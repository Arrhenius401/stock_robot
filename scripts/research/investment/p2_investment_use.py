"""P2-C。大华、海康同一去重起点的年报核对。只解释资金用途，不重新估计参数。"""

import argparse
import io
import json
import re
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path
from typing import Any

import pandas as pd
from pypdf import PdfReader

from stock_robot.data.storage.financial_history import FinancialHistory
from stock_robot.domains.stock.archive.source_archive import (
    collect_documents,
    read_archived_pdf,
)

BASE = Path("tmp/research/investment")
DEST = BASE / "p2_investment_use"
ARCHIVE = DEST / "archive"
HISTORY = Path("tmp/historical-financial-research/accepted.sqlite")
DAY = "2021-09-30"
# 按 PDF 从 1 起算，依次为主要指标、研发、合并现金流、未分配利润、回购、现金流补充资料。
PINS = {
    ("002236", 2022): (
        "2023-04-28/1216656919",
        "322f46945ffa80470cf5bf5a617283f0f2de757b4bbd0e7e582704eb1725c190",
        (11, 71, 138, 201, 207, 208),
    ),
    ("002236", 2023): (
        "2024-04-16/1219624275",
        "39a6937a01c857e32c455830ec2947e6f851bb67d30292cd53bff030fc0c09ba",
        (12, 79, 148, 213, 220, 221),
    ),
    ("002236", 2024): (
        "2025-03-29/1222950079",
        "493c32cc390bf5b5ddbdfc1105347a58d840b90518b94c83fad91b760f065f2d",
        (12, 86, 151, 215, 222, 223),
    ),
    ("002236", 2025): (
        "2026-04-18/1225122378",
        "5542bde681d9562640d00def533b101bd0aefd19b81a63fa973c30f2ed98398c",
        (12, 88, 155, 219, 225, 226),
    ),
    ("002415", 2022): (
        "2023-04-15/1216417187",
        "8ba8401a64c8229d5a434e6031875b4486f69b5850c65e3f2d0fd83ffe7a67ab",
        (10, 80, 152, 218, 225, 226),
    ),
    ("002415", 2023): (
        "2024-04-20/1219703072",
        "258cd87781e0ea36f2e4e73521d8e6c4ab740612969102d2c31a6ac279f5f67f",
        (10, 96, 166, 235, 242, 243),
    ),
    ("002415", 2024): (
        "2025-04-19/1223153152",
        "f1a8771d81d6ed723c4d1a7d552400cf408cca4752033f5bbd0f88ae2729757b",
        (9, 94, 163, 231, 238, 239),
    ),
    ("002415", 2025): (
        "2026-04-18/1225123062",
        "a805779efb81bea8158e119ad7c733c4669b8d492dc03c7613199970bfa4b8b2",
        (9, 92, 153, 221, 228, 229),
    ),
}
URL = "https://static.cninfo.com.cn/finalpage/{}.PDF"
AMOUNT = re.compile(r"(?:\([\d,]+\.\d{2}\)|-?[\d,]+\.\d{2})")


class Annual:
    """仅适用于锁定版式。所有金额为合并口径人民币元，另标注项目表万元。"""

    def __init__(self, code: str, year: int, record: dict):
        ref, pin, self.pages = PINS[code, year]
        if record["source_url"] != URL.format(ref) or record["sha256"] != pin:
            raise ValueError(f"{code} {year} 原件不符")
        raw = read_archived_pdf(ARCHIVE, record, max_bytes=25_000_000)
        self.pdf = PdfReader(io.BytesIO(raw))
        self.cache: dict[int, str] = {}
        self.cells: list[dict] = []
        self.source = {
            "code": code,
            "report_year": year,
            "published": ref[:10],
            "url": record["source_url"],
            "sha256": pin,
            "fetched": record["fetched_at"],
            "parser": "use-v1",
        }
        assert f"{year}年年度报告" in self.page(1)
        assert any(code in self.page(i) for i in range(1, 15))

    def page(self, i: int) -> str:
        if i not in self.cache:
            self.cache[i] = re.sub(r"\s+", "", self.pdf.pages[i - 1].extract_text())
        return self.cache[i]

    def read(
        self,
        field: str,
        first: int,
        label: str,
        *,
        last: int | None = None,
        col: int = 0,
        unit: str = "元",
    ) -> D:
        # 两栏金额常连在一起，固定到分，跳过附注号。空栏和横线由单独的勾稽处理。
        text = "".join(self.page(i) for i in range(first, (last or first) + 1))
        before, marker, tail = text.partition(label)
        assert marker, (self.source["code"], first, label)
        tail = re.sub(r"^(?:\(五\)\d{2}(?:\(\d\))?|\(注\d?\))", "", tail)
        for _ in range(col + 1):
            m = AMOUNT.match(tail)
            assert m, (first, field, tail[:48])
            value = D(m[0].replace(",", "").replace("(", "-").replace(")", ""))
            tail = tail[m.end() :]
        page = first
        while len(before) >= len(self.page(page)):
            before = before[len(self.page(page)) :]
            page += 1
        self.cells.append(
            dict(
                self.source,
                field=field,
                page=page,
                label=label,
                column=col + 1,
                unit=unit,
                value=value,
            )
        )
        return value


