"""舆情分析模块 — 新闻采集与情绪评估"""
from typing import Any, Literal

from stock_robot.analysis.base import AnalysisModule
from stock_robot.analysis.sentiment_rules import score_sentiment
from stock_robot.data.processing.news_relevance import name_aliases
from stock_robot.data.processing.sentiment_rules import assessment_inputs, mark_related
from stock_robot.data.schemas import AnalysisContext, AnalysisResult, SufficiencyLevel


def _hk_news_result(context: AnalysisContext) -> AnalysisResult:
    """港股资讯仅作可追溯检索参考，独立于舆情打分和充足度门槛。"""
    from stock_robot.data.providers.hk_news import HK_TZ, SOURCE, current_news

    news = context.news_data
    snapshot = news.hk_news if news else None
    disclaimer = "关键词检索结果，按标题公司简称过滤；可能遗漏间接报道，不作AI筛选或情绪评分，不保证完整覆盖近30天新闻。"
    if snapshot is None:
        return AnalysisResult(dimension="sentiment", status="unavailable", summary="新闻暂时获取失败",
            metrics={"news_items": [], "news_disclaimer": disclaimer, "news_notes": []}, score=None)
    snapshot = current_news(snapshot, context.collected_at)
    record = context.collection_records.get("news")
    stale = bool(news and news._from_stale_cache) or getattr(record, "cache_status", "") == "stale"
    notes = []
    if stale:
        notes.append("本次刷新失败，使用此前缓存；仍按最近30天过滤，原采集时间未更新。")
    if snapshot.query_errors:
        notes.append("部分关键词查询失败或未执行，检索不完整。")
    if snapshot.limit_reached:
        notes.append("已达到单关键词100条候选上限，不保证覆盖窗口内全部新闻。")
    items = snapshot.items
    aliases = name_aliases(context.name)
    if aliases:
        matched = [item for item in items if any(alias in item.title for alias in aliases)]
        if matched:
            items = matched
        else:
            notes.append("标题未命中公司简称，保留候选报道供参考。")
    items = items[:20]
    summary = (f"近30天关键词检索结果，展示最新{len(items)}条" if items
               else "本次检索未获得近30天有效记录")
    if stale and not items:
        summary = "新闻暂时获取失败，暂无可展示的近30天记录"
    return AnalysisResult(dimension="sentiment", status="partial" if stale or snapshot.query_errors else "ok",
        summary=summary, score=None, score_detail="关键词检索参考，不参与情绪评分或分析覆盖率",
        metrics={"news_items": [{"title": item.title,
            "content": item.content,
            "published_at": item.published_at.astimezone(HK_TZ).isoformat(),
            "links": [link.model_dump() for link in item.links]} for item in items],
            "news_fetched_at": snapshot.fetched_at.astimezone(HK_TZ).isoformat(),
            "news_source": SOURCE, "news_disclaimer": disclaimer, "news_notes": notes})


