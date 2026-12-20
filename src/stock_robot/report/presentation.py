"""个股报告展示副本：不修改评分、原始指标或采集诊断。"""
import re
from typing import Any

from stock_robot.report.signal import SIGNAL_LABELS, SignalConfig, derive_signal


def assessment_fields(*, complete: bool, available: bool, scored: bool = True) -> dict[str, str]:
    """跨输出共用评估范围与评分标签，数据覆盖率仍由各业务计算。"""
    assessment = "complete" if complete else "partial" if available else "facts_only"
    return {"assessment_status": assessment,
            "report_scope": "full" if complete else "limited" if available else "facts_only",
            "score_label": ({"complete": "最终综合得分", "partial": "部分评估综合得分（参考）",
                             "facts_only": "事实报告（不计分）"}[assessment]
                            if scored else "不形成综合评分")}


def compact_score_detail(detail: str) -> str:
    """保留实际计分依据及缺项影响，详细计算证据留在原始结果。"""
    detail = re.sub(
        r"（(?:[^（）]|（[^（）]*）)*）",
        lambda match: "" if re.search(r"\d{4}-\d{2}-\d{2}|直接披露|分母日期", match[0]) else match[0],
        detail,
    )
    parts = []
    for clause in detail.split("；"):
        clause = clause.strip()
        if clause.startswith(("评分模板", "投资风格", "通用规则回退", "未做美股历史回测校准",
                              "真实 HSICS 分类不变", "营收同比/ROE/净利率原权重",
                              "有效子项", "权重由其余", "按原相对权重")) or "重新归一" in clause:
            continue
        clause = re.sub(r"[，,]\s*得\s*[\d.]+\s*/\s*[\d.]+\s*分", "", clause)
        clause = re.sub(r"最近(\d+)期同类型同口径波动\s*([\d.]+)pp", r"近\1期波动 \2 个百分点", clause)
        clause = re.sub(r"(经营现金流/净利润\s*[\d.]+)(?=\s*$)", r"\1 倍", clause)
        if clause:
            parts.append(clause.rstrip("。"))
    return "。".join(parts) + ("。" if parts else "")


def stock_score_view(rows: list[dict], market: str, final_score: float | None, *,
                     scoring_method: str | None = None) -> dict[str, Any]:
    """Markdown 与网页使用相同的评分列和权重说明。"""
    from stock_robot.report.scoring import (
        A_SHARE_WEIGHTS,
        DIM_LABELS,
        DIM_WEIGHTS,
        SCORING_METHOD,
    )

    three_dimensions = market == "a-shares" and scoring_method != SCORING_METHOD
    configured = A_SHARE_WEIGHTS if three_dimensions else DIM_WEIGHTS
    by_label = {row["label"]: row for row in rows}
    display = []
    unused = []
    for key, label in DIM_LABELS.items():
        row = by_label.get(label, {})
        weight = configured.get(key)
        score = row.get("score")
        scored = score not in (None, "", "N/A", "暂无数据")
        if weight is None:
            display.append({"label": label, "score": "仅展示", "weight": "—", "basis": "该维度不计入综合评分。"})
            continue
        if not scored:
            unused.append(label)
        detail = compact_score_detail(row.get("detail") or "")
        if market == "us" and key == "sentiment" and not scored:
            detail = "本期仅展示新闻及公告。"
        weight_text = f"{weight / sum(configured.values()):.1%}" if three_dimensions else f"{weight:.0%}"
        display.append({
            "label": label, "score": score if scored else "未计分", "weight": row.get("weight") or weight_text,
            "basis": detail or ("依据未记录。" if scored else "本期暂无可用计分数据。"),
        })
    note = ""
    if unused and final_score is not None:
        note = f"¹ 本期{'、'.join(unused)}未参与评分，其余维度按配置权重的相对比例折算为总分。"
    return {"rows": display, "note": note}


def stock_overview_view(symbol: str, name: str, market: str, **data: Any) -> dict[str, Any]:
    from stock_robot.report.formatter import format_metric_value

    quote = data.get("current_price") or {}
    price = quote.get("value") if quote else data.get("latest_close")
    note = str(quote.get("note") or "").removesuffix("；美元").removesuffix("；人民币").strip("。")
    rows = [["股票名称", name], ["股票代码", symbol], ["所属行业", data.get("industry")],
            ["当前价格" + ("¹" if note else ""), format_metric_value("latest_close", price)]]
    if not data.get("facts_only"):
        rows += [["采集区间最高价", format_metric_value("year_high", data.get("year_high"))],
                 ["采集区间最低价", format_metric_value("year_low", data.get("year_low"))],
                 ["采集区间价格位置", data.get("price_position")],
                 ["行情区间", (f"{data.get('price_start') or '未记录'} 至 {data.get('price_end') or '未记录'}"
                             f"（{data.get('price_bars') if data.get('price_bars') is not None else '未记录'} 个交易日）")]]
    rows.append(["展示币种", "美元" if market == "us" else "人民币"])
    return {"rows": rows, "note": "¹ " + note + "。" if note else ""}


