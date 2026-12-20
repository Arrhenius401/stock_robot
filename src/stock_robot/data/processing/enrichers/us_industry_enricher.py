"""美股同分类、市值分层的 TTM 比较；未证实营收不派生净利率。"""
import logging
import statistics
import time
from datetime import date
from typing import Any

from stock_robot.core.numbers import is_finite_number
from stock_robot.data.collection_runtime import CollectionRuntime, current_runtime
from stock_robot.data.enricher import DataEnricher
from stock_robot.data.providers.us_industry import SOURCE, _positive, metric_values
from stock_robot.data.providers.us_operating import BANK, ttm_roe
from stock_robot.data.schemas import (
    AnalysisContext,
    DimensionSufficiency,
    EnrichedIndustry,
    PeerComparison,
    SufficiencyLevel,
)


def _metric(key: str, label: str, target: float | None, values: list[float], unit: str = "") -> dict[str, Any]:
    target = target if is_finite_number(target) else None
    values = [value for value in values if is_finite_number(value)]
    enough = len(values) >= 5
    return {"key": key, "label": label, "target": target, "unit": unit,
            "sample_count": len(values), "median": statistics.median(values) if enough else None,
            "percentile": (sum(value < target for value in values) + sum(value == target for value in values) / 2) / len(values) * 100
            if enough and target is not None else None,
            "status": "ok" if enough and target is not None else "insufficient",
            "reason": "" if enough and target is not None else "有效同行不足五家或目标缺失"}


_ANNUAL_METRICS = {"revenue_growth_yoy": "营收同比", "net_margin": "净利率", "roe": "ROE"}
_BANK_METRICS = {
    "net_interest_income_ratio_pct": "净利息收入占比",
    "provision_to_revenue_pct": "拨备／营收",
    "loan_to_deposit_pct": "贷存比",
    "loan_to_assets_pct": "贷款／资产",
    "roe_pct": "银行 ROE",
    "roa_pct": "银行 ROA",
}


def _reference_periods(target: dict, peers: list[dict]) -> tuple[dict, dict, dict]:
    # 从目标完整年度中筛选期间可比的同行，作为独立的年度参考资料。
    year = target.get("annual")
    if not isinstance(year, dict) or year.get("basis") != "FY":
        return {}, {}, {}
    target_end = date.fromisoformat(year["end"])
    comparable = [
        peer for peer in peers
        if (peer_year := peer.get("annual")) and peer_year.get("basis") == "FY"
        and abs((date.fromisoformat(peer_year["end"]) - target_end).days) <= 100
    ]
    annual_metrics = [_metric(key, label, year.get(key), [peer["annual"].get(key) for peer in comparable], "percent")
                      for key, label in _ANNUAL_METRICS.items()]
    # 只输出已使用的展示字段，避免带入财务原值或专项对象。
    period = {key: year.get(key) for key in ("start", "end", "basis", "source")}
    period.update(reference_only=True, label="完整年度（参考）", metrics=annual_metrics,
                  reason="" if sum(metric["status"] == "ok" for metric in annual_metrics) >= 2
                  else "至少两项指标各五家的年度同期样本不足")
    special = target.get("special")
    if year.get("source") != BANK or not isinstance(special, dict):
        return period, {}, {}
    bank_peers = [peer["special"] for peer in comparable if peer["annual"].get("source") == BANK and peer.get("special")]
    special_metrics = [_metric(key, label, special.get(key), [peer.get(key) for peer in bank_peers], "percent")
                       for key, label in _BANK_METRICS.items()]
    if not any(item["target"] is not None for item in special_metrics):
        return period, {}, {"reason": "银行专项事实未取得"}
    return period, special, {**{key: year[key] for key in ("start", "end", "basis", "source")},
                             "label": "银行专项指标（年度）", "metrics": special_metrics,
                             "reference_only": True}


def attach_market_cap_rank(comparison: dict[str, Any], target: str, as_of: str) -> dict[str, Any]:
    """按独立行情快照日期排名，不借用财报日期。"""
    from stock_robot.data.processing.peer_rank import market_cap_rank

    valuation = comparison.get("valuation", {})
    target_row = comparison.get("target") or valuation.get("target", {})
    peers = valuation.get("peers", [])
    snapshot = {"target": {**target_row, "as_of": target_row.get("as_of") or as_of},
                "peers": [{**row, "as_of": row.get("as_of") or as_of} for row in peers], "as_of": as_of}
    comparison["market_cap_rank"] = market_cap_rank(snapshot, [row["symbol"] for row in peers], target)
    return comparison


