"""指数宏观面分析测试"""
from datetime import datetime

from stock_robot.data.schemas import (
    AnalysisTarget,
    IndexAnalysisContext,
    MacroContext,
)
from stock_robot.domains.index.analysis.macro import MacroAnalyzer


class TestMacroAnalyzer:
    def test_analyze_sector_na(self):
        target = AnalysisTarget(
            target_type="index", symbol="801080",
            name="电子", market="a-shares", index_style="sector"
        )
        ctx = IndexAnalysisContext(target=target)
        ctx.macro = MacroContext(symbol="801080", fetch_date=datetime.now().astimezone().astimezone().date())
        result = MacroAnalyzer().analyze(ctx)
        assert result.metrics["tag"] == "na"


def test_overseas_macro_is_not_adapted():
    from stock_robot.data.schemas import AnalysisTarget, IndexAnalysisContext
    from stock_robot.domains.index.analysis.macro import MacroAnalyzer
    target = AnalysisTarget(target_type="index", symbol="DAX", name="DAX", market="a-shares", index_style="overseas")
    result = MacroAnalyzer().analyze(IndexAnalysisContext(target=target))
    assert result.status == "unavailable"
    assert "尚未适配" in result.summary


def test_bls_fallback_uses_latest_month_with_same_month_base(mocker):
    from datetime import date

    from stock_robot.data.providers.us_cpi import fetch_cpi_yoy

    observations = [("2026", "M10", "337.511"), ("2025", "M10", "-"),
                    ("2026", "M09", "336.940"), ("2025", "M09", "324.800")]
    request = mocker.patch("stock_robot.data.providers.us_cpi.collection_get")
    request.return_value.json.return_value = {
        "status": "REQUEST_SUCCEEDED",
        "Results": {"series": [{"seriesID": "CUUR0000SA0", "data": [
            {"year": year, "period": period, "value": value} for year, period, value in observations
        ]}]},
    }
    assert fetch_cpi_yoy(date(2026, 12, 1)) == (date(2026, 9, 1), 3.7)


def test_us_cpi_uses_release_date_for_freshness():
    from datetime import timedelta

    today = datetime.now().astimezone().date()
    month = (today - timedelta(days=95)).replace(day=1)
    release = today - timedelta(days=65)
    target = AnalysisTarget(target_type="index", symbol="SPX", name="标普500", market="us", index_style="overseas")
    macro = MacroContext(symbol="SPX", fetch_date=today, us_cpi_yoy=3.7, indicator_dates={
        "us_cpi_yoy": month.isoformat(), "us_cpi_yoy_release": release.isoformat(),
    })
    result = MacroAnalyzer().analyze(IndexAnalysisContext(target=target, macro=macro))
    assert result.metrics["us_cpi_yoy"] == 3.7
    assert result.metrics["indicator_dates"]["us_cpi_yoy"] == month.isoformat()