def signal_presentation(score: float, config: SignalConfig, *, cap_at_watch: bool = False) -> dict[str, str]:
    """以实际配置说明分数映射，不向报告暴露动作或仓位。"""
    level = derive_signal(score, config.thresholds)
    if cap_at_watch and level == "attack":
        return {"level": "watch", "label": SIGNAL_LABELS["watch"],
                "basis": f"综合得分 {score:.1f}/10，已核实 PB 和净资产为负，最高为观望。"}
    attack, watch = config.thresholds["attack"], config.thresholds["watch"]
    return {"level": level, "label": SIGNAL_LABELS[level], "basis": (
        f"本次综合得分 {score:.1f}/10；按当前配置，≥{attack}分为进攻，"
        f"≥{watch}且<{attack}分为观望，<{watch}分为防御。")}


def _unique_clauses(value: str, seen: set[str]) -> str:
    """同一维度内只保留一次重复限制，保留其余独立原因。"""
    kept = []
    for part in value.split("；"):
        part = part.strip()
        if part and part not in seen:
            kept.append(part)
            seen.add(part)
    return "；".join(kept)


def compact_quality(quality: dict[str, Any], *, stock: bool = False) -> dict[str, Any]:
    """汇总每维元数据，异常、降级和历史参考仍逐项直出。"""
    dimensions = [item for item in (quality.get("dimensions") or []) if isinstance(item, dict)]
    if not dimensions:
        rows = quality.get("summary_rows") or []
        if stock:
            rows = [{**row, "sample": "；".join(part for part in str(row.get("sample") or "未记录").split("；")
                                             if not part.strip().startswith(("评估窗口", "有效评估")))} for row in rows]
        return {"summary_rows": rows,
                "limitations": quality.get("limitations") or []}
    rows: list[dict[str, Any]] = []
    limitations: list[dict[str, str]] = []
    important = {"缺失原因", "分析限制", "采集限制", "评估说明", "依赖说明",
                 "最新报告字段来源", "估值字段来源", "现金流期间", "最近完整年度现金流期间", "分位窗口",
                 "最近完整年度资本开支（非 TTM）", "最近完整年度自由现金流（非 TTM）"}
    if stock:
        important = {"缺失原因", "分析限制", "采集限制", "评估说明"}
    for dimension in dimensions:
        title = str(dimension.get("title") or dimension.get("key") or "未记录")
        fields = [item for item in (dimension.get("fields") or []) if isinstance(item, dict)]
        values = {item.get("label"): item.get("value") for item in fields}
        sample = str(values.get("样本范围") or "未记录")
        if not stock and values.get("评估窗口"):
            sample += f"；评估窗口 {values['评估窗口']}"
        if not stock and values.get("有效评估"):
            sample += f"；有效评估 {values['有效评估']}"
        status = str(dimension.get("status") or "unavailable")
        rows.append({"key": dimension.get("key", ""), "title": title, "status": status,
                     "sample": sample, "cutoff": str(values.get("数据截止") or "未记录"),
                     "source": str(values.get("完整来源") or values.get("数据来源") or "未记录")})
        seen_clauses: set[str] = set()
        has_reason = False
        for item in fields:
            label, value = str(item.get("label") or ""), str(item.get("value") or "")
            relevant = label in important or label == "披露易公告" or item.get("reference_only") is True
            if label == "财务包说明" and value not in {"完整来源包", ""}:
                if not stock:
                    relevant = True
                elif "采用备用来源" in value:
                    relevant = True
                    value = "财务数据采用备用来源"
            if stock and value.startswith(("完整年度仅供参考，行业评分仍采用", "美股舆情仅展示新闻事实")):
                has_reason = True
                continue
            if label == "缓存状态" and "过期缓存" in value:
                relevant = True
                detail = value.replace("过期缓存", "").strip(" ·；")
                value = f"使用过期缓存{'（' + detail + '）' if detail else ''}，请结合实际数据截止日判断时效。"
            if not relevant or not value:
                continue
            if label == "依赖说明" and value == "估值序列由行情和财务派生计算；实测快照用于锚定":
                # 通用过程说明已在估值表标明；此处只保留实际限制。
                continue
            if label == "分析限制" and "有效日期样本" in value and "不计算分位" in value:
                counts = re.findall(r"有效日期样本\s*(\d+)", value)
                if counts and len(set(counts)) == 1 and not any(
                        word in value for word in ("过期", "失效", "失败", "未验证", "未校验", "派生", "参考")):
                    value = f"历史样本 {counts[0]}／120 个，分位暂缺"
            if label == "分析限制" and "存在直接相关但内容不足以评估" in value:
                value = "相关消息信息不足，本期不计分"
            has_reason = has_reason or label in {"缺失原因", "分析限制", "采集限制", "评估说明"}
            value = _unique_clauses(value, seen_clauses)
            if value:
                limitations.append({"dimension": title, "label": label, "value": value})
        if status not in {"ok", "not_applicable"} and not has_reason:
            limitations.append({"dimension": title, "label": "原因", "value": "未记录"})
    return {"summary_rows": rows, "limitations": limitations}