class UsIndustryEnricher(DataEnricher):
    def enrich(self, ctx: AnalysisContext) -> AnalysisContext:
        # 从口径已核验的比较快照筛选可比公司。市值分组与各指标的有效样本分别判断，防止缺失值拖入计算。
        if ctx.market != "us":
            return ctx
        ctx.enriched_industry = None
        ctx.financial_special = {}
        data = ctx.industry_data
        if data is None:
            ctx.sufficiency.industry = DimensionSufficiency(level=SufficiencyLevel.INSUFFICIENT,
                reason="行业数据缺失", score_weight=0)
            return ctx
        snapshot = data.comparison_snapshot
        target = snapshot.get("target", {})
        if not isinstance(target, dict) or target.get("basis_verified") is not True:
            target = {}
        cap = _positive(target.get("market_cap"))
        raw_quotes = snapshot.get("quotes", {})
        candidates = list(raw_quotes.values()) if isinstance(raw_quotes, dict) else []
        candidates = [row for row in candidates if isinstance(row, dict) and row.get("symbol") in data.peers and row.get("symbol") != ctx.symbol
                      and row.get("basis_verified") is True and any(_positive(row.get(key)) is not None for key in ("market_cap", "pe", "pb"))]
        # 缓存中的数字字符串必须规范化后再比较，不能通过校验后仍按字符串计算。
        candidates = [{**row, **{key: _positive(row.get(key)) for key in ("market_cap", "pe", "pb")}}
                      for row in candidates]
        selected = []
        relaxed = False
        if cap is not None:
            for low, high in ((.1, 5), (.01, 20)):
                selected = [row for row in candidates if row["market_cap"] is not None and low * cap <= row["market_cap"] <= high * cap]
                if len(selected) >= 5:
                    break
            if len(selected) < 5:
                selected = candidates
                relaxed = True
            selected = sorted(selected, key=lambda row: abs(row["market_cap"] / cap - 1) if row["market_cap"] is not None else float("inf"))[:10]
        if cap is None:
            selected = candidates[:10]
        pe, pb = _positive(target.get("pe")), _positive(target.get("pb"))
        pe_metric = _metric("pe_ttm", "PE(TTM)", pe, metric_values(selected, "pe"))
        pb_metric = _metric("pb", "PB", pb, metric_values(selected, "pb"))
        operating = snapshot.get("operating", {})
        operating = operating if isinstance(operating, dict) else {}
        target_op = operating.get(ctx.symbol) or {}
        metrics = []
        for key, label in (("revenue_growth_yoy", "TTM营收同比"), ("net_margin", "TTM净利率")):
            values = []
            for peer in selected:
                row = operating.get(peer["symbol"]) or {}
                try:
                    comparable = (row.get("revenue_verified") is True and target_op.get("revenue_verified") is True
                                  and row.get("currency") == target_op.get("currency") and bool(row.get("currency"))
                                  and row.get("source") == target_op.get("source")
                                  and row.get("basis") == "TTM" and row.get("source") and row.get("start")
                                  and abs((date.fromisoformat(row["end"]) - date.fromisoformat(target_op["end"])).days) <= 100)
                except (ValueError, TypeError, KeyError):
                    comparable = False
                value = row.get(key)
                if comparable and isinstance(value, (int, float)) and not isinstance(value, bool):
                    values.append(value)
            metrics.append(_metric(key, label, target_op.get(key) if target_op.get("revenue_verified") is True else None, values, "percent"))
        # 仅为最终选中的目标和同行补权益，单家失败隔离。
        from stock_robot.data.providers.us_stock import _statement

        def fetch_roe(code):
            row = operating.get(code) or {}
            try:
                balance = _statement(code, "资产负债表")
                end = row.get("end")
                if row.get("basis") != "TTM" or not end or end not in balance:
                    return code, None
                equity_row = balance[end]
                if not row.get("currency") or equity_row.get("_meta", {}).get("currency") != row["currency"]:
                    return code, None
                if code != ctx.symbol and (row.get("currency") != target_op.get("currency")
                        or abs((date.fromisoformat(end) - date.fromisoformat(target_op["end"])).days) > 100):
                    return code, None
                equity = next((equity_row[key] for key in ("004013999", "001005999", "002005999")
                               if is_finite_number(equity_row.get(key))), None)
                return code, ttm_roe(row.get("net_profits", []), equity)
            except Exception as error:  # noqa: BLE001 — 第三方数据源单家公司隔离
                logging.getLogger(__name__).warning("美股同行权益失败 %s: %s", code, error)
            return code, None

        codes = [ctx.symbol, *[row["symbol"] for row in selected]]
        roes = dict.fromkeys(codes)
        from stock_robot.data.providers.peer_comparison_fetch import COLLECTION_BUDGET

        deadline = data._comparison_deadline or (time.monotonic() + COLLECTION_BUDGET)

        def collect_roes(runtime):
            try:
                for code, value in runtime.map_completed(fetch_roe, codes, max_inflight=2, deadline=deadline):
                    roes[code] = value
            except TimeoutError:
                logging.getLogger(__name__).warning("美股同行权益采集预算已耗尽，迟到结果不采用")

        runtime = current_runtime()
        if runtime is not None:
            collect_roes(runtime)
        else:
            with CollectionRuntime(max_workers=2) as standalone:
                collect_roes(standalone)
        target_roe = roes.get(ctx.symbol)
        metrics.append(_metric("roe", "TTM ROE", target_roe * 100 if target_roe is not None else None,
                               [value * 100 for code, value in roes.items() if code != ctx.symbol and value is not None], "percent"))
        ready = (target_op.get("basis") == "TTM" and all(target_op.get(k) for k in ("start", "end", "source"))
                 and sum(m["status"] == "ok" for m in metrics) >= 2)
        reason = "" if ready else ("SEC 抽样未通过，营收维持未核实、不计分" if target_op.get("revenue_verified") is not True else "TTM经营期间未核实或至少两项各五家有效同行不足")
        notes = ["东财美股 F10 行业（BELONG_INDUSTRY）；经营指标为 TTM 派生，不是年度+最新两期。",
                 "美股上市代码（含类别股）；优先目标市值0.1至5倍，不足五家放宽0.01至20倍，最多十家。",
                 "经营指标采用F10连续单季TTM；ROE采用四季归母净利与同期普通权益，PB仅作估值比较。"]
        if relaxed:
            notes.append("市值分层不足，已放宽到全部有效同行，按距目标市值最近选取，最多十家。")
        sources = sorted({row.get("source") or "来源未记录" for row in [target, *selected]})
        valuation_source = sources[0] if len(sources) == 1 else "混合来源（逐行标注）"
        comparison = {"version": 1, "scope": SOURCE + "·" + data.industry, "peer_count": len(selected),
            "valuation": {"as_of": snapshot.get("as_of"), "source": valuation_source,
                          "show_source_rows": True, "target": {**target, "symbol": ctx.symbol},
                          "peers": [{**row, "pe_ttm": row["pe"]} for row in selected],
                          "metrics": [pe_metric, pb_metric]},
            "periods": {"latest": {**target_op, "start": target_op.get("start"), "end": target_op.get("end"),
                         "basis": "TTM", "label": "TTM最新期", "source": target_op.get("source"),
                         "metrics": metrics, "reason": reason}},
            "notes": notes, "errors": [reason] if reason else []}
        attach_market_cap_rank(comparison, ctx.symbol, target.get("as_of") or "")
        annual, special, special_comparison = _reference_periods(
            target_op, [operating.get(peer["symbol"]) or {} for peer in selected])
        latest_bank = target_op.get("latest_bank_special")
        if ctx.symbol == "JPM" and isinstance(latest_bank, dict) and latest_bank.get("source") == BANK:
            special = {key: latest_bank.get(key) for key in _BANK_METRICS}
            special_comparison = {**{key: latest_bank.get(key) for key in ("start", "end", "basis", "source", "currency")},
                "label": "银行专项指标（累计报告期）", "reference_only": True,
                "metrics": [_metric(key, label, special[key], [], "percent") for key, label in _BANK_METRICS.items()]}
        ctx.financial_special = special
        comparison["score_periods"] = ["latest"]
        # TTM 节点仅保留原有事实，年度与专项各有独立口径。
        for key in ("annual", "special"):
            comparison["periods"]["latest"].pop(key, None)
        if annual:
            comparison["periods"]["annual"] = annual
            notes[0] = "东财美股 F10 行业（BELONG_INDUSTRY）；行业评分仅使用连续单季派生的 TTM。"
            notes.append("完整年度仅参考，不计分。")
        if special_comparison:
            comparison["financial_special"] = special_comparison
        if special:
            notes.append("银行专项按披露期间展示，不参与评分。")
        enough = len(selected) >= 5
        data.comparison_ready = enough
        ctx.enriched_industry = EnrichedIndustry(peer_count=len(selected),
            top_peers=[PeerComparison(symbol=row["symbol"], name=row.get("name") or "", market_cap=row["market_cap"],
                pe_ttm=row["pe"], pb=row["pb"], roe=roes.get(row["symbol"]),
                net_margin=(operating[row["symbol"]]["net_margin"] / 100
                            if isinstance(operating.get(row["symbol"]), dict)
                            and operating[row["symbol"]].get("revenue_verified") is True
                            and is_finite_number(operating[row["symbol"]].get("net_margin")) else None)) for row in selected],
            industry_median_pe=pe_metric["median"], industry_median_pb=pb_metric["median"],
            target_pe_premium=(pe / pe_metric["median"] - 1) * 100 if pe and pe_metric["median"] else None,
            target_pe_percentile=pe_metric["percentile"], target_pb_percentile=pb_metric["percentile"],
            peer_pe_sample=pe_metric["sample_count"], peer_pb_sample=pb_metric["sample_count"], comparison=comparison)
        ctx.sufficiency.industry = DimensionSufficiency(
            level=SufficiencyLevel.SUFFICIENT if ready else SufficiencyLevel.PARTIAL if len(selected) >= 3 else SufficiencyLevel.INSUFFICIENT,
            reason=reason if enough else "行业对比样本不足；" + reason,
            sample_count=len(selected), score_weight=1 if ready else .5 if len(selected) >= 3 else 0)
        return ctx
