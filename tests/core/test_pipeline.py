from datetime import date, datetime, timedelta
from threading import Event, Thread
from time import monotonic
from unittest.mock import MagicMock

import pytest

from stock_robot.ai.llm.base import LLMBackend
from stock_robot.core.config import Config
from stock_robot.core.pipeline import Pipeline
from stock_robot.core.registry import Registry
from stock_robot.data.base import DataSource
from stock_robot.data.collection_runtime import current_runtime
from stock_robot.data.schemas import (
    AnalysisContext,
    AnalysisResult,
    FinancialData,
    IndustryData,
    NewsData,
    PriceData,
    RawSentimentData,
    RawSentimentItem,
    ValuationData,
)
from tests.support import FetchResultMixin


@pytest.mark.parametrize(("symbol", "market"), [("000338", "a-shares"), ("00700.HK", "hk"), ("AAPL", "us")])
def test_profile_and_quote_overlap_independent_collection(symbol, market, monkeypatch):
    """用事件依赖证明重叠执行，避免仅凭总时间或 Mock 次数判断。"""
    from stock_robot.data.collection_state import ValueResult, make_record

    profile_started, collect_started, quote_started, enrich_started = (Event() for _ in range(4))
    pipeline = Pipeline(Registry(), llm_enabled=False)
    pipeline._extra_analysis_enabled = True

    def profile(*args, **kwargs):
        profile_started.set()
        assert collect_started.wait(2)
        return ValueResult({"status": "ok", "main_business": "样本"}, make_record("主营资料", "complete"))

    def collect(*args, **kwargs):
        collect_started.set()
        assert profile_started.wait(2)
        return AnalysisContext(symbol=symbol, name="样本", market=market)

    def quote(*args, **kwargs):
        quote_started.set()
        assert enrich_started.wait(2)
        return {"status": "unavailable", "symbol": symbol}

    def enrich(self, ctx, **kwargs):
        enrich_started.set()
        assert quote_started.wait(2)
        return ctx

    monkeypatch.setattr("stock_robot.core.pipeline.load_business_profile_result", profile)
    monkeypatch.setattr(pipeline, "collect", collect)
    monkeypatch.setattr("stock_robot.data.providers.current_quote.collect_current_quote", quote)
    monkeypatch.setattr("stock_robot.data.providers.peer_comparison.PeerComparisonService.enrich", enrich)
    monkeypatch.setattr("stock_robot.data.processing.enrichers.us_industry_enricher.UsIndustryEnricher.enrich", enrich)
    monkeypatch.setattr("stock_robot.data.processing.hk_cny.cny_context", lambda ctx: ctx)
    _, _, ctx = pipeline.run(symbol, "样本", market=market)
    assert ctx.business_profile["main_business"] == "样本"
    assert ctx.current_quote["symbol"] == symbol


def test_default_pipeline_does_not_wait_for_expired_background_request(monkeypatch):
    release, returned = Event(), Event()
    pipeline = Pipeline(Registry(), llm_enabled=False)
    errors = []

    def collect(*args, **kwargs):
        runtime = current_runtime()
        assert runtime is not None
        return runtime.call_bounded(lambda: release.wait(3), monotonic() + .04)

    def invoke():
        try:
            pipeline.collect("000338", "样本")
        except TimeoutError:
            errors.append("timeout")
        finally:
            returned.set()

    monkeypatch.setattr(pipeline, "_collect", collect)
    caller = Thread(target=invoke)
    caller.start()
    try:
        assert returned.wait(1), "入口退出不能重新等待迟到请求"
        assert errors == ["timeout"]
    finally:
        release.set()
        caller.join(3)


