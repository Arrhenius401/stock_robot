"""个股网页与会话工具共用的结构化报告。"""
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from stock_robot.data.schemas import AnalysisContext, AnalysisResult
from stock_robot.report.formatter import (
    news_table_view,
    stock_news_empty_message,
    stock_news_rows,
)
from stock_robot.report.market_profile import build_disclaimer, profile_for
from stock_robot.report.presentation import stock_overview_view, stock_score_view
from stock_robot.report.quality import hk_industry_label
from stock_robot.report.scoring import (
    A_SHARE_SCORING_METHOD,
    LLM_UNAVAILABLE_PREFIXES,
    SCORING_METHOD,
    assess_report_signal,
    compute_price_info,
    quantitative_commentary,
    with_commentary_fallback,
)
from stock_robot.report.signal import SignalConfig
from stock_robot.report.valuation_dates import stock_date_presentation


def dimension_table_view(result: AnalysisResult, display: dict | None = None, *,
                         currency_conversion: dict | None = None,
                         peer_display: dict[str, Any] | None = None) -> dict[str, Any]:
    """将报告展示契约随快照保存，网页无需再实现一份表注规则。"""
    from stock_robot.report.peer_comparison import format_peer_comparison_markdown
    from stock_robot.report.table_notes import stock_table_view

    if result.dimension == "sentiment":
        rows = stock_news_rows(result.metrics)
        return {**news_table_view(rows), "news_rows": rows,
                **({"empty_message": stock_news_empty_message(result.summary)} if not rows else {})}
    if result.dimension == "industry" and result.metrics.get("comparison"):
        return {"markdown": format_peer_comparison_markdown(result.metrics["comparison"], **(peer_display or {}))}
    return stock_table_view(result.dimension, result.metrics, display, currency_conversion=currency_conversion)


