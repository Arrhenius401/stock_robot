"""pipeline_tools 单元测试"""
import pytest

from stock_robot.ai.agent.pipeline_tools import (
    AnalyzeIndexTool,
    AnalyzeStockTool,
    GetSnapshotTool,
    ScreenStocksTool,
)


class TestAnalyzeStockTool:
    @pytest.mark.asyncio
    async def test_execute_returns_error_when_pipeline_fails(self, mocker):
        mock_pipeline = mocker.Mock()
        mock_pipeline.run.side_effect = Exception("数据源不可用")

        tool = AnalyzeStockTool(pipeline=mock_pipeline)
        result = await tool.execute(symbol="000001")

        assert result.status == "error"
        assert "数据源不可用" in (result.error or "")
        assert (result.metadata or {}).get("source") == "pipeline"

    @pytest.mark.asyncio
    async def test_execute_calls_pipeline_with_correct_target(self, mocker):
        mock_pipeline = mocker.Mock()
        mock_report = mocker.Mock()
        mock_report.code = "000001"
        mock_report.name = "平安银行"
        mock_report.overview = {}
        mock_report.comments = []
        mock_report.dimensions = {}
        mock_pipeline.run.return_value = mocker.Mock(
            reports=[mock_report],
            errors=[],
        )

        tool = AnalyzeStockTool(pipeline=mock_pipeline)
        result = await tool.execute(symbol="000001")

        assert result.status == "success"
        mock_pipeline.run.assert_called_once()

    @pytest.mark.asyncio
    async def test_execute_normalizes_hk_symbol_and_sets_hk_market(self, mocker):
        mock_pipeline = mocker.Mock()
        mock_report = mocker.Mock()
        mock_report.code = "00700.HK"
        mock_report.name = "腾讯控股"
        mock_report.overview = {}
        mock_report.comments = []
        mock_report.dimensions = {}
        mock_pipeline.run.return_value = mocker.Mock(reports=[mock_report], errors=[])

        result = await AnalyzeStockTool(pipeline=mock_pipeline).execute(symbol="hk00700")

        assert result.status == "success"
        target = mock_pipeline.run.call_args.kwargs["targets"][0]
        assert target.symbol == "00700.HK"
        assert target.market == "hk"
        assert result.metadata == {"source": "pipeline", "symbol": "00700.HK"}

    @pytest.mark.asyncio
    async def test_execute_returns_error_when_pipeline_not_injected(self):
        tool = AnalyzeStockTool()
        result = await tool.execute(symbol="000001")
        assert result.status == "error"
        assert "未注入" in (result.error or "")


class TestAnalyzeIndexTool:
    @pytest.mark.asyncio
    async def test_execute_returns_error_when_pipeline_fails(self, mocker):
        mock_pipeline = mocker.Mock()
        mock_pipeline.run.side_effect = Exception("IndexPipeline 执行失败")

        tool = AnalyzeIndexTool(index_pipeline=mock_pipeline)
        result = await tool.execute(symbol="000300")

        assert result.status == "error"
        assert "IndexPipeline 执行失败" in (result.error or "")

    @pytest.mark.asyncio
    async def test_execute_returns_analysis_report(self, mocker):
        mock_pipeline = mocker.Mock()
        mock_report = mocker.Mock()
        mock_report.code = "000300"
        mock_report.name = "沪深300"
        mock_report.overview = {"pe_ttm": 12.5}
        mock_report.composite_comment = "谨慎看多"
        mock_report.position_coeff = 0.7
        mock_report.model_dump.return_value = {"code":"000300", "name":"沪深300", "overview":{"pe_ttm":12.5}}
        mocker.patch("stock_robot.domains.index.archives.save_index_report")
        mock_pipeline.run.return_value = mocker.Mock(
            reports=[mock_report],
            errors=[],
        )

        tool = AnalyzeIndexTool(index_pipeline=mock_pipeline)
        result = await tool.execute(symbol="000300")

        assert result.status == "success"
        assert result.data["code"] == "000300"
        assert result.data["name"] == "沪深300"
        assert result.data["overview"] == {"pe_ttm": 12.5}

    @pytest.mark.asyncio
    async def test_execute_returns_error_when_no_reports(self, mocker):
        mock_pipeline = mocker.Mock()
        mock_pipeline.run.return_value = mocker.Mock(
            reports=[],
            errors=[],
        )

        tool = AnalyzeIndexTool(index_pipeline=mock_pipeline)
        result = await tool.execute(symbol="000300")

        assert result.status == "error"


