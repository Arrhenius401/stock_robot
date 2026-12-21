"""深度分析 Markdown 阅读版。名称仅作展示，不参与判断和前瞻入组。"""

import json
import os
import re
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from stock_robot.core.paths import runtime_path
from stock_robot.data.storage.source_files import json_digest
from stock_robot.report.builder import _QUALITY_STATUS, _quality_range
from stock_robot.report.content import _plain, display_text
from stock_robot.report.deep_research import CHAPTERS, clean

EDITION = "deep-reading-v4"


def table(columns, rows, title="") -> str:
    lines = [f"### {title}", ""] if title else []
    for row in [columns, ["---"] * len(columns), *rows]:
        lines.append("| " + " | ".join(map(clean, row)) + " |")
    return "\n".join(lines)


def chapter(c: dict) -> str:
    rows = [
        [r["number"], r["item"], r["evidence"], "**" + r["result"] + "**"]
        for r in c["items"]
    ]
    return f"## {c['title']}\n\n" + table(
        ["编号", "分析项目", "分析依据", "分析结果"], rows
    )


def coverage(rows, limits: list[tuple[str, str]]) -> str:
    """两种报告都走普通个股与指数共用的状态和缺失值映射。"""
    names = [title.split("、", 1)[1] for title in CHAPTERS]
    body = "## 九、数据覆盖与时效\n\n" + table(
        ["章节", "状态", "数据范围／截至", "主要来源"],
        [
            [
                name,
                _QUALITY_STATUS[status],
                _quality_range(sample or "未记录", str(cutoff or "")),
                source or "未记录",
            ]
            for name, (status, sample, cutoff, source) in zip(names, rows, strict=True)
        ],
    )
    # 只允许固定类别进入加粗标题，外部来源的描述仍须脱敏和转义。
    categories = (
        "财务报表",
        "偿债能力",
        "行业分类",
        "估值数据",
        "同行比较",
        "分红记录",
        "分红能力",
        "历史回放",
        "行情数据",
        "资料核验",
    )
    grouped: dict[str, list[str]] = {}
    for category, value in limits:
        detail = " ".join(display_text(value).splitlines()).strip().rstrip("。")
        if detail:
            key = category if category in categories else "资料核验"
            grouped.setdefault(key, []).append(detail)
    if not grouped:
        return body
    lines = ["> **数据限制**", ">"]
    for category in categories:
        if category in grouped:
            details = list(dict.fromkeys(grouped[category]))
            if (
                category == "财务报表"
                and len(details) > 1
                and details[0] in ("公告日期未核实", "未明确合并报表范围")
                and details[1].startswith("缺少")
            ):
                details[:2] = ["，".join(details[:2])]
            text = "。".join(details)
            lines.append(f"> **{category}** · {_plain(text)}。")
    return body + "\n\n" + "  \n".join(lines)


def holding_section(rows: list, starts: list[str]) -> str:
    """列出有效起点的范围。各持有期缺数据时，以表中实际分母为准。"""
    summary = table(
        [
            "持有月数",
            "买点数¹",
            "回报中位数",
            "亏损次数",
            "最低回报",
            "最高回报",
            "回撤中位数",
            "最大回撤",
        ],
        rows,
        "持有期回报与回撤",
    )
    return (
        summary
        + "\n\n"
        + f"¹ 选取能观察满两年的最近至多 48 个月末，本次有效买点从 {starts[0]} 至 {starts[-1]}。按每月最后一个交易日收盘价模拟买入，同一批起点分别持有 6、12、24 个月。缺报价或停牌剔除相关窗口，不另补买点。股息留存，按可比股本计算，不计税费。窗口重叠，历史频率不代表未来概率。"
    )