def extract(n: Annual, code: str, year: int) -> dict[str, Any]:
    """当期取原报本年列。2021 端点只取 2022 年报上年列。"""
    main, rd, cf, shares, buy, wc = n.pages
    row: dict[str, Any] = {"code": code, "year": year}
    hik = code == "002415"
    assert "合并现金流量表" in n.page(cf)
    for key, label in {
        "sales": "营业收入（元）",
        "profit": "归属于上市公司股东的净利润（元）",
        "adjusted": "归属于上市公司股东的扣除非经常性损益的净利润（元）",
        "ocf": "经营活动产生的现金流量净额（元）",
    }.items():
        row[key] = n.read(key, main, label)
        if year == 2022:
            row[key + "0"] = n.read(key + "0", main, label, col=1)
    row["rd"] = n.read("rd", rd, "研发投入金额（元）")
    row["capitalized"] = n.read("capitalized", rd, "研发投入资本化的金额（元）")
    assert (
        row["rd"] == n.read("expense", cf - 2 if hik else cf - 3, "研发费用")
        and row["capitalized"] == 0
    )
    row["dividend_due"] = n.read("dividend_due", shares, "应付普通股股利")
    row["receivable_effect"] = n.read(
        "receivable_effect",
        wc,
        "经营性应收项目的减少(增加)"
        if hik
        else "经营性应收项目的减少（增加以“－”号填列）",
    )
    if hik:
        # 两种回购含义不同，按现金流附注保留。2023 流通股及 2025 限制股本年栏明确列横线。
        for key, label, absent in [
            ("public", "回购流通股份", 2023),
            ("restricted", "回购限制性股票", 2025),
        ]:
            if year == absent:
                assert label + "-" in n.page(buy)
                row[key] = D(0)
            else:
                row[key] = n.read(key, buy, label)
        row["buyback"] = row["public"] + row["restricted"]
    else:
        row["buyback"] = n.read("buyback", buy, "支付的股权回购现金")
    cash = {
        "operating": "经营活动产生的现金流量净额",
        "capex": "购建固定资产、无形资产和其他长期资产支付的现金",
        "purchase": "投资支付的现金",
        "invest_out": "投资活动现金流出小计",
        "invest": "投资活动产生的现金流量净额",
        "debt_in": "取得借款收到的现金",
        "debt_out": "偿还债务支付的现金",
        "paid_incl_interest": "分配股利、利润或偿付利息支付的现金",
        "finance": "筹资活动产生的现金流量净额",
        "fx": "汇率变动对现金及现金等价物的影响" + ("额" if hik else ""),
        "opening": ("年初" if hik else "期初") + "现金及现金等价物余额",
        "closing": ("年末" if hik else "期末") + "现金及现金等价物余额",
    }
    if not hik or year != 2025:
        cash["equity_in"] = "吸收投资收到的现金"
    else:
        assert "吸收投资收到的现金-" in n.page(cf)
        row["equity_in"] = D(0)
    if not hik or year == 2025:
        cash["other_spend"] = "支付其他与投资活动有关的现金"
    for key, label in cash.items():
        row[key] = n.read(key, cf, label, last=cf if hik else cf + 1)
    # 空栏不能被误当成上年金额。逐表扣除其他明列项目，再与非空的收购净支付核对。
    residual = (
        row["invest_out"] - row["capex"] - row["purchase"] - row.get("other_spend", 0)
    )
    if (hik and year >= 2023) or (not hik and year == 2024):
        assert residual == n.read(
            "acquisition", cf, "取得子公司及其他营业单位支付的现金净额", last=cf + 1
        )
    else:
        assert residual == 0
    row["acquisition"] = residual
    assert row["operating"] == row["ocf"]
    assert row["closing"] - row["opening"] == sum(
        row[k] for k in ("operating", "invest", "finance", "fx")
    )
    row["debt_net"] = row["debt_in"] - row["debt_out"]
    row["after_capex"] = row["ocf"] - row["capex"]
    row["profit_less_dividends"] = row["profit"] - row["dividend_due"]
    return row


