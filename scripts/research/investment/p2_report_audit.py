"""复核 2026-12-18 深度报告样本。逐行保存原回答和复算结果，不修改存档或前瞻协议。"""

import json
import re
import sqlite3
import zlib
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from statistics import median
from typing import Any

import pandas as pd

from stock_robot.core.paths import runtime_path
from stock_robot.data.providers.deep_research import liquidity as extract_liquidity
from stock_robot.data.storage.deep_archive import restore, verified_payload
from stock_robot.report.deep_facts import Facts, build_facts
from stock_robot.report.deep_forward import Report, Store, json_digest

ROOT = Path("reports/stock")
BASE = Path("tmp/research/investment/p2_report_audit")
DEST = BASE / "v3"
FACTS = Path("tmp/deep-facts-probe/replay-audit/state/latest.sqlite")
FIRST = "7b09b7c4487532c380db9818272e3f7c98ecd3a0a2e9a444cc96ac22f8b908bc"
FACT_CODES = {
    "00005.HK",
    "00071.HK",
    "00388.HK",
    "00700.HK",
    "02513.HK",
    "09988.HK",
    "600036",
    "688326",
    "920001",
    "AAPL",
    "BRK.B",
    "JPM",
    "MSFT",
    "NVDA",
}


def rows(md: str) -> list[tuple[str, str, str]]:
    """只看主表。附表里的历史分组、五类条件和情景均不计入 49 项。"""
    result = []
    chapters = re.split(r"^## ", md, flags=re.MULTILINE)[1:]
    for chapter in chapters:
        if "| 编号 |" not in chapter:
            continue
        tables = [
            s for s in chapter.split("\n\n") if s.startswith("| 编号 | 分析项目 |")
        ]
        (table,) = tables
        header, _, *lines = table.splitlines()
        columns = [s.strip() for s in header[1:-1].split("|")]
        for line in lines:
            assert line.startswith("|") and line.endswith("|")
            cells = dict(
                zip(columns, (s.strip() for s in line[1:-1].split("|")), strict=True)
            )
            num, title, answer, reason = (
                cells[key] for key in ("编号", "分析项目", "分析结果", "分析依据")
            )
            assert (
                int(num) == len(result) + 1 and title and answer.strip("*") and reason
            )
            result.append((title, answer.strip("*"), reason))
    assert len(result) == 49
    return result


def status(i: int, answer: str, basis: str, full: bool) -> str:
    """只给本批回答标注边界。能回放历史频率不代表能预测，另列独立验证状态。"""
    if full:
        if i in (15, 31, 48):
            return "资料缺失"
        if i in (21, 29):
            return "缺少可比样本"
        if i in (12, 13, 16, 22, 32, 34, 42, 43, 44, 45, 47, 49):
            return "规则待验证"
        return "确定性计算"
    if i in (22, 45) and answer not in ("未计算", "未评估反对依据"):
        return "只列部分事实"
    if i in (15, 22, 23, 44, 45, 47, 48, 49):
        return "未实现该项判断"
    if "本公司缺少同期指标" in basis:
        return "资料或口径不足"
    if i in (17, 46) or answer in (
        "无匹配同行",
        "未找到相似起点",
        "暂无可比起点",
        "无完整两年窗口",
        "两期对照不足",
        "仅一次同比",
    ):
        return "缺少可比样本"
    if "符合本项条件的同行仅" in basis:
        return "缺少可比样本"
    if answer == "需核对资本约束":
        return "企业类型不适用"
    if answer in ("扣非同比基数非正", "利润增速不可比"):
        return "基数不适用"
    if answer in (
        "暂无法比较",
        "暂无法比价",
        "暂无法排名",
        "期间未对齐",
        "未取得",
        "未取得收盘价",
        "仅列已披露估值",
        "扣非口径待核实",
        "仅核实本期利润",
        "持有期未核实",
        "派息记录不完整",
        "仅有股息率快照",
        "近一年无法比较",
        "派息覆盖待核实",
    ):
        return "资料或口径不足"
    # 经营变化、现金覆盖或一个收盘价只能回答原问题的一部分。
    if i in (10, 12, 13, 16, 26, 27, 31, 32, 34, 42, 43):
        return "只列部分事实"
    return "确定性计算"


