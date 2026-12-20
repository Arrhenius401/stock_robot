"""同一证券的历史对照。估值按月取样，经营按同期首次披露取样，两组独立。"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from stock_robot.analysis.deep_operations import comparable
from stock_robot.analysis.deep_returns import Window
from stock_robot.data.processing.peer_comparison_rules import finite
from stock_robot.data.providers.deep_facts import Facts, Period
from stock_robot.data.providers.deep_holding import Holding, month

# 固定的描述性区间，不根据后续收益调整。
TOLERANCE = 20


@dataclass(frozen=True)
class Observation:
    """保留候选、可用时间及被排除的具体原因，便于离线逐笔核对。"""

    day: date
    window: Window | None
    match: bool | None
    reason: str = ""
    reference: str = ""


def valuation_replay(f: Facts, two: list[Window]) -> tuple[list[Observation], str]:
    v = f.visible_valuation()
    if not v or not f.day or v.symbol != f.security.symbol or not v.history_source:
        return [], "缺少同源的历史估值曲线。"

    def multiples(day: date) -> tuple[float, float] | None:
        pe = finite(v.extended_pe_history.get(day))
        pb = finite(v.extended_pb_history.get(day))
        return (pe, pb) if pe and pe > 0 and pb and pb > 0 else None

    current = multiples(f.day)
    if (
        not current
        or v.pe_as_of != f.day
        or v.pb_as_of != f.day
        or not v.pe_ttm
        or v.pe_ttm <= 0
        or not v.pb
        or v.pb <= 0
    ):
        return [], "当前收盘日的市盈率和市净率需在长窗曲线中同时为正。"
    observations = []
    for w in two:
        d = date.fromisoformat(w.start)
        values = multiples(d)
        if not values:
            observations.append(Observation(d, w, None, "缺少月末正倍数"))
            continue
        matched = all(
            abs(Decimal(str(x)) - Decimal(str(y))) * 100 <= Decimal(str(y)) * TOLERANCE
            for x, y in zip(values, current, strict=True)
        )
        observations.append(Observation(d, w, matched))
    return observations, ""


def _direction(p: Period, prior: Period | None) -> tuple[int, int, int] | None:
    """只对照收入、利润同比方向与盈亏状态，不在负基数上计算增长率。"""
    if p.revenue is None or p.profit is None or p.revenue <= 0:
        return None
    if p.filing and p.filing.comparison:
        revenue, profit = p.filing.comparison.revenue, p.filing.comparison.profit
    elif prior and comparable(p, prior):
        revenue, profit = prior.revenue, prior.profit
    else:
        return None
    if revenue is None or profit is None or revenue <= 0:
        return None

    def sign(value: Decimal) -> int:
        return (value > 0) - (value < 0)

    return sign(p.revenue - revenue), sign(p.profit - profit), sign(p.profit)


def _visible(p: Period, d: date) -> bool:
    return bool(
        p.reference
        and p.filed
        and p.end <= p.filed < d
        and (not p.revised or p.revised < d)
    )


def _season(p: Period, current: Period) -> bool:
    # 52/53 周财年同一财季的自然日可能变化，不能用自然季度序号替换财季。
    years = round((current.end - p.end).days / 365.25)
    return (
        years >= 1
        and abs((current.end - p.end).days - years * 365.25) <= 10
        and abs((current.start - p.start).days - years * 365.25) <= 10
        and p.kind == current.kind
        and p.currency == current.currency
        and p.basis == current.basis
        and p.fiscal.split()[1:] == current.fiscal.split()[1:]
    )


def _first_close(h: Holding, filed: date) -> date | None:
    # 缺失公告当月的基准就不能知道首次月末，禁止顺延到下一次有价的月份。
    key = month(filed)
    current = h.months.get(key)
    if not current:
        return None
    if current.day > filed:
        return current.day
    following = h.months.get(key + 1)
    return following.day if following else None


def _version(versions: list[Period], d: date) -> Period | None:
    # 修订只从该版本可见后生效。同一时间的冲突版本不能按输入顺序挑选。
    known = [p for p in versions if _visible(p, d)]
    if not known:
        return None

    def stamp(p: Period) -> date:
        return max(p.filed or date.min, p.revised or date.min)

    latest = max(map(stamp, known))
    candidates = [p for p in known if stamp(p) == latest]
    return candidates[0] if len(candidates) == 1 else None


def business_replay(
    f: Facts, h: Holding, two: list[Window]
) -> tuple[list[Observation], str]:
    """每个财年只计一个同季起点。先选公告与比较期，再核对是否有到期窗口。"""
    if h.symbol != f.security.symbol or h.market != f.security.market or h.day != f.day:
        return [], "回放行情与当前证券或交易日不一致。"
    if not f.periods:
        return [], "未取得当前报告期。"
    current = f.periods[0]
    hk = f.security.market == "HK"
    if hk and not current.has_original(f.security.symbol):
        return [], "缺少带公告日及上年比较列的港交所原报。"
    if not _visible(current, h.day):
        return [], "当前报告的公告或修订日期未核实。"
    previous = [p for p in f.periods if comparable(current, p) and _visible(p, h.day)]
    signal = _direction(current, previous[0] if len(previous) == 1 else None)
    if not signal:
        return [], "本期与上年同期的收入和利润无法对齐。"
    releases = f.releases
    if (
        not releases
        or releases.symbol != f.security.symbol
        or releases.issuer != f.issuer
        or (not hk and not f.issuer)
        or not releases.periods
    ):
        return [], "未取得可核实的同一证券历史原报，未回填现行修订值。"
    groups: dict[date, list[Period]] = defaultdict(list)
    # 先选当时可见的最新版本，再验口径。先筛口径会让已被修订的旧版本重新入组。
    for p in releases.periods:
        if hk and not p.has_original(f.security.symbol):
            continue
        groups[p.end].append(p)
    available = {
        date.fromisoformat(w.start): w for w in two if date.fromisoformat(w.end) < h.day
    }
    results = []
    for end, versions in sorted(groups.items()):
        if not any(_season(p, current) for p in versions):
            continue
        # 只用首次公告确定起点，不能以一份事后更正替代首次公告。
        dates = [
            p.filed
            for p in versions
            if p.filed
            and p.end <= p.filed < h.day
            and not p.reference.startswith(("10-K/A ", "10-Q/A "))
        ]
        if not dates:
            results.append(Observation(end, None, None, "未核实首次公告"))
            continue
        d = _first_close(h, min(dates))
        if not d or d not in available:
            results.append(Observation(d or end, None, None, "非已到期的有效月末"))
            continue
        p = _version(versions, d)
        if not p or not _season(p, current):
            results.append(Observation(d, available[d], None, "公告版本当时不可用"))
            continue
        prior = [
            v
            for group in groups.values()
            if (v := _version(group, d)) and comparable(p, v)
        ]
        then = _direction(p, prior[0] if len(prior) == 1 else None)
        if not then:
            results.append(
                Observation(d, available[d], None, "上年可比数据未核实", p.reference)
            )
            continue
        results.append(
            Observation(d, available[d], then == signal, reference=p.reference)
        )
    return results, ""
