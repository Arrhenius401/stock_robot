from datetime import UTC, date, datetime, timedelta

from stock_robot.data.base import CollectionResult
from stock_robot.data.collection_state import make_record
from stock_robot.data.schemas import IndexClosePriceData, IndexPriceData
from stock_robot.domains.index.request_cache import IndexRequestCache


def test_refresh_bypasses_cache_and_keeps_success_on_failure(tmp_path, mocker):
    mocker.patch("stock_robot.domains.index.request_cache.market_now", return_value=datetime(2026, 10, 29, 10, tzinfo=UTC))
    cache = IndexRequestCache(tmp_path / 'index.db')
    row = IndexPriceData(symbol='000300', trade_date=date(2026, 10, 29), open=10, high=11, low=9, close=10, volume=100)
    class Adapter:
        calls = 0
        def fetch_result(self, *_args, **_kwargs):
            self.calls += 1
            return CollectionResult([row.model_copy(update={"trade_date": row.trade_date - timedelta(days=i)})
                                     for i in range(60)]) if self.calls == 1 else CollectionResult([])
    adapter = Adapter()
    assert cache.fetch_cached(adapter, '000300', 'index_price', index_style='broad').rows
    assert cache.fetch_cached(adapter, '000300', 'index_price', index_style='broad').rows
    assert adapter.calls == 1
    refreshed = cache.fetch_cached(adapter, '000300', 'index_price', index_style='broad', refresh=True)
    assert adapter.calls == 2
    assert refreshed.record is not None
    assert refreshed.rows and refreshed.record.cache_status == 'stale'


def test_delayed_or_truncated_prices_preserve_success_and_collect_diagnostics(tmp_path):
    end = datetime.now().astimezone().date() - timedelta(days=1)
    rows = [IndexPriceData(symbol="000300", trade_date=end - timedelta(days=i),
                           open=10, high=11, low=9, close=10, volume=100) for i in range(100)]
    cache = IndexRequestCache(tmp_path / "index.db")

    class Adapter:
        result = CollectionResult(rows)

        def fetch_result(self, *_args, **_kwargs):
            return self.result

    adapter = Adapter()
    first = cache.fetch_cached(adapter, "000300", "index_price", index_style="broad")
    for partial in (rows[22:], rows[:2], [row.model_copy(update={"symbol": "000905"}) for row in rows]):
        adapter.result = CollectionResult(partial)
        ref = cache.fetch_cached(adapter, "000300", "index_price", refresh=True, index_style="broad")
        assert ref.record and ref.record.cache_status == "stale" and ref.record.error_message
        assert first.record and ref.record.collected_at == first.record.collected_at
        assert ref.rows == rows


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


def test_global_history_cache_preserves_the_long_series_on_source_fallback(tmp_path, mocker):
    mocker.patch("stock_robot.domains.index.request_cache.market_now", return_value=datetime(2026, 12, 3, 12, tzinfo=UTC))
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


def test_stoxx_short_fallback_keeps_verified_compiler_history_and_original_cutoff(tmp_path, mocker):
    from stock_robot.data.processing.global_index import STOXX_PRICE_SOURCE
    mocker.patch("stock_robot.domains.index.request_cache.market_now", return_value=datetime(2026, 12, 3, 20, tzinfo=UTC))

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


def test_nasdaq_delayed_response_preserves_newer_close(tmp_path, mocker):
    mocker.patch("stock_robot.domains.index.request_cache.market_now", return_value=datetime(2026, 12, 4, 1, tzinfo=UTC))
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
