"""P2 财务安全。核验两份锁定的合并报表，只解释口径，不外推偿付能力。"""

import argparse
import io
import json
import re
from decimal import Decimal as D
from typing import Any

import pandas as pd
from effects import OUT
from p2 import inputs
from pypdf import PdfReader

from stock_robot.domains.stock.archive.source_archive import (
    collect_documents,
    read_archived_pdf,
)

DEST = OUT / "p2_liquidity"
ARCHIVE = DEST / "archive"
PINS = {
    "000333": (
        "2021-08-31/1210925582",
        "023fe8bf77dc2f6ff19211666bbd892914ace722af04ffd7709c95ee48400666",
    ),
    "000002": (
        "2021-08-30/1210900675",
        "843e7bc1a5faf040c330c6c0d7008aa8dfbe55046fa066867ce0f948dff8c277",
    ),
}


class Notes:
    """按指定页与行首核对人工抄录的合并列。保留原单位、主键及原件指纹。"""

    def __init__(self, code: str, record: dict, scale: int):
        if record["sha256"] != PINS[code][1]:
            raise ValueError(f"{code} 原件版本不同")
        raw = read_archived_pdf(ARCHIVE, record, max_bytes=10_000_000)
        self.pdf = PdfReader(io.BytesIO(raw))
        self.pages: dict[int, list[str]] = {}
        self.scale = scale
        self.cells: list[dict[str, Any]] = []
        self.source = {
            "code": code,
            "period": "2021-06-30",
            "seen": PINS[code][0][:10],
            "day": "2021-09-30",
            "url": record["source_url"],
            "sha256": record["sha256"],
            "fetched": record["fetched_at"],
            "version": 1,
        }

    def lines(self, page: int) -> list[str]:
        if page not in self.pages:
            text = self.pdf.pages[page - 1].extract_text()
            self.pages[page] = [re.sub(r"\s+", "", s) for s in text.splitlines()]
        return self.pages[page]

    def check(self, page: int, term: str) -> None:
        if not any(term in s for s in self.lines(page)):
            raise ValueError(f"第 {page} 页缺少 {term}")

    def amount(
        self, page: int, label: str, value: str, *, scale: int | None = None
    ) -> D:
        # 同一行多列可能连在一起。限定合并款项、列起点和固定原件，不按数值全篇搜索。
        matches = [s for s in self.lines(page) if s.startswith(label + value)]
        if len(matches) != 1:
            raise ValueError(f"第 {page} 页 {label} {value} 匹配数 {len(matches)}")
        unit = self.scale if scale is None else scale
        result = D(value.replace(",", "")) * unit
        self.cells.append(
            {
                **self.source,
                "page": page,
                "label": label,
                "original": value,
                "unit": unit,
                "yuan": result,
            }
        )
        return result


def midea(n: Notes) -> dict:
    n.check(1, "美的集团股份有限公司")
    n.check(1, "2021年6月30日")
    n.check(1, "金额单位为人民币千元")
    n.check(63, "使用权受到限制的资产")
    n.check(93, "未折现的合同现金流量")
    a = n.amount
    funds = a(1, "货币资金四(1)", "63,426,726")
    restricted = a(63, "合计", "26,949,489")
    term = a(63, "其中：银行存款(附注四(1))", "19,814,537") + a(
        63, "存放同业款项(附注四(1))", "6,000,000"
    )
    assert restricted == term + a(63, "其他货币资金(附注四(1))", "594,748") + a(
        63, "存放中央银行法定准备金(附注四(1))", "540,204"
    )
    accrued = a(46, "应计利息", "408,620")
    cash = a(75, "期末现金及现金等价物余额", "36,068,617")
    assert cash == funds - restricted - accrued
    assert cash == sum(
        [
            a(75, "库存现金", "2,811"),
            a(75, "可随时用于支付的银行存款", "18,962,105"),
            a(75, "可随时用于支付的其他货币资金", "355,727"),
            a(75, "可用于支付的存放中央银行款项", "104,174"),
            a(75, "存放同业款项", "16,643,800"),
        ]
    )
    short = a(2, "短期借款四(27)", "11,946,120")
    due = a(2, "一年内到期的非流动负债四(34)", "1,458,314")
    lease = a(65, "一年内到期的租赁负债", "776,014")
    assert due == a(65, "一年内到期的长期借款", "673,131") + lease + a(
        65, "一年内到期的长期应付款", "9,169"
    )
    bills = a(65, "应付短期融资券(a)", "3,020,791")
    # 合同现金流还含应付账款等，不能与短融、借款相加。
    contractual = a(93, "小计", "133,149,815")
    return {
        **n.source,
        "funds": funds,
        "restricted": restricted,
        "term": term,
        "accrued": accrued,
        "equivalents": cash,
        "borrow": short,
        "due": due,
        "leases": lease,
        "bills": bills,
        "prior_short": short + due + bills,
        "all_contracts_within_year": contractual,
    }


