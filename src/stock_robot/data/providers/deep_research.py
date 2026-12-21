"""在同一已校验的本地发布批次内读取个股和同日同行，不建立额外数据库。"""

import csv
import hashlib
import json
import logging
import os
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from math import isclose, isfinite, nan
from pathlib import Path
from typing import Literal

from stock_robot.data.processing.financial_snapshot import (
    Snapshot,
    snapshot_from_reports,
)
from stock_robot.data.storage.financial_history import Release, normalize

logger = logging.getLogger(__name__)


class NotCovered(ValueError):
    """本地批次未覆盖请求标的。"""


@dataclass(frozen=True)
class Security:
    """深度分析的证券身份。同发行人不同股份或交易柜台不能共用每股数据。"""

    market: Literal["CN", "HK", "US"]
    venue: str
    symbol: str
    share_class: str
    counter: str

    @classmethod
    def mainland(cls, symbol: str) -> "Security":
        return cls(
            "CN", "XSHG" if symbol.startswith("6") else "XSHE", symbol, "A", "CNY"
        )


@dataclass(frozen=True)
class TradingSession:
    """交易所提供收盘和下一可交易时刻，时区和提前收盘均由数据入口确定。"""

    close_at: datetime
    next_open_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.close_at.tzinfo is None or (
            self.next_open_at is not None
            and (self.next_open_at.tzinfo is None or self.next_open_at <= self.close_at)
        ):
            raise ValueError("交易时刻必须带时区，下一开市须晚于收盘")

    def visible(
        self, announced: datetime | date, revised: datetime | date | None = None
    ) -> bool:
        """只有日期时不假设盘前可见，修订版本还须通过修订时间检查。"""
        for stamp in (announced, revised):
            if isinstance(stamp, datetime):
                if stamp.tzinfo is None or stamp > self.close_at:
                    return False
            elif stamp is not None and stamp >= self.close_at.date():
                return False
        return True

    def prospective(self, generated: datetime) -> bool:
        return bool(
            generated.tzinfo
            and self.next_open_at
            and self.close_at <= generated < self.next_open_at
        )


@dataclass(frozen=True)
class EvidenceScope:
    """在数据入口绑定历史样本约束，报告生成时逐项核对。"""

    security: Security
    day: date
    industry: str
    membership_digest: str
    universe: str = "hs300"
    accounting: str = "CN-季度扣非-CNY"
    classification: str = "申万一级"
    sample: str = "hs300-20251231-v1"
    rules: str = "five-v1"


@dataclass(frozen=True)
class Company:
    snapshot: Snapshot
    close: float
    pe: float
    pb: float
    security: Security | None = None

    @property
    def identity(self) -> Security:
        return self.security or Security.mainland(self.snapshot.symbol)

    def check_basis(self) -> None:
        """禁止其他市场借用当前 A 股季度模型，修订值另在报告披露。"""
        snap = self.snapshot
        if (
            snap.market != "CN"
            or len(snap.symbol) != 6
            or not snap.symbol.isdigit()
            or snap.symbol[0] not in "036"
            or self.identity != Security.mainland(snap.symbol)
        ):
            raise NotCovered("该证券的市场、交易场所或股类不适用当前深度分析口径。")
        session = TradingSession(
            datetime.combine(snap.as_of, time(15), timezone(timedelta(hours=8)))
        )
        for r in (*snap.inputs, *(q.report for q in snap.quarters if q.report)):
            if (
                r.symbol != snap.symbol
                or r.market != snap.market
                or r.currency != "CNY"
                or not session.visible(r.notice)
            ):
                raise NotCovered("财报证券、币种或公告日与本次深度分析不符。")


@dataclass(frozen=True)
class Liquidity:
    """深度报告的补充依据，随判断保存。流量为年内累计，存量为期末值。"""

    digest: str
    current_ratio: float
    quick_ratio: float
    current_liabilities: float
    operating_cash: float


