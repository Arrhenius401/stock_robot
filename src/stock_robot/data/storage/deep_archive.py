"""深度分析专用的不可覆盖观察记录。缓存可刷新，存档只追加。"""

import hashlib
import json
import zlib
from dataclasses import asdict
from datetime import datetime, time, timedelta
from pathlib import Path

from pydantic import ConfigDict, TypeAdapter

from stock_robot.data.providers.deep_research import ResearchData, TradingSession
from stock_robot.data.providers.research_sources import CHINA, INDEX, ticker
from stock_robot.data.storage.research_store import Store
from stock_robot.data.storage.source_files import json_digest

# 版本随影响重算的输入格式、公式或报告实现变化而更新。
FORMAT = "deep-input-v1"
RULES = "five-v1"
BUILD = "deep-report-forward-v1"
# 通过外层列表配置非有限数的无损序列化。行情缺值不能还原为零。
_CODEC = TypeAdapter(list[ResearchData], config=ConfigDict(ser_json_inf_nan="strings"))


def source_bundle() -> dict[str, str]:
    """冻结决定规则、输入、成交和结果的实际源码，含尚未提交的修改。"""
    base = Path(__file__).resolve().parents[2]
    files = (
        "analysis/deep_research.py",
        "analysis/deep_returns.py",
        "analysis/deep_outcomes.py",
        "backtest/daily.py",
        "backtest/holding.py",
        "backtest/holding_inputs.py",
        "data/processing/financial_snapshot.py",
        "data/providers/a_financial_sources.py",
        "data/providers/deep_research.py",
        "data/providers/latest_research.py",
        "data/providers/research_sources.py",
        "data/storage/financial_history.py",
        "data/storage/deep_archive.py",
        "data/storage/research_store.py",
        "report/deep_research.py",
        "report/deep_history.py",
        "report/latest_research.py",
        "report/deep_forward.py",
    )
    return {name: (base / name).read_text(encoding="utf-8") for name in files}


def sources(bundle: dict[str, str]) -> dict[str, str]:
    return {
        name: hashlib.sha256(text.encode()).hexdigest() for name, text in bundle.items()
    }


def _bound(store: Store, data: ResearchData, stamps: dict) -> bool:
    """只有最新收盘入口可入组。把同日成分、行业、行情、财报和派息凭据绑定到本次输入。"""
    snap = data.stock.snapshot
    day, code = str(snap.as_of), snap.symbol
    digest = json_digest(store.hashes)
    daily = "daily:" + ticker(code)
    required = {
        "members:",
        daily,
        "daily:" + INDEX,
        "finance:" + code,
        "dividend:" + code,
    }
    for p in data.peers:
        required.update(("peer:" + p.snapshot.symbol, "finance:" + p.snapshot.symbol))
    if data.version != "latest-v1" or any(
        stamps.get(k, {}).get("day") != day for k in required
    ):
        return False
    if any(c.snapshot.dataset_id != digest for c in [data.stock, *data.peers]):
        return False
    # Batch.industry 允许复用已核验且成分未变的行业表，不能要求每次重新发布。
    if "industry:" not in stamps or stamps["industry:"]["day"] > day:
        return False
    members = store.used["members:"].value or {}
    groups = (store.used["industry:"].value or {}).get("groups", {})
    if any(
        c not in members or groups.get(c) != data.industry
        for c in [code, *(p.snapshot.symbol for p in data.peers)]
    ):
        return False
    quote = (store.used[daily].value or {}).get(day)
    return bool(
        quote
        and float(quote[0]) == data.stock.close
        and (store.used["daily:" + INDEX].value or {}).get(day)
        and all(
            store.used["finance:" + c.snapshot.symbol].value
            for c in [data.stock, *data.peers]
        )
        and json_digest(data.actions)
        == json_digest(store.used["dividend:" + code].value)
    )


def _timely(data: ResearchData, now: datetime, calendar: dict) -> bool:
    day = data.stock.snapshot.as_of
    local = now.astimezone(CHINA)
    # 只对已核实交易日开放候选。跨日重跑须早于下一交易日集合竞价。
    close = datetime.combine(day, time(15), CHINA)
    if calendar.get(str(day)) != "1" or local < close:
        return False
    cursor = day + timedelta(days=1)
    while cursor <= local.date():
        flag = calendar.get(str(cursor))
        if flag == "1":
            return TradingSession(
                close, datetime.combine(cursor, time(9, 15), CHINA)
            ).prospective(local)
        if flag != "0":
            return False
        cursor += timedelta(days=1)
    return True


def _checksum(
    key: str,
    security: str,
    day: str,
    rules: str,
    complete: int,
    created: str,
    candidate: int,
    payload: bytes,
) -> str:
    # 索引列决定样本归属，必须和压缩内容一起防止意外改写。
    return json_digest(
        [
            key,
            security,
            day,
            rules,
            complete,
            created,
            candidate,
            hashlib.sha256(payload).hexdigest(),
        ]
    )


def verified_payload(store: Store, key: str) -> bytes:
    """先验索引和原文的绑定，旧批次可以不解析其输入格式。"""
    row = store.con.execute(
        "SELECT security,day,rules,complete,created,candidate,payload,digest FROM deep_observations WHERE id=?",
        (key,),
    ).fetchone()
    if not row or _checksum(key, *row[:-1]) != row[-1]:
        raise ValueError("深度分析存档不存在或校验失败")
    return row[-2]