@pytest.mark.parametrize(("stable_main", "peer_ok", "expected"), [(True, False, 1), (False, True, 1), (False, False, 0)])
def test_sentiment_overlap_waits_for_stable_main_data(stable_main, peer_ok, expected, monkeypatch, tmp_path):
    import json

    from stock_robot.data.schemas import DimensionSufficiency, SufficiencyLevel
    from tests.analysis.test_sentiment_risk import context

    model_started, peer_started, annual_started = Event(), Event(), Event()
    overlapped = []
    calls = []

    class Model(LLMBackend):
        @property
        def model_name(self):
            return "fixed"

        def generate(self, prompt, **kwargs):
            calls.append(1)
            model_started.set()
            assert (peer_started if stable_main else annual_started).wait(2)
            items = json.loads(prompt.split("输入数据：\n", 1)[1])
            return json.dumps([{"item_id": row["item_id"], "related": True, "assessable": True,
                                    "tendency": "neutral", "severity": "minor", "evidence": row["title"]} for row in items])

    reg = Registry()
    reg.register_llm_backend(Model(), provider="openai")
    cfg = Config(tmp_path)
    cfg.set("analysis.extra_enabled", True)
    pipeline = Pipeline(reg, cfg, llm_enabled=True)
    source = context()
    monkeypatch.setattr(pipeline, "collect", lambda *args, **kwargs: source)
    monkeypatch.setattr(pipeline, "_generate_commentary", lambda *args, **kwargs: {})

    def base(self, ctx):
        if stable_main:
            ctx.sufficiency.price = DimensionSufficiency(level=SufficiencyLevel.PARTIAL)
        return ctx

    def initial_industry(self, ctx):
        ctx.sufficiency.industry = DimensionSufficiency(level=SufficiencyLevel.PARTIAL)
        return ctx

    def peers(self, ctx, **kwargs):
        peer_started.set()
        if stable_main:
            overlapped.append(model_started.wait(2))
        else:
            assert not model_started.is_set(), "初步行业状态不能触发提前标注"
        ctx.sufficiency.industry = DimensionSufficiency(
            level=SufficiencyLevel.PARTIAL if peer_ok else SufficiencyLevel.INSUFFICIENT)
        return ctx

    def annual(self, ctx, **kwargs):
        annual_started.set()
        if peer_ok:
            overlapped.append(model_started.wait(2))
        return ctx

    monkeypatch.setattr("stock_robot.data.processing.enrichers.price_enricher.PriceEnricher.enrich", base)
    monkeypatch.setattr("stock_robot.data.processing.enrichers.industry_enricher.IndustryEnricher.enrich", initial_industry)
    monkeypatch.setattr("stock_robot.data.providers.peer_comparison.PeerComparisonService.enrich", peers)
    monkeypatch.setattr("stock_robot.data.processing.financial_scoring_facts.FinancialScoringFactsService.enrich", annual)
    _, _, result = pipeline.run(source.symbol, source.name)
    assert len(calls) == expected
    assert all(overlapped) and len(overlapped) == int(stable_main) + int(peer_ok)
    assert result.enriched_sentiment is not None
    assert result.enriched_sentiment.risk_score == (0 if expected else None)


@pytest.fixture(autouse=True)
def isolate_default_pipeline_state(tmp_path, monkeypatch):
    """默认构造也隔离真实运行缓存，避免失败等待状态串入其他用例。"""
    monkeypatch.setattr("stock_robot.core.config.project_state_dir", lambda: tmp_path / "state")


