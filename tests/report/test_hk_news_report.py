"""港股旧检索参考兼容及新五维质量边界。"""
from datetime import datetime, timedelta, timezone

from stock_robot.analysis.sentiment import SentimentAnalyzer
from stock_robot.data.processing.enrichers.sentiment_enricher import SentimentEnricher
from stock_robot.data.schemas import (
    AnalysisContext,
    HKNewsItem,
    HKNewsLink,
    HKNewsSnapshot,
    NewsData,
)
from stock_robot.report.payload import build_stock_payload
from stock_robot.report.quality import build_data_quality

NOW = datetime.now(timezone(timedelta(hours=8)))


def context(count=22, *, errors=None):
    snapshot = HKNewsSnapshot(fetched_at=NOW, queries=["00700", "腾讯控股"],
        query_errors=errors or [], items=[HKNewsItem(title=f"新闻 {i}", published_at=NOW - timedelta(minutes=i),
            links=[HKNewsLink(media="测试媒体", url=f"https://example.com/{i}")]) for i in range(count)])
    return AnalysisContext(symbol="00700.HK", name="腾讯", market="hk", news_data=NewsData(
        symbol="00700.HK", date=NOW.date(), hk_news=snapshot))


def test_hk_legacy_news_twenty_items_remain_unscored_without_new_assessment():
    result = SentimentAnalyzer().analyze(context(), config={"enabled": True})
    assert result.score is None
    assert result.status == "ok"
    assert len(result.metrics["news_items"]) == 20
    assert "关键词检索结果" in result.metrics["news_disclaimer"]
    assert "不保证完整覆盖" in result.metrics["news_disclaimer"]


def test_hk_news_title_filter_keeps_company_titles_only():
    items = [
        HKNewsItem(title="腾讯控股发布财报", published_at=NOW,
                   links=[HKNewsLink(media="媒体", url="https://example.com/1")]),
        HKNewsItem(title="市场综述", published_at=NOW,
                   links=[HKNewsLink(media="媒体", url="https://example.com/2")]),
    ]
    snapshot = HKNewsSnapshot(fetched_at=NOW, items=items)
    ctx = AnalysisContext(
        symbol="00700.HK", name="腾讯控股", market="hk", collected_at=NOW,
        news_data=NewsData(symbol="00700.HK", date=NOW.date(), hk_news=snapshot),
    )
    result = SentimentAnalyzer().analyze(ctx)
    assert [item["title"] for item in result.metrics["news_items"]] == ["腾讯控股发布财报"]


def test_hk_news_empty_failure_and_partial_differ():
    empty = SentimentAnalyzer().analyze(context(0))
    assert "本次检索未获得近30天有效记录" in empty.summary
    failed = SentimentAnalyzer().analyze(AnalysisContext(symbol="00700.HK", name="腾讯", market="hk"))
    assert failed.status == "unavailable"
    assert "获取失败" in failed.summary
    partial = SentimentAnalyzer().analyze(context(2, errors=["00700: timeout"]))
    assert partial.status == "partial"
    assert "检索不完整" in "；".join(partial.metrics["news_notes"])


def test_stale_preserves_original_timestamp_and_empty_is_not_fresh_success():
    ctx = context(0)
    assert ctx.news_data is not None
    ctx.news_data._from_stale_cache = True
    result = SentimentAnalyzer().analyze(ctx)
    assert result.status == "partial"
    assert "获取失败" in result.summary
    assert result.metrics["news_fetched_at"] == NOW.isoformat()


def test_missing_legacy_snapshot_never_displays_headlines_as_verified_news():
    ctx = context(0)
    assert ctx.news_data is not None
    ctx.news_data.hk_news = None
    ctx.news_data.headlines = ["旧缓存不可信新闻"]
    result = SentimentAnalyzer().analyze(ctx)
    assert result.status == "unavailable"
    assert result.metrics["news_items"] == []


def test_hk_enricher_model_failure_retains_reference_without_scoring():
    class Model:
        def generate(self, prompt):
            raise TimeoutError("舆情标注超时")
    ctx = context()
    SentimentEnricher(llm=Model()).enrich(ctx)
    assert ctx.enriched_sentiment is not None
    assert ctx.enriched_sentiment.assessment_status == "failed"
    assert ctx.enriched_sentiment.risk_score is None
    assert ctx.sufficiency.sentiment.score_weight == 0


def test_hk_quality_reference_and_payload_markdown():
    ctx = context(2)
    result = SentimentAnalyzer().analyze(ctx)
    quality = build_data_quality(ctx, [result])
    assert quality["applicable_dimensions"] == 5
    assert quality["coverage"] == 0
    news = next(row for row in quality["dimensions"] if row["key"] == "sentiment")
    assert news["status"] != "not_applicable"
    assert news["title"] == "舆情"
    assert not quality["has_scored_data"]
    payload = build_stock_payload(ctx.symbol, "腾讯", [result], {}, ctx, no_llm=True)
    assert payload["dimensions"]["sentiment"]["metrics"]["news_items"] == result.metrics["news_items"]


def test_cached_news_expiry_and_unsafe_links_hidden():
    ctx = context(2)
    assert ctx.news_data is not None
    snapshot = ctx.news_data.hk_news
    assert snapshot is not None
    snapshot.items[0].published_at = NOW - timedelta(days=31)
    snapshot.items[1].links[0].url = "javascript:alert(1)"
    result = SentimentAnalyzer().analyze(ctx)
    assert result.metrics["news_items"] == []