def _quality(r: dict) -> str:
    m, day, live = r["metrics"], r["as_of"], r["latest"]
    local = "沪深 300 本地发布库"
    quote, financial = ("BaoStock", "东方财富") if live else (local, local)
    holding = m["holding"]
    count = m["peer_count"]
    pe, pb = m["valuation_days"]
    notes = r["coverage_notes"]
    report = m["period"]
    limits = []
    industry_date = ""
    fallback = False
    # 冻结输入的覆盖备注同时含正常统计和异常，只提取有实际影响的部分。
    for note in notes:
        if note.startswith("申万一级行业表更新至 "):
            industry_date = note.removeprefix("申万一级行业表更新至 ").rstrip("。")
        elif "申万" in note and ("沿用" in note or "失败" in note):
            fallback = True
            if "沿用" in note and "失败" in note:
                note = "申万行业在线核验失败，沿用最近一次核验结果"
            limits.append(("行业分类", note))
        elif note.startswith("月末排期未确认"):
            limits.append(("历史回放", note))
        elif note.startswith("同行共 "):
            excluded = re.findall(
                r"(停牌或无成交|报告期不同|取数失败) ([1-9]\d*) 家", note
            )
            if excluded:
                limits.append(
                    (
                        "同行比较",
                        "、".join(f"{k} {n} 家" for k, n in excluded),
                    )
                )
    for warning in r["warnings"]:
        if warning != "最新报告有字段缺失" or not m["missing"]:
            if warning.startswith("来源未标明合并范围"):
                warning = "未明确合并报表范围"
            limits.append(("财务报表", warning))
    missing: list[str] = m["missing"]
    if missing:
        fields = {
            "revenue": "营业收入",
            "total_revenue": "营业总收入",
            "profit": "归母利润",
            "adjusted": "扣非利润",
            "cashflow": "经营现金流",
            "assets": "总资产",
            "equity": "权益合计",
            "parent_equity": "归母权益",
            "shares": "总股本",
            "eps": "基本每股收益",
        }
        limits.append(
            (
                "财务报表",
                "缺少" + "、".join(fields.get(k, k) for k in missing) + "数据",
            )
        )
    for issue in r["issues"]:
        name = (
            "分红记录"
            if "分红送转" in issue
            else "行情数据"
            if "日线" in issue
            else "行业分类"
            if "申万" in issue
            else "同行比较"
        )
        limits.append((name, issue))
    chapters = r["chapters"]
    items = {int(item["number"]): item for c in chapters for item in c["items"]}

    def available(*numbers: int) -> bool:
        return all(items[i]["data_status"] == "可用" for i in numbers)

    def financial_status(*numbers: int) -> str:
        return (
            "unavailable" if not report else "ok" if available(*numbers) else "partial"
        )

    if r["history_version"]:
        history = "、沪深 300 历史研究库"
    else:
        history = ""
    combined = quote + "、" + financial if live else local
    years = chapters[0]["tables"]
    span = f"{len(years[0]['rows'])} 个年度同期的近四季数据" if years else ""
    if m["notice"]:
        span += f"，最新公告 {m['notice']}"
    if m["ordinary"] and report:
        limits.append(
            (
                "偿债能力",
                "缺少短债到期表和受限资金明细，无法核实到期可用现金",
            )
        )
        limits.append(
            (
                "分红能力",
                "缺少同期资本开支和实际派息总额，无法核实自由现金流能否覆盖派息",
            )
        )
    if m["no_match"]:
        limits.append(
            (
                "同行比较",
                "缺少盈利率相近且估值有效的同行，无法在相近盈利水平下比较估值",
            )
        )
    peer_info = f"{count} 家同期同行，{m['growth_peers']} 家增速可比"
    if industry_date:
        peer_info += "，行业表更新至 " + industry_date
    year = int(day[:4])
    dividend = f"{year - 3}—{year - 1} 年派息" if m["dividends"] else "派息记录不全"
    if available(33):
        dividend += "，近一年含息回报"
    overview = (
        day
        + " "
        + ("收盘价" if m["traded"] else "收盘价未核实")
        + ("、当日成分" if m["member"] else "、成分未核实")
    )
    if report:
        overview += "，财报期末 " + report
    if m["history_cutoff"]:
        overview += "，历史统计截至 " + m["history_cutoff"]
    rows = [
        (financial_status(1, 2, 4, 5), span, report, financial),
        (
            financial_status(6, 7, 8, 9),
            "单季同比及近四季增长" if report else "",
            report,
            financial + history,
        ),
        (
            "partial" if report else "unavailable",
            "财报风险指标，短债覆盖待核实" if report else "",
            report,
            financial + history,
        ),
        (
            "ok" if min(pe, pb) >= 120 else "insufficient_sample",
            f"市盈率 {pe} 日，市净率 {pb} 日",
            day if m["traded"] else "",
            combined + history,
        ),
        (
            "insufficient_sample"
            if count < 5
            else "partial"
            if fallback or m["growth_peers"] < count or r["industry"] == "未分类"
            else "ok",
            peer_info,
            report,
            "申万、" + combined if live else local,
        ),
        (
            "partial" if m["dividends"] or available(33) else "unavailable",
            dividend,
            holding["cutoff"] if available(33) else "",
            combined,
        ),
        (
            "insufficient_sample"
            if not holding["count"]
            else "ok"
            if available(40, 41) and m["benchmark"]
            else "partial",
            f"{holding['count']} 个有效两年期买点",
            holding["cutoff"],
            combined + history,
        ),
        (
            "ok"
            if m["member"] and m["traded"] and m.get("price") and m["history_cutoff"]
            else "partial",
            overview,
            "",
            "中证指数、前七章资料" if live else local,
        ),
    ]
    return coverage(rows, limits)