def make_test_registry():
    """构建测试用注册表"""
    class MockDataSource(FetchResultMixin, DataSource):
        def supports(self, market, data_type):
            return True

        def fetch(self, symbol, **kwargs):
            data_type = kwargs.get("data_type", "price")
            if data_type == "price":
                return [PriceData(symbol=symbol, trade_date=date(2026,7,1), open=10, high=11, low=9.5, close=10.5, volume=1_000_000)]
            elif data_type == "financial":
                return [FinancialData(symbol=symbol, fiscal_quarter=date(2025,12,31), revenue=45e9, net_profit=8.5e9, total_assets=500e9, total_equity=45e9, operating_cash_flow=12e9)]
            elif data_type == "valuation":
                return [ValuationData(symbol=symbol, date=date(2026,7,1), pe_ttm=7.5, pb=0.85, ps_ttm=1.2)]
            elif data_type == "industry":
                return [IndustryData(symbol=symbol, industry="银行", sector="金融", peers=["600036"])]
            elif data_type == "news":
                news = NewsData(
                    symbol=symbol, date=date(2026, 7, 1), headlines=["利好公告"]
                )
                news._raw_sentiment = RawSentimentData(
                    symbol=symbol,
                    fetch_date=date(2026, 7, 1),
                    items=[RawSentimentItem(
                        title="利好公告", source="news", publish_date=date(2026, 7, 1)
                    )],
                )
                return [news]

            return []

    reg = Registry()
    reg.register_data_source(MockDataSource())

    from stock_robot.analysis.base import AnalysisModule, DimensionName
    dims: list[DimensionName] = ["financial", "technical", "valuation", "industry", "sentiment"]
    for dim in dims:
        mod = MagicMock(spec=AnalysisModule)
        mod.dimension = dim
        mod.analyze.return_value = AnalysisResult(
            dimension=dim, status="ok", summary=f"{dim} analysis", metrics={}
        )
        reg.register_analysis_module(mod)
    return reg


class TestPipeline:
    def test_run_without_llm(self):
        reg = make_test_registry()
        pipeline = Pipeline(registry=reg, llm_enabled=False)
        results, _, ctx = pipeline.run("000001", "平安银行")
        assert len(results) == 5
        assert all(isinstance(r, AnalysisResult) for r in results)
        assert isinstance(ctx, AnalysisContext)

    def test_single_dimension_filter(self):
        reg = make_test_registry()
        pipeline = Pipeline(registry=reg, llm_enabled=False)
        results, _, _ = pipeline.run("000001", "平安银行", dimension="financial")
        assert len(results) == 1
        assert results[0].dimension == "financial"


class TestPipelineProgress:
    def test_collect_calls_on_progress_for_each_data_type(self):
        reg = make_test_registry()
        pipeline = Pipeline(registry=reg, llm_enabled=False)
        calls = []

        def on_progress(stage, current, total, label):
            calls.append((stage, current, total, label))

        pipeline.collect("000001", "平安银行", "a-shares", on_progress=on_progress)

        assert len(calls) == 5
        expected_labels = {"采集财务数据", "采集价格数据", "采集估值数据", "采集行业数据", "采集舆情数据"}
        actual_labels = {c[3] for c in calls}
        assert actual_labels == expected_labels
        assert all(c[0] == "collect" for c in calls)
        assert {c[1] for c in calls} == set(range(1, 6))
        assert all(c[2] == 5 for c in calls)

    def test_run_calls_on_progress_for_collect_and_analyze(self):
        reg = make_test_registry()
        pipeline = Pipeline(registry=reg, llm_enabled=False)
        calls = []

        def on_progress(stage, current, total, label):
            calls.append((stage, current, total, label))

        pipeline.run("000001", "平安银行", on_progress=on_progress)

        collect_calls = [c for c in calls if c[0] == "collect"]
        analyze_calls = [c for c in calls if c[0] == "analyze"]
        assert len(collect_calls) == 5
        assert len(analyze_calls) == 5

    def test_run_single_dimension_reports_correct_totals(self):
        reg = make_test_registry()
        pipeline = Pipeline(registry=reg, llm_enabled=False)
        calls = []

        def on_progress(stage, current, total, label):
            calls.append((stage, current, total, label))

        pipeline.run("000001", "平安银行", dimension="financial", on_progress=on_progress)

        collect_calls = [c for c in calls if c[0] == "collect"]
        analyze_calls = [c for c in calls if c[0] == "analyze"]
        assert len(collect_calls) == 1
        assert collect_calls[0][1:3] == (1, 1)
        assert len(analyze_calls) == 1
        assert analyze_calls[0][1:3] == (1, 1)


class CountingLLM(LLMBackend):
    def __init__(self):
        self.calls = []

    @property
    def model_name(self):
        return "fake"

    def generate(self, prompt, **kwargs):
        self.calls.append(prompt)
        return "MOCK解读"


