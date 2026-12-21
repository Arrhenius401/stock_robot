"""启用或复核独立前瞻观察。只接受本机实时时钟，不提供旧日回填开关。"""

import argparse
import json
import sqlite3
import sys
import zlib
from collections import Counter
from contextlib import closing
from dataclasses import asdict
from datetime import date, datetime, timedelta
from math import isfinite
from pathlib import Path
from statistics import median
from typing import Any

from filelock import FileLock, Timeout

from stock_robot.analysis.deep_outcomes import outcomes, scheduled
from stock_robot.analysis.deep_research import assess
from stock_robot.backtest.daily import TradingCosts
from stock_robot.core.paths import runtime_path
from stock_robot.data.providers.deep_research import ResearchData, Security
from stock_robot.data.providers.research_sources import CHINA
from stock_robot.data.storage.deep_archive import (
    BUILD,
    FORMAT,
    RULES,
    restore,
    source_bundle,
    sources,
    verified_payload,
)
from stock_robot.data.storage.financial_history import FinancialHistory, Release
from stock_robot.data.storage.research_store import Store
from stock_robot.data.storage.source_files import json_digest
from stock_robot.report.deep_research import Report
from stock_robot.report.latest_research import _write

TERMS = {"op1": "一年经营", "op2": "两年经营", "ret2": "两年持有", "ret4": "四年持有"}
GOAL = 8


def _definition(bundle: dict[str, str]) -> dict:
    return {
        "rules": RULES,
        "build": BUILD,
        "format": FORMAT,
        "files": sources(bundle),
        "pool": "按需查询沪深300通用企业，收盘至下次竞价前首次完整判断",
        "selection": "按证券与期限分别锁定，起点占用至周年同月末",
        "outcomes": TERMS,
        "goal_percent": GOAL,
        "annualization": "固定期限按2或4年复利，实际年化按成交日至期末的日数和365天折算",
        "capital": 100000,
        "policy": "hold30",
        "entry": "次日开盘只试一次，保留现金，税前现金股息不复投，送转按实持，月末收盘结算",
        "costs": asdict(TradingCosts()),
    }


def _protocol(store: Store, now: datetime, *, enable: bool = False) -> dict:
    con = store.con
    bundle = source_bundle()
    definition = _definition(bundle)
    fp = json_digest(definition["files"])
    if not con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='deep_protocols'"
    ).fetchone():
        if not enable:
            raise ValueError("尚未启用独立前瞻验证")
        con.executescript("""
            CREATE TABLE deep_protocols (
                id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE,
                created TEXT NOT NULL, definition TEXT NOT NULL, code BLOB NOT NULL);
            CREATE TABLE deep_evaluations (
                protocol TEXT NOT NULL, observation TEXT NOT NULL, term TEXT NOT NULL,
                created TEXT NOT NULL, source TEXT NOT NULL, result TEXT NOT NULL,
                digest TEXT NOT NULL, PRIMARY KEY(protocol, observation, term, source));
        """)
    row = con.execute(
        "SELECT id,created,definition,code FROM deep_protocols WHERE fingerprint=?",
        (fp,),
    ).fetchone()
    if row:
        key, created, encoded, raw = row
        if (
            key != json_digest([created, definition])
            or json.loads(encoded) != definition
            or json.loads(zlib.decompress(raw)) != bundle
        ):
            raise ValueError("前瞻规则或启用时间校验失败")
        if datetime.fromisoformat(created) > now:
            raise ValueError("本机时钟早于启用时间")
    else:
        if not enable:
            raise ValueError("当前代码未启用，请核实规则与版本，旧批次须按原版本复核")
        created = now.isoformat()
        key = json_digest([created, definition])
        con.execute(
            "INSERT INTO deep_protocols VALUES(?,?,?,?,?)",
            (
                key,
                fp,
                created,
                json.dumps(definition, ensure_ascii=False),
                zlib.compress(json.dumps(bundle, ensure_ascii=False).encode()),
            ),
        )
    return {"id": key, "created": created, "definition": definition}


def start(store: Store, now: datetime) -> str:
    """相同版本重复启用不会移动起点。"""
    with store.con:
        return _protocol(store, now, enable=True)["id"]


def _record(
    con: sqlite3.Connection,
    pid: str,
    key: str,
    term: str,
    now: datetime,
    source: str,
    item: dict,
) -> None:
    """追加批次凭据。第一份有效结果为主，后续修订不改变原口径。"""
    created = now.isoformat()
    encoded = json.dumps(item, ensure_ascii=False, allow_nan=False, sort_keys=True)
    values = (pid, key, term, created, source, encoded)
    con.execute(
        "INSERT OR IGNORE INTO deep_evaluations VALUES(?,?,?,?,?,?,?)",
        (*values, json_digest(values)),
    )