def _names(r: dict, codes: list[str]) -> dict[str, str]:
    """冻结结果只含同行代码。仅用同日成分表或同批次历史财报补名称。"""
    try:
        if r["latest"]:
            from stock_robot.data.storage.research_store import VERSION

            path = (
                runtime_path(Path(".stock_robot"), "latest-research") / "latest.sqlite"
            )
            if not path.is_file():
                return {}
            with closing(
                sqlite3.connect(
                    path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1
                )
            ) as con:
                row = con.execute(
                    "SELECT payload,digest FROM inputs WHERE key='members:'"
                ).fetchone()
            if row:
                entry = json.loads(row[0])
                names = entry["data"]
                if (
                    json_digest(entry) == row[1]
                    and entry["key"] == "members:"
                    and entry["parser"] == VERSION
                    and entry["day"] == r["as_of"]
                    and isinstance(names, dict)
                    and names.get(r["symbol"]) == r["name"]
                ):
                    return {
                        code: names[code]
                        for code in codes
                        if isinstance(names.get(code), str)
                    }
            return {}
        from stock_robot.data.storage.financial_history import Release

        catalog = Path(
            os.environ.get(
                "STOCK_ROBOT_CATALOG",
                "../stock-robot-datasets/local/datasets/catalog.json",
            )
        )
        if not catalog.is_file():
            return {}
        release = Release.open(catalog)
        if release.digest != r["dataset"]:
            return {}
        with release.verified_connection() as con:
            result = {}
            for code in codes:
                row = con.execute(
                    "SELECT payload FROM financial_reports WHERE code=? AND notice<? ORDER BY period DESC LIMIT 1",
                    (code, r["as_of"]),
                ).fetchone()
                if row:
                    result[code] = json.loads(row[0]).get("SECURITY_NAME_ABBR") or "—"
            return result
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        return {}


def _peers(r: dict, t: dict) -> str:
    # 仅排序展示副本，统计仍使用全部有效同行。以表内精度比较，同距按代码排。
    own, *others = t["rows"]

    def distance(row):
        if "—" in (own[1], row[1]):
            return Decimal("Infinity"), row[0]
        return abs(Decimal(row[1].rstrip("%")) - Decimal(own[1].rstrip("%"))), row[0]

    selected = sorted(others, key=distance)[:5]
    names = _names(r, [row[0] for row in selected]) if selected else {}
    rows = [[r["name"], *own], *[[names.get(row[0]) or "—", *row] for row in selected]]
    criterion = (
        "扣非资产盈利率最接近的"
        if own[1] != "—" and all(row[1] != "—" for row in selected)
        else "按盈利率差距排序、缺值按代码补列的"
    )
    note = (
        f"本公司列在首行，另列{criterion} {len(selected)} 家同行。排名和估值仍按全部 {len(others)} 家同行中各项指标的有效样本计算。"
        if others
        else "暂无同期同行。"
    )
    return table(["名称", *t["columns"]], rows, "同期同行对比") + "\n\n" + note


def _price(m: dict) -> list[str]:
    req = m.get("requirements")
    if not req:
        return []
    return [
        "### 年化 8% 的盈利要求",
        f"按收盘价买入并持有四年，目标年化回报为 8%。以实际每股扣非利润 {req['actual']:.4f} 元为起点。固定股本和基准年股息，只改变期末市盈率。",
        table(
            ["期末扣非市盈率", "第四年每股扣非利润", "四年复合年增速"],
            [
                [
                    f"{multiple:.3f} 倍" + ("（基准）" if i == 1 else ""),
                    f"{eps:.3f} 元",
                    f"{growth:+.2f}%",
                ]
                for i, (multiple, eps, growth) in enumerate(req["cases"])
            ],
        ),
        f"若每股盈利保持不变，期末需约 {req['flat_multiple']:.2f} 倍。以上是达标条件，不能据此推断市场的唯一预期。",
    ]