def vanke(n: Notes) -> dict:
    n.check(1, "万科企业股份有限公司")
    n.check(49, "2021年6月30日单位：元币种：人民币")
    n.check(96, "其他货币资金为物业管理项目代管基金")
    a = n.amount
    funds = a(96, "合计", "195,216,042,918.38")
    restricted = a(96, "有受限使用资金为人民币", "8,230,264,455.11")
    supervised = a(96, "年6月30日，本集团预售监管资金为人民币", "46,198,983,312.92")
    cash = a(159, "期末现金及现金等价物", "186,985,778,463.27")
    entrusted = a(159, "可随时用于支付的其他货币资金", "700,799,581.57")
    assert entrusted == a(146, "维护基金*", "700,799,581.57")
    assert (
        cash
        == funds - restricted
        == a(159, "库存现金", "11,414,643.19")
        + a(159, "可随时用于支付的银行存款", "186,273,564,238.51")
        + entrusted
    )
    short = a(49, "短期借款23", "20,837,215,461.05")
    interest = a(129, "加：借款应付利息", "10,592,708.46")
    due = a(49, "一年内到期的非流动负债30", "66,480,710,897.40")
    lease = a(139, "一年内到期的租赁负债五、17", "1,750,414,510.23")
    payable = a(139, "一年内到期的应付利息", "1,253,537,094.28")
    loans = a(139, "一年内到期的长期借款五、32", "52,986,817,826.97")
    bonds = a(139, "一年内到期的应付债券五、33", "10,489,941,465.92")
    assert due == lease + payable + loans + bonds
    principal = short - interest + loans + bonds
    reported = a(
        19,
        "有息负债以中长期负债为主，其中短期借款和一年内到期的有息负债合计",
        "843.0",
        scale=10**8,
    )
    assert principal.quantize(D("1E7")) == reported
    # 监管余额是否已含受限项、按项目可提取的金额均未确认，不二次扣除。
    return {
        **n.source,
        "funds": funds,
        "restricted": restricted,
        "equivalents": cash,
        "entrusted": entrusted,
        "supervised": supervised,
        "borrow": short,
        "due": due,
        "leases": lease,
        "interest": interest + payable,
        "principal": principal,
        "prior_short": reported,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--fetch", action="store_true", help="使用项目原件归档入口补取巨潮半年报"
    )
    args = parser.parse_args()
    urls = {
        c: f"https://static.cninfo.com.cn/finalpage/{doc}.PDF"
        for c, (doc, _) in PINS.items()
    }
    if args.fetch:
        collect_documents(
            [{"source_url": u} for u in urls.values()],
            ARCHIVE,
            allowed_hosts={"static.cninfo.com.cn"},
        )
    docs = json.loads((ARCHIVE / "manifest.json").read_bytes())["documents"]
    x = inputs()
    rows, cells = [], []
    for code, url in urls.items():
        n = Notes(code, docs[url], 1000 if code == "000333" else 1)
        row = midea(n) if code == "000333" else vanke(n)
        z = x[x.code.eq(code) & x.day.eq(row["day"])]
        assert (
            len(z) == 1
            and z.period.item() == row["period"]
            and z.seen.item() == row["seen"] < row["day"]
        )
        pair = row["borrow"] + row["due"]
        row.update(
            pair=pair,
            cover_pair=row["equivalents"] / pair,
            cover_prior=row["equivalents"] / row["prior_short"],
            cells=len(n.cells),
        )
        rows.append(row)
        cells.extend(n.cells)
    pd.DataFrame(cells).to_csv(DEST / "evidence.csv", index=False)
    df = pd.DataFrame(rows)
    df.to_csv(DEST / "cases.csv", index=False)
    print(
        df[["code", "cells", "pair", "cover_pair", "cover_prior"]].to_string(
            index=False
        )
    )


if __name__ == "__main__":
    main()