def restore(store: Store, key: str) -> tuple[ResearchData, dict]:
    """校验后返回冻结输入和当时产物，允许断网复算。"""
    payload = verified_payload(store, key)
    try:
        record = json.loads(zlib.decompress(payload))
    except zlib.error as exc:
        raise ValueError("深度分析存档无法解压") from exc
    if record["format"] != FORMAT:
        raise ValueError("不支持的深度分析存档版本")
    (data,) = _CODEC.validate_json(record["inputs"])
    return data, record["report"]


def archive(store: Store, data: ResearchData, report: dict, now: datetime) -> str:
    """在最新研究的独占锁内保存首次输入。修订可供复查，不替换原有候选。"""
    data.check_basis()
    snap = data.stock.snapshot
    security = json_digest(asdict(data.stock.identity))
    day = str(snap.as_of)
    if (report["as_of"], report["symbol"], report["dataset"]) != (
        day,
        snap.symbol,
        snap.dataset_id,
    ):
        raise ValueError("报告与存档输入不匹配")
    stamps = {}
    for key in store.hashes:
        entry = store.prior(key)
        if (
            not entry
            or json_digest([key, entry["day"], entry["data"]]) != store.hashes[key]
        ):
            raise ValueError(f"无法核实取数凭据 {key}")
        stamps[key] = {
            k: entry[k] for k in ("day", "source", "parser", "fetched", "count")
        }
    raw = _CODEC.dump_json([data]).decode()
    effective = json.loads(raw)[0]
    # 复用次数、取数时钟和说明文案不改变当时实际采用的指标。
    effective.pop("provenance")
    # 周末重跑会滚动日历并改变整批摘要。只把决定满期的有效日期纳入去重。
    effective.pop("coverage_notes")
    for company in [effective["stock"], *effective["peers"]]:
        company["snapshot"].pop("dataset_id")
    inputs = {k: v for k, v in store.hashes.items() if k not in ("month", "calendar")}
    # 获取成功不等于可判定。缺少关键字段的报告不能占用首次有效观察。
    complete = int(
        not data.issues
        and report["decision"] not in ("暂不能判断", "模型不适用")
        and data.actions is not None
        and day in data.quotes
    )
    key = json_digest(
        [security, day, RULES, BUILD, FORMAT, complete, effective, inputs]
    )
    created = now.isoformat()
    # 只有明确启用后产生的观察才绑定前瞻批次。旧库和独立报告不补记。
    protocol = None
    if store.con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='deep_protocols'"
    ).fetchone():
        row = store.con.execute(
            "SELECT id FROM deep_protocols WHERE fingerprint=?",
            (json_digest(sources(source_bundle())),),
        ).fetchone()
        if row:
            protocol = row[0]
    record = {
        "protocol": protocol,
        "format": FORMAT,
        "rules": RULES,
        "build": BUILD,
        "inputs": raw,
        "report": report,
        "receipts": stamps,
        "hashes": store.hashes,
        "created": created,
    }
    payload = zlib.compress(
        json.dumps(
            record, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
    )
    calendar = store.used.get("calendar")
    verified = (
        data.scope
        and data.scope.security == data.stock.identity
        and data.scope.day == snap.as_of
        and data.scope.industry == data.industry
        and data.scope.rules == RULES
        and data.member
        and data.scope.membership_digest == store.hashes.get("members:")
        and calendar
        and calendar.value
        and _timely(data, now, calendar.value)
        and (protocol is None or _bound(store, data, stamps))
        and all(datetime.fromisoformat(v["fetched"]) <= now for v in stamps.values())
        and all(
            not r.updated or r.updated <= now.astimezone(CHINA).date()
            for c in [data.stock, *data.peers]
            for r in c.snapshot.inputs
        )
    )
    with store.con as con:
        con.execute("""CREATE TABLE IF NOT EXISTS deep_observations (
            id TEXT PRIMARY KEY, security TEXT NOT NULL, day TEXT NOT NULL, rules TEXT NOT NULL,
            complete INTEGER NOT NULL, created TEXT NOT NULL, candidate INTEGER NOT NULL,
            payload BLOB NOT NULL, digest TEXT NOT NULL)""")
        con.execute("""CREATE UNIQUE INDEX IF NOT EXISTS deep_first_candidate
            ON deep_observations(security,day,rules) WHERE candidate=1""")
        if con.execute("SELECT 1 FROM deep_observations WHERE id=?", (key,)).fetchone():
            restore(store, key)
            return key
        prior = con.execute(
            """SELECT id FROM deep_observations
            WHERE security=? AND day=? AND rules=? AND complete=1 LIMIT 1""",
            (security, day, RULES),
        ).fetchone()
        if prior:
            restore(store, prior[0])
        candidate = int(bool(complete and verified and not prior))
        con.execute(
            "INSERT INTO deep_observations VALUES (?,?,?,?,?,?,?,?,?)",
            (
                key,
                security,
                day,
                RULES,
                complete,
                created,
                candidate,
                payload,
                _checksum(
                    key, security, day, RULES, complete, created, candidate, payload
                ),
            ),
        )
    return key
