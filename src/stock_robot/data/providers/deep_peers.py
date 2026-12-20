"""深度分析专用的同行快照。当前行业名单只用于本次横向比较，不回填历史。"""

import json
import logging
import re
from datetime import date
from time import monotonic

from pydantic import BaseModel

from stock_robot.core.symbols import is_us_symbol, normalize_symbol
from stock_robot.data.processing.peer_comparison_rules import (
    finite,
    iso_date,
    normalize_financial_rows,
)
from stock_robot.data.providers.a_financial_sources import _EM_MAIN, _market
from stock_robot.data.providers.peer_comparison_fetch import fetch_financial_rows
from stock_robot.data.providers.research_sources import Sources
from stock_robot.data.providers.us_industry import normalize_us_code
from stock_robot.data.providers.us_stock import BAIDU_METRICS, _baidu_metric
from stock_robot.data.schemas import IndustryData, ValuationData

logger = logging.getLogger(__name__)


class Peer(BaseModel):
    """每个指标独立缺失。营业指标只保留与目标期间相符的行。"""

    pe_ttm: float | None = None
    pb: float | None = None
    net_margin: float | None = None
    roe: float | None = None
    revenue_growth_yoy: float | None = None
    previous_growth: float | None = None


SCOPES = {
    "CN": "申万三级",
    "HK": "港股通·恒生HSICS二级",
    "US": "东财美股 F10 行业（BELONG_INDUSTRY）",
}


def same_market(code: str, market: str) -> bool:
    """拒绝其他市场及不同格式的重复代码，避免重复计数或拼入批量请求。"""
    if market == "US":
        return is_us_symbol(code) and code == normalize_symbol(code)
    if market == "HK":
        return bool(re.fullmatch(r"[0-9]{5}\.HK", code))
    return market == "CN" and bool(
        re.fullmatch(r"(?:(?:60|68|00|30)[0-9]{4}|920[0-9]{3}|[48][0-9]{5})", code)
    )


class Pool(BaseModel):
    """同市场的当次样本。行业名单日期与估值交易日分别保留。"""

    market: str
    symbol: str
    day: date
    scope: str
    industry: str
    classification: str
    source: str
    start: date | None = None
    end: date | None = None
    basis: str = ""
    members: dict[str, Peer]
    exclusions: dict[str, str] = {}

    @property
    def use_roe(self) -> bool:
        # 银行、保险的收入和普通企业口径不同，不以销售净利率替代 ROE。
        return any(k in self.industry for k in ("银行", "保险"))


def _mainland(web: Sources, symbols: list[str], end: date, day: date) -> list[dict]:
    """复用深度研究财报入口。整批校验证券与条数，过滤观察日尚不可见的版本。"""
    rows = []
    for i in range(0, len(symbols), 40):
        batch = symbols[i : i + 40]
        codes = {s + "." + _market(s).upper() for s in batch}
        names = ",".join(f'"{s}"' for s in sorted(codes))
        params = {
            "type": "RPT_F10_FINANCE_MAINFINADATA",
            "sty": "ALL",
            "filter": f"""(SECUCODE in ({names}))(REPORT_DATE>='{end.year - 1}-01-01')(REPORT_DATE<='{end}')""",
            "p": "1",
            "ps": "500",
            "sr": "-1",
            "st": "REPORT_DATE",
            "source": "HSF10",
            "client": "PC",
        }
        payload = json.loads(web.fetch("东方财富", _EM_MAIN, params))
        result = payload.get("result") or {}
        raw = result.get("data", [])
        if (
            not payload.get("success")
            or result.get("count") != len(raw)
            or any(
                r.get("SECUCODE") not in codes
                or r["SECUCODE"].split(".")[0] != r.get("SECURITY_CODE")
                for r in raw
            )
        ):
            raise ValueError("同行财务批次不完整或证券不符")
        for row in raw:
            notice = iso_date(row.get("NOTICE_DATE"))
            updated = iso_date(row.get("UPDATE_DATE") or notice)
            if notice and updated and max(notice, updated) < day.isoformat():
                rows.append(row)
    # 银行等特殊模板不能和普通企业混排。
    kinds = {
        r.get("ORG_TYPE")
        for r in rows
        if r["SECURITY_CODE"] == symbols[0] and iso_date(r["REPORT_DATE"]) == str(end)
    }
    if len(kinds) != 1 or not next(iter(kinds)):
        return []
    return normalize_financial_rows(
        [r for r in rows if r.get("ORG_TYPE") in kinds], "a-shares"
    )


def _operating(pool: Pool, rows: list[dict], start: date, end: date) -> None:
    """按同起止日、同报表口径筛选。上期增速另取同一批公司，避免样本变化。"""
    # 同期如果仍有不同报表类型，不能让返回顺序决定采用哪一条。
    eligible: dict[tuple[str, str, str], dict | None] = {}
    for row in rows:
        if row.get("reason"):
            continue
        key = row["symbol"], row["start"], row["end"]
        eligible[key] = None if key in eligible else row
    target = eligible.get((pool.symbol, str(start), str(end)))
    if not target:
        return
    pool.start, pool.end, pool.basis = start, end, target["basis"]
    # 闰日没有上年同月同日的对照时，仍保留本期排名。
    prior_start = f"{start.year - 1}-{start:%m-%d}"
    prior_end = f"{end.year - 1}-{end:%m-%d}"
    for code, peer in pool.members.items():
        row = eligible.get((code, str(start), str(end)))
        if not row or (row["report_type"], row["basis"]) != (
            target["report_type"],
            target["basis"],
        ):
            pool.exclusions[code] = "缺同口径同期经营指标"
            continue
        peer.net_margin = None if pool.use_roe else finite(row.get("net_margin"))
        peer.roe = finite(row.get("roe"))
        peer.revenue_growth_yoy = finite(row.get("revenue_growth_yoy"))
        prev = eligible.get((code, prior_start, prior_end))
        if prev and (prev["report_type"], prev["basis"]) == (
            row["report_type"],
            row["basis"],
        ):
            peer.previous_growth = finite(prev.get("revenue_growth_yoy"))