def _make_hermetic_pipeline(reg, llm, provider="openai"):
    """创建隔离的 Pipeline，避免受本地 ~/.stock_robot/config.yaml 影响"""
    from stock_robot.core.config import Config
    reg.register_llm_backend(llm, provider=provider)
    # 强制使用 openai provider，覆盖本地配置
    cfg = Config()
    cfg.data["analysis"]["extra_enabled"] = True
    cfg.data["llm"]["provider"] = provider
    return Pipeline(registry=reg, config=cfg)


class TestGenerateCommentary:
    def test_batch_commentary_with_mixed_results(self):
        reg = Registry()
        llm = CountingLLM()
        pipeline = _make_hermetic_pipeline(reg, llm, "openai")
        results = [
            AnalysisResult(dimension="valuation", status="ok", summary="",
                           metrics={"pe_ttm": 7.5, "pb": 0.85},
                           score=6.0, score_detail="PE偏低，PB合理"),
            AnalysisResult(dimension="financial", status="unavailable",
                           summary="财务数据不可用", metrics={}),
            AnalysisResult(dimension="technical", status="ok", summary="",
                           metrics={"close": 10.5},
                           score=7.0, score_detail="均线多头排列"),
        ]
        commentary = pipeline._generate_commentary("600350", "山东高速", results)
        assert "bulk" in commentary
        assert isinstance(commentary["bulk"], str)
        assert len(llm.calls) == 1  # 单次批量调用，不再逐维度+总结

    def test_batch_commentary_all_unavailable_skips_batch(self):
        reg = Registry()
        llm = CountingLLM()
        pipeline = _make_hermetic_pipeline(reg, llm, "openai")
        results = [
            AnalysisResult(dimension="financial", status="unavailable", summary="x", metrics={}),
            AnalysisResult(dimension="technical", status="unavailable", summary="x", metrics={}),
        ]
        commentary = pipeline._generate_commentary("600350", "山东高速", results)
        assert commentary == {}
        assert len(llm.calls) == 0


