from datetime import date

import pytest

from data.base import CollectionResult
from data.collection_state import make_record
from data.schemas import IndexClosePriceData, IndexPriceData
from index.request_cache import IndexRequestCache


def test_refresh_bypasses_cache_and_keeps_success_on_failure(tmp_path):
    cache = IndexRequestCache(tmp_path / 'index.db')
    row = IndexPriceData(symbol='000300', trade_date=date(2026, 10, 29), open=10, high=11, low=9, close=10, volume=100)
    class Adapter:
        calls = 0
        def fetch_result(self, *_args, **_kwargs):
            self.calls += 1
            return CollectionResult([row]) if self.calls == 1 else CollectionResult([])
    adapter = Adapter()
    assert cache.fetch_cached(adapter, '000300', 'index_price', index_style='broad').rows
    assert cache.fetch_cached(adapter, '000300', 'index_price', index_style='broad').rows
    assert adapter.calls == 1
    refreshed = cache.fetch_cached(adapter, '000300', 'index_price', index_style='broad', refresh=True)
    assert adapter.calls == 2
    assert refreshed.record is not None
    assert refreshed.rows and refreshed.record.cache_status == 'stale'


def test_pipeline_and_collector_pass_refresh_to_bounded(monkeypatch):
    from data.schemas import AnalysisTarget, IndexAnalysisContext
    from index.collector import IndexDataCollector
    from index.pipeline import IndexPipeline

    target = AnalysisTarget(target_type='index', symbol='HSI:00001.00', name='恒指', market='hk', index_style='overseas')
    calls = []
    def bounded(item, **kwargs):
        calls.append(kwargs.get('refresh_cache', False))
        return IndexAnalysisContext(target=item)
    monkeypatch.setattr('index.collection_budget.collect_bounded', bounded)
    collector = IndexDataCollector()
    collector.collect(target)
    collector.collect(target, refresh_cache=True)
    assert calls == [False, True]
    pipeline = IndexPipeline(llm_enabled=False)
    pipeline._collector = collector
    pipeline.run([target], refresh_cache=True)
    assert calls[-1] is True


def test_bounded_worker_accepts_refresh_flag(monkeypatch, tmp_path):
    import io
    import json
    import sys

    from data.schemas import AnalysisTarget, IndexAnalysisContext
    from index.collection_budget import main

    target = AnalysisTarget(target_type='index', symbol='HSI', name='恒指', market='hk', index_style='overseas')
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps({'target': target.model_dump(), 'output': str(tmp_path / 'out'), 'refresh_cache': True})))
    calls = []
    def collect(_self, value, **kwargs):
        calls.append(kwargs.get('refresh_cache'))
        return IndexAnalysisContext(target=value)
    monkeypatch.setattr('index.collector.IndexDataCollector.collect', collect)
    monkeypatch.setattr('index.collector.IndexDataCollector._checkpoint', lambda *_: None)
    main()
    assert calls == [True]


def test_strategy_force_refresh_keeps_cached_prices_on_failure(tmp_path, monkeypatch):
    from datetime import date

    from index.strategy_data import StrategyDataProvider

    provider = StrategyDataProvider(cache_path=tmp_path / 'strategy.db')
    today = date(2026, 10, 29)
    item = IndexPriceData(symbol='930740', trade_date=today, open=10, high=11, low=9, close=10, volume=100)
    calls = []
    def source(*_args):
        calls.append(True)
        return [item] if len(calls) == 1 else []
    monkeypatch.setattr(provider, '_official_prices', source)
    monkeypatch.setattr(provider, '_fallback_prices', lambda *_: [])
    assert provider.fetch_prices('930740', end=today)
    assert provider.fetch_prices('930740', end=today)
    assert len(calls) == 1
    provider.refresh_cache = True
    assert provider.fetch_prices('930740', end=today)
    assert len(calls) == 2
    assert provider._read_cached('strategy_price', f'csi:930740:{today}')
    assert provider.refresh_notes