def _results(
    con: sqlite3.Connection,
    pid: str,
    key: str,
    data: ResearchData,
    now: datetime,
    batch: tuple[Release, FinancialHistory] | None,
) -> dict:
    # 当日未收盘前使用上一自然日，真实交易日和公告截止由后续批次再核对。
    local = now.astimezone(CHINA)
    as_of = local.date() - timedelta(days=int(local.hour < 15))
    results = scheduled(data, as_of)
    if batch is not None:
        release, history = batch
        if release.digest != history.batch["source_sha256"]:
            raise ValueError("财务与行情批次不一致")
        source = json.dumps([release.digest, history.batch["dataset_id"], str(as_of)])
        observed = outcomes(data, release, history, as_of)
        for term, item in observed.items():
            if item["status"] == "未到期":
                results[term] = item
                continue
            if item["status"] in ("已到期", "未成交"):
                end = date.fromisoformat(item["end"])
                expected = results[term]["end"]
                if results[term]["status"] == "未到期" or end > as_of:
                    raise ValueError("不能提前登记未来结果")
                if end <= data.stock.snapshot.as_of or (
                    expected != item["end"]
                    if term.startswith("op")
                    else expected[:7] != item["end"][:7]
                ):
                    raise ValueError("后续结果与约定考核期不符")
            _record(con, pid, key, term, now, source, item)
    for term, created, src, encoded, digest in con.execute(
        "SELECT term,created,source,result,digest FROM deep_evaluations "
        "WHERE protocol=? AND observation=? ORDER BY rowid",
        (pid, key),
    ):
        if (
            digest != json_digest([pid, key, term, created, src, encoded])
            or datetime.fromisoformat(created) > now
        ):
            raise ValueError("后续结果校验失败")
        if results[term]["status"] not in ("已到期", "未成交"):
            results[term] = {
                **json.loads(encoded),
                "source": json.loads(src),
                "checked": created,
            }
    return results


def review(
    store: Store, now: datetime, batch: tuple[Release, FinancialHistory] | None = None
) -> dict[str, Any]:
    """从有效初次存档断网重建。先按起点去重，后续结果不参与选择。"""
    con = store.con
    protocol = _protocol(store, now)
    cases = []
    exclusions = []
    summary = {
        "protocol": protocol,
        "checked": now.isoformat(),
        "cases": cases,
        "exclusions": exclusions,
        "excluded": 0,
    }
    if not con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='deep_observations'"
    ).fetchone():
        return summary
    busy: dict[tuple[str, str], str] = {}
    with con:
        for key, security, day, created, candidate, complete in con.execute(
            "SELECT id,security,day,created,candidate,complete FROM deep_observations ORDER BY day,created,id"
        ):
            raw = verified_payload(store, key)
            if datetime.fromisoformat(created) < datetime.fromisoformat(
                protocol["created"]
            ):
                exclusions.append({"id": key, "day": day, "reason": "启用前"})
                continue
            try:
                item = json.loads(zlib.decompress(raw))
            except (zlib.error, ValueError) as exc:
                raise ValueError(f"{key} 存档内容校验失败") from exc
            if (
                item.get("protocol") != protocol["id"]
                or item["build"] != BUILD
                or item["rules"] != RULES
            ):
                exclusions.append({"id": key, "day": day, "reason": "其他版本或未登记"})
                continue
            data, report = restore(store, key)
            reason = ""
            if not complete:
                reason = "资料不完整或暂不可判断"
            elif not candidate:
                reason = "非首次、时点或来源未核实"
            elif datetime.fromisoformat(created) > now:
                reason = "记录晚于复核时间"
            elif (
                not data.member
                or not data.scope
                or data.scope.universe != "hs300"
                or data.stock.identity != Security.mainland(report["symbol"])
            ):
                reason = "不在适用范围"
            if reason:
                exclusions.append(
                    {
                        "id": key,
                        "day": day,
                        "symbol": report["symbol"],
                        "reason": reason,
                    }
                )
                continue
            # 原始正文由观察校验和及独立展示摘要保护，不能用今天的排版重写。
            frozen = report.copy()
            view = frozen.pop("presentation", {})
            body = frozen.pop("markdown", None)
            if (
                not isinstance(view, dict)
                or not view.get("edition")
                or not isinstance(body, str)
                or view.get("digest") != json_digest([view["edition"], body])
            ):
                raise ValueError(f"{key} 的存档正文校验失败")
            if json_digest(Report(data).structured()) != json_digest(frozen):
                raise ValueError(f"{key} 的冻结报告无法一致复算")
            assessment = assess(data)
            included = []
            ineligible = []
            schedule = scheduled(data, data.stock.snapshot.as_of)
            for term in TERMS:
                if schedule[term]["end"] <= day:
                    ineligible.append(term)
                    continue
                slot = (security, term)
                if busy.get(slot, "") < day[:7]:
                    included.append(term)
                    busy[slot] = str(int(day[:4]) + int(term[-1])) + day[4:7]
            price = assessment.valuation.price()
            cases.append(
                {
                    "id": key,
                    "day": day,
                    "created": created,
                    "symbol": report["symbol"],
                    "matches": report["matches"],
                    "primary": report["primary"],
                    "decision": report["decision"],
                    "reference": price if isfinite(price) else None,
                    "close": data.stock.close,
                    "included": included,
                    "ineligible": ineligible,
                    "results": _results(con, protocol["id"], key, data, now, batch),
                }
            )
    summary["excluded"] = len(exclusions)
    return summary


