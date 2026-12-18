"""在同一已校验的本地发布批次内读取个股和同日同行，不建立额外数据库。"""

import json
import logging
import os
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from math import isfinite, nan
from pathlib import Path

from stock_robot.data.processing.financial_snapshot import (
    Snapshot,
    snapshot_from_reports,
)
from stock_robot.data.storage.financial_history import Release, normalize

logger = logging.getLogger(__name__)


class NotCovered(ValueError):
    """本地批次未覆盖请求标的。"""


@dataclass(frozen=True)
class Company:
    snapshot: Snapshot
    close: float
    pe: float
    pb: float


@dataclass(frozen=True)
class ResearchData:
    stock: Company
    name: str
    industry: str
    member: bool
    peers: list[Company]
    benchmark: dict[str, float]
    # 收盘价、PE、PB。休市或停牌不作为买入点。
    quotes: dict[str, tuple[float, float, float]]
    # 除权除息日对应每股现金和送转比例。None 表示资料缺失。
    actions: dict[str, tuple[float, float]] | None
    version: str
    # 联网报告单独说明覆盖和失败原因。旧批次不填，保持历史输出。
    coverage_notes: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()
    provenance: tuple[str, ...] = ()


def positive(x: object) -> float:
    if x is None or x == "":
        return nan
    v = float(str(x))
    return v if isfinite(v) and v > 0 else nan


def company(
    con: sqlite3.Connection,
    code: str,
    day: date,
    release: Release,
    quote: tuple[float, float, float],
) -> tuple[Company, str]:
    rows = con.execute(
        "SELECT period,notice,updated,payload FROM financial_reports WHERE code=? AND notice<? ORDER BY period DESC LIMIT 26",
        (code, day.isoformat()),
    )
    reports = []
    name = code
    for period, notice, updated, payload in rows:
        try:
            report = normalize(code, period, notice, updated, payload)
        except ValueError as exc:
            logger.warning("跳过无效财报 %s %s %s", code, period, exc)
            continue
        if not reports:
            name = json.loads(payload).get("SECURITY_NAME_ABBR") or code
        reports.append(report)
    snapshot = snapshot_from_reports(
        tuple(reports), code, day, dataset=release.digest, periods=21
    )
    return Company(snapshot, *quote), name


def actions_for(release: Release, code: str, day: str):
    key = f"dividends-by-issuer/{code}.json"
    if key not in release.inputs:
        return None
    amounts: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for item in json.loads(release.read(key)):
        d = (item["除权除息日"] or "")[:10]
        if d and d <= day and item["方案进度"] == "实施分配":
            amounts[d][0] += float(item["现金分红-现金分红比例"] or 0) / 10
            amounts[d][1] += float(item["送转股份-送转总比例"] or 0) / 10
    return {k: (v[0], v[1]) for k, v in sorted(amounts.items())}


def read_research(code: str, catalog: Path | None = None) -> ResearchData:
    catalog = catalog or Path(
        os.environ.get(
            "STOCK_ROBOT_CATALOG", "../stock-robot-datasets/local/datasets/catalog.json"
        )
    )
    release = Release.open(catalog)
    quote_key = f"daily/{'sh' if code.startswith('6') else 'sz'}.{code}.json"
    if quote_key not in release.inputs:
        raise NotCovered("本地沪深 300 历史样本未覆盖该股票，请使用普通研报。")
    raw = json.loads(release.read(quote_key))
    if raw["fields"] != [
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "tradestatus",
        "peTTM",
        "pbMRQ",
    ]:
        raise ValueError("行情列定义发生变化")
    index = json.loads(release.read("daily/sh.000300.json"))
    if index["fields"][:5] != raw["fields"][:5]:
        raise ValueError("指数列定义发生变化")
    today = datetime.now().astimezone().date().isoformat()
    with release.verified_connection() as con:
        day = con.execute(
            "SELECT max(day) FROM observation_facts WHERE day<=?", (today,)
        ).fetchone()[0]
        if not day:
            raise NotCovered("缺少可用观察日。")
        benchmark = {r[0]: positive(r[4]) for r in index["rows"] if r[0] <= day}
        quotes = {
            r[0]: (positive(r[4]), positive(r[7]), positive(r[8]))
            for r in raw["rows"]
            if r[0] <= day
            and r[6] == "1"
            and float(r[5] or 0) > 0
            and float(r[4] or 0) > 0
        }
        row = con.execute(
            "SELECT f.sw_name,s.can_open_position FROM observation_facts f JOIN daily_samples s USING(code,day) WHERE f.code=? AND f.day=?",
            (code, day),
        ).fetchone()
        if row is None or not quotes or day not in benchmark:
            raise NotCovered("该股票缺少能与本地行业批次对齐的行情。")
        industry, member = row
        as_of = date.fromisoformat(day)
        stock, name = company(
            con, code, as_of, release, quotes.get(day, (nan, nan, nan))
        )
        peers = []
        if industry and industry != "未分类" and stock.snapshot.quarters:
            rows = con.execute(
                """SELECT f.code, f.close, s.pe_ttm, s.pb_mrq
              FROM observation_facts f JOIN daily_samples s USING(code,day)
              WHERE f.day=? AND f.sw_name=? AND f.code<>? AND s.can_open_position=1
              AND f.tradestatus='1' AND f.volume>0 AND f.close>0 ORDER BY f.code""",
                (day, industry, code),
            )
            for symbol, close, pe, pb in rows:
                peer, _ = company(
                    con,
                    symbol,
                    as_of,
                    release,
                    (positive(close), positive(pe), positive(pb)),
                )
                if (
                    peer.snapshot.quarters
                    and peer.snapshot.quarters[0].period
                    == stock.snapshot.quarters[0].period
                ):
                    peers.append(peer)
    return ResearchData(
        stock,
        name,
        industry or "未分类",
        bool(member),
        peers,
        benchmark,
        quotes,
        actions_for(release, code, day),
        release.version,
    )
