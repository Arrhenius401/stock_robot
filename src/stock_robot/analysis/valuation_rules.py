"""估值证据逐项校验；残留历史结果不能替代当前有效快照。"""
from datetime import date, timedelta
from typing import Any

from stock_robot.core.numbers import (
    is_finite_number,
    is_positive_finite,
    is_valid_percentile,
)
from stock_robot.data.processing.dividend_yield import A_TTM_BASIS
from stock_robot.data.processing.financial_ttm import financial_ttm
from stock_robot.data.processing.valuation_history import valuation_reference_only
from stock_robot.data.schemas import AnalysisContext


def valuation_snapshot_dates(ctx: AnalysisContext) -> dict[str, date | None]:
    """逐项日期优先；仅未携带逐项日期字段的旧港股对象沿用接口共同日期。"""
    val = ctx.valuation_data
    if val is None:
        return dict.fromkeys(("pe_ttm", "pb", "ps_ttm"))
    # 显式的 None 是日期未知，不能借另一指标或汇总日期补成已知。
    legacy_date = (val.date if ctx.market == "hk"
                   and {"pe_as_of", "pb_as_of"}.isdisjoint(val.model_fields_set) else None)
    return {
        "pe_ttm": (val.pe_as_of or legacy_date) if val.pe_ttm is not None else None,
        "pb": (val.pb_as_of or legacy_date) if val.pb is not None else None,
        "ps_ttm": val.ps_as_of if val.ps_ttm is not None else None,
    }


def a_share_scoring_yield(ctx: AnalysisContext) -> float | None:
    """旧版单次分红股息率只用于展示。"""
    val = ctx.valuation_data
    if (ctx.market != "a-shares" or val is None or val.dividend_yield_basis != A_TTM_BASIS
            or valuation_reference_only(ctx)):
        return None
    yield_pct = val.dividend_yield
    price_day = max((bar.trade_date for bar in ctx.price_data or []), default=None)
    if (price_day is None or val.dividend_yield_as_of != price_day
            or yield_pct is None or not is_finite_number(yield_pct) or yield_pct < 0):
        return None
    return yield_pct


def valuation_evidence(ctx: AnalysisContext) -> tuple[float | None, float | None, float | None]:
    """返回可用于计分的 PE/PB 分位和行业 PE 溢价，保留现有计分档位。"""
    val, ev, ei = ctx.valuation_data, ctx.enriched_valuation, ctx.enriched_industry
    pe_ok = val is not None and is_positive_finite(val.pe_ttm)
    pb_ok = val is not None and is_positive_finite(val.pb)
    if ctx.market == "hk":
        # 分位仍使用自身曲线参照值，但当前已知非正时不再借旧正值分位计分。
        pe_nonpositive = val is not None and is_finite_number(val.pe_ttm) and not pe_ok
        pb_nonpositive = val is not None and is_finite_number(val.pb) and not pb_ok
        pe_summary = ev.pe_history_summary if ev else None
        pb_summary = ev.pb_history_summary if ev else None
        pe_pct = (ev.pe_percentile if not pe_nonpositive and ev and pe_summary and pe_summary.source
                  and pe_summary.sample_count >= 120 and is_positive_finite(pe_summary.reference)
                  and is_valid_percentile(ev.pe_percentile) else None)
        pb_pct = (ev.pb_percentile if not pb_nonpositive and ev and pb_summary and pb_summary.source
                  and pb_summary.sample_count >= 120 and is_positive_finite(pb_summary.reference)
                  and is_valid_percentile(ev.pb_percentile) else None)
    else:
        pe_pct = ev.pe_percentile if pe_ok and ev and is_valid_percentile(ev.pe_percentile) else None
        pb_pct = ev.pb_percentile if pb_ok and ev and is_valid_percentile(ev.pb_percentile) else None
    if valuation_reference_only(ctx):
        # 同期同行比较有单独的目标值和日期，不依赖回退曲线。
        pe_pct = pb_pct = None
    latest_fin = max(ctx.financial_data or [], key=lambda row: row.fiscal_quarter, default=None)
    equity = (latest_fin.common_equity if latest_fin.common_equity is not None else latest_fin.total_equity) if latest_fin else None
    if equity is not None and equity <= 0:
        pb_pct = None
    comparison = getattr(ei, "comparison", {}) if ei else {}
    if comparison:
        premium = None
        for metric in comparison.get("valuation", {}).get("metrics", []):
            if metric.get("key") != "pe_ttm":
                continue
            target, median = metric.get("target"), metric.get("median")
            count = metric.get("sample_count")
            if (metric.get("status") == "ok" and is_finite_number(count) and count >= 5
                    and is_positive_finite(target) and is_positive_finite(median)):
                calculated = (target - median) / median * 100
                premium = calculated if is_finite_number(calculated) else None
            break
        return pe_pct, pb_pct, premium
    return pe_pct, pb_pct, None



