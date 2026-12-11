"""指数报告展示副本与个股共用的数据质量汇总。"""
from typing import Any

from data.schemas import IndexAnalysisContext
from index.profile import IndexProfile, profile_for
from report.formatter import format_metric_value
from report.presentation import compact_quality
from utils.numbers import is_finite_number, is_positive_finite, is_valid_percentile

LABELS = {
    "latest_close": "最新点位", "change_pct": "日涨跌幅", "ma_5": "5日均线", "ma_20": "20日均线", "ma_60": "60日均线",
    "adx_14": "ADX(14)", "atr_20": "ATR(20)（点）", "atr_pct": "ATR占收盘价", "price_position_pct": "近12个月价格位置",
    "year_high": "近12个月最高价", "year_low": "近12个月最低价", "pmi": "PMI", "shibor_3m": "Shibor3M",
    "cpi_yoy": "CPI同比", "usd_cny": "USD/CNY", "north_bound": "北向资金（亿元）", "main_net_inflow": "主力资金（亿元）", "margin_balance": "融资余额",
    "us_cpi_yoy": "美国CPI年率", "us_10y_yield": "美国10年期国债收益率",
    "hibor_1m": "HIBOR 1个月（%）", "hk_base_rate": "香港基本利率（%）", "hk_closing_balance_million": "香港总结余（百万港元）",
    "southbound_sh_yi": "港股通（沪）成交净买额（亿元）", "southbound_sz_yi": "港股通（深）成交净买额（亿元）",
    "margin_change": "融资余额较前一交易日变化",
}


def display_rows(metrics: dict[str, Any], keys: tuple[str, ...]) -> list[dict[str, str]]:
    return [{"label": LABELS.get(key, key), "value": f"{metrics[key]:.2f}%" if key in {"atr_pct", "price_position_pct", "us_cpi_yoy", "us_10y_yield"} else f"{metrics[key]:.2f}" if key in {"adx_14", "atr_20"} else format_metric_value(key, metrics[key]), "note": _indicator_note(metrics, key)}
            for key in keys if metrics.get(key) is not None]


def _indicator_note(metrics: dict[str, Any], key: str) -> str:
    if key not in {"us_cpi_yoy", "us_10y_yield"}:
        return ""
    dates = metrics.get("indicator_dates", {})
    release = dates.get(f"{key}_release")
    day = dates.get(key, "")
    if key == "us_cpi_yoy":
        return f"{day[:7]}；发布日期 {release}" if release else day[:7]
    return day


def _valuation_source_names(*urls: str | None, fallback: str) -> str:
    """来源列显示可读名称；完整 URL 仍保留在估值证据字段。"""
    csindex: list[str] = []
    others: list[str] = []
    for url in urls:
        text = str(url or "")
        if not text:
            continue
        if "csindex.com.cn" in text:
            part = ("指数表现" if "perf" in text else "月末单张" if "factsheet" in text
                    else "估值数据" if "valuation" in text else "估值")
            if part not in csindex:
                csindex.append(part)
        elif "eastmoney.com" in text:
            if "东方财富" not in others:
                others.append("东方财富")
        elif text not in others:
            others.append(text)
    names = ([f"中证指数官网（{'、'.join(csindex)}）"] if csindex else []) + others
    return "；".join(names) or fallback


