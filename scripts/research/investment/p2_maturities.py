"""复核两家公司连续五期半年报。金额统一为元，保留原页、合并列和现金限制口径。"""

import argparse
import io
import json
import re
from decimal import Decimal as D
from pathlib import Path

import pandas as pd
from audit import FULL, Release
from effects import KEY, OUT, median_other
from p2 import attach, inputs
from p2_safety import METRICS, read_reports, study
from pypdf import PdfReader

from stock_robot.domains.stock.archive.source_archive import (
    collect_documents,
    read_archived_pdf,
)

DEST = OUT / "p2_maturities"
PINS = Path(__file__).with_name("p2_maturities_inputs.json")
LABELS = {
    "funds": "货币资金",
    "trading": "交易性金融资产",
    "short": "短期借款",
    "due": "一年内到期的非流动负债",
    "cl": "流动负债合计",
    "cfo": "经营活动",
    "borrowed": "取得借款收到的现金",
    "repaid": "偿还债务支付的现金",
    "cash": "六、期末现金及现金等价物余额",
}


def check(row: dict, source: dict) -> tuple[dict, list]:
    """按公司和年度选定合并列。数字只在锁定文件、页码、行名和附注序号吻合时采用。"""
    code, period, url = row["code"], row["period"], row["url"]
    y = int(period[:4])
    m = code == "000333"
    scale = 1000 if m else 1
    archive = (OUT / "p2_liquidity" if y == 2021 else DEST) / "archive"
    rec = json.loads((archive / "manifest.json").read_bytes())["documents"][url]
    if rec["sha256"] != row["sha256"] or rec["source_url"] != url:
        raise ValueError(f"{code} {period} 原报摘要或地址不符")
    pdf = PdfReader(io.BytesIO(read_archived_pdf(archive, rec, max_bytes=15000000)))
    pages: dict[int, list[str]] = {}

    def lines(page: int) -> list[str]:
        if page not in pages:
            pages[page] = [
                re.sub(r"\s+", "", s)
                for s in pdf.pages[page - 1].extract_text().splitlines()
            ]
        return pages[page]

    b = row["balance"]
    heading = "".join(lines(b))
    assert ("美的集团股份有限公司" if m else "万科企业股份有限公司") in heading
    assert (
        f"{y}年6月30日" in heading
        and ("人民币千元" if m else "人民币元" if y == 2025 else "单位：元") in heading
    )
    assert ("合并及公司资产负债表" if m else "合并资产负债表") in heading
    assert source["SECURITY_CODE"] == code and source["CURRENCY"] == "CNY"
    notice = source["NOTICE_DATE"][:10]
    assert period < notice == url.split("/")[-2]
    case = {
        "code": code,
        "period": period,
        "notice": notice,
        "url": url,
        "sha256": rec["sha256"],
        "fetched": rec["fetched_at"],
        "version": 1,
    }
    evidence = []

    def amount(
        page: int,
        key: str,
        label: str,
        raw: str,
        unit: int = scale,
        *,
        note: bool = False,
    ) -> D:
        number = D(raw)
        formatted = f"{abs(number):,}"
        if number < 0 or (key == "repaid" and m):
            formatted = f"({formatted})"
        # 不能直接从连续数字猜测附注序号与金额分界。合并列由人工对原表确认。
        pattern = (
            re.escape(label)
            + (r".*?" if note else r"[四五()a-d\d、使用/产生的现金流量净额]*")
            + re.escape(formatted)
        )
        hits = [s for s in lines(page) if re.match(pattern, s)]
        if len(hits) != 1:
            raise ValueError(
                f"{code} {period} {page} {key} {formatted} 匹配 {len(hits)} 行"
            )
        evidence.append(
            {
                **case,
                "page": page,
                "field": key,
                "original": raw,
                "unit": unit,
                "yuan": number * unit,
            }
        )
        return number * unit

    cf = b + 3 if m else b + 6 if y == 2025 else b + 7
    finance = cf if m else cf + 1
    cols = [b, b, b + 1, b + 1, b + 1, cf, finance, finance, finance]
    fields = {
        k: amount(page, k, label, row["amounts"][k])
        for (k, label), page in zip(LABELS.items(), cols, strict=True)
    }
    page, raw = row["restrictions"]
    label = (
        ("货币资金" if y == 2025 else "合计")
        if m
        else {2024: "中含有受限使用资金为人民币", 2025: "存款中受限资金为人民币"}.get(
            y, "有受限使用资金为人民币"
        )
    )
    restricted = amount(page, "restricted", label, raw)
    page, raw = row["disclosure"]
    if m:
        accrued = amount(page, "interest", "应计利息", raw)
        fields["interest"] = accrued
    else:
        # 管理层期限披露只作第二种分母。不同年份的附注可能另含股东借款。
        label = [
            "有息负债以中长期负债为主",
            "有息负债以中长期负债为主",
            "债为主。",
            "债为主。",
            "的股东借款及一年内到期的有息负债",
        ][y - 2021]
        debt = amount(page, "reported", label, raw, 10**8, note=True)
        fields.update(reported=debt, reported_cover=fields["cash"] / debt)
        accrued = D(0)
    assert fields["funds"] - restricted - accrued == fields["cash"]
    # 独立核对供应商比率的实际分子。统一保留交易性金融资产，不能据此认定可用现金。
    cl = D(str(source["LIABILITY"])) * D(str(source["CL_TL"])) / 100
    assert abs(cl - fields["cl"]) < 1
    assert abs(D(str(source["NETCASH_OPERATE_PK"])) - fields["cfo"]) < 1
    ratio = D(str(source["CASH_RATIO"]))
    implied = ratio * fields["cl"]
    assert abs(implied - fields["funds"] - fields["trading"]) < 1
    pair = fields["short"] + fields["due"]
    case.update(
        fields,
        restricted=restricted,
        pair=pair,
        pair_cover=fields["cash"] / pair,
        funds_cover=fields["funds"] / pair,
        ratio=ratio,
        cash_cl=fields["cash"] / fields["cl"],
        numerator_gap=implied - fields["funds"] - fields["trading"],
        cash_gap=implied - fields["cash"],
        debt_flows=fields["borrowed"] - fields["repaid"],
    )
    return case, evidence


