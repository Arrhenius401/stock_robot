"""腾讯 QQ 失败报告的跨层回归：行情故障不应抹掉真实财报和估值。"""

import json
from pathlib import Path

import pytest
import requests

from stock_robot.analysis.financial import FinancialAnalyzer
from stock_robot.analysis.industry import IndustryAnalyzer
from stock_robot.analysis.sentiment import SentimentAnalyzer
from stock_robot.analysis.technical import TechnicalAnalyzer
from stock_robot.analysis.valuation import ValuationAnalyzer
from stock_robot.core.config import Config
from stock_robot.core.pipeline import Pipeline
from stock_robot.core.registry import Registry
from stock_robot.core.symbols import normalize_symbol, resolve_name, symbol_market
from stock_robot.data.providers.akshare import AkShareAdapter
from stock_robot.interfaces.api.report_library import get_report_detail, list_reports
from stock_robot.report.formatter import ReportFormatter
from stock_robot.report.payload import build_stock_payload
from stock_robot.report.scoring import build_report

RESOURCES = Path(__file__).parent / "resources"


@pytest.mark.parametrize("cash_flow_failure", [False, True])
def test_real_financial_rows_survive_price_outage_through_saved_report(tmp_path, monkeypatch, cash_flow_failure):
    from stock_robot.data.providers.fx_rates import FxRate

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("stock_robot.data.providers.fx_rates.rate_on",
                        lambda c, target="CNY", *, day: FxRate(c, target, 1.0, (day,)))
    monkeypatch.setattr("stock_robot.data.providers.fx_rates.average_rate",
                        lambda c, s, e, target="CNY": FxRate(c, target, 1.0, (s, e)))
    monkeypatch.setattr("stock_robot.data.providers.akshare.financial_report_directory", lambda code: [])
    snapshot = json.loads((RESOURCES / "data/eastmoney-00700-valuation-snapshot.json").read_text(encoding="utf-8"))

    class Response:
        def __init__(self, data):
            self.data = data

        def raise_for_status(self):
            return None

        def json(self):
            return self.data

    def get(url, **kwargs):
        if url.startswith("https://datacenter.eastmoney.com/securities/api/data/"):
            statements = {"RPT_HKF10_FN_INCOME_PC": "income", "RPT_HKF10_FN_BALANCE_PC": "balance", "RPT_HKF10_FN_CASHFLOW_PC": "cash-flow"}
            report_name = kwargs["params"]["reportName"]
            if report_name == "RPT_HKF10_FN_MAININDICATOR":
                return Response({"success": True, "result": {"data": [], "count": 0, "pages": 1}})
            kind = statements.get(report_name)
            if kind is None:
                raise requests.ConnectionError("未配置该财报来源的离线样本")
            if cash_flow_failure and kind == "cash-flow":
                raise requests.Timeout("复现云端现金流量表超时")
            path = RESOURCES / "data" / f"eastmoney-00700-{kind}-report.json"
            rows = json.loads(path.read_text(encoding="utf-8"))
            return Response({"success": True, "result": {"data": rows, "count": len(rows), "pages": 1}})
        if url.startswith("https://push2.eastmoney.com/api/qt/stock/get"):
            assert kwargs["params"]["secid"] == "116.00700"
            return Response(snapshot)
        raise requests.ConnectionError("复现云端行情连接被上游断开")

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests.Session, "get", lambda _session, url, **kwargs: get(url, **kwargs))
    monkeypatch.setattr("stock_robot.data.providers.hk_news.fetch_news", lambda *_args, **_kwargs: None)
    registry = Registry()
    registry.register_data_source(AkShareAdapter())
    for analyzer in (FinancialAnalyzer(), TechnicalAnalyzer(), ValuationAnalyzer(), IndustryAnalyzer(), SentimentAnalyzer()):
        registry.register_analysis_module(analyzer)
    config = Config(tmp_path / ".stock_robot")
    config.set("llm.enabled", False)
    # 本用例验证评分保留，需显式启用额外分析；默认模式由模式专项测试覆盖。
    config.set("analysis.extra_enabled", True)
    symbol = normalize_symbol("hk00700")
    name = resolve_name(symbol)
    assert name == "腾讯控股"
    pipeline = Pipeline(registry, config=config, llm_enabled=False)
    results, commentary, context = pipeline.run(symbol, name, market=symbol_market(symbol))
    assert context.market == "hk"
    assert context.price_data is None
    assert context.financial_data is not None and len(context.financial_data) == 4
    assert any(item.get("status") == "excluded" for item in context.currency_conversion["financial"])
    latest = max(context.financial_data, key=lambda item: item.fiscal_quarter)
    assert latest.revenue == 396431000000
    assert latest.net_profit == 114115000000
    assert latest.gross_margin == pytest.approx(229698000000 / 401243000000)
    financial = next(result for result in results if result.dimension == "financial")
    assert financial.score is not None and not financial.risk_flags
    assert len(financial.metrics["operating_trends"]) <= 3
    assert latest.total_assets == 2159394000000
    assert latest.operating_cash_flow == (None if cash_flow_failure else 154061000000)
    if cash_flow_failure:
        assert context.collection_records["financial"].error_kind == "timeout"
        assert "现金流量表" in context.collection_records["financial"].error_message
    assert context.valuation_data is not None
    assert context.valuation_data.pe_ttm == 14.23
    assert context.valuation_data.pb == 2.9
    assert context.enriched_valuation is not None
    assert context.enriched_valuation.daily_points == []
    payload = build_stock_payload(symbol, name, results, commentary, context, no_llm=True)
    assert payload["market"] == "hk"
    assert payload["data_quality"]["has_analysis_data"] is True
    assert payload["data_quality"]["has_scored_data"] is True
    assert payload["commentary_status"] == "disabled"
    assert payload["score"]["final"] is not None
    assert payload["signal"] is None
    original = (RESOURCES / "report/qq-00700-unavailable-report.md").read_text(encoding="utf-8")
    assert "市场：A 股" in original and "2241期财报" in original
    markdown = build_report(symbol, name, results, commentary, context, no_llm=True)
    assert "计算值：同期间披露毛利÷营运收入" in financial.metrics["gross_margin_basis"]
    assert "其他营业收入" in financial.metrics["gross_margin_basis"]
    if cash_flow_failure:
        cached = pipeline.collect(symbol, name, market="hk", data_types=["financial"])
        assert cached.collection_records["financial"].cache_status == "cache"
        assert "现金流量表" in cached.collection_records["financial"].error_message
    root = tmp_path / "reports"
    saved = ReportFormatter.save(markdown, symbol, output_dir=root, category="stock", stock_payload=payload)
    assert saved.parent.parent.name == "00700.HK"
    summary, = list_reports(root)
    detail = get_report_detail(root, summary.id)
    assert detail.markdown == markdown
    saved_payload = detail.stock_payload
    assert saved_payload is not None and saved_payload["symbol"] == symbol
    assert saved_payload["market"] == "hk"
    assert saved_payload["dimensions"]["financial"]["metrics"]["revenue"] == 396431000000
    assert saved_payload["dimensions"]["financial"]["metrics"]["gross_margin_basis"] == latest.gross_margin_basis