def compare(code: str, key: str, archive: str, current: str, full: bool) -> list[dict]:
    old, new = rows(archive), rows(current)
    result = []
    for i, (before, after) in enumerate(zip(old, new, strict=True), 1):
        title, answer, basis = after
        result.append(
            {
                "code": code,
                "key": key,
                "full": full,
                "item": i,
                "title": title,
                "answer": answer,
                "basis": basis,
                "status": status(i, answer, basis, full),
                "independently_validated": False,
                "changed": before != after,
                "old_title": before[0],
                "old_answer": before[1],
                "old_basis": before[2],
                "same_pair_text": i in (21, 29) and new[20][1:] == new[28][1:],
            }
        )
    return result


def read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def finance_inputs(store: Store, data: Any, folder: Path) -> list[dict]:
    """只保留首份观察可核对的财务来源。缓存更新后不许用新版本补旧观察。"""
    record = json.loads(zlib.decompress(verified_payload(store, FIRST)))
    path = folder / f"{FIRST}-finance.json"
    keys = {f"finance:{stock.snapshot.symbol}" for stock in (data.stock, *data.peers)}
    pinned = path.exists()
    entries = (
        json.loads(path.read_bytes())
        if pinned
        else {k: store.prior(k) for k in sorted(keys)}
    )
    if set(entries) != keys or len(keys) != 9:
        raise ValueError("原观察财务名单不符")
    checks = []
    for stock in (data.stock, *data.peers):
        snap = stock.snapshot
        key = f"finance:{snap.symbol}"
        source = entries[key]
        receipt = record["receipts"][key]
        if (
            not source
            or source["key"] != key
            or any(source.get(k) != v for k, v in receipt.items())
            or len(source["data"]) != receipt["count"]
            or json_digest([key, source["day"], source["data"]])
            != record["hashes"][key]
        ):
            raise ValueError(f"{key} 已缺失或与原观察凭据不符")
        reports = [json.loads(s) for s in source["data"]]
        by_period = {r["REPORT_DATE"][:10]: r for r in reports}
        assert len(by_period) == len(reports)
        for q in snap.quarters[0:9:4]:
            r = by_period[str(q.period)]
            assert (r["SECURITY_CODE"], r["ORG_CODE"], r["CURRENCY"]) == (
                snap.symbol,
                q.report.issuer,
                "CNY",
            )
            assert r["NOTICE_DATE"][:10] == str(q.report.notice) < str(snap.as_of)
            assert r["UPDATE_DATE"][:10] == str(q.report.updated) <= str(snap.as_of)
            for col, field in [
                ("TOTAL_ASSETS_PK", "assets"),
                ("NETCASH_OPERATE_PK", "cashflow"),
                ("TOTAL_SHARE", "shares"),
                ("PARENTNETPROFIT", "profit"),
                ("KCFJCXSYJLR", "adjusted"),
            ]:
                assert r[col] == float(q.report.values[field])
            # CL_TL 与 CA_TA 以百分数记录。现金流只对齐年内累计数，不与滚动现金混用。
            cl = r["LIABILITY"] * r["CL_TL"] / 100
            ca = r["TOTAL_ASSETS_PK"] * r["CA_TA"] / 100
            assert cl > 0 and abs(ca / cl - r["LD"]) < 1e-8
            assert abs(r["NETCASH_OPERATE_PK"] / cl - r["XJLLB"]) < 1e-8
            checks.append(
                {
                    "code": snap.symbol,
                    "period": q.period,
                    "notice": q.report.notice,
                    "updated": q.report.updated,
                    "source": record["hashes"][key],
                    "current_liabilities": cl,
                    "current_assets": ca,
                    **{
                        k: r[k]
                        for k in (
                            "LD",
                            "SD",
                            "CASH_RATIO",
                            "NETCASH_OPERATE_PK",
                            "XJLLB",
                        )
                    },
                }
            )
    assert len(checks) == 27
    if not pinned:
        # 原始缓存只有一个版本，研究副本只创建一次。原有文件损坏时显式报错。
        with path.open("x", encoding="utf8") as f:
            json.dump(entries, f, ensure_ascii=False, allow_nan=False)
    return checks