def _us(
    pool: Pool,
    snapshot: dict,
    valuation: ValuationData | None,
    end: date | None,
    deadline: float,
) -> None:
    """美股行业快照的日期是采集日。只用能核实交易日的百度曲线作同日比较。"""
    operating = snapshot.get("operating") or {}
    target = operating.get(pool.symbol) or {}
    if end and target.get("end") == str(end) and iso_date(target.get("start")):
        pool.start, pool.end = date.fromisoformat(target["start"]), end
        pool.basis = "TTM"
        for code, peer in pool.members.items():
            row = operating.get(code) or {}
            notices = row.get("notice_dates") or []
            if (
                row.get("symbol") != code
                or row.get("revenue_verified") is not True
                or row.get("basis") != "TTM"
                or not row.get("source")
                or row.get("currency") != "USD"
                or any(
                    row.get(k) != target.get(k)
                    for k in ("start", "end", "currency", "source")
                )
                or len(notices) != 4
                or iso_date(notices[-1]) < str(end)
                or not all(iso_date(d) and iso_date(d) < str(pool.day) for d in notices)
            ):
                pool.exclusions[code] = "近四季期间、币种或公告未对齐"
                continue
            peer.revenue_growth_yoy = finite(row.get("revenue_growth_yoy"))
            peer.net_margin = None if pool.use_roe else finite(row.get("net_margin"))
    if (
        not valuation
        or valuation.symbol != pool.symbol
        or "百度美股" not in valuation.history_source
    ):
        return
    ref = pool.members[pool.symbol]
    ref.pe_ttm = finite(valuation.pe_history.get(pool.day))
    ref.pb = finite(valuation.pb_history.get(pool.day))
    for code, peer in pool.members.items():
        if code == pool.symbol:
            continue
        for metric, key in BAIDU_METRICS.items():
            if monotonic() + 1 >= deadline:
                return
            try:
                value = finite(
                    _baidu_metric(normalize_us_code(code), metric).get(pool.day)
                )
            except Exception as exc:  # noqa: BLE001 — 单个行情来源错误不能影响已取得的同行财报
                logger.warning(
                    "美股同行 %s %s 未核实 %s", code, key, type(exc).__name__
                )
                continue
            if key == "pe":
                peer.pe_ttm = value
            else:
                peer.pb = value


def collect_pool(
    industry: IndustryData,
    market: str,
    symbol: str,
    day: date,
    start: date | None,
    end: date | None,
    valuation: ValuationData | None,
    web: Sources,
    deadline: float,
) -> Pool:
    """只在本市场已验证的行业范围内比较，同行名单按代码去重。"""
    scope = SCOPES[market]
    if (
        not industry.comparison_ready
        or industry.symbol != symbol
        or not same_market(symbol, market)
        or industry.peer_scope != scope
        or not industry.peer_industry
    ):
        raise ValueError("未取得可核实的细分行业")
    snapshot = industry.comparison_snapshot
    peers = {s for s in industry.peers if s != symbol and same_market(s, market)}
    if market == "US":
        # 沿用美股采集器已筛出的规模可比组，不用剩余成员补足门槛。
        peers.intersection_update(snapshot.get("operating") or {})
    codes = [symbol, *sorted(peers)]
    pool = Pool(
        market=market,
        symbol=symbol,
        day=day,
        scope=scope,
        industry=industry.peer_industry,
        classification=str(
            snapshot.get("classification_as_of") or snapshot.get("as_of") or ""
        ),
        source="百度美股估值、东财 F10"
        if market == "US"
        else (
            "腾讯批量估值、东财财报"
            if market == "CN"
            else snapshot.get("source") or "东方财富"
        ),
        members={code: Peer() for code in codes},
    )
    if market == "US":
        _us(pool, snapshot, valuation, end, deadline)
        return pool
    target = snapshot.get("target") or {}
    if target.get("symbol") == symbol and iso_date(snapshot.get("as_of")) == str(day):
        # 重复报价不能使同一证券多次入样，冲突版本也不能靠返回顺序决定。
        quotes: dict[str, set[tuple[float | None, float | None]]] = {}
        for row in [target, *snapshot.get("peers", [])]:
            code = row.get("symbol")
            if (
                not code
                or code not in pool.members
                or row.get("reason")
                or iso_date(row.get("as_of")) != str(day)
            ):
                continue
            quotes.setdefault(code, set()).add(
                (finite(row.get("pe_ttm")), finite(row.get("pb")))
            )
        for code, values in quotes.items():
            if len(values) == 1:
                pool.members[code].pe_ttm, pool.members[code].pb = next(iter(values))
            else:
                pool.exclusions[code] = "同日估值冲突"
    if start and end and end <= day:
        try:
            if market == "CN":
                rows = _mainland(web, codes, end, day)
            else:
                rows = fetch_financial_rows(
                    codes, "hk", start=f"{start.year - 1}-01-01", deadline=deadline
                ).rows
            _operating(pool, rows, start, end)
        except Exception as exc:  # noqa: BLE001 — 财务批次故障时保留已核实的同日估值
            logger.warning("%s 同行经营数据不可用 %s", symbol, exc)
    return pool