def liquidity(snapshot: Snapshot, raw: list[str]) -> Liquidity | None:
    """仅接纳构成当前快照的同一原始行，不按日期猜测版本或从其他期补数。"""
    report = snapshot.quarters[0].report if snapshot.quarters else None
    if not report or report.industry_type != "通用":
        return None
    for text in raw:
        if hashlib.sha256(text.encode()).hexdigest() != report.digest:
            continue
        row = json.loads(text)
        fields = ("LD", "SD", "LIABILITY", "CL_TL", "CA_TA", "XJLLB")
        assets, cash = report.values.get("assets"), report.values.get("cashflow")
        if (
            assets is None
            or cash is None
            or any(isinstance(row.get(k), bool) for k in fields)
        ):
            return None
        try:
            current, quick, debts, share, portion, flow = (
                float(row[k]) for k in fields
            )
        except (KeyError, ValueError, TypeError, OverflowError):
            return None
        # 两个占比以百分数存储。比率勾稽不通过时仍可出原报告。
        cl = debts * share / 100
        if (
            not all(
                map(isfinite, (current, quick, cl, flow, float(cash), float(assets)))
            )
            or not (0 < share <= 100 and 0 <= portion <= 100 and cl > 0 and assets > 0)
            or not 0 <= quick <= current
            or not isclose(current, float(assets) * portion / 100 / cl, abs_tol=1e-8)
            or not isclose(flow, float(cash) / cl, abs_tol=1e-8)
        ):
            return None
        return Liquidity(report.digest, current, quick, cl, float(cash))
    return None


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
    scope: EvidenceScope | None = None
    confirmed_end: str | None = None
    invalid_months: tuple[str, ...] = ()
    suspended: tuple[str, ...] = ()
    exclusions: tuple[str, ...] = ()
    liquidity: Liquidity | None = None

    def check_basis(self) -> None:
        """先核对所有身份，防止拼入另一批报告的同行或未来数据。"""
        self.stock.check_basis()
        snap = self.stock.snapshot
        if self.liquidity and (
            not snap.quarters
            or not snap.quarters[0].report
            or self.liquidity.digest != snap.quarters[0].report.digest
        ):
            raise NotCovered("流动性资料与本期财报版本不符。")
        if any(
            d > str(snap.as_of)
            for rows in (self.quotes, self.benchmark, self.actions or {})
            for d in rows
        ):
            raise NotCovered("行情或分红送转日期超过观察日。")
        seen = {self.stock.identity}
        for peer in self.peers:
            peer.check_basis()
            other = peer.snapshot
            if (
                peer.identity in seen
                or other.as_of != snap.as_of
                or other.dataset_id != snap.dataset_id
                or not other.quarters
                or not snap.quarters
                or other.quarters[0].period != snap.quarters[0].period
            ):
                raise NotCovered("同行身份重复或观察日、批次、财报期间不一致。")
            seen.add(peer.identity)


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
    # 读取观察截点前已公开的公司财报并构造历史快照，再与观察日行情关联。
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
    # 从同一个历史发布批次读取标的、基准和其他证据，先校验输入列与快照口径再构造研究数据。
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
    # 离线发布包也须按沪深市场收盘时间选择观察日，不依赖机器所在时区。
    now = datetime.now(timezone(timedelta(hours=8)))
    today = (now.date() - timedelta(days=int(now.hour < 15))).isoformat()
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
            "SELECT sw_name FROM observation_facts WHERE code=? AND day=?",
            (code, day),
        ).fetchone()
        if row is None or not quotes or day not in benchmark:
            raise NotCovered("该股票缺少能与本地行业批次对齐的行情。")
        (industry,) = row
        membership = "csi300_membership_intervals.csv"
        members = set()
        if membership in release.inputs:
            intervals = csv.DictReader(
                release.read(membership).decode("utf-8-sig").splitlines()
            )
            # 调出日已不属于该指数，成员区间左闭右开。停牌不改变成员资格。
            members = {
                r["code"]
                for r in intervals
                if r["start_date"] <= day and (not r["end_date"] or day < r["end_date"])
            }
        member = code in members
        as_of = date.fromisoformat(day)
        stock, name = company(
            con, code, as_of, release, quotes.get(day, (nan, nan, nan))
        )
        # 发布批次与最新收盘入口共用校验，仅取目标公司本期原文。
        financial_rows = (
            [
                r[0]
                for r in con.execute(
                    "SELECT payload FROM financial_reports WHERE code=? AND period=? AND notice<?",
                    (code, str(stock.snapshot.quarters[0].period), day),
                )
            ]
            if stock.snapshot.quarters
            else []
        )
        peers = []
        if members and industry and industry != "未分类" and stock.snapshot.quarters:
            rows = con.execute(
                """SELECT f.code, f.close, s.pe_ttm, s.pb_mrq
              FROM observation_facts f JOIN daily_samples s USING(code,day)
              WHERE f.day=? AND f.sw_name=? AND f.code<>? AND s.can_open_position=1
              AND f.tradestatus='1' AND f.volume>0 AND f.close>0 ORDER BY f.code""",
                (day, industry, code),
            )
            for symbol, close, pe, pb in rows:
                if symbol not in members:
                    continue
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
        scope=EvidenceScope(stock.identity, as_of, industry, release.inputs[membership])
        if member
        else None,
        suspended=tuple(r[0] for r in raw["rows"] if r[0] <= day and r[6] == "0"),
        liquidity=liquidity(stock.snapshot, financial_rows),
    )