def additional(n: Annual, row: dict) -> None:
    """按指定项目核实外部募资置换和项目效益，不把项目效益当成集团增量利润。"""
    year = row["year"]
    if row["code"] == "002415":
        if year in (2023, 2024):
            page = n.pages[0]
            reason = "会计政策变更" if year == 2023 else "同一控制下合并"
            assert reason in n.page(page) and "调整前调整后" in n.page(page)
            row["revision"] = reason
            for key, label in {
                "sales": "营业收入（元）",
                "profit": "归属于上市公司股东的净利润（元）",
                "adjusted": "归属于上市公司股东的扣除非经常性损益的净利润（元）",
                "ocf": "经营活动产生的现金流量净额（元）",
            }.items():
                for col, tag in [(1, "before_"), (2, "after_")]:
                    row[tag + key] = n.read(tag + key, page, label, col=col)
        if year == 2025:
            row["receivable_comparative"] = n.read(
                "receivable_comparative", 229, "经营性应收项目的减少(增加)", col=1
            )
        return
    if year == 2023:
        row["new_equity_net"] = n.read("new_equity_net", 83, "实际募集资金净额为")
        row["proceeds_used"] = (
            n.read("proceeds_used", 83, "公司累计使用募集资金人民币", unit="万元")
            * 10000
        )
        row["replaced"] = (
            n.read("replaced", 83, "包含先期投入的置换金额", unit="万元") * 10000
        )
        row["disposal_gain"] = n.read(
            "disposal_gain", 216, "处置长期股权投资产生的投资收益"
        )
        assert "公司不再持有零跑股份" in n.page(114)
    if year >= 2023:
        page = {2023: 83, 2024: 91, 2025: 131}[year]
        assert "智慧物联解决方案研发及产业化项目" in n.page(page)
        label = "100.00%2023年"
        row["iot_benefit"] = n.read("iot_benefit", page, label, unit="万元") * 10000
        assert "否否杭州智能制造基地二期建设" in n.page(page).split(label, 1)[1][:55]
        if year == 2025:
            row["iot_cost"] = (
                n.read(
                    "iot_cost",
                    131,
                    "智慧物联解决方案研发及产业化项目运营管理项目否",
                    unit="万元",
                    col=3,
                )
                * 10000
            )
            row["iot_total"] = (
                n.read("iot_total", 131, label, unit="万元", col=1) * 10000
            )
            assert "研发投入加大" in n.page(132) and "毛利率有所下降" in n.page(132)


def forecasts() -> dict[str, dict]:
    """原研究表中只读两家最后一个共同的、四年到期且已去重的起点。"""
    raw = (BASE / "p2_reinvestment/annual.csv").read_bytes()
    assert (
        sha256(raw).hexdigest()
        == "250c53a083b019c72ca12cf9aed8ecb982cffbb845513868e109edefe71afb77"
    )
    x = pd.read_csv(io.BytesIO(raw), dtype={"code": str})
    a = x.loc[
        x.code.isin(["002236", "002415"]) & x.spaced & x.aligned & x.actual_eps.notna()
    ]
    dates = a.groupby("day").code.nunique()
    assert dates[dates == 2].index.max() == DAY
    selected = a[a.day == DAY]
    assert len(selected) == 2 and selected.period.eq("2021-06-30").all()
    return {
        r.code: {
            k: getattr(r, k)
            for k in (
                "day",
                "period",
                "roe3",
                "retention",
                "eps",
                "forecast",
                "actual_eps",
                "cagr4",
            )
        }
        for r in selected.itertuples()
    }


