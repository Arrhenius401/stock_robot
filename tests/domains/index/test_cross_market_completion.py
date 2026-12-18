from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from stock_robot.analysis.mode import objective_results
from stock_robot.data.providers.akshare import AkShareAdapter
from stock_robot.data.schemas import (
    AnalysisTarget,
    CapitalFlowData,
    IndexAnalysisContext,
    IndexValuationData,
)
from stock_robot.domains.index.analysis.capital_flow import CapitalFlowAnalyzer
from stock_robot.domains.index.analysis.valuation import IndexValuationAnalyzer
from stock_robot.domains.index.build_single import (
    IndexReportBuilder,
    render_index_report_markdown,
)
from stock_robot.domains.index.valuation_data import (
    CURRENT_PE_BASIS,
    CURRENT_URL,
    StrategyValuationProvider,
)

ANCHOR = date(2026, 11, 18)


def test_current_snapshot(tmp_path, mocker):
    symbol, name = ('000922', '中证红利')
    provider = StrategyValuationProvider(cache_path=tmp_path / 'cache.db')
    request = mocker.patch.object(provider, '_get_json', return_value={'data': {'indexValuations': [
        {'indexName': name, 'tradeDate': '20261117', 'pe': 13.74, 'peg': 13.05, 'pb': 1.28, 'dp': 3.05},
    ]}})
    assert provider.fetch_current('801780', end=ANCHOR) is None
    request.assert_not_called()
    result = provider.fetch_current(symbol, end=ANCHOR)
    assert result is not None
    assert result.pe_snapshot == 13.74 and result.pb == 1.28 and result.dividend_yield == 3.05
    assert result.date == result.pe_snapshot_as_of == result.pb_as_of == date(2026, 11, 17)
    assert result.pe_ttm is result.pe_percentile is result.pb_percentile is None
    assert result.valuation_valid is False
    request.assert_called_once_with(CURRENT_URL)


def test_broad_index_refresh_reaches_cached_official_history(tmp_path, mocker):
    from stock_robot.domains.index.request_cache import IndexRequestCache

    mocker.patch("stock_robot.core.config.Config", return_value=mocker.Mock(config_dir=tmp_path))
    mocker.patch.object(StrategyValuationProvider, "_factsheet", return_value={})
    mocker.patch.object(StrategyValuationProvider, "_current_pb", return_value={})
    sample = datetime.now().astimezone().date() - timedelta(days=1)
    while sample.weekday() >= 5:
        sample -= timedelta(days=1)
    request = mocker.patch.object(StrategyValuationProvider, "_get_json", return_value={"data": [
        {"indexCode": "000905", "tradeDate": sample.isoformat(), "close": 100, "peg": 12},
    ]})
    cache = IndexRequestCache(tmp_path / "index.db")
    adapter = AkShareAdapter()
    args = (adapter, "000905", "index_valuation")
    first = cache.fetch_cached(*args)
    assert first.rows[0].pe_ttm == 12 and first.record
    assert cache.fetch_cached(*args).rows[0].pe_ttm == 12
    request.return_value["data"][0]["peg"] = 13
    refreshed = cache.fetch_cached(*args, refresh=True)
    assert refreshed.rows[0].pe_ttm == 13 and refreshed.record
    request.side_effect = TimeoutError
    failed = cache.fetch_cached(*args, refresh=True)
    assert failed.rows[0].pe_ttm == 13 and failed.record
    assert failed.record.cache_status == "stale"
    assert failed.record.collected_at == refreshed.record.collected_at
    assert request.call_count == 3


def test_current_snapshot_cache_does_not_replace_full_valuation(tmp_path, mocker):
    from stock_robot.domains.index.request_cache import IndexRequestCache

    snapshot = IndexValuationData(symbol="000905", date=ANCHOR, pe_snapshot=13.79, pb=1.28)
    full = snapshot.model_copy(update={"pe_ttm": 13.1, "pe_percentile": 68.7})
    mocker.patch.object(StrategyValuationProvider, "fetch_current", return_value=snapshot)
    mocker.patch.object(StrategyValuationProvider, "fetch", return_value=full)
    cache = IndexRequestCache(tmp_path / "index.db")
    adapter = AkShareAdapter()
    current = cache.fetch_cached(adapter, "000905", "index_valuation", current_only=True)
    complete = cache.fetch_cached(adapter, "000905", "index_valuation")
    assert current.rows[0].pe_ttm is None
    assert complete.rows[0].pe_ttm == 13.1 and complete.rows[0].pe_percentile == 68.7


