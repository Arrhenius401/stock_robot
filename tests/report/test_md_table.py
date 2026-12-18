from stock_robot.report.builder import _md_table


class TestMdTableDict:
    def test_filters_list_values(self):
        data = {"peers": ["000001", "600036"], "roe": 0.12}
        result = _md_table(data)
        assert "peers" not in result  # list 字段被过滤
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
