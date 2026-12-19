"""东方财富按交易所披露的沪深融资余额。"""
from datetime import date
from math import isclose

from stock_robot.core.numbers import parse_cn_number
from stock_robot.data.collection_runtime import get

SOURCE = "东方财富沪深融资融券历史汇总"
URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"


def balance_history(start: date, end: date) -> list[tuple[date, float]]:
    # 按目标区间解析融资余额响应，保留实际披露日期以便后续对齐两市记录。
    response = get(URL, params={
        "reportName": "RPTA_RZRQ_LSDB", "columns": "DIM_DATE,H_RZYE,S_RZYE,RZYE",
        "pageNumber": 1, "pageSize": 12, "sortColumns": "DIM_DATE", "sortTypes": -1,
        "source": "WEB", "client": "WEB", "filter": f"(DIM_DATE>='{start}')(DIM_DATE<='{end}')",
    }, timeout=(4, 7))
    response.raise_for_status()
    payload = response.json()
    result = payload.get("result") if isinstance(payload, dict) and payload.get("success") is True else None
    rows = result.get("data") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        raise TypeError("东财沪深融资余额未返回有效报表")
    days: dict[date, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            day = date.fromisoformat(str(row["DIM_DATE"])[:10])
        except (KeyError, ValueError):
            continue
        if not start <= day <= end or day.weekday() >= 5:
            continue
        sh, sz, total = map(parse_cn_number, (row.get("H_RZYE"), row.get("S_RZYE"), row.get("RZYE")))
        if (sh is None or sz is None or total is None or min(sh, sz) <= 0
                or not isclose(sh + sz, total, rel_tol=0, abs_tol=1)):
            continue
        if days.setdefault(day, total / 1e8) != total / 1e8:
            raise ValueError("东财沪深融资余额同日记录冲突")
    return sorted(days.items(), reverse=True)[:2]