class TestCacheHealth:
    """缓存健康校验：退化结果不写持久缓存"""

    def _make_pipeline(self, tmp_path, mocker):
        """构建隔离缓存管道的 Pipeline（缓存 DB 落在 tmp_path）"""
        from stock_robot.core.config import Config
        from stock_robot.core.pipeline import Pipeline
        from stock_robot.core.registry import Registry

        reg = Registry()
        cfg = Config(config_dir=tmp_path)
        cfg.data["analysis"]["extra_enabled"] = True
        return Pipeline(registry=reg, config=cfg, llm_enabled=False)

    def test_industry_unknown_not_cached(self, tmp_path, mocker):
        """行业未知的结果不写持久缓存"""
        from stock_robot.data.schemas import IndustryData
        pipe = self._make_pipeline(tmp_path, mocker)
        ind = IndustryData(symbol="000001", industry="未知", sector="", peers=[], top_peers=[])
        pipe._set_cache("000001", "industry", [ind])
        assert pipe._get_cached("000001", "industry") is None

    def test_industry_cache_without_sw_scope_is_invalidated(self, tmp_path, mocker):
        """旧版东财口径缓存不得进入新的申万同业比较。"""
        from stock_robot.data.schemas import IndustryData

        pipe = self._make_pipeline(tmp_path, mocker)
        old_data = IndustryData(
            symbol="000001", industry="银行", sector="金融", peers=["600000"],
        )
        pipe._set_cache("000001", "industry", [old_data])

        assert pipe._get_cached("000001", "industry") is None
        assert pipe._cache.get("industry", "000001", "latest") is None

    def test_industry_cache_without_peer_names_is_invalidated(self, tmp_path, mocker):
        """旧快照缺少同行名称时应刷新，以提升报告可读性。"""
        from stock_robot.data.schemas import IndustryData

        pipe = self._make_pipeline(tmp_path, mocker)
        old_data = IndustryData(
            symbol="000001", industry="银行", sector="金融", peers=["600000"],
            peer_scope="申万二级", peer_industry="银行",
        )
        pipe._set_cache("000001", "industry", [old_data])

        assert pipe._get_cached("000001", "industry") is None
        assert pipe._cache.get("industry", "000001", "latest") is None

    def test_financial_all_equity_missing_not_cached(self, tmp_path, mocker):
        """财务 equity 全缺失不写缓存"""
        from stock_robot.data.schemas import FinancialData
        pipe = self._make_pipeline(tmp_path, mocker)
        fin = FinancialData(symbol="000001", fiscal_quarter=date(2026, 6, 30))
        pipe._set_cache("000001", "financial", [fin])
        assert pipe._get_cached("000001", "financial") is None

    def test_financial_cache_uses_current_latest_key(self, tmp_path, mocker):
        """财务缓存统一使用 latest 键；历史数据由显式清理命令处理。"""
        pipe = self._make_pipeline(tmp_path, mocker)
        pipe._cache.put(
            "financial", "000001", "latest",
            '[{"symbol":"000001","fiscal_quarter":"2026-06-30",'
            '"total_assets":100,"total_equity":50,"roe":-7.48}]',
        )

        cached = pipe._get_cached("000001", "financial")
        assert cached is not None
        assert cached[0].roe == -7.48

    def test_empty_news_not_cached_as_healthy(self, tmp_path, mocker):
        """空舆情结果视为退化数据，避免覆盖可用旧缓存"""
        pipe = self._make_pipeline(tmp_path, mocker)
        news = NewsData(symbol="000001", date=date(2026, 8, 30), headlines=[])
        news._raw_sentiment = RawSentimentData(
            symbol="000001", fetch_date=date(2026, 8, 30), items=[],
        )

        pipe._set_cache("000001", "news", [news])

        assert pipe._get_cached("000001", "news") is None

    def test_legacy_empty_news_cache_is_ignored(self, tmp_path, mocker):
        """历史版本写入的空舆情缓存读取时应视为未命中"""
        pipe = self._make_pipeline(tmp_path, mocker)
        pipe._cache.put(
            "news", "000001", "latest",
            '[{"symbol": "000001", "date": "2026-08-30", "headlines": []}]',
        )

        assert pipe._get_cached("000001", "news") is None

    def test_successful_empty_news_does_not_revive_legacy_news(self, tmp_path, mocker):
        """成功空新闻是正常结果，不复活无采集时间且已超窗口的旧新闻"""
        class EmptyNewsSource(FetchResultMixin, DataSource):
            def supports(self, market, data_type):
                return data_type == "news"

            def fetch(self, symbol, **kwargs):
                news = NewsData(symbol=symbol, date=date(2026, 8, 30), headlines=[])
                news._raw_sentiment = RawSentimentData(
                    symbol=symbol, fetch_date=date(2026, 8, 30), items=[],
                )
                return [news]

        reg = Registry()
        reg.register_data_source(EmptyNewsSource())
        pipe = Pipeline(registry=reg, config=Config(config_dir=tmp_path), llm_enabled=False)

        cached = NewsData(
            symbol="000001", date=date(2026, 8, 1),
            headlines=["旧新闻1", "旧新闻2", "旧公告"],
        )
        cached._raw_sentiment = RawSentimentData(
            symbol="000001",
            fetch_date=date(2026, 8, 1),
            items=[
                RawSentimentItem(
                    title="旧新闻1", source="news",
                    publish_date=date(2026, 8, 1),
                ),
                RawSentimentItem(
                    title="旧新闻2", source="news",
                    publish_date=date(2026, 8, 1),
                ),
                RawSentimentItem(
                    title="旧公告", source="announcement",
                    publish_date=date(2026, 8, 1),
                ),
            ],
        )
        pipe._set_cache("000001", "news", [cached])
        stale_value = pipe._cache.get_stale("news", "000001", "latest") or "[]"
        pipe._cache.put(
            "news", "000001", "latest", stale_value, ttl_seconds=0,
        )

        ctx = pipe.collect("000001", "平安银行", data_types=["news"])
        assert ctx.raw_sentiment is not None
        assert ctx.raw_sentiment.items == []
        assert ctx.collection_records["news"].cache_state == "complete"
        assert ctx.reference_data == {}

    def test_cache_served_when_breaker_open(self, tmp_path, mocker):
        """断路器打开时，collect 仍从本地缓存返回健康数据"""
        from stock_robot.data.schemas import FinancialData
        pipe = self._make_pipeline(tmp_path, mocker)
        # 先写入健康缓存
        fin = FinancialData(symbol="000001", fiscal_quarter=date(2026, 6, 30),
                            net_profit=10e8, basic_eps=0.5, precision_version=1)
        pipe._set_cache("000001", "financial", [fin])
        assert pipe._get_cached("000001", "financial") is not None
        # 手动打开断路器
        for _ in range(3):
            pipe._breaker.record_failure("000001", "financial")
        assert pipe._breaker.is_open("000001", "financial")
        # 断路器打开期间 collect：应命中缓存返回，而非被断路器屏蔽为 None
        ctx = pipe.collect("000001", "平安银行", data_types=["financial"])
        assert ctx.financial_data == [fin]
        # 缓存命中走 record_success，断路器被重置
        assert not pipe._breaker.is_open("000001", "financial")