class TestGetSnapshotTool:
    @pytest.mark.asyncio
    async def test_execute_returns_valuation_snapshot(self, mocker):
        mock_pipeline = mocker.Mock()
        mock_pipeline.get_snapshot.return_value = {
            "symbol": "000300",
            "pe_ttm": 12.5,
            "pe_percentile": 0.35,
            "valuation_valid": True,
        }

        tool = GetSnapshotTool(index_pipeline=mock_pipeline)
        result = await tool.execute(symbol="000300")

        assert result.status == "success"
        assert result.data["pe_ttm"] == 12.5
        assert result.data["pe_percentile"] == 0.35

    @pytest.mark.asyncio
    async def test_execute_returns_error_when_snapshot_is_none(self, mocker):
        mock_pipeline = mocker.Mock()
        mock_pipeline.get_snapshot.return_value = None

        tool = GetSnapshotTool(index_pipeline=mock_pipeline)
        result = await tool.execute(symbol="999999")

        assert result.status == "error"
        assert "快照" in (result.error or "") or "不支持" in (result.error or "")

    @pytest.mark.asyncio
    async def test_execute_returns_error_when_pipeline_fails(self, mocker):
        mock_pipeline = mocker.Mock()
        mock_pipeline.get_snapshot.side_effect = Exception("估值数据源不可用")

        tool = GetSnapshotTool(index_pipeline=mock_pipeline)
        result = await tool.execute(symbol="000300")

        assert result.status == "error"
        assert "估值数据源不可用" in (result.error or "")


class TestScreenStocksTool:
    @pytest.mark.asyncio
    async def test_matches_both_industry_levels_in_catalog_order(self, tmp_path, mocker):
        path = tmp_path / "industries.csv"
        path.write_text(
            "symbol,sw_level1,sw_level2,style_category\n"
            "000002,半导体设备,半导体,制造\n"
            "000001,电子,半导体材料,科技\n"
            "000003,银行,,金融\n",
            encoding="utf-8",
        )
        mocker.patch("stock_robot.data.processing.industry_classifier.industry_mapping_path", return_value=path)

        result = await ScreenStocksTool().execute(industry=" 半导体 ")

        assert result.status == "success"
        assert result.data == {
            "stocks": [
                {"symbol": "000002", "sw_level1": "半导体设备", "sw_level2": "半导体", "style_category": "制造"},
                {"symbol": "000001", "sw_level1": "电子", "sw_level2": "半导体材料", "style_category": "科技"},
            ],
            "industry": "半导体",
            "count": 2,
        }
        assert (await ScreenStocksTool().execute(industry="家电")).status == "error"

    @pytest.mark.asyncio
    async def test_execute_returns_error_for_empty_industry(self):
        tool = ScreenStocksTool()
        result = await tool.execute(industry="")
        assert result.status == "error"
        assert "行业" in (result.error or "")

@pytest.mark.asyncio
async def test_index_agent_preserves_hk_identity_and_rejects_unknown(mocker):
    from stock_robot.ai.agent.pipeline_tools import AnalyzeIndexTool
    from stock_robot.data.storage.index_mapping import IndexMappingEntry
    pipeline = mocker.Mock()
    pipeline.run.return_value = mocker.Mock(reports=[], errors=[])
    entry = IndexMappingEntry(symbol="HSI:10068.00", name="恒指总收益", index_style="overseas", market="hk", provider="hsi", price_symbol="10068.00", return_type="gross_total_return")
    lookup = mocker.patch("stock_robot.data.storage.index_mapping.IndexMapping.resolve", return_value=entry)
    await AnalyzeIndexTool(pipeline).execute(symbol="HSI:10068.00")
    target = pipeline.run.call_args.kwargs["targets"][0]
    assert (target.market, target.symbol, target.official_index_code, target.return_type) == ("hk", "HSI:10068.00", "10068.00", "gross_total_return")
    lookup.return_value = None
    pipeline.reset_mock()
    result = await AnalyzeIndexTool(pipeline).execute(symbol="UNKNOWN")
    assert result.status == "error"
    pipeline.run.assert_not_called()
