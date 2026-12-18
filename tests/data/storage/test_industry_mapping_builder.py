"""行业映射表构建器单元测试"""

import pytest

from stock_robot.data.storage.industry_mapping_builder import (
    IndustryMappingError,
    fetch_taxonomy,
    publish_candidate,
    rebuild_all,
    update_symbol,
)

# 真实页面结构精简 fixture（一级无 parent，二级/三级带 parent span）
OVERVIEW_HTML = """
<div id="801010.SI" class="lg-industries-item">
  <div class="lg-industries-item-title-code"><div class="lg-industries-item-chinese-title">801010.SI</div></div>
  <div class="lg-sw-industries-item-title">
    <div class="lg-industries-item-number">农林牧渔(104)</div>
  </div>
</div>
<div id="801980.SI" class="lg-industries-item">
  <div class="lg-sw-industries-item-title">
    <div class="lg-industries-item-number">银行(42)</div>
  </div>
</div>
<div id="801015.SI" class="lg-industries-item">
  <div class="lg-sw-industries-item-title">
    <div class="lg-industries-item-number">种植业(20)<span class="parent-industry-name">[农林牧渔]</span></div>
  </div>
</div>
<div id="801016.SI" class="lg-industries-item">
  <div class="lg-sw-industries-item-title">
    <div class="lg-industries-item-number">渔业(6)<span class="parent-industry-name">[农林牧渔]</span></div>
  </div>
</div>
<div id="850111.SI" class="lg-industries-item">
  <div class="lg-sw-industries-item-title">
    <div class="lg-industries-item-number">种子(8)<span class="parent-industry-name">[种植业]</span></div>
  </div>
</div>
<div id="850121.SI" class="lg-industries-item">
  <div class="lg-sw-industries-item-title">
    <div class="lg-industries-item-number">海洋捕捞(3)<span class="parent-industry-name">[渔业]</span></div>
  </div>
</div>
"""


class TestFetchTaxonomy:
    @pytest.fixture(autouse=True)
    def relax_limits(self, mocker):
        """fixture 容器数低于生产阈值（400/100/300），放低校验门槛"""
        mocker.patch("stock_robot.data.storage.industry_mapping_builder.MIN_TAXONOMY_COUNT", 5)
        mocker.patch("stock_robot.data.storage.industry_mapping_builder.MIN_LEVEL2_COUNT", 2)
        mocker.patch("stock_robot.data.storage.industry_mapping_builder.MIN_LEVEL3_COUNT", 2)
        # 清空模块级缓存，避免 test_parse_tree 填充后被本类后续用例复用
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._TAXONOMY_CACHE", None)

    def test_parse_tree(self, mocker):
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._get_with_retry",
                     return_value=OVERVIEW_HTML)
        level2_map, level3_map = fetch_taxonomy()
        # 二级 → 一级
        assert level2_map == {"种植业": "农林牧渔", "渔业": "农林牧渔"}
        # 三级码 → (三级名, 二级名)
        assert level3_map["850111.SI"] == ("种子", "种植业")
        assert level3_map["850121.SI"] == ("海洋捕捞", "渔业")

# 真实表结构 fixture：列序 0序号 1代码 2简称 3纳入时间 4申万2级 5细分概念
# 6价格 7市盈率 8市盈率ttm 9市净率 10ROE 11股息率 12市值（亿元）
# th 含 JSON-LD 注入（真实格式，解析不依赖列名）
LEVEL2_MAP = {"种植业": "农林牧渔", "渔业": "农林牧渔", "银行": "银行"}
LEVEL3_MAP = {"850111.SI": ("种子", "种植业"), "850121.SI": ("海洋捕捞", "渔业")}
STOCK_A = {"symbol": "000998", "name": "隆平高科", "level2": "种植业",
           "pe_ttm": 88.5, "pb": 6.2, "market_cap": 310.4}
STOCK_B = {"symbol": "600097", "name": "开创国际", "level2": None,
           "pe_ttm": 25.6, "pb": 1.8, "market_cap": 46.2}


# 模拟现网旧表（2 只占位股），作为覆盖率分母
OLD_CSV = (
    "symbol,sw_level1,sw_level2,style_category\n"
    "000001,综合,,高端制造\n"
    "600036,综合,,高端制造\n"
)