def price_check(data: Any, metrics: dict) -> None:
    """只复算首份存档的价格假设。九家公司均为同一三季报，观察期内无送转。"""

    def rolling(field: str, periods: Any) -> float:
        # 累计前三季加上一年第四季，避免引用报告生成器算好的滚动结果。
        assert [periods[j].period.month for j in (0, 3, 4)] == [9, 12, 9]
        assert all(
            periods[j].report.notice < data.stock.snapshot.as_of for j in (0, 3, 4)
        )
        a, b, c = (periods[j].report.values[field] for j in (0, 3, 4))
        return float(a + b - c)

    checks = []
    for stock in (data.stock, *data.peers):
        snap = stock.snapshot
        q = snap.quarters
        assert str(q[0].period) == "2026-09-30" and str(snap.as_of) == "2026-12-18"
        shares = float(q[0].report.values["shares"])
        profit, adjusted = rolling("profit", q), rolling("adjusted", q)
        market = float(stock.close) * shares
        gap = market / profit - float(stock.pe)
        assert abs(gap) <= 1e-6 and adjusted > 0
        checks.append(
            {
                "code": snap.symbol,
                "shares": shares,
                "profit": profit,
                "adjusted": adjusted,
                "close": stock.close,
                "pe": stock.pe,
                "difference": gap,
                "multiple": market / adjusted,
            }
        )
    assert len(checks) == 9
    q = data.stock.snapshot.quarters
    profits = [rolling("adjusted", q[i:]) for i in (0, 4, 8)]
    eps = min(profits[0], median(profits)) / checks[0]["shares"]
    assert all(
        split == 0 for day, (_, split) in data.actions.items() if day >= "2023-01-01"
    )
    annual = [
        sum(float(d) for day, (d, _) in data.actions.items() if day.startswith(str(y)))
        for y in (2023, 2024, 2025)
    ]
    assert min(annual) > 0
    paid = min(
        sum(annual) / 3 * min(1, profits[0] / profits[1]),
        profits[0] / checks[0]["shares"],
    )
    scenarios = []
    for skip in [None, *[row["code"] for row in checks[1:]]]:
        mult = median(row["multiple"] for row in checks[1:] if row["code"] != skip)
        ref2, ref4 = ((eps * mult + t * paid) / 1.08**t for t in (2, 4))
        spot = float(data.stock.close)
        required = (spot * 1.08**4 - 4 * paid) / mult
        if skip is None:
            price = metrics["price"]
            req = metrics["requirements"]
            assert (
                abs(price["reference"] - ref4) < 1e-6
                and abs(price["dividend"] - paid) < 1e-6
            )
            assert abs(price["change"] - 100 * (ref4 / spot - 1)) < 1e-6
            assert abs(req["cases"][1][1] - required) < 1e-6
            assert (
                abs(
                    req["cases"][1][2]
                    - 100 * ((required * checks[0]["shares"] / profits[0]) ** 0.25 - 1)
                )
                < 1e-6
            )
        assert ref4 < spot
        scenarios.append(
            {
                "removed": skip,
                "eps": eps,
                "dps": paid,
                "exit_pe": mult,
                "ref2": ref2,
                "ref4": ref4,
                "required_eps": required,
            }
        )
    pd.DataFrame(checks).to_csv(DEST / "equity.csv", index=False)
    pd.DataFrame(scenarios).to_csv(DEST / "price.csv", index=False)