def build_quality(
    ctx: IndexAnalysisContext, sections: dict[str, dict], profile: IndexProfile | None = None,
) -> dict:
    profile = profile or profile_for(ctx.target.market, ctx.target.index_style, symbol=ctx.target.symbol)
    applicable_sections = profile.quality_sections
    dimensions = []
    definitions = [("technical", "行情与技术", "index_price"), ("valuation", "估值", "index_valuation"),
                   ("capital", "资金", "index_capital_flow"), ("macro", "宏观", "index_macro"),
                   ("sentiment", "新闻", "index_sentiment")]
    if "strategy" in profile.sections:
        definitions.append(("strategy", "策略专项", "strategy_data"))
    prices = sorted({p.trade_date: p for p in ctx.price_data if p.symbol == ctx.target.symbol and is_positive_finite(p.close)}.values(), key=lambda p: p.trade_date)
    for key, title, record_key in definitions:
        section = sections.get(key) or {}
        metrics = section.get("metrics") or {}
        record = ctx.collection_records.get(record_key)
        applicable = key in applicable_sections
        status = {"ok": "ok", "partial": "partial"}.get(str(section.get("status")), "unavailable") if applicable else "not_applicable"
        # 采集状态和分析状态共同决定覆盖，旧值可分析不等于本次采集完整。
        if applicable and record:
            if ctx.target.symbol == "KOSPI" and key == "valuation" and record.error_kind == "not_supported":
                status = "not_collected"
            elif record.result_state == "not_applicable":
                status = "not_applicable"
            elif record.result_state in {"failed", "empty"} and record.cache_status != "stale":
                status = "unavailable"
            elif status == "ok" and (record.result_state == "partial" or record.cache_status == "stale"
                                     or record.cache_state == "degraded" or record.error_kind or record.error_message):
                status = "partial"
        sample, cutoff, source = "未记录", "未记录", record.source if record else "未记录"
        if key == "technical" and prices:
            sample, cutoff = f"{prices[0].trade_date}至{prices[-1].trade_date}，{len(prices)}个交易日", str(prices[-1].trade_date)
        elif key == "valuation" and ctx.valuation_data:
            val = ctx.valuation_data
            sample = (f"PE 日频样本 {val.pe_sample_count} 个" if val.pe_sample_count
                      else "PE 无日频样本")
            sample += (f"；PB 日频样本 {val.pb_sample_count} 个" if val.pb_sample_count
                       else "；PB 无日频样本")
            if val.pe_snapshot is not None and is_finite_number(val.pe_snapshot) and val.pe_sample_count == 0:
                sample += f"；PE 快照 {float(val.pe_snapshot):.2f}"
            if val.percentile_sample_start and val.percentile_sample_end:
                sample += f"；分位区间 {val.percentile_sample_start} 至 {val.percentile_sample_end}"
            snapshot_date = val.pe_snapshot_period or val.pe_snapshot_as_of
            cutoff_parts = []
            if val.pe_as_of:
                cutoff_parts.append(f"{val.pe_as_of}（PE）")
            if snapshot_date:
                label = "PE 快照" if val.external_evidence else (
                    "日频快照" if val.pe_snapshot_basis == "申万指数日报" else "月末快照"
                )
                cutoff_parts.append(f"{snapshot_date}（{label}）")
            if val.pb_as_of:
                cutoff_parts.append(f"{val.pb_as_of}（PB）")
            cutoff = "；".join(dict.fromkeys(cutoff_parts)) or str(val.date)
            source = _valuation_source_names(
                val.pe_source_url, val.pe_snapshot_source_url, val.pb_source_url, fallback=source)
        elif key == "capital" and ctx.capital_flow:
            cutoff = str(ctx.capital_flow.date)
        elif key == "macro" and ctx.macro:
            dates = getattr(ctx.macro, "indicator_dates", {})
            observations = [f"{LABELS.get(k, k)} {v}" for k, v in dates.items() if v and not k.endswith("_release")]
            observations.extend(
                f"{item['label']} {item['as_of']}" for item in ctx.macro.local_evidence
                if item.get("label") and item.get("as_of")
            )
            cutoff = "；".join(dict.fromkeys(observations)) or "未记录"
        elif key == "sentiment":
            sample = f"本次取得{len(metrics.get('items') or [])}条新闻"
        elif key == "strategy" and ctx.strategy_data:
            cutoff, source = str(ctx.strategy_data.as_of), ctx.strategy_data.source
            sample = f"{len(ctx.strategy_data.members)}个成分样本"
        fields = [{"label": "样本范围", "value": sample}, {"label": "数据截止", "value": cutoff}, {"label": "数据来源", "value": source}]
        notes = list(metrics.get("notes") or []) + list(metrics.get("valuation_notes") or [])
        if key == "technical":
            for window in (sections.get("performance") or {}).get("metrics", {}).get("windows") or []:
                notes.extend(f"{window.get('label', '')}：{note}" for note in window.get("notes") or [])
        if record and record.error_message:
            notes.append(record.error_message)
        elif record and record.error_kind:
            notes.append(f"采集异常：{record.error_kind}；具体原因未记录")
        elif record and record.result_state in {"partial", "failed", "empty"}:
            notes.append("本次采集部分返回或未取得可用数据；具体原因未记录")
        elif record and record.cache_state == "degraded":
            notes.append("采集记录标记降级；具体原因未记录")
        if record and record.cache_status:
            fields.append({"label": "缓存状态", "value": "过期缓存" if record.cache_status == "stale" else str(record.cache_status)})
        if applicable and status != "ok" and not notes:
            notes.append(section.get("summary") or "原因未记录")
        if status == "not_applicable":
            overseas_gap = {
                "macro": "尚未适配当地宏观来源。",
                "sentiment": "本次未采集可核查的市场新闻。",
            }.get(key) if profile.key == "overseas" else None
            notes = [overseas_gap or "当前指数不适用或未接入该项数据。"]
        for note in notes:
            if note and status != "ok":
                fields.append({"label": "分析限制", "value": str(note)})
        dimensions.append({"key": key, "title": title, "status": status, "fields": fields})
    from report.presentation import assessment_fields
    from report.quality import dedupe_pending

    applicable = [item for item in dimensions if item["status"] not in {"not_applicable", "not_collected"}
                  and item["key"] != "sentiment"]
    available = any(item["status"] in {"ok", "partial"} for item in applicable)
    complete = bool(applicable) and all(item["status"] == "ok" for item in applicable)
    quality = {"dimensions": dimensions,
               "status": "ok" if complete else "partial" if available else "unavailable",
               **assessment_fields(complete=complete and ctx.extra_analysis_enabled,
                                   available=available and ctx.extra_analysis_enabled, scored=False),
               "pending_verifications": dedupe_pending([
                   f"{item['title']}：{field['value']}" for item in applicable
                   for field in item["fields"] if field["label"] == "分析限制"
               ])}
    quality.update(compact_quality(quality))
    return quality