def test_refresh_does_not_reuse_another_style_or_ambiguous_legacy(tmp_path):
    cache = IndexRequestCache(tmp_path / 'index.db')
    row = IndexPriceData(symbol='000300', trade_date=date(2026, 10, 29), open=10, high=11, low=9, close=10, volume=100)
    class Adapter:
        def fetch_result(self, *_args, **kwargs):
            return CollectionResult([row]) if kwargs.get('index_style') == 'broad' else CollectionResult([])
    adapter = Adapter()
    cache.fetch_cached(adapter, '000300', 'index_price', index_style='broad')
    assert not cache.fetch_cached(adapter, '000300', 'index_price', index_style='sector', refresh=True).rows
    import json
    cache.cache.put('index_price', '000300', 'last-success', json.dumps({'rows':[row.model_dump(mode='json')], 'record':None}), -1)
    assert not cache.fetch_cached(adapter, '000300', 'index_price', index_style='sector', refresh=True).rows


def test_legacy_cache_only_migrates_when_style_status_matches(tmp_path):
    import json
    cache = IndexRequestCache(tmp_path / 'index.db')
    row = IndexPriceData(symbol='000300', trade_date=date(2026, 10, 29), open=10, high=11, low=9, close=10, volume=100)
    raw = json.dumps({'rows': [row.model_dump(mode='json')], 'record': None})
    cache.cache.put('index_price', '000300', 'last-success', raw, -1)
    cache.cache.put('index_price', '000300:broad', 'status', raw, 86400)
    class Adapter:
        def fetch_result(self, *_args, **_kwargs):
            return CollectionResult([])
    assert cache.fetch_cached(Adapter(), '000300', 'index_price', index_style='broad', refresh=True).rows
    assert not cache.fetch_cached(Adapter(), '000300', 'index_price', index_style='sector', refresh=True).rows


def test_strategy_financial_refresh_failure_keeps_previous_cache(tmp_path, monkeypatch):
    from index.strategy_data import StrategyDataProvider

    provider = StrategyDataProvider(cache_path=tmp_path / 'strategy.db')
    today = date(2026, 10, 29)
    calls = []
    def get(*_args):
        calls.append(True)
        if len(calls) == 1:
            return {'success': True, 'result': {'data': [{'SECURITY_CODE': '600000'}], 'pages': 1}}
        raise OSError('offline')
    monkeypatch.setattr(provider, '_get_json', get)
    rows, errors = provider._cached_report('RPT_DMSK_FN_CASHFLOW', ['600000'], today)
    assert rows and not errors
    provider.refresh_cache = True
    restored, errors = provider._cached_report('RPT_DMSK_FN_CASHFLOW', ['600000'], today)
    assert restored == rows and any('使用原日期缓存' in item for item in errors)
    provider.refresh_cache = False
    assert provider._cached_report('RPT_DMSK_FN_CASHFLOW', ['600000'], today)[0] == rows
    assert len(calls) == 2


@pytest.mark.parametrize(("symbol", "scope"), [
    ("N225", {"market": "jp"}),
    ("XNDX", {"market": "us", "nasdaq_symbol": "XNDX"}),
])
def test_global_close_only_cache_keeps_row_type_and_source_on_failed_refresh(tmp_path, symbol, scope):
    cache = IndexRequestCache(tmp_path / "index.db")
    rows = [IndexClosePriceData(symbol=symbol, trade_date=date(2026, 12, day), close=100) for day in (2, 3)]

    class Adapter:
        result = CollectionResult(rows, make_record("新浪全球指数历史", "complete"))

        def fetch_result(self, *_args, **_kwargs):
            return self.result

    adapter = Adapter()
    cache.fetch_cached(adapter, symbol, "index_price", index_style="overseas", **scope)
    cached = cache.fetch_cached(adapter, symbol, "index_price", index_style="overseas", **scope)
    assert cached.rows == rows
    assert cached.record is not None and cached.record.source == "新浪全球指数历史"
    adapter.result = CollectionResult([])
    stale = cache.fetch_cached(adapter, symbol, "index_price", index_style="overseas", refresh=True, **scope)
    assert stale.rows == rows
    assert stale.record is not None and stale.record.cache_status == "stale"
    repeated = cache.fetch_cached(adapter, symbol, "index_price", index_style="overseas", **scope)
    assert repeated.rows == rows
    assert repeated.record is not None and repeated.record.cache_status == "stale"