def main() -> None:
    if not __debug__:
        raise RuntimeError("请保留财务勾稽断言，不要以 -O 运行")
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--fetch", action="store_true", help="补取指定年报，仍按原摘要校验"
    )
    args = parser.parse_args()
    if args.fetch:
        collect_documents(
            [{"source_url": URL.format(v[0])} for v in PINS.values()],
            ARCHIVE,
            allowed_hosts={"static.cninfo.com.cn"},
        )
    docs = json.loads((ARCHIVE / "manifest.json").read_bytes())["documents"]
    history = FinancialHistory(HISTORY)
    assert (
        history.batch["dataset_id"]
        == "bf1f3b113509399a3ec36d793cf749014eaa24baf9aab785a68af78698451c4d"
    )
    cases = forecasts()
    cells, rows, comparisons = [], [], []
    for (code, year), (ref, _, _) in PINS.items():
        annual = Annual(code, year, docs[URL.format(ref)])
        row = extract(annual, code, year)
        additional(annual, row)
        rows.append(row)
        cells.extend(annual.cells)
        for report in history.reports(code):
            y = report.period.year
            if report.period.month != 12 or not (
                y == year or y == 2021 and year == 2022
            ):
                continue
            for field, name in [
                ("sales", "revenue"),
                ("adjusted", "adjusted"),
                ("profit", "profit"),
                ("ocf", "cashflow"),
            ]:
                value = row[field if y == year else field + "0"]
                other = report.values[name]
                assert other is not None
                comparisons.append(
                    {
                        "code": code,
                        "year": y,
                        "field": field,
                        "original": value,
                        "history": other,
                        "gap": other - value,
                        "updated": report.updated,
                        "digest": report.digest,
                    }
                )
    assert len(comparisons) == 40
    for check in comparisons:
        if check["gap"]:
            # 后续年报只解释历史库差异，不覆盖原年报。不能把整组视作同一时点。
            later = next(
                r
                for r in rows
                if r["code"] == check["code"] and r["year"] == check["year"] + 1
            )
            assert later["before_" + check["field"]] == check["original"]
            assert later["after_" + check["field"]] == check["history"]
            check["revision"] = later["revision"]
    for code, case in cases.items():
        years = [r for r in rows if r["code"] == code]
        base, end = years[0], years[-1]
        for key in ("sales", "profit", "adjusted", "ocf"):
            case[key + "21"], case[key + "25"] = base[key + "0"], end[key]
        case["margin21"] = case["adjusted21"] / case["sales21"]
        case["margin25"] = case["adjusted25"] / case["sales25"]
        for key in (
            "profit",
            "adjusted",
            "ocf",
            "after_capex",
            "capex",
            "acquisition",
            "rd",
            "capitalized",
            "equity_in",
            "debt_net",
            "dividend_due",
            "paid_incl_interest",
            "buyback",
            "profit_less_dividends",
        ):
            case[key] = sum(r[key] for r in years)
        if code == "002236":
            assert sum(r["iot_benefit"] for r in years[1:]) == end["iot_total"]
        else:
            case["receivable_swing"] = (
                end["receivable_effect"] - end["receivable_comparative"]
            )
            case["ocf_swing"] = end["ocf"] - years[-2]["ocf"]
    for name, table in (
        ("annual", rows),
        ("evidence", cells),
        ("comparison", comparisons),
        ("cases", [dict(code=k, **v) for k, v in cases.items()]),
    ):
        pd.DataFrame(table).to_csv(DEST / f"{name}.csv", index=False)
    print(
        f"{len(rows)} 份原报，{len(cells)} 项原报取值，40 项交叉核对，差异 {sum(r['gap'] != 0 for r in comparisons)} 项"
    )


if __name__ == "__main__":
    main()