def render(r: dict) -> str:
    """生成含八章分析、数据说明及必要附表的阅读版。"""
    m, chapters = r["metrics"], r["chapters"]
    ch = m["changes"]
    price = m.get("price")
    req = m.get("requirements")
    decision = r["decision"]
    parts = [
        f"# {r['name']}（{r['symbol']}）个股深度研究",
        f"{'收盘日' if r['latest'] else '历史观察日'} {r['as_of']}　｜　{r['industry']}　｜　报告期 {m['period'] or '未核实'}",
        f"**买入价值　{decision}。** {r['reason']}",
    ]
    quality = chapters[7]["items"][0]["result"]
    if "rate" in ch and "peer_rate" in ch:
        quality += f"。资产盈利率 {ch['rate']:.2f}%，同行中位数 {ch['peer_rate']:.2f}%"
    if "sales" in ch and "profit" in ch:
        quality += (
            f"。近四季营收同比 {ch['sales']:+.2f}%，扣非利润同比 {ch['profit']:+.2f}%。"
        )
    summary = [["企业质量", quality]]
    if price:
        change = price["change"]
        move = (
            f"下跌 {abs(change):.2f}%"
            if change < 0
            else f"上涨 {change:.2f}%"
            if change > 0
            else "变动 0%"
        )
        summary.append(
            [
                "价格与回报",
                f"收盘价 {price['close']:.2f} 元，四年年化 8% 参考价 {price['reference']:.2f} 元，相差 {abs(price['close'] - price['reference']):.2f} 元。从收盘价到参考价需{move}。基准年化回报 {price['base_return']:.2f}%。",
            ]
        )
    if req:
        trend = (
            f"近四季扣非利润总额同比 {ch['profit']:+.2f}%。" if "profit" in ch else ""
        )
        summary.append(
            [
                "盈利要求",
                f"基准股息和倍数下，要实现四年年化 8%，每股扣非利润需年均变化 {req['cases'][1][2]:+.2f}%。"
                + trend,
            ]
        )
    risk = r["holding_risk"]
    watch = (
        f"本季经营现金流同比 {ch['cash']:.2f}%，下期复查回款及支付节奏。"
        if ch.get("cash", 0) < 0
        else ""
    )
    summary.append(["持有风险", risk["result"] + "。" + risk["evidence"] + watch])
    parts.extend(
        [
            table(["重点", "判断与依据"], summary),
            "扣非利润指扣除非经常性损益后的归母净利润。参考价只反映测算假设，未来回报尚未独立验证。",
        ]
    )
    if r["issues"]:
        parts.append("**部分资料未核实，受影响的判断见第九章。**")
    appendix = []
    for i, c in enumerate(chapters, 1):
        parts.append(chapter(c))
        tables = c["tables"]
        if i == 1 and tables:
            if "margin" in ch and ch["margin"] > 0:
                parts.append(
                    f"近四季每 100 元收入对应 {ch['margin']:.2f} 元扣非利润。仅凭财务排名无法确认竞争优势能持续多久。"
                )
            parts.append(
                table(
                    tables[0]["columns"],
                    tables[0]["rows"],
                    "近五年同期表现（金额为亿元）",
                )
            )
        if i == 2 and tables:
            if "bridge" in m:
                total, sales, margin = m["bridge"]
                parts.append(
                    f"近四季扣非利润同比变化 {total / 1e8:+.2f} 亿元。按上年净利率估算，收入变化贡献 {sales / 1e8:+.2f} 亿元，净利率变化贡献 {margin / 1e8:+.2f} 亿元。量价和成本原因需查经营明细。"
                )
            parts.append(
                table(
                    tables[0]["columns"],
                    tables[0]["rows"][::-1],
                    "单季同比变化",
                )
            )
        if i == 5:
            appendix.extend(_peers(r, t) for t in tables)
        if i == 6 and price and price["dividend"] > 0:
            parts.append(
                "第 32 项按各端点前一完整年的实际派息计算。稳定分红逻辑另用三年平均派息及按盈利调整后的估算派息，股息率会有差异。"
            )
        if i == 7 and tables:
            parts.append(holding_section(tables[0]["rows"], m["holding"]["starts"]))
            parts.extend(c["notes"])
        elif i == 8:
            parts.append(
                table(
                    ["投资逻辑", "判断依据", "持有复查条件", "判断结果"],
                    [
                        [
                            t["name"],
                            t["evaluation"] + "。" + t["reason"],
                            t["invalid"]
                            if t["status"] not in ("资料不足", "模型不适用")
                            else "—",
                            "**" + t["status"] + "**",
                        ]
                        for t in r["theses"]
                    ],
                    "五种投资逻辑",
                )
            )
            parts.append(
                "五类均要求近四季扣非为正且未触发联合预警。多项可以同时成立，优质复利只评价质量。未通过买入条件不自动触发卖出。"
            )
            if price:
                parts.extend(_price(m))
                parts.append(
                    table(
                        tables[-1]["columns"],
                        tables[-1]["rows"],
                        "含息回报情景",
                    )
                )
                parts.append(c["notes"][-1])
                if req and price["dividend"] > 0:
                    parts.append(
                        f"**重新评估买入价值的条件**　仅股价变化时，约 {price['dividend_threshold']:.2f} 元对应调整后股息率 3%。这只是稳定分红的一项条件。若利润也下滑，参考价可能降得更快，需用新财报重算。"
                    )
                appendix.append(
                    table(
                        tables[1]["columns"],
                        tables[1]["rows"],
                        "不同回报率下的参考价（元）",
                    )
                )
                appendix.extend(c["notes"][2:-1])
        else:
            parts.extend(c["notes"])
    parts.append(_quality(r))
    if appendix:
        parts.extend(["## 附录｜同行与参考价", *appendix])
    return "\n\n".join(parts) + "\n"