def build_stock_payload(
    symbol: str, name: str, results: list[AnalysisResult], commentary: dict[str, str],
    ctx: AnalysisContext, *, no_llm: bool = False,
    signal_cfg: SignalConfig | None = None, llm_available: bool = True,
) -> dict[str, Any]:
    """质量门槛只组装一次，所有入口共享相同事实。"""
    from stock_robot.data.processing.hk_cny import cny_context

    ctx = cny_context(ctx)
    if not ctx.extra_analysis_enabled:
        from stock_robot.analysis.mode import objective_results

        results = objective_results(results)
    profile = profile_for(ctx.market)
    method = A_SHARE_SCORING_METHOD if ctx.market == "a-shares" else SCORING_METHOD
    summary, quality, signal = assess_report_signal(ctx, results, signal_cfg)
    facts_only = quality.get("report_scope") == "facts_only"
    if facts_only and ctx.extra_analysis_enabled:
        if any(result.dimension == "technical" for result in results):
            commentary = {}
        results = [result for result in results if result.dimension != "technical"]

    price = compute_price_info(ctx)
    if facts_only:
        price.update(year_high=None, year_low=None, price_position="不适用（事实报告）")
    record = ctx.collection_records.get("price")
    bulk = (commentary.get("bulk") or "").strip()
    if not ctx.extra_analysis_enabled:
        status = "not_requested"
        bulk = ""
    elif not quality["has_analysis_data"]:
        status = "insufficient"
        bulk = "主要数据不足，暂不调用模型生成结论。"
    elif no_llm:
        status = "disabled"
        bulk = quantitative_commentary(summary, "disabled")
    elif not llm_available:
        status = "config"
        bulk = quantitative_commentary(summary, "config")
    elif bulk and not bulk.startswith(LLM_UNAVAILABLE_PREFIXES):
        status = "ok"
    else:
        status = "failed"
        bulk = with_commentary_fallback(commentary, summary, no_llm=False).get("bulk", "")

    from stock_robot.report.research import render_research, resolve_research

    research = resolve_research(ctx, results, commentary, profile=profile, allow_model=(
        ctx.extra_analysis_enabled and not no_llm and llm_available
        and quality["has_analysis_data"] and bool(commentary.get("research"))))
    if research and research.get("model"):
        status = "ok"
    if research:
        if status == "ok" and not research.get("model"):
            status = "failed"
        bulk = render_research(research)

    if signal is not None and ctx.market == "us":
        signal = {**signal, "basis": signal["basis"] + "；美股规则信号未做历史回测校准，仅研究参考。"}
    if ctx.market == "us":
        industry = ctx.industry_data.industry if ctx.industry_data else "行业数据不足"
    elif ctx.market == "hk":
        industry = hk_industry_label(ctx, results)
    else:
        industry = ctx.sw_industry or (
            ctx.industry_data.industry if ctx.industry_data else "未知")
    dimensions = {}
    valuation = next((result for result in results if result.dimension == "valuation"), None)
    peer_display = {"symbol": symbol, "name": name, "current_price": price["current_price"],
                    "stock_pb": valuation.metrics.get("pb") if valuation else None}
    for result in results:
        if method == A_SHARE_SCORING_METHOD and result.dimension in {"industry", "sentiment"}:
            result = result.model_copy(update={"score": None, "score_detail": "仅展示，不计分"})
        display = stock_date_presentation(ctx, result.metrics, result.summary) if result.dimension == "valuation" else None
        dimensions[result.dimension] = {
            **result.model_dump(mode="json", exclude={"dimension", "charts"}),
            **({"display": display} if display else {}),
            "table_view": dimension_table_view(result, display, currency_conversion=ctx.currency_conversion,
                                               peer_display=peer_display),
        }
    return {
        **({key: quality[key] for key in ("report_scope", "assessment_status", "identity_status")}
           if ctx.market in {"a-shares", "hk", "us"} else {}),
        "analysis_mode": "extra" if ctx.extra_analysis_enabled else "objective",
        **({"currency_conversion": ctx.currency_conversion} if ctx.market == "hk" else {}),
        "scoring_method": method,
        "symbol": symbol, "code": symbol, "name": name, "market": ctx.market,
        "market_profile": profile.payload(),
        "price": {"bars": price["price_bars"], "start": price["price_start"], "end": price["price_end"],
                  "cache_status": record.cache_status if record else "unknown",
                  "sources": record.sources if record else []},
        "overview": {
            "table_view": stock_overview_view(
                symbol, name, ctx.market, industry=industry, latest_close=price["latest_price"],
                current_price=price["current_price"], year_high=price["year_high"], year_low=price["year_low"],
                price_position=price["price_position"], price_start=price["price_start"], price_end=price["price_end"],
                price_bars=price["price_bars"], facts_only=facts_only,
            ),
            "price_bars": price["price_bars"],
            "latest_close": price["latest_price"], "year_high": price["year_high"],
            "current_price": price["current_price"], "quote_diagnostics": ctx.current_quote,
            "year_low": price["year_low"], "price_position": price["price_position"],
            "change_pct": price["current_price"]["change_pct"] if price["current_price"]["kind"] == "quote" else price["change_pct"],
            "price_start": price["price_start"], "price_end": price["price_end"],
            "industry": industry,
        },
        "score": {"base": summary.base_score if quality["has_scored_data"] else None,
                  "final": summary.final_score if quality["has_scored_data"] else None,
                  "risk_deduction": summary.risk_deduction},
        "score_rows": summary.score_rows if ctx.extra_analysis_enabled else [],
        **({"score_view": stock_score_view(summary.score_rows, ctx.market, summary.final_score, scoring_method=method)}
           if ctx.extra_analysis_enabled else {}),
        "dimensions": dimensions,
        "commentary": bulk, "comments": [bulk] if bulk else [],
        **({"research_commentary": research} if research else {}),
        "commentary_status": status, "signal": signal, "data_quality": quality,
        "pending_verifications": quality["pending_verifications"],
        "disclaimer": build_disclaimer(profile),
        "generated_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
    }