def markdown(summary: dict) -> str:
    """优先列分母。不同逻辑可以重合，不能把分组笔数相加。"""
    protocol = summary["protocol"]
    cases = summary["cases"]
    lines = [
        "# 深度分析独立前瞻验证",
        "",
        f"启用时间 {protocol['created']}，复核时间 {summary['checked']}。",
        f"纳入 {len(cases)} 次真实候选，排除 {summary['excluded']} 份完整路径存档。事实报告另存。",
        "按需观察仅代表被查询的股票。每个期限分别去重，未成交和缺失均保留，未到期不计算回报。",
        "",
        "| 期限 | 去重起点 | 重叠 | 非未来期间 | 未到期 | 缺资料 | 未成交 | 有效结果 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    valid = {}
    for term, label in TERMS.items():
        selected = [c for c in cases if term in c["included"]]
        counts = Counter(c["results"][term]["status"] for c in selected)
        excluded = sum(term in c["ineligible"] for c in cases)
        valid[term] = [c for c in selected if c["results"][term]["status"] == "已到期"]
        lines.append(
            f"| {label} | {len(selected)} | {len(cases) - len(selected) - excluded} | {excluded} | {counts['未到期']} | {counts['缺资料']} | {counts['未成交']} | {len(valid[term])} |"
        )
    if not any(valid.values()):
        lines.extend(["", "暂无可用到期结果，无法评价预测表现。"])
    if cases:
        lines.extend(
            [
                "",
                "## 首次观察",
                "",
                "| 证券 | 观察日 | 当时判断 | 成立逻辑 | 四年参考价 |",
                "|---|---|---|---|---:|",
            ]
        )
        for c in cases:
            price = f"{c['reference']:.2f}" if c["reference"] is not None else "缺资料"
            lines.append(
                f"| {c['symbol']} | {c['day']} | {c['decision']} | {'、'.join(c['matches']) or '无'} | {price} |"
            )
    if any(valid.values()):
        lines.extend(
            [
                "",
                "## 到期对照",
                "",
                "经营看同期滚动扣非金额增加次数。含息股票回报按固定期限复利 8% 和实际持有天数折算年化 8% 分别核对，回撤按每日收盘计算。逻辑重合，分组不能相加。",
                "",
            ]
        )
        for term, available in valid.items():
            if not available:
                continue
            lines.extend([f"### {TERMS[term]}", ""])
            groups: dict[str, list] = {"全部": available}
            for c in available:
                for name in c["matches"]:
                    groups.setdefault(name, []).append(c)
                groups.setdefault("原判断为" + c["decision"], []).append(c)
                price = c["reference"]
                group = (
                    "无法估价"
                    if price is None
                    else "不高于四年参考价"
                    if c["close"] <= price
                    else "高于四年参考价"
                )
                groups.setdefault(group, []).append(c)
            for group, s in groups.items():
                metrics = [c["results"][term] for c in s]
                if term.startswith("op"):
                    text = f"扣非利润增加 {sum(m['improved'] for m in metrics)}/{len(s)} 次"
                else:
                    wins = sum(m["cagr"] >= GOAL for m in metrics)
                    actual = sum(m["actual_cagr"] >= GOAL for m in metrics)
                    losses = sum(m["cagr"] < 0 for m in metrics)
                    dd = median(m["drawdown"] for m in metrics)
                    text = f"固定期限达标 {wins}/{len(s)} 次，实际年化达标 {actual}/{len(s)} 次，亏损 {losses}/{len(s)} 次，最大回撤中位数 {dd:.2f}%"
                lines.append(f"- {group}，{text}。")
            lines.append("")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "review"))
    parser.add_argument("--catalog", type=Path, help="核实后续结果的本地发布目录文件")
    parser.add_argument("--financial", type=Path, help="与发布批次一致的财务库")
    args = parser.parse_args()
    if bool(args.catalog) != bool(args.financial) or (
        args.catalog and args.action != "review"
    ):
        parser.error("仅在 review 时同时提供 --catalog 与 --financial")
    state = runtime_path(Path(".stock_robot"), "latest-research")
    try:
        state.mkdir(parents=True, exist_ok=True)
        batch = None
        if args.catalog:
            batch = Release.open(args.catalog), FinancialHistory(args.financial)
        with (
            FileLock(state / "update.lock", timeout=0),
            closing(sqlite3.connect(state / "latest.sqlite")) as con,
        ):
            store = Store(con)
            now = datetime.now(CHINA)
            if args.action == "start":
                start(store, now)
            result = review(store, now, batch)
            key = result["protocol"]["id"]
            path = Path("reports/stock/forward") / f"{key}.md"
            _write(
                state / "forward" / f"{key}.json",
                json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2),
            )
            _write(path, markdown(result))
            print(path.resolve())
            print(f"前瞻候选 {len(result['cases'])}，排除 {result['excluded']}")
    except (
        OSError,
        ValueError,
        Timeout,
        sqlite3.Error,
        KeyError,
        TypeError,
        zlib.error,
    ) as exc:
        print(f"前瞻复核失败　{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