class TestRebuildAll:
    def test_rebuild_writes_csv(self, mocker, tmp_path):
        old_csv = tmp_path / "industry_mapping.csv"
        old_csv.write_text(OLD_CSV, encoding="utf-8")
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._get_with_retry")
        mocker.patch("stock_robot.data.storage.industry_mapping_builder.fetch_taxonomy",
                     return_value=(LEVEL2_MAP, LEVEL3_MAP))
        mocker.patch("stock_robot.data.storage.industry_mapping_builder.fetch_constituents",
                     side_effect=[[STOCK_A], [STOCK_B]])
        # 行内 level2 缺失时用容器 parent 兜底
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._csv_path",
                     return_value=old_csv)
        mocker.patch("stock_robot.data.storage.industry_mapping_builder.time.sleep")

        mocker.patch("stock_robot.data.storage.industry_mapping_builder._candidate_path",
                     return_value=tmp_path / "industry_mapping.candidate.csv")
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._checkpoint_path",
                     return_value=tmp_path / "industry_mapping.candidate.state.json")
        result = rebuild_all(delay=0.0)
        assert result["stock_count"] == 2
        assert result["failed_industries"] == []
        assert result["coverage_pct"] == 100.0
        record = result["refresh_record"]
        assert (record.source, record.result_state, record.published) == ("乐咕申万", "partial", False)
        assert record.attempted_at.utcoffset() is not None

        import csv as _csv
        assert old_csv.read_text(encoding="utf-8") == OLD_CSV
        with open(tmp_path / "industry_mapping.candidate.csv", encoding="utf-8") as f:
            rows = list(_csv.DictReader(f))
        assert len(rows) == 2
        by_symbol = {r["symbol"]: r for r in rows}
        assert by_symbol["000998"]["sw_level1"] == "农林牧渔"
        assert by_symbol["000998"]["sw_level2"] == "种植业"
        assert by_symbol["000998"]["style_category"] == "必选消费"
        # level2 缺失 → 容器 parent（渔业）兜底
        assert by_symbol["600097"]["sw_level1"] == "农林牧渔"
        assert by_symbol["600097"]["sw_level2"] == "渔业"
        assert result["valid_classification_rate"] == 100.0

    def test_publish_preserves_hk_placeholders(self, mocker, tmp_path):
        current = tmp_path / "industry_mapping.csv"
        candidate = tmp_path / "industry_mapping.candidate.csv"
        state = tmp_path / "industry_mapping.candidate.state.json"
        valid = (
            "symbol,sw_level1,sw_level2,style_category,mapping_status\n"
            "000998,农林牧渔,种植业,必选消费,verified\n"
            "600097,农林牧渔,渔业,必选消费,verified\n"
        )
        current.write_text(valid + "00700.HK,,,,missing\n", encoding="utf-8")
        candidate.write_text(valid, encoding="utf-8")
        state.write_text(
            '{"version": 1, "completed": ["850111.SI", "850121.SI"], "failed": [], '
            '"expected_codes": ["850111.SI", "850121.SI"], '
            '"level2_map": {"种植业": "农林牧渔", "渔业": "农林牧渔"}}',
            encoding="utf-8",
        )
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._csv_path", return_value=current)
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._candidate_path", return_value=candidate)
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._checkpoint_path", return_value=state)

        result = publish_candidate()

        rows = _read_csv(current)
        assert list(rows) == ["000998", "600097", "00700.HK"]
        assert rows["00700.HK"]["mapping_status"] == "missing"
        assert rows["00700.HK"]["sw_level1"] == ""
        assert result["stock_count"] == 2
        record = result["refresh_record"]
        assert (record.source, record.result_state, record.published) == ("乐咕申万", "complete", True)

    def test_publish_rejects_unresolved_failed_industries(self, mocker, tmp_path):
        current = tmp_path / "industry_mapping.csv"
        candidate = tmp_path / "industry_mapping.candidate.csv"
        state = tmp_path / "industry_mapping.candidate.state.json"
        current.write_text(OLD_CSV, encoding="utf-8")
        candidate.write_text(
            "symbol,sw_level1,sw_level2,style_category\n"
            "000998,农林牧渔,种植业,必选消费\n"
            "600097,农林牧渔,渔业,必选消费\n",
            encoding="utf-8",
        )
        state.write_text(
            '{"version": 1, "completed": ["850111.SI", "850121.SI"], '
            '"failed": ["850121.SI"], "expected_codes": ["850111.SI", "850121.SI"], '
            '"level2_map": {"种植业": "农林牧渔", "渔业": "农林牧渔"}}',
            encoding="utf-8",
        )
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._csv_path", return_value=current)
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._candidate_path", return_value=candidate)
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._checkpoint_path", return_value=state)
        with pytest.raises(IndustryMappingError, match="失败行业"):
            publish_candidate()

    def test_publish_rejects_invalid_hierarchy(self, mocker, tmp_path):
        current = tmp_path / "industry_mapping.csv"
        candidate = tmp_path / "industry_mapping.candidate.csv"
        state = tmp_path / "industry_mapping.candidate.state.json"
        current.write_text("symbol,sw_level1,sw_level2,style_category\n000998,农林牧渔,种植业,必选消费\n",
                           encoding="utf-8")
        candidate.write_text("symbol,sw_level1,sw_level2,style_category\n000998,错误行业,种植业,必选消费\n",
                             encoding="utf-8")
        state.write_text(
            '{"version": 1, "completed": ["850111.SI"], "failed": [], '
            '"expected_codes": ["850111.SI"], "level2_map": {"种植业": "农林牧渔"}}',
            encoding="utf-8",
        )
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._csv_path", return_value=current)
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._candidate_path", return_value=candidate)
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._checkpoint_path", return_value=state)
        with pytest.raises(IndustryMappingError, match="非法行业层级"):
            publish_candidate()

    def test_publish_rejects_incomplete_checkpoint(self, mocker, tmp_path):
        current = tmp_path / "industry_mapping.csv"
        candidate = tmp_path / "industry_mapping.candidate.csv"
        state = tmp_path / "industry_mapping.candidate.state.json"
        current.write_text("symbol,sw_level1,sw_level2,style_category\n000998,农林牧渔,种植业,必选消费\n",
                           encoding="utf-8")
        candidate.write_text("symbol,sw_level1,sw_level2,style_category\n000998,农林牧渔,种植业,必选消费\n",
                             encoding="utf-8")
        state.write_text(
            '{"version": 1, "completed": ["850111.SI"], "failed": [], '
            '"expected_codes": ["850111.SI", "850121.SI"], '
            '"level2_map": {"种植业": "农林牧渔"}}', encoding="utf-8")
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._csv_path", return_value=current)
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._candidate_path", return_value=candidate)
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._checkpoint_path", return_value=state)
        with pytest.raises(IndustryMappingError, match="尚未完成"):
            publish_candidate()

    def test_publish_rejects_low_coverage_candidate(self, mocker, tmp_path):
        current = tmp_path / "industry_mapping.csv"
        candidate = tmp_path / "industry_mapping.candidate.csv"
        state = tmp_path / "industry_mapping.candidate.state.json"
        current.write_text(OLD_CSV, encoding="utf-8")
        candidate.write_text("symbol,sw_level1,sw_level2,style_category\n000998,农林牧渔,种植业,必选消费\n",
                             encoding="utf-8")
        state.write_text(
            '{"version": 1, "completed": ["850111.SI"], "failed": [], '
            '"expected_codes": ["850111.SI"], "level2_map": {"种植业": "农林牧渔"}}',
            encoding="utf-8",
        )
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._csv_path", return_value=current)
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._candidate_path", return_value=candidate)
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._checkpoint_path", return_value=state)
        with pytest.raises(IndustryMappingError, match="覆盖率"):
            publish_candidate()