def test_migrated_capability_is_rejected_by_legacy_branch(tmp_path, monkeypatch):
    from stock_robot.core.registry import Registry
    from tests.support import FetchResultMixin

    class Source(FetchResultMixin, DataSource):
        def __init__(self):
            self.calls = []

        def supports(self, market, data_type):
            return True

        def fetch(self, symbol, **kwargs):
            self.calls.append(kwargs)
            return []

    source = Source()
    registry = Registry()
    registry.register_data_source(source)
    pipeline = Pipeline(registry, Config(config_dir=tmp_path), llm_enabled=False)
    monkeypatch.setattr("stock_robot.core.resilient_collection.supports", lambda market, kind: False)
    ctx = pipeline.collect("000001", "测试", data_types=["financial"])
    assert ctx.collection_records["financial"].error_kind == "contract_error"
    assert source.calls == []


def test_us_price_refresh_uses_backup_when_primary_date_regresses(tmp_path, mocker):
    from stock_robot.data.providers.akshare import AkShareAdapter
    from tests.data.providers.test_us_stock import _price_frame

    # 让三条路径都在新鲜度宽限期内，单独检验日期倒退触发的换源。
    start = datetime.now().astimezone().date() - timedelta(days=72)
    primary = mocker.patch("akshare.stock_us_daily", return_value=_price_frame(start + timedelta(days=2), 70))
    backup = mocker.patch("akshare.stock_us_hist")
    registry = Registry()
    registry.register_data_source(AkShareAdapter())
    pipeline = Pipeline(registry, Config(config_dir=tmp_path), llm_enabled=False)

    original = pipeline.collect("MSFT", "微软", market="us", data_types=["price"])
    backup.assert_not_called()
    primary.return_value = _price_frame(start, 70)
    backup.side_effect = [
        _price_frame(start + timedelta(days=1), 70),
        _price_frame(start + timedelta(days=3), 70),
    ]
    refreshed = pipeline.collect("MSFT", "微软", market="us", data_types=["price"], refresh_cache=True)
    assert original.price_data and refreshed.price_data
    assert len(refreshed.price_data) == 70
    assert refreshed.price_data[-1].trade_date > original.price_data[-1].trade_date
    assert refreshed.collection_records["price"].result_state == "complete"
    assert "东方财富" in refreshed.collection_records["price"].source
    assert refreshed.collection_records["price"].sources[0]["status"] == "failed"

    backup.side_effect = None
    backup.return_value = _price_frame(start, 70)
    mocker.patch("stock_robot.core.pipeline.time.sleep")
    degraded = pipeline.collect("MSFT", "微软", market="us", data_types=["price"], refresh_cache=True)
    assert not degraded.price_data
    assert degraded.collection_records["price"].result_state == "failed"


