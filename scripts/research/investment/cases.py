"""对照原报和冻结库。金额按人民币元录入，来源和页码见docs/research/01-研究方法与数据可靠性.md。"""

from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from effects import BASE, OUT, classify, read

from stock_robot.data.storage.financial_history import FinancialHistory


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    history = FinancialHistory(
        Path("tmp/historical-financial-research/accepted.sqlite")
    )
    fields = ["revenue", "adjusted", "cashflow", "assets"]
    # 同期比较用当时已经披露的调整后口径，不回填更晚发布的更正。
    rows = [
        (
            "002450",
            "2016-03-31",
            "2017-04-14",
            "1203297522",
            ["2035295542.97", "412445014.74", "231957955.92"],
        ),
        (
            "002450",
            "2016-12-31",
            "2018-04-20",
            "1204669462",
            ["9232749388.88", "1880994618.02", "-47582840.78"],
        ),
        (
            "002450",
            "2017-03-31",
            "2018-04-20",
            "1204669444",
            ["2700241153.00", "538355720.50", "1141384861.88"],
        ),
        (
            "002450",
            "2017-12-31",
            "2018-04-20",
            "1204669462",
            ["11789073516.69", "2404535931.88", "3661761690.57"],
        ),
        (
            "002450",
            "2018-03-31",
            "2018-04-20",
            "1204669444",
            ["3550359888.69", "705910020.62", "300428948.22", "35677602885.81"],
        ),
        (
            "300122",
            "2023-09-30",
            "2023-10-27",
            "1218167762",
            ["39271716845.21", "6380228467.50", "2585833501.00", "49272167156.80"],
        ),
    ]
    results = []
    for code, period, day, doc, values in rows:
        v = next(v for v in history.reports(code) if str(v.period) == period)
        asof = "2018-05-31" if code == "002450" else "2023-11-30"
        assert day < asof and str(v.notice) < asof
        for field, val in zip(fields[: len(values)], values, strict=True):
            results.append(
                {
                    "code": code,
                    "asof": asof,
                    "period": period,
                    "field": field,
                    "original": Decimal(val),
                    "frozen": v.values[field],
                    "updated": v.updated,
                    "equal": v.values[field] == Decimal(val),
                    "source": f"https://static.cninfo.com.cn/finalpage/{day}/{doc}.PDF",
                }
            )
    t: Any = pd.DataFrame(results)
    assert t.loc[~t.equal, "field"].tolist() == ["revenue", "cashflow"] * 2
    t.to_csv(OUT / "filings.csv", index=False)
    x = read(BASE / "outcomes.csv")
    r = x[x.code.eq("002450") & x.day.eq("2018-05-31")].iloc[0]
    a = x[x.day.eq(r.day) & x.industry.eq(r.industry)].loc[:, :"div3"].copy()
    b = t[t.code == "002450"]
    # 更正公告 2021-018 第 6、7 页列示的更正后收入，与冻结库精确到分一致。
    for year, val in [(2016, "2869357185.62"), (2017, "2559802019.33")]:
        assert b[
            (b.period == f"{year}-12-31") & (b.field == "revenue")
        ].frozen.item() == Decimal(val)
    for field, cols in [
        ("revenue", ["s0", "s1"]),
        ("cashflow", ["c0"]),
        ("adjusted", ["p0", "p1"]),
    ]:
        for version in ["frozen", "original"]:
            v = b[b.field == field][version].tolist()
            for i, col in enumerate(cols):
                value = float(v[4 - 2 * i] + v[3 - 2 * i] - v[2 - 2 * i])
                if version == "frozen":
                    assert np.isclose(r[col], value, atol=1e-5, rtol=0)
                else:
                    a.loc[r.name, col] = value
    new = classify(a).loc[r.name]
    assert not r.any_core and new.growth and new.hits == 1
    assert not new.test2 and not new.test4 and r.trade4 == "缺行情"
    for row in [r, new]:
        print(row.primary, 100 * (row.s0 / row.s1 - 1), row.c0, row.ref4_8)
    print(r.cagr2)
