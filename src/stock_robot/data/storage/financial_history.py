"""从已发布的 A 股结构化数据集建立独立的季度库。每个报告期只保留一个当前值。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from stock_robot.data.collection_state import ValueResult, make_record
from stock_robot.data.storage.source_files import (
    SourceFileReceipt,
    json_digest,
    stream_source,
)

# 主要指标表的金额为人民币元。权益合计含少数股东权益，不能作为归母净资产。
FIELDS = {
    "revenue": "OPERATE_INCOME_PK",
    "total_revenue": "TOTALOPERATEREVE",
    "profit": "PARENTNETPROFIT",
    "adjusted": "KCFJCXSYJLR",
    "cashflow": "NETCASH_OPERATE_PK",
    "assets": "TOTAL_ASSETS_PK",
    "equity": "TOTAL_EQUITY_PK",
    "parent_equity": "TOTAL_PARENT_EQUITY",
    "shares": "TOTAL_SHARE",
    "eps": "EPSJB",
}
UNITS = {k: {"shares": "股", "eps": "元/股"}.get(k, "元") for k in FIELDS}
SOURCE = "东方财富主要财务指标"
SCHEMA = "cn-main-1"
QUARTERS = ("03-31", "06-30", "09-30", "12-31")


@dataclass(frozen=True)
class Release:
    database: Path
    version: str
    digest: str
    inputs: dict[str, str]

    @classmethod
    def open(cls, catalog: Path, index: str = "hs300") -> Release:
        # 从目录中定位唯一有效的研究发布批次，再解析数据库和清单的位置。
        root = catalog.resolve().parent
        items = [
            x
            for x in json.loads(catalog.read_bytes())["datasets"]
            if x["index"] == index
        ]
        if len(items) != 1:
            raise ValueError("数据目录未唯一匹配指数")
        item = items[0]
        database = (root / item["database"]).resolve()
        manifest = (root / item["manifest"]).resolve()
        if not database.is_relative_to(root) or manifest.parent != database.parent:
            raise ValueError("数据文件不属于当前发布目录")
        meta = json.loads(manifest.read_bytes())
        digest = item["database_sha256"]
        if (
            digest != meta["database_sha256"]
            or SourceFileReceipt.inspect(database).sha256 != digest
        ):
            raise ValueError("发布库摘要不符")
        raw = (database.parent / "sources.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != meta["source_manifest_sha256"]:
            raise ValueError("来源清单摘要不符")
        return cls(database, item["version"], digest, json.loads(raw)["inputs"])

    def read(self, name: str) -> bytes:
        path = (self.database.parent / name).resolve()
        if not path.is_relative_to(self.database.parent) or name not in self.inputs:
            raise ValueError(f"未登记来源 {name}")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != self.inputs[name]:
            raise ValueError(f"来源摘要不符 {name}")
        return raw

    @contextmanager
    def _pinned_path(self) -> Iterator[Path]:
        """Windows 持有禁止替换的读句柄。允许重命名打开文件的平台只读经核验的独占副本。"""
        with self.database.open("rb") as src:
            if os.name == "nt":
                if hashlib.file_digest(src, "sha256").hexdigest() != self.digest:
                    raise ValueError("读取期间发布库摘要不符")
                yield self.database
                return
            with tempfile.TemporaryDirectory(prefix="financial-release-") as root:
                path = Path(root) / "snapshot.sqlite"
                with path.open("xb") as target:
                    receipt = stream_source(
                        iter(lambda: src.read(1024 * 1024), b""),
                        target,
                        expected_size=os.fstat(src.fileno()).st_size,
                    )
                if receipt.sha256 != self.digest:
                    raise ValueError("读取期间发布库摘要不符")
                yield path

    @contextmanager
    def verified_connection(self) -> Iterator[sqlite3.Connection]:
        """固定读取事务。开始和结束均核对发布库，拒绝未计入摘要的 WAL。"""
        with self._pinned_path() as path, closing(read_only(path)) as con:
            con.execute("BEGIN")
            con.execute("SELECT count(*) FROM sqlite_master").fetchone()
            self._verify_database()
            yield con
            self._verify_database()

    def _verify_database(self) -> None:
        wal = self.database.with_name(self.database.name + "-wal")
        if (wal.exists() and wal.stat().st_size) or SourceFileReceipt.inspect(
            self.database
        ).sha256 != self.digest:
            raise ValueError("读取期间发布库摘要不符")

    def reports(self) -> Iterator[tuple[str, str, str | None, str | None, str]]:
        with self.verified_connection() as con:
            yield from con.execute(
                "SELECT code,period,notice,updated,payload FROM financial_reports ORDER BY code,period"
            )


def read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


@dataclass(frozen=True)
class Report:
    symbol: str
    issuer: str
    industry_type: str
    period: date
    notice: date
    updated: date | None
    values: dict[str, Decimal | None]
    digest: str
    market: str = "CN"
    currency: str = "CNY"
    scope: str = "来源未标明"


def _number(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("字段金额无效") from exc
    if not number.is_finite():
        raise ValueError("金额非有限值")
    return number


def normalize(
    symbol: str, period: str, notice: str | None, updated: str | None, raw: str
) -> Report:
    # 在写入历史财报前核对标的、币种与披露时间，只接受符合历史截点口径的记录。
    row = json.loads(raw, parse_float=Decimal)
    if (
        not isinstance(row, dict)
        or not re.fullmatch("[0-9]{6}", symbol)
        or row.get("SECURITY_CODE") != symbol
        or not row.get("ORG_CODE")
    ):
        raise ValueError("证券或机构身份不明")
    for key, expected in (
        ("REPORT_DATE", period),
        ("NOTICE_DATE", notice),
        ("UPDATE_DATE", updated),
    ):
        if (str(row.get(key) or "")[:10] or None) != expected:
            raise ValueError("来源日期不一致")
    if not notice or notice <= period or period[5:] not in QUARTERS:
        raise ValueError("报告期或公告日无效")
    if row.get("CURRENCY") != "CNY":
        raise ValueError("非人民币")
    if updated and updated < notice:
        raise ValueError("更新早于公告")
    values = {field: _number(row.get(name)) for field, name in FIELDS.items()}
    if all(x is None for x in values.values()):
        raise ValueError("无可用字段")
    return Report(
        symbol,
        str(row["ORG_CODE"]),
        str(row.get("ORG_TYPE") or "未知"),
        date.fromisoformat(period),
        date.fromisoformat(notice),
        date.fromisoformat(updated) if updated else None,
        values,
        hashlib.sha256(raw.encode()).hexdigest(),
        scope=str(row.get("REPORT_SCOPE") or "来源未标明"),
    )


def _encoded(r: Report) -> str:
    return json.dumps(asdict(r), ensure_ascii=False, sort_keys=True, default=str)


def _decode(raw: str) -> Report:
    row = json.loads(raw)
    for key in ("period", "notice", "updated"):
        if row[key]:
            row[key] = date.fromisoformat(row[key])
    row["values"] = {k: _number(v) for k, v in row["values"].items()}
    return Report(**row)


def publish_history(
    path: Path,
    rows: Iterable[tuple[str, str, str | None, str | None, str]],
    *,
    version: str,
    source_sha: str,
    acquired_at: datetime | None = None,
) -> ValueResult[dict]:
    """一次替换完整批次。获取时间未知时保留空值，另记本地导入时间。"""
    if acquired_at is not None and acquired_at.utcoffset() is None:
        raise ValueError("采集时间缺少时区")
    if not version or not re.fullmatch("[0-9a-f]{64}", source_sha):
        raise ValueError("缺少发布来源凭据")
    reports = []
    excluded = []
    seen = set()
    coverage: Counter[str] = Counter()
    for code, period, notice, updated, payload in rows:
        if (code, period) in seen:
            raise ValueError(f"重复季度 {code} {period}")
        seen.add((code, period))
        try:
            r = normalize(code, period, notice, updated, payload)
        except ValueError as exc:
            excluded.append((code, period, str(exc)))
            continue
        reports.append((r.market, code, period, notice, _encoded(r)))
        coverage.update(k for k, v in r.values.items() if v is not None)
    if not reports:
        raise ValueError("没有有效财报，保留原库")
    reports.sort()
    excluded.sort()
    batch = {
        "schema": SCHEMA,
        "version": version,
        "source": SOURCE,
        "source_sha256": source_sha,
        "received": len(seen),
        "accepted": len(reports),
        "excluded": len(excluded),
        "fields": {k: coverage[k] for k in FIELDS},
        "source_fields": FIELDS,
        "units": UNITS,
        "acquired_at": acquired_at.isoformat() if acquired_at else None,
    }
    batch["dataset_id"] = json_digest([batch, reports, excluded])
    batch["imported_at"] = datetime.now(UTC).isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if tables and tables != {
            "history_batch",
            "history_reports",
            "history_exclusions",
        }:
            raise ValueError("目标文件不是独立财务库")
        con.execute(
            "CREATE TABLE IF NOT EXISTS history_batch(id INTEGER PRIMARY KEY CHECK(id=1), metadata TEXT NOT NULL)"
        )
        con.execute(
            "CREATE TABLE IF NOT EXISTS history_reports(market TEXT,symbol TEXT,period TEXT,notice TEXT,payload TEXT,PRIMARY KEY(market,symbol,period)) WITHOUT ROWID"
        )
        con.execute(
            "CREATE TABLE IF NOT EXISTS history_exclusions(symbol TEXT,period TEXT,reason TEXT)"
        )
        con.execute("DELETE FROM history_reports")
        con.execute("DELETE FROM history_exclusions")
        con.executemany("INSERT INTO history_reports VALUES (?,?,?,?,?)", reports)
        con.executemany("INSERT INTO history_exclusions VALUES (?,?,?)", excluded)
        con.execute(
            "INSERT OR REPLACE INTO history_batch VALUES (1,?)",
            (json.dumps(batch, ensure_ascii=False),),
        )
    return ValueResult(
        batch,
        make_record(
            SOURCE,
            "partial" if excluded else "complete",
            collected_at=acquired_at,
            cache_status="cache",
            error_message=f"{len(excluded)} 条排除原因见 history_exclusions"
            if excluded
            else "",
        ),
    )


def import_release(release: Release, path: Path) -> ValueResult[dict]:
    if path.resolve().is_relative_to(release.database.parent):
        raise ValueError("不能在已发布目录内写库")
    return publish_history(
        path, release.reports(), version=release.version, source_sha=release.digest
    )


class FinancialHistory:
    """加载一次一致的只读视图，避免一次研究中途切换数据集。"""

    def __init__(self, path: Path):
        # 加载并核验历史财务数据的批次身份，再按标的整理可用于截点查询的披露序列。
        self._series: dict[str, list[Report]] = {}
        with closing(read_only(path)) as con:
            con.execute("BEGIN")
            self.batch = json.loads(
                con.execute("SELECT metadata FROM history_batch WHERE id=1").fetchone()[
                    0
                ]
            )
            rows = con.execute(
                "SELECT * FROM history_reports ORDER BY market,symbol,period"
            ).fetchall()
            excluded = con.execute(
                "SELECT * FROM history_exclusions ORDER BY symbol,period"
            ).fetchall()
        identity = {
            k: v
            for k, v in self.batch.items()
            if k not in ("dataset_id", "imported_at")
        }
        if (
            self.batch["schema"] != SCHEMA
            or json_digest([identity, rows, excluded]) != self.batch["dataset_id"]
        ):
            raise ValueError("财务库格式或摘要不符")
        self.exclusions = excluded
        for _, symbol, _, _, payload in rows:
            self._series.setdefault(symbol, []).append(_decode(payload))

    @property
    def symbols(self) -> tuple[str, ...]:
        return tuple(self._series)

    def reports(self, symbol: str, *, market: str = "CN") -> tuple[Report, ...]:
        if market != "CN":
            raise ValueError("暂只支持 A 股")
        return tuple(
            replace(r, values=r.values.copy()) for r in self._series.get(symbol, ())
        )
