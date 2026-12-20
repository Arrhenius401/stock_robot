"""客观工具响应须绑定本次归档，单次模式不得修改共享管道。"""
from datetime import date, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient

from stock_robot.analysis.technical import TechnicalAnalyzer
from stock_robot.data.schemas import (
    AnalysisContext,
    AnalysisResult,
    IndexAnalysisContext,
    PriceData,
)
from stock_robot.domains.index.build_single import IndexReportBuilder
from stock_robot.domains.index.pipeline import IndexPipelineResult
from stock_robot.interfaces.api.app import create_app


class StockPipeline:
    _extra_analysis_enabled = True
    _llm_enabled = True

    def run(self, symbol, name, market="a-shares", **kwargs):
        assert self._extra_analysis_enabled is False and self._llm_enabled is False
        ctx = AnalysisContext(symbol=symbol, name=name, market=market, extra_analysis_enabled=False)
        ctx.price_data = [
            PriceData(symbol=symbol, trade_date=date(2026, 11, 30) + timedelta(days=offset),
                      open=10, high=16, low=9, close=11 + offset, volume=100)
            for offset in range(5)
        ]
        financial = AnalysisResult(dimension="financial", status="partial", summary="财报期间缺失", metrics={"revenue": 0})
        return [financial, TechnicalAnalyzer().analyze(ctx)], {}, ctx


class IndexPipeline:
    _extra_analysis_enabled = True
    _llm_enabled = True

    def run(self, targets, **kwargs):
        assert self._extra_analysis_enabled is False and self._llm_enabled is False
        return IndexPipelineResult(reports=[IndexReportBuilder().build(
            IndexAnalysisContext(target=target, extra_analysis_enabled=False), []) for target in targets])


def test_exact_objective_archive_and_tampered_snapshot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("stock_robot.core.symbols.resolve_name", lambda symbol: "测试标的")
    stock, index = StockPipeline(), IndexPipeline()
    client = TestClient(create_app(core=SimpleNamespace(pipeline=stock, index_pipeline=index, llm=None), push=False))
    for endpoint, symbol, kind, field in (("analyze", "600519", "stock", "stock_payload"), ("index", "000300", "index", "index_payload")):
        first = client.post(f"/api/v1/{endpoint}", json={"symbol": symbol, "report_format": "objective_json"})
        assert first.status_code == 200, first.text
        result = first.json()
        assert result["status"] == "ready" and result["complete"] and result["analysis_mode"] == "objective"
        assert result["report_type"] == kind and result["symbol"] == symbol
        assert "dimensions" not in result and "score" not in result and "commentary" not in result
        other = client.post(f"/api/v1/{endpoint}", json={"symbol": symbol, "report_format": "objective_json"}).json()
        assert result["report_id"] != other["report_id"]
        detail = client.get(f"/api/v1/reports/{result['report_id']}").json()
        assert detail[field]["objective_report"]["sections"] == result["sections"]
        if kind == "stock":
            # 五条行情足以计算五日均线，客观报告应保留该事实。
            stock_payload = detail[field]
            technical = stock_payload["dimensions"]["technical"]
            assert technical["metrics"]["ma_5"] == 13
            assert technical["metrics"]["ma_20"] is None
            assert technical["score"] is None
            assert stock_payload["score"]["final"] is None and stock_payload["signal"] is None
            assert ["5 日均线", "13.00"] in [
                row for section in result["sections"] for block in section["blocks"] for row in block.get("rows", [])
            ]
        assert client.get(f"/api/v1/reports/{result['report_id']}/objective").json()["sections"] == result["sections"]
        # 合法 JSON 中的内容结构损坏同样明确失效。
        import json

        snapshot = (tmp_path / "reports" / detail["report"]["path"]).with_suffix(".report.json")
        wrapper = json.loads(snapshot.read_text(encoding="utf-8"))
        wrapper["payload"]["objective_report"] = []
        snapshot.write_text(json.dumps(wrapper), encoding="utf-8")
        assert client.get(f"/api/v1/reports/{result['report_id']}/objective").status_code == 422
        # 归档损坏后失效，不能以同标的其他报告补位。
        path = tmp_path / "reports" / detail["report"]["path"]
        path.write_text("已被改写", encoding="utf-8")
        assert client.get(f"/api/v1/reports/{result['report_id']}").json()[field] is None
    assert stock._extra_analysis_enabled and stock._llm_enabled
    assert index._extra_analysis_enabled and index._llm_enabled
