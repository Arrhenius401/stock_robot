from report.builder import _md_table


class TestMdTableDict:
    def test_simple_dict(self):
        data = {"revenue": 100, "roe": 0.12}
        result = _md_table(data)
        lines = result.split("\n")
        assert len(lines) == 4  # header + sep + 2 data rows
        assert "指标" in lines[0]
        assert "数值" in lines[0]
        assert "营业收入" in result
        assert "100" in result
        assert "ROE" in result
        assert "12.00%" in result

    def test_with_none_value(self):
        data = {"ps_ttm": None}
        result = _md_table(data)
        assert "暂无数据" in result

    def test_filters_list_values(self):
        data = {"peers": ["000001", "600036"], "roe": 0.12}
        result = _md_table(data)
        assert "peers" not in result  # list 字段被过滤
        assert "ROE" in result
        assert "12.00%" in result

    def test_technical_metrics_are_display_rounded(self):
        result = _md_table({
            "ma_60": 443.2266666666667,
            "volume_ratio": 0.8621968458224063,
            "macd_dif": -5.305251657462463,
            "roe": 0.12,
        })
        assert "443.23" in result
        assert "0.86" in result
        assert "-5.305" in result
        assert "12.00%" in result
        for raw in ("443.2266666666667", "0.8621968458224063", "-5.305251657462463"):
            assert raw not in result


class TestMdTableListOfDicts:
    def test_list_of_dicts(self):
        data = [
            {"label": "财务健康", "score": "8.5", "weight": "30%"},
            {"label": "技术趋势", "score": "7.0", "weight": "20%"},
        ]
        result = _md_table(data)
        lines = result.split("\n")
        assert len(lines) == 4  # header + sep + 2 rows
        assert "label" in result
        assert "score" in result
        assert "weight" in result
        assert "财务健康" in result
        assert "8.5" in result

    def test_with_custom_headers(self):
        data = [
            {"维度": "财务", "得分": "8.0"},
            {"维度": "估值", "得分": "9.5"},
        ]
        result = _md_table(data)
        lines = result.split("\n")
        # 表头从 keys 生成
        assert "维度" in lines[0]
        assert "得分" in lines[0]