def test_us_financial_refresh_preserves_complete_cache(tmp_path, mocker):
    from stock_robot.data.providers.akshare import AkShareAdapter
    from tests.data.providers.test_us_stock import _statement_frames

    frames = _statement_frames()
    frames["资产负债表"]["2026-09-25"] = frames["资产负债表"]["2026-06-26"].copy()
    for statement in frames.values():
        for row in statement.values():
            row["_meta"] = {"currency": "USD"}

    def fetch(_symbol, name):
        if name == "现金流量表" and fail_cash:
            raise TimeoutError("模拟超时")
        return frames[name]

    fail_cash = False
    mocker.patch("stock_robot.data.providers.us_stock._load_statement", side_effect=fetch)
    registry = Registry()
    registry.register_data_source(AkShareAdapter())
    pipeline = Pipeline(registry, Config(config_dir=tmp_path), llm_enabled=False)
    args = ("MSFT", "微软")
    initial = pipeline.collect(*args, market="us", data_types=["financial"])
    assert initial.collection_records["financial"].result_state == "complete"

    fail_cash = True
    partial = pipeline.collect(*args, market="us", data_types=["financial"], refresh_cache=True)
    assert partial.financial_data and partial.financial_data[-1].operating_cash_flow is None
    assert partial.financial_data[-1].revenue == 140
    record = partial.collection_records["financial"]
    assert record.result_state == "partial"
    assert "现金流量表请求超时" in record.error_message
    assert any(item["report"] == "现金流量表" and item.get("status") == "failed" for item in record.sources)
    reference = partial.reference_data["financial"]
    assert reference.financial_data[-1].operating_cash_flow == 24
    cached = pipeline.collect(*args, market="us", data_types=["financial"])
    assert cached.financial_data and cached.financial_data[-1].operating_cash_flow == 24
    assert cached.collection_records["financial"].cache_status == "cache"
    mocker.patch("stock_robot.data.providers.us_stock._load_statement", side_effect=TimeoutError)
    failed = pipeline.collect(*args, market="us", data_types=["financial"], refresh_cache=True)
    assert failed.financial_data is None
    assert failed.collection_records["financial"].result_state == "failed"
    assert failed.reference_data["financial"].financial_data == cached.financial_data
    assert failed.reference_data["financial"].record.collected_at == cached.collection_records["financial"].collected_at


def test_us_statement_cache_preserves_origin_through_collection(tmp_path, mocker):
    from stock_robot.data.providers.akshare import AkShareAdapter
    from tests.data.providers.test_us_stock import _statement_frames

    frames = _statement_frames()
    for periods in frames.values():
        for row in periods.values():
            row["_meta"] = {"currency": "USD"}
    source = mocker.patch("stock_robot.data.providers.us_stock._load_statement", side_effect=lambda _, name: frames[name])
    registry = Registry()
    registry.register_data_source(AkShareAdapter())
    pipeline = Pipeline(registry, Config(config_dir=tmp_path), llm_enabled=False)
    first = pipeline.collect("MSFT", "微软", market="us", data_types=["financial"])
    original = first.collection_records["financial"]
    pipeline._cache.invalidate("financial", "MSFT", "latest")
    second = pipeline.collect("MSFT", "微软", market="us", data_types=["financial"])
    cached = second.collection_records["financial"]
    assert first.financial_data == second.financial_data
    assert original.cache_status == "live"
    assert cached.cache_status == "cache"
    assert cached.collected_at == original.collected_at
    assert {item["report"] for item in cached.sources} == set(frames)
    assert all(item["cache_status"] == "cache" for item in cached.sources)
    assert [item["collected_at"] for item in cached.sources] == [item["collected_at"] for item in original.sources]
    assert source.call_count == 3