def compare() -> None:
    """沿用 P2-A 的起点、配对和满期条件。这里只检验来源比率，不外推原报分子。"""
    x = inputs()
    z = x.join(read_reports(x))
    valid = z.CL_TL.between(0, 100) & z.cl.gt(0) & z.CASH_RATIO.between(0, z.LD)
    ratio = z.CASH_RATIO.where(valid)
    peer = ratio.groupby([z.day, z.industry]).transform(median_other)
    flag = ratio.lt(peer).where(ratio.notna() & peer.notna()).rename("low_ratio")
    y = attach(x)
    z = z.join(y[["loss2", "loss4", "trade2", "trade4"]]).copy()
    for col, v, base in [
        ("red", z.future_profit, 0),
        ("cash_negative", z.future_cash, 0),
        ("fall", z.future_profit, z.p0),
    ]:
        z[col] = (100 * v.lt(base)).where(v.notna())
    coverage, pairs, stats = study(z, flag.to_frame())
    keys = [
        *KEY,
        "industry",
        "period",
        "seen",
        "updated",
        "source_sha",
        "p0",
        "alert",
        "CASH_RATIO",
        "pe0",
        "trade2",
        "trade4",
        *METRICS,
    ]
    z[keys].assign(peer=peer, valid=valid, low_ratio=flag).to_csv(
        DEST / "observations.csv", index=False
    )
    coverage.to_csv(DEST / "coverage.csv", index=False)
    pairs.to_csv(DEST / "pairs.csv", index=False)
    stats.to_csv(DEST / "stats.csv", index=False)
    print(coverage.to_string(index=False))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--fetch", action="store_true", help="补取缺件，须与锁定原文同版"
    )
    args = parser.parse_args()
    pins = json.loads(PINS.read_bytes())
    assert len(pins) == 10 and {(p["code"], p["period"]) for p in pins} == {
        (c, f"{y}-06-30") for c in ["000002", "000333"] for y in range(2021, 2026)
    }
    if args.fetch:
        for initial in (True, False):
            path = (OUT / "p2_liquidity" if initial else DEST) / "archive"
            collect_documents(
                [
                    {"source_url": p["url"]}
                    for p in pins
                    if p["period"].startswith("2021") == initial
                ],
                path,
                allowed_hosts={"static.cninfo.com.cn"},
            )
    rel = Release.open(Path("../stock-robot-datasets/local/datasets/catalog.json"))
    assert (
        rel.digest == json.loads((FULL / "manifest.json").read_bytes())["source_sha256"]
    )
    cases, evidence = [], []
    for c in ("000002", "000333"):
        reports = json.loads(rel.read(f"eastmoney-financial-snapshots/{c}.json"))
        indexed = {v["REPORT_DATE"][:10]: v for v in reports}
        assert len(indexed) == len(reports)
        for p in pins:
            if p["code"] == c:
                case, records = check(p, indexed[p["period"]])
                evidence.extend(records)
                cases.append(case)
    df = pd.DataFrame(cases)
    assert len(evidence) == 110
    pd.DataFrame(evidence).to_csv(DEST / "evidence.csv", index=False)
    df.to_csv(DEST / "cases.csv", index=False)
    compare()
    print(
        df[
            [
                "code",
                "period",
                "pair_cover",
                "funds_cover",
                "ratio",
                "cash_cl",
                "numerator_gap",
            ]
        ].to_string(index=False)
    )


if __name__ == "__main__":
    main()