def test_global_history_cache_preserves_the_long_series_on_source_fallback(tmp_path):
    cache = IndexRequestCache(tmp_path / "index.db")
    old = IndexClosePriceData(symbol="N225", trade_date=date(2021, 10, 1), close=100)
    common = [IndexClosePriceData(symbol="N225", trade_date=date(2026, 11, d), close=190)
              for d in (24, 25, 26, 27, 30)]
    latest = IndexClosePriceData(symbol="N225", trade_date=date(2026, 12, 3), close=200)

    class Adapter:
        rows = [old, *common]

        def fetch_result(self, *_args, **_kwargs):
            return CollectionResult(self.rows, make_record("指数数据源", "complete"))

    adapter = Adapter()
    cache.fetch_cached(adapter, "N225", "index_price", market="jp", index_style="overseas")
    adapter.rows = [*common, latest]
    merged = cache.fetch_cached(adapter, "N225", "index_price", refresh=True, market="jp", index_style="overseas")
    assert [r.trade_date for r in merged.rows] == [old.trade_date, *(r.trade_date for r in common), latest.trade_date]
    assert merged.record is not None


def test_stoxx_short_fallback_keeps_verified_compiler_history_and_original_cutoff(tmp_path):
    from data.global_index import STOXX_PRICE_SOURCE

    cache = IndexRequestCache(tmp_path / "index.db")
    official = [
        IndexClosePriceData(symbol="SX5E", trade_date=date(2021, 12, 3), close=4080.15),
        IndexClosePriceData(symbol="SX5E", trade_date=date(2026, 12, 1), close=6137.36),
    ]

    class Adapter:
        result = CollectionResult(official, make_record(STOXX_PRICE_SOURCE, "complete"))

        def fetch_result(self, *_args, **_kwargs):
            return self.result

    adapter = Adapter()
    cache.fetch_cached(adapter, "SX5E", "index_price", market="eurozone", index_style="overseas")
    adapter.result = CollectionResult(
        [official[-1].model_copy(update={"close": 6138.94})],
        make_record("新浪全球指数历史", "complete"),
    )
    stale = cache.fetch_cached(adapter, "SX5E", "index_price", refresh=True, market="eurozone", index_style="overseas")
    assert stale.rows == official
    assert stale.record is not None and stale.record.cache_status == "stale"
    assert stale.record.source == STOXX_PRICE_SOURCE
    assert cache.fetch_cached(adapter, "SX5E", "index_price", market="eurozone", index_style="overseas").rows == official


def test_nasdaq_delayed_response_preserves_newer_close(tmp_path):
    cache = IndexRequestCache(tmp_path / "index.db")
    older, newer = [IndexClosePriceData(symbol="NDX", trade_date=date(2026, 12, day), close=100 + day)
                    for day in (2, 3)]

    class Adapter:
        rows = [older, newer]

        def fetch_result(self, *_args, **_kwargs):
            return CollectionResult(self.rows, make_record("Nasdaq", "complete"))

    adapter = Adapter()
    cache.fetch_cached(adapter, "NDX", "index_price", market="us", nasdaq_symbol="NDX", index_style="overseas")
    adapter.rows = [older]
    retained = cache.fetch_cached(
        adapter, "NDX", "index_price", market="us", nasdaq_symbol="NDX", index_style="overseas", refresh=True,
    )
    assert retained.rows == [older, newer]
    assert retained.record and retained.record.cache_status == "stale"


def test_nasdaq_cache_without_two_valid_days_refreshes(tmp_path):
    cache = IndexRequestCache(tmp_path / "index.db")

    class Adapter:
        rows = [IndexClosePriceData(symbol="NQUSB", trade_date=date(2025, 1, day), close=100)
                for day in (8, 9)]

        def fetch_result(self, *_args, **_kwargs):
            return CollectionResult(self.rows, make_record("Nasdaq", "complete"))

    adapter = Adapter()
    cache.fetch_cached(adapter, "NQUSB", "index_price", market="us", nasdaq_symbol="NQUSB")
    adapter.rows = [IndexClosePriceData(symbol="NQUSB", trade_date=date(2025, 1, day), close=100)
                    for day in (8, 10)]
    result = cache.fetch_cached(adapter, "NQUSB", "index_price", market="us", nasdaq_symbol="NQUSB")
    assert [row.trade_date.day for row in result.rows] == [8, 10]