@pytest.mark.parametrize(('previous', 'change'), [(45, 5), (50, 0), (None, None)])
def test_margin_common_days(mocker, previous, change):
    mocker.patch('akshare.stock_margin_sse', return_value=pd.DataFrame([
        {'信用交易日期': day, '融资余额': 6_000_000_000} for day in ('20261118', '20261117', '20261116')
    ]))

    def szse(*, date):
        if date == '20261118':
            raise ValueError('非交易日或尚未发布')
        return pd.DataFrame([{'融资余额': 50 if date == '20261117' else previous}])

    mocker.patch('akshare.stock_margin_szse', side_effect=szse)
    north = mocker.patch('akshare.stock_hsgt_north_net_flow_in_em', create=True)
    row, = AkShareAdapter().fetch('000300', data_type='index_capital_flow', as_of=ANCHOR)
    assert row.margin_date == '2026-11-17'
    assert row.margin_balance == 110
    assert row.margin_change == change
    north.assert_not_called()


def test_margin_rejects_mismatched_days(mocker):
    mocker.patch('akshare.stock_margin_sse', return_value=pd.DataFrame([
        {'信用交易日期': '20261117', '融资余额': 6_000_000_000},
    ]))
    mocker.patch('akshare.stock_margin_szse', return_value=pd.DataFrame([
        {'日期': '20261116', '融资余额': 50},
    ]))
    fallback = mocker.patch('akshare.stock_hsgt_fund_flow_summary_em')
    assert not AkShareAdapter().fetch('801780', data_type='index_capital_flow', index_style='sector', as_of=ANCHOR)
    fallback.assert_not_called()


def test_margin_backup_checks_two_exchange_sum_and_preserves_source(mocker):
    mocker.patch("akshare.stock_margin_sse", side_effect=TimeoutError)
    response = mocker.Mock()
    response.json.return_value = {"success": True, "result": {"data": [
        {"DIM_DATE": "2026-11-18", "H_RZYE": 6e9, "S_RZYE": 5e9, "RZYE": 11.7e9},
        {"DIM_DATE": "2026-11-17", "H_RZYE": 6e9, "S_RZYE": 5e9, "RZYE": 11e9, "TOTAL_RZYE": 11.7e9},
        {"DIM_DATE": "2026-11-16", "H_RZYE": 6e9, "S_RZYE": 4.5e9, "RZYE": 10.5e9},
    ]}}
    mocker.patch("stock_robot.data.providers.cn_margin.get", return_value=response)
    result = AkShareAdapter().fetch_result("000300", data_type="index_capital_flow", as_of=ANCHOR)
    row, = result.rows
    assert row.margin_date == "2026-11-17" and row.margin_balance == 110 and row.margin_change == 5
    assert result.record and result.record.source == "东方财富沪深融资融券历史汇总"


@pytest.mark.parametrize(('symbol', 'style'), [('000300', 'broad'), ('801780', 'sector')])
def test_margin_and_snapshot_remain_facts_in_default_report(symbol, style):
    day = datetime.now().astimezone().date() - timedelta(days=1)
    target = AnalysisTarget(target_type='index', symbol=symbol, name=symbol, market='a-shares', index_style=style)
    ctx = IndexAnalysisContext(target=target, capital_flow=CapitalFlowData(
        symbol=symbol, date=day, margin_date=day.isoformat(), margin_balance=22097.71, margin_change=0,
    ))
    if style == 'broad':
        ctx.valuation_data = IndexValuationData(symbol=symbol, date=day, pe_snapshot=13.74,
            pe_snapshot_basis=CURRENT_PE_BASIS, pb=1.28, dividend_yield=3.05, valuation_valid=False)
    results = objective_results([CapitalFlowAnalyzer().analyze(ctx), IndexValuationAnalyzer().analyze(ctx)])
    report = IndexReportBuilder().build(ctx, results)
    markdown = render_index_report_markdown(report)
    assert '22,097.71' in markdown and '0.00' in markdown and str(day) in markdown
    assert report.section_capital['metrics']['margin_change'] == 0
    if style == 'sector':
        assert not report.section_valuation['metrics']
    else:
        assert '13.74' in markdown and '3.05%' in markdown
        assert report.section_valuation['metrics'].get('pe_ttm') is None


def test_old_margin_date_only_provides_partial_background():
    day = datetime.now().astimezone().date() - timedelta(days=8)
    ctx = IndexAnalysisContext(
        target=AnalysisTarget(target_type='index', symbol='000300', name='沪深300', index_style='broad'),
        capital_flow=CapitalFlowData(symbol='000300', date=day, margin_date=str(day), margin_balance=110, margin_change=1),
    )
    result = CapitalFlowAnalyzer().analyze(ctx)
    assert result.status == 'partial'
    assert '仅作历史参考' in result.summary
