"""美国 CPI-U 月度同比及时间口径。"""
from calendar import monthrange
from datetime import date

from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.providers.hk_eastmoney import finite_number

_SERIES = "CUUR0000SA0"
_URL = f"https://api.bls.gov/publicAPI/v2/timeseries/data/{_SERIES}"
CPI_MAX_AGE_DAYS = 90


def cpi_freshness_day(month: date, release: date | None) -> date:
    """已知发布日期时使用发布日期，否则按观察月末保守判断。"""
    return release or month.replace(day=monthrange(month.year, month.month)[1])


def fetch_cpi_yoy(as_of: date) -> tuple[date, float] | None:
    # 校验美国 CPI 返回的序列，再从可用的观察期计算同比。
    response = collection_get(_URL, timeout=(3, 5))
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("status") != "REQUEST_SUCCEEDED":
        raise ValueError("BLS 月度 CPI 查询失败")
    series = payload["Results"]["series"]
    if (not isinstance(series, list) or len(series) != 1
            or not isinstance(series[0], dict) or series[0].get("seriesID") != _SERIES):
        raise ValueError("BLS CPI 序列不匹配")
    rows = series[0].get("data")
    if not isinstance(rows, list):
        raise TypeError("BLS CPI 缺少月度数据")
    observations: dict[date, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        period = row.get("period")
        if not isinstance(period, str) or not period.startswith("M"):
            continue
        try:
            month = date(int(row["year"]), int(period[1:]), 1)
        except (KeyError, TypeError, ValueError):
            continue
        value = finite_number(row.get("value"))
        if value is not None and value > 0 and month < as_of.replace(day=1):
            if month in observations and observations[month] != value:
                raise ValueError("BLS CPI 存在重复月份冲突")
            observations[month] = value
    for month in sorted(observations, reverse=True):
        base = observations.get(month.replace(year=month.year - 1))
        if base is not None:
            return month, round((observations[month] / base - 1) * 100, 1)
    return None
