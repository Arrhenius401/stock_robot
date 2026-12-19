"""指数宏观面分析 — PMI、利率、汇率关联"""
from datetime import date, datetime
from typing import Any, Literal

from stock_robot.analysis.base import AnalysisModule
from stock_robot.core.numbers import is_finite_number
from stock_robot.data.processing.global_index import GLOBAL_STUDY_SYMBOLS
from stock_robot.data.providers.us_cpi import CPI_MAX_AGE_DAYS, cpi_freshness_day
from stock_robot.data.schemas import AnalysisResult, IndexAnalysisContext


class MacroAnalyzer(AnalysisModule):
    @property
    def dimension(self) -> Literal["index_macro"]:
        return "index_macro"

    def analyze(self, context: IndexAnalysisContext,
                config: dict[str, Any] | None = None) -> AnalysisResult:
        # 按市场和指数风格选取宏观解释口径，缺失指标与整份资料不可用分别呈现。
        if context.target.symbol in GLOBAL_STUDY_SYMBOLS and context.macro and context.macro.local_evidence:
            observations = context.macro.local_evidence
            collection = context.collection_records.get("index_macro")
            background = {}
            if context.target.market == "us":
                background = self._analyze_us(context).metrics
            elif context.target.market == "a-shares":
                background = self.analyze(context.model_copy(update={
                    "macro": context.macro.model_copy(update={"local_evidence": []}),
                })).metrics
            return AnalysisResult(
                dimension=self.dimension, status="ok" if len(observations) == 2 and not (
                    collection and collection.result_state == "partial"
                ) else "partial", summary="",
                metrics={**background, "local_evidence": observations, "notes": context.macro.notes,
                         "indicator_dates": {**background.get("indicator_dates", {}),
                                             **{str(item["label"]): str(item["as_of"]) for item in observations}}},
            )
        if context.target.market == "hk":
            macro = context.macro
            if macro is None:
                return AnalysisResult(dimension=self.dimension, status="unavailable", summary="香港金融背景未取得或已过期", metrics={})
            values = {"hibor_1m": macro.hibor_1m, "hk_base_rate": macro.hk_base_rate,
                      "hk_closing_balance_million": macro.hk_closing_balance_million,
                      "indicator_dates": macro.indicator_dates, "notes": macro.notes}
            fields = [("HIBOR 1个月", macro.hibor_1m, "%"), ("基本利率", macro.hk_base_rate, "%"),
                      ("总结余", macro.hk_closing_balance_million, "百万港元")]
            signals = [f"{label} {value:g}{unit}" for label, value, unit in fields if value is not None]
            return AnalysisResult(dimension=self.dimension, status="partial" if len(signals) < 3 else "ok",
                                  summary="；".join(signals) or "香港金融背景未取得", metrics=values)
        if context.target.market == "us":
            return self._analyze_us(context)
        if context.target.index_style == "overseas":
            return AnalysisResult(dimension=self.dimension, status="unavailable", summary="尚未适配当地宏观来源，国内PMI/Shibor不代表当地环境", metrics={})
        macro = context.macro
        if macro is None:
            return AnalysisResult(dimension=self.dimension, status="unavailable",
                                  summary="宏观数据不可用", metrics={})

        # sector 的 macro 字段全为 None → 输出 na
        vals = [macro.pmi, macro.shibor_3m, macro.cpi_yoy, macro.usd_cny]
        if all(v is None for v in vals):
            return AnalysisResult(dimension=self.dimension, status="unavailable",
                                  summary="未取得适用的宏观指标",
                                  metrics={"tag": "na"})

        # 简单宏观信号
        signals = []
        if macro.pmi is not None:
            signals.append(f"PMI {macro.pmi:.1f}" + ("（扩张）" if macro.pmi >= 50 else "（收缩）"))
        if macro.shibor_3m is not None:
            signals.append(f"Shibor3M {macro.shibor_3m:.2f}%")
        if macro.usd_cny is not None:
            signals.append(f"USD/CNY {macro.usd_cny:.4f}")

        metrics = {
            "indicator_dates": macro.indicator_dates, "notes": macro.notes,
            "pmi": macro.pmi, "shibor_3m": macro.shibor_3m,
            "cpi_yoy": macro.cpi_yoy, "usd_cny": macro.usd_cny,
            "shibor_percentile": macro.shibor_percentile,
            "pmi_percentile": macro.pmi_percentile,
            "pmi_state": "未取得" if macro.pmi is None else "扩张" if macro.pmi >= 50 else "收缩",
        }

        return AnalysisResult(dimension=self.dimension, status="ok",
                              summary="；".join(signals) if signals else "宏观数据不足",
                              metrics=metrics)


    def _analyze_us(self, context: IndexAnalysisContext) -> AnalysisResult:
        # 按指标分别检查美股宏观数据的发布日期和时效，缺失或过期的观察保留在说明里。
        macro = context.macro
        if macro is None:
            record = context.collection_records.get("index_macro")
            reason = record.error_message if record else ""
            return AnalysisResult(dimension=self.dimension, status="unavailable",
                                  summary=reason or "未取得有效的美国 CPI 或 10 年期国债收益率。")

        today = datetime.now().astimezone().date()
        notes, signals = list(macro.notes), []
        metrics: dict[str, Any] = {"indicator_dates": macro.indicator_dates, "notes": notes}
        for key, label, value, max_days in (
            ("us_cpi_yoy", "美国CPI年率", macro.us_cpi_yoy, CPI_MAX_AGE_DAYS),
            ("us_10y_yield", "美国10年期国债收益率", macro.us_10y_yield, 14),
        ):
            raw_day = macro.indicator_dates.get(key, "")
            released = macro.indicator_dates.get(f"{key}_release")
            metrics[key] = None
            try:
                observed = date.fromisoformat(raw_day)
                published = date.fromisoformat(released) if released else None
            except ValueError:
                if value is not None:
                    notes.append(f"{label}日期未取得")
                continue
            freshness_day = cpi_freshness_day(observed, published) if key == "us_cpi_yoy" else observed
            if not observed <= freshness_day <= today or (today - freshness_day).days > max_days:
                notes.append(f"{label}（{raw_day}）日期无效或已过期")
                continue
            if is_finite_number(value):
                metrics[key] = value
                dates = f"{observed:%Y-%m}，发布日期 {released}" if released else (
                    f"{observed:%Y-%m}" if key == "us_cpi_yoy" else raw_day)
                signals.append(f"{label} {value:g}%（{dates}）")
        status = "ok" if len(signals) == 2 and not notes else "partial" if signals or notes else "unavailable"
        return AnalysisResult(dimension=self.dimension, status=status, metrics=metrics,
                              summary="；".join([*signals, *notes]) or "未取得当前有效的美国宏观数据。")