def valuation_rows(ctx: IndexAnalysisContext, *, include_monthly: bool = True) -> list[dict[str, str]]:
    val = ctx.valuation_data
    if val is None:
        return []
    if val.external_evidence:
        rows = []
        for key, label, value, unit in (
            ("pe", "PE（快照）", val.pe_snapshot, ""), ("pb", "PB（快照）", val.pb, ""),
            ("ntm", "预期市盈率（未来12个月）", val.pe_ntm, ""),
            ("dy", "股息率", val.dividend_yield, "%"),
        ):
            evidence = val.external_evidence.get(key)
            if value is not None and evidence:
                rows.append({"label": label, "value": f"{value:.2f}{unit}",
                             "note": f"{evidence['as_of']} · {evidence['basis']} · {evidence['source_url']}"})
                if "percentile" in evidence:
                    rows.append({
                        "label": f"{label.split('（')[0]}历史分位",
                        "value": f"{evidence['percentile']}%",
                        "note": (f"五年窗口内 {evidence['sample_count']} 个交易日 · "
                                 f"{evidence['sample_start']} 至 {evidence['sample_end']} · "
                                 f"历史完整月 {evidence['history_months']}/60 · {evidence['basis']}"),
                    })
        if include_monthly and val.monthly_valuation_source:
            for label, series in (("PE", val.monthly_pe), ("PB", val.monthly_pb), ("股息率", val.monthly_dividend_yield)):
                if series:
                    days = sorted(series)
                    unit = "%" if label == "股息率" else ""
                    values = " · ".join(f"{day:%Y-%m} {series[day]:.2f}{unit}" for day in days[-6:])
                    note = f"{days[0]:%Y-%m} 至 {days[-1]:%Y-%m} · {len(days)} 个已取得的月末样本 · {val.monthly_valuation_source}"
                    rows.append({"label": f"{label}月末历史", "value": values, "note": note})
        return rows
    rows = []
    if val.pe_ttm is not None and is_finite_number(val.pe_ttm):
        rows.append({"label": "PE（TTM）", "value": f"{val.pe_ttm:.2f}",
                     "note": f"{val.pe_as_of or val.date}；{val.pe_basis or '滚动市盈率'}"})
    elif val.monthly_pe and not include_monthly:
        latest = max(val.monthly_pe)
        rows.append({"label": "PE（月末）", "value": f"{val.monthly_pe[latest]:.2f}",
                     "note": f"{latest:%Y-%m}；{val.monthly_pe_source or val.monthly_valuation_source or '月末市盈率'}"})
    elif not val.monthly_pe and val.pe_snapshot is not None and is_finite_number(val.pe_snapshot):
        sampled = val.pe_snapshot_period or val.pe_snapshot_as_of or val.date
        rows.append({"label": "PE（快照）", "value": f"{val.pe_snapshot:.2f}",
                     "note": f"{sampled}；{val.pe_snapshot_basis or '官方快照，未声明TTM'}"})
    for label, value, sampled, basis in [
        ("PB", val.pb, val.pb_as_of or val.date, val.pb_basis or "市净率"),
        ("股息率", val.dividend_yield, val.date, "来源披露口径"),
    ]:
        if value is not None and is_finite_number(value):
            rows.append({"label": label, "value": f"{float(value):.2f}" + ("%" if label == "股息率" else ""), "note": f"{sampled}；{basis}"})
    if not include_monthly and not is_positive_finite(val.pb) and val.monthly_pb:
        latest = max(val.monthly_pb)
        rows.append({"label": "PB（月末）", "value": f"{val.monthly_pb[latest]:.2f}",
                     "note": f"{latest:%Y-%m}；{val.monthly_valuation_source}"})
    for label, value, count in [("PE历史分位", val.pe_percentile, val.pe_sample_count), ("PB历史分位", val.pb_percentile, val.pb_sample_count)]:
        valid = (val.valuation_valid and is_positive_finite(val.pe_ttm)) if label == "PE历史分位" else (val.pb_sample_count >= 252 and is_positive_finite(val.pb))
        if value is not None and is_valid_percentile(value) and valid:
            rows.append({"label": label, "value": f"{float(value):.1f}%", "note": f"近{val.percentile_lookback_years}年窗口，实际{count}个交易日；{val.percentile_sample_start}至{val.percentile_sample_end}"})
    if include_monthly:
        for label, monthly in (("PE", val.monthly_pe), ("PB", val.monthly_pb)):
            if not monthly:
                continue
            days = sorted(monthly)
            first, latest = days[0], days[-1]
            count = len(days)
            basis = ("滚动PE" if label == "PE" else "市净率") if val.symbol == "000300" else "月末加权平均PE"
            source = val.monthly_pe_source if label == "PE" and val.monthly_pe_source else val.monthly_valuation_source
            rows.append({"label": f"{label}月频历史", "value": f"{monthly[latest]:.2f}",
                         "note": f"{basis}最新值，{first:%Y-%m}至{latest:%Y-%m}，{count}个月末样本，{source}"})
            if val.symbol == "000300" and count >= 60:
                window = days[-60:]
                offsets = [day.year * 12 + day.month for day in window]
                if offsets == list(range(offsets[0], offsets[0] + 60)):
                    rank = sum(monthly[day] <= monthly[latest] for day in window) / len(window) * 100
                    rows.append({"label": f"{label}月频分位", "value": f"{rank:.1f}%",
                                 "note": f"{window[0]:%Y-%m}至{latest:%Y-%m}，60个月末样本"})
    return rows