def main() -> None:
    evidence = []
    reports = {}
    with closing(read_only(FACTS)) as db:
        for key, created, blob, report in db.execute(
            "SELECT id,created,snapshot,markdown FROM deep_facts ORDER BY id"
        ):
            data = Facts.model_validate_json(zlib.decompress(blob))
            snapshot = data.model_dump(mode="json", exclude={"fetched"})
            if data.holding:
                snapshot["holding"]["record"].pop("collected_at", None)
            assert created == data.fetched.isoformat() and key == json_digest(
                ["deep-facts-v9", snapshot]
            )
            code = data.security.symbol
            assert code in FACT_CODES
            (source,) = (ROOT / "replay").glob(
                f"{data.security.market}-{code}-2026-12-18-facts*.md"
            )
            old = zlib.decompress(report).decode()
            assert source.read_text("utf8") == old
            current = build_facts(data)
            reports[source.name] = current
            evidence.extend(compare(code, key, old, current, False))
    # Store 会初始化表，只向内存副本传递可写连接。
    path = runtime_path(Path(".stock_robot"), "latest-research") / "latest.sqlite"
    with closing(read_only(path)) as db, closing(sqlite3.connect(":memory:")) as mem:
        db.backup(mem)
        store = Store(mem)
        data_full, saved = restore(store, FIRST)
        DEST.mkdir(exist_ok=True, parents=True)
        liquidity = finance_inputs(store, data_full, BASE)
        # 用首份原文补充当时未进报告的字段。仅离线展示，绝不调用入组入口。
        pinned = json.loads((BASE / f"{FIRST}-finance.json").read_bytes())
        extra = extract_liquidity(
            data_full.stock.snapshot, pinned["finance:600519"]["data"]
        )
        assert (
            extra
            and abs(extra.current_liabilities - liquidity[0]["current_liabilities"])
            < 0.01
        )
        regenerated = Report(replace(data_full, liquidity=extra)).build()
        for field in (
            "decision",
            "matches",
            "primary",
            "quality_review",
            "holding_risk",
            "dataset",
            "as_of",
        ):
            assert saved[field] == regenerated[field]
        assert regenerated["metrics"]["no_match"]
        old = saved["markdown"]
        current = regenerated["markdown"]
        reports["600519-2026-12-18-latest.md"] = current
        evidence.extend(compare("600519", FIRST, old, current, True))
    df = pd.DataFrame(evidence)
    # 锁定 v2 核查结果，旧观察的原始正文仍按原协议留存。
    columns = ["code", "key", "item", "title", "answer", "basis"]
    prior = pd.read_csv(BASE / "v2" / "items.csv", dtype=str, keep_default_na=False)
    assert json_digest(prior[columns].values.tolist()) == (
        "98cba138f997439fc39c35f84c0eefb9a2355f530d9e35105e234d92b75235e0"
    )
    assert (
        set(df.code) == FACT_CODES | {"600519"}
        and len(df) == 735
        and not df.duplicated(["code", "item"]).any()
    )
    assert df[columns[:3]].astype(str).equals(prior[columns[:3]])
    for col in columns[3:]:
        df["old_" + col] = prior[col]
    df["changed"] = (df[columns[3:]] != prior[columns[3:]]).any(axis=1)
    changes = df[df.changed].groupby(["full", "item"]).size().to_dict()
    assert not df.same_pair_text.any()
    pd.DataFrame(liquidity).to_csv(DEST / "liquidity.csv", index=False)
    price_check(data_full, regenerated["metrics"])
    folder = ROOT / "replay-v3"
    folder.mkdir(exist_ok=True)
    for filename, md in reports.items():
        (folder / filename).write_text(md, encoding="utf8")
    df.to_csv(DEST / "items.csv", index=False)
    df.groupby(["full", "item", "status"]).size().unstack(fill_value=0).to_csv(
        DEST / "coverage.csv"
    )
    print(len(df), changes)
    print(df.groupby(["full", "status"]).size())


if __name__ == "__main__":
    main()