class SentimentAnalyzer(AnalysisModule):
    @property
    def dimension(self) -> Literal["sentiment"]:
        return "sentiment"

    def analyze(self, context: AnalysisContext,
                config: dict[str, Any] | None = None) -> AnalysisResult:
        # 优先使用已核验的舆情评估，按市场和扩展分析开关选择展示内容，并为只能使用旧版新闻数据的情况保留降级路径。
        if context.market == "us" and context.extra_analysis_enabled:
            # 美股 v1 只展示检索事实；即使残留旧评估也不进入计分。
            objective = context.model_copy(update={"extra_analysis_enabled": False})
            result = self.analyze(objective)
            result.score = None
            result.score_detail = "舆情本期未计分，权重由其余有效维度归一"
            return result
        if not context.extra_analysis_enabled:
            if context.market == "hk":
                return _hk_news_result(context)
            inputs = assessment_inputs(context)
            raw_titles = [item["title"] for item in inputs] or (context.news_data.headlines if context.news_data else [])
            aliases = name_aliases(context.name, context.symbol)
            notes: list[str] = []
            if aliases and raw_titles:
                matched = [title for title in raw_titles if any(alias in title for alias in aliases)]
                if matched:
                    titles = matched
                    inputs = [item for item in inputs if item["title"] in matched] if inputs else []
                else:
                    titles = raw_titles
                    notes.append("标题未命中公司简称，保留候选报道供参考。")
            else:
                titles = raw_titles
            metrics: dict[str, Any] = {
                "news_items": inputs, "headline_count": len(titles),
                "headlines": titles,
            }
            if notes:
                metrics["news_notes"] = notes
            if context.market == "us":
                announcements = context.news_data.announcement_items if context.news_data else []
                inputs[0:0] = [{**item, "publish_date": item.get("filingDate", ""),
                               "published_at": item.get("filingDate", ""),
                               "links": [{"url": item["url"], "media": "SEC EDGAR"}]}
                              for item in announcements]
                metrics["used_in_score"] = False
                metrics["news_disclaimer"] = "关键词检索结果，可能包含同名或间接报道；仅作新闻参考，不作情绪评分。"
            elif context.market == "a-shares":
                metrics["news_disclaimer"] = "个股新闻与公告接口结果，可能包含间接报道；仅作新闻参考，不作情绪评分。"
            return AnalysisResult(dimension=self.dimension, status="ok" if inputs else "partial",
                                  summary=f"本次取得新闻 {len(titles)} 条",
                                  metrics=metrics)
        es = context.enriched_sentiment
        if context.market != "hk" and ((es is None and assessment_inputs(context)) or (
                es is not None and es.assessment_status in {"failed", "unavailable"})):
            inputs = mark_related(assessment_inputs(context), name=context.name, symbol=context.symbol)
            return AnalysisResult(dimension=self.dimension, status="partial", score=None,
                summary="未获得有效模型评估，相关性仅按名称/代码匹配",
                metrics={"news_items": inputs, "all_items": inputs,
                         "headline_count": len(inputs), "headlines": [item["title"] for item in inputs]})
        if es is not None and es.assessment_status != "legacy":
            inputs = assessment_inputs(context)
            originals = {item["item_id"]: item for item in inputs}
            all_items = [{**originals.get(item.item_id, {}), **item.model_dump(mode="json")}
                         for item in es.all_items]
            score, detail, flags = score_sentiment(context)
            metrics: dict[str, Any] = {
                "sentiment_scoring_version": "risk-v1", "risk_score": score,
                "participation_score": 10 - score if score is not None else None,
                "assessment_status": es.assessment_status, "assessment_reason": es.assessment_reason,
                "evaluated_count": es.evaluated_count,
                "window_start": es.window_start.isoformat() if es.window_start else None,
                "window_end": es.window_end.isoformat() if es.window_end else None,
                "total_count": es.total_count, "positive_count": es.positive_count,
                "negative_count": es.negative_count, "neutral_count": es.neutral_count,
                "all_items": all_items, "news_items": inputs,
                "headline_count": len(inputs), "headlines": [item["title"] for item in inputs],
                "news_disclaimer": "本次限量采集样本，不保证覆盖窗口内全部新闻公告；原文可追溯不代表多源核实。",
            }
            if context.market == "hk":
                fallback = _hk_news_result(context)
                metrics = {**fallback.metrics, **metrics}
            return AnalysisResult(dimension=self.dimension,
                status="ok" if score is not None else ("partial" if inputs else "unavailable"),
                summary=(f"近30天有效评估 {es.evaluated_count} 条；{es.assessment_reason}"),
                metrics=metrics, score=score, score_detail=detail, risk_flags=flags)
        if context.market == "hk":
            return _hk_news_result(context)
        news = context.news_data
        if news is None:
            return AnalysisResult(dimension=self.dimension, status="unavailable",
                                  summary="舆情数据不可用", metrics={})

        headlines = news.headlines or []
        metrics = {
            "headline_count": len(headlines),
            "headlines": headlines,
            "date": news.date.isoformat(),
        }

        if len(headlines) == 0:
            status = "partial"
            summary = "近期无相关新闻"
        else:
            status = "ok"
            summary = f"近1日共 {len(headlines)} 条相关新闻"

        if context.sufficiency and context.sufficiency.sentiment.level == SufficiencyLevel.INSUFFICIENT:
            return AnalysisResult(dimension=self.dimension, status="unavailable",
                                  summary="舆情数据不足", metrics=metrics,
                                  score=None, score_detail="舆情维度数据不足，跳过打分")

        return AnalysisResult(dimension=self.dimension, status=status, summary=summary,
                              metrics=metrics)