def a_share_negative_valuation(ctx: AnalysisContext) -> set[str]:
    """核实当日负倍数的财务依据，历史回放接受带生效日期的原披露证明。"""
    val = ctx.valuation_data
    if ctx.market != "a-shares" or val is None or valuation_reference_only(ctx):
        return set()
    if not any(v is not None and is_finite_number(v) and v < 0 for v in (val.pe_ttm, val.pb)):
        return set()
    snapshot = valuation_snapshot_dates(ctx)
    price_day = max((bar.trade_date for bar in ctx.price_data or []), default=None)
    if price_day is None or price_day > ctx.collected_at.date():
        return set()

    rows = sorted(ctx.financial_data or [], key=lambda row: row.fiscal_quarter)
    latest = rows[-1] if rows else None
    stamped = [
        row for row in rows
        if row.symbol == ctx.symbol and row.period_basis == "cumulative"
        and row.report_currency == "CNY" and row.disclosed_on is not None
        and row.version_on is not None and row.fiscal_quarter < row.disclosed_on
        and row.disclosed_on <= row.version_on < price_day
    ]
    explicit = ctx.financial_scoring_facts.get("negative_valuation", {})
    result = set()
    for key, value in (("pe_ttm", val.pe_ttm), ("pb", val.pb)):
        if value is None or not is_finite_number(value) or value >= 0 or snapshot[key] != price_day:
            continue
        fact = explicit.get(key, {}) if isinstance(explicit, dict) else {}
        verified = False
        if isinstance(fact, dict) and fact.get("source") and fact.get("as_of") == price_day.isoformat():
            amount = fact.get("value")
            available = fact.get("available_on")
            verified = (isinstance(available, str) and len(available) == 10
                        and available < price_day.isoformat() and amount is not None
                        and is_finite_number(amount) and amount < 0)
        if not verified and latest is not None and stamped and stamped[-1] == latest:
            amount = (financial_ttm(stamped, "net_profit", "a-shares", require_precision=True)
                      if key == "pe_ttm" else latest.parent_equity)
            verified = amount is not None and is_finite_number(amount) and amount < 0
        if verified:
            result.add(key)
    return result


def a_share_short_history_scores(ctx: AnalysisContext) -> dict[str, float]:
    """已核实的一年实测历史不足时，返回各子项满分比例。"""
    val, ev = ctx.valuation_data, ctx.enriched_valuation
    if (ctx.market != "a-shares" or val is None or ev is None or val.cache_degraded
            or not val.listing_date or not val.observed_valuation_dates or valuation_reference_only(ctx)
            or not is_positive_finite(val.pe_ttm) or not is_positive_finite(val.pb)):
        return {}
    dates = valuation_snapshot_dates(ctx)
    price_day = max((bar.trade_date for bar in ctx.price_data or []), default=None)
    if (price_day is None or price_day > ctx.collected_at.date() or val.listing_date > price_day
            or dates["pe_ttm"] != price_day or dates["pb"] != price_day):
        return {}
    start = max(val.listing_date, price_day - timedelta(days=365))
    observed = set(val.observed_valuation_dates)
    if (min(observed) > start + timedelta(days=7) or price_day not in observed
            or any(bar.trade_date not in observed for bar in ctx.price_data or []
                   if start <= bar.trade_date <= price_day)):
        return {}
    pe_rank, pb_rank, _ = valuation_evidence(ctx)
    latest = max(ctx.financial_data or [], key=lambda r: r.fiscal_quarter, default=None)
    equity = (latest.common_equity if latest.common_equity is not None else latest.total_equity) if latest else None
    scores = {}
    for key, field, rank, summary in (
        ("pe_ttm", "pe_history", pe_rank, ev.pe_history_summary),
        ("pb", "pb_history", pb_rank, ev.pb_history_summary),
    ):
        if (rank is None and summary.source and summary.sample_count < 120
                and summary.as_of == price_day and field not in val.failed_components
                and (key != "pb" or equity is None or equity > 0)):
            scores[key] = 0.5 if (price_day - val.listing_date).days < 365 else 0.0
    return scores


def a_share_valuation_exception_signal_basis(
    ctx: AnalysisContext, config: dict[str, Any], exceptions: set[str],
) -> bool:
    """负值按有效零分处理，其余启用子项仍需有完整依据。"""
    if not exceptions:
        return False
    valuation = config.get("valuation", {})
    if not valuation.get("enabled", True):
        return False
    pe_rank, pb_rank, _ = valuation_evidence(ctx)
    active = [(key, rank) for key, rank, item in (
        ("pe_ttm", pe_rank, "pe_percentile"), ("pb", pb_rank, "pb_percentile"),
    ) if valuation.get(item, {}).get("enabled", True)]
    if not exceptions.intersection(key for key, _ in active):
        return False
    return (all(rank is not None or key in exceptions for key, rank in active)
            and (not valuation.get("dividend_yield", {}).get("enabled", True)
                 or a_share_scoring_yield(ctx) is not None))