def _read_csv(path):
    import csv as _csv
    with open(path, encoding="utf-8") as f:
        return {row["symbol"]: row for row in _csv.DictReader(f)}


# 真实个股页行业区块结构（I/II/III 前缀标记层级）
STOCK_PAGE_HTML = """
<div class="lg-stock-info-basic-title clearfix">
  <span class="industry">
    <a class="industry-name" href="/stockdata/sw-industry-2021?industryCode=801010.SI" >I农林牧渔</a>
    <i class="fa fa-angle-right arrow" aria-hidden="true"></i>
    <a class="industry-name" href="/stockdata/sw-industry-2021?industryCode=801015.SI" >II渔业</a>
    <i class="fa fa-angle-right arrow" aria-hidden="true"></i>
    <a class="industry-name" href="/stockdata/sw-industry-2021?industryCode=850121.SI" >III海洋捕捞</a>
  </span>
</div>
"""


class TestUpdateSymbol:
    def test_rejects_invalid_industry_hierarchy_without_writing(self, mocker, tmp_path):
        csv_path = tmp_path / "industry_mapping.csv"
        original = "symbol,sw_level1,sw_level2,style_category\n600097,综合,,高端制造\n"
        csv_path.write_text(original, encoding="utf-8")
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._get_with_retry",
                     return_value=STOCK_PAGE_HTML)
        mocker.patch("stock_robot.data.storage.industry_mapping_builder.fetch_taxonomy",
                     return_value=({"渔业": "银行"}, {}))
        mocker.patch("stock_robot.data.storage.industry_mapping_builder._csv_path", return_value=csv_path)

        with pytest.raises(IndustryMappingError, match="行业层级无效"):
            update_symbol("600097")

        assert csv_path.read_text(encoding="utf-8") == original
