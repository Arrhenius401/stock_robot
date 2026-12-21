"""深度事实报告的分红与历史回放。保留四列主表，历史样本不参与交易判断。"""

from decimal import Decimal
from statistics import median

from stock_robot.analysis.deep_holding import cash_sum, segment, windows
from stock_robot.analysis.deep_replay import (
    TOLERANCE,
    Observation,
    business_replay,
    valuation_replay,
)
from stock_robot.analysis.deep_returns import Window
from stock_robot.data.providers.deep_distributions import annual
from stock_robot.data.providers.deep_facts import Facts
from stock_robot.data.providers.deep_holding import MARKETS, Holding, month

Rows = dict[int, tuple[str, str]]


def _coverage(f: Facts, rows: Rows) -> None:
    # 结合年度财务与分派记录核对股息覆盖，判断依据随市场和可用字段调整。
    p = annual(f)
    v = f.distribution
    if (
        not p
        or not v
        or v.symbol != f.security.symbol
        or (v.start, v.end) != (p.start, p.end)
    ):
        return
    if v.eps is not None and f.security.market == "CN" and p.currency == "CNY":
        rows[31] = (
            "每股收益覆盖派息" if v.eps >= v.paid else "每股收益不足以覆盖派息",
            f"{p.end.year} 财年基本每股收益 {v.eps:g} 元，按东财实施方案每股派息 {v.paid:g} 元。按财年归属，现金覆盖待核实。",
        )
    elif p.cash is not None and (
        (f.security.market == "US" and p.currency == "USD")
        or (f.security.market == "HK" and p.currency == "CNY")
    ):
        # 银行、保险和无法核对行业的美股不能用经营现金流代替可分配现金。
        if (
            f.security.market == "US"
            and v.capex is None
            and (
                not f.peers
                or f.peers.symbol != v.symbol
                or f.peers.day != f.day
                or f.peers.use_roe
            )
        ):
            return
        cash = p.cash
        label = "经营现金流"
        if v.capex is not None:
            cash -= v.capex
            label = "扣除资本开支后的经营现金流"
        status = "覆盖派息" if cash >= v.paid else "未覆盖派息"
        detail = f"截至 {p.end} 的财年，{label}为已付股息的 {cash / v.paid:.2f} 倍（{v.source}）。"
        if v.capex is None:
            detail += "资本开支未核全。"
        rows[31] = (
            ("扣除资本开支后" if v.capex is not None else label) + status,
            detail,
        )


def _dividends(f: Facts, h: Holding, rows: Rows, gaps: Rows) -> None:
    # 分开组织整年派息记录和最近持有窗口的股息贡献，缺少月末价格时保留缺口说明。
    year = h.day.year
    amounts = [cash_sum(h, y * 12 + 12) for y in range(year - 3, year)]
    if all(v is not None for v in amounts):
        paid = [v for v in amounts if v is not None]
        n = sum(x > 0 for x in paid)
        status = (
            "连续三年派息"
            if n == 3
            else f"三年中有 {n} 年派息"
            if n
            else "三年未见现金派息"
        )
        text = f"{year - 3}—{year - 1} 年按除息日折算，每股依次为 "
        text += (
            "、".join(f"{x:.4f}".rstrip("0").rstrip(".") for x in paid)
            + " "
            + MARKETS[h.market][2]
            + "。"
        )
        if paid[1] > 0:
            text += f"最近一年同比 {(paid[2] / paid[1] - 1) * 100:+.1f}%。"
        v = f.visible_valuation()
        if v and v.dividend_yield is not None:
            text += f"{v.dividend_yield_as_of} 股息率 {v.dividend_yield:.2f}%（{v.dividend_yield_basis or '快照'}）。"
        rows[30] = (status, text)
    elif 30 not in rows:
        gaps[30] = (
            "派息记录不完整",
            "近三个完整自然年中有月份无法核对，未按零派息处理。",
        )
    # 取两个完整年度的滚动现金股息，避免用今天的股息解释一年前的股价。
    last = month(h.day) - 1
    win = segment(h, last - 12, 12)
    if not win:
        gaps[32] = gaps[33] = (
            "近一年无法比较",
            "最近 12 个月的月末成交或除息记录未核全。",
        )
        return
    rows[33] = (
        f"近一年回报 {win.net:+.2f}%",
        f"{win.start} 至 {win.end}，价格贡献 {win.price:+.2f} 个百分点，现金股息贡献 {win.income:.2f} 个百分点。",
    )
    before = cash_sum(h, last - 12)
    after = cash_sum(h, last)
    start = h.months[last - 12].close
    end = h.months[last].close
    if before is None or after is None or not start or not end:
        gaps[32] = ("两期股息未核全", "需要两个连续 12 个月的派息和对应月末价格。")
    elif not before:
        rows[32] = ("上期未见现金派息", "起点前 12 个月未见现金股息，不计算股息增幅。")
    else:
        y0 = before / Decimal(str(start)) * 100
        y1 = after / Decimal(str(end)) * 100
        status = (
            "股价下跌推高股息率"
            if y1 > y0 and after <= before
            else "股息率上升且派息增加"
            if y1 > y0
            else "股息率未上升"
        )
        rows[32] = (
            status,
            f"{win.start} 与 {win.end} 的滚动一年股息率分别为 {y0:.2f}% 和 {y1:.2f}%，每股派息变化 {(after / before - 1) * 100:+.1f}%。",
        )


def _replay(
    rows: Rows, gaps: Rows, number: int, observations: list[Observation], reason: str
) -> None:
    """让记录不足、条件不符与已匹配的小样本各有明确的解释。"""
    candidates = [
        o for o in observations if o.match is not None and o.window is not None
    ]
    if not candidates:
        detail = (
            "没有对齐月末的历史正 PE、PB。"
            if number == 24
            else "未找到公告时点、上年同期与两年持有期均可核对的原报。"
        )
        gaps[number] = ("暂无可比起点", reason or detail)
        return
    matches = [o.window for o in candidates if o.match and o.window]
    if number == 24:
        condition = f"本股月末 PE、PB 与当前同源倍数相差均不超过 {TOLERANCE}%。历史曲线可能修订。"
    else:
        condition = "本股同财季收入和利润同比方向、盈亏状态一致。取公告后首个月末。"
    count = f"{len(candidates)} 个可比起点中匹配 {len(matches)} 个。"
    if not matches:
        rows[number] = ("未找到相似起点", condition + count)
    elif len(matches) < 3:
        examples = "、".join(f"{w.start} 买入后两年 {w.net:+.2f}%" for w in matches)
        rows[number] = (
            f"仅 {len(matches)} 个历史案例",
            condition + count + examples + "。",
        )
    else:
        rows[number] = (
            f"两年回报中位数 {median(w.net for w in matches):+.2f}%",
            condition
            + count
            + f"其中 {sum(w.net < 0 for w in matches)} 个两年后亏损。",
        )


def _statistics(
    f: Facts, h: Holding, rows: Rows, gaps: Rows, series: dict[int, list[Window]]
) -> None:
    # 用完整持有窗口汇总两年收益、回撤和回本情况，并用同一组样本回放估值与经营对比。
    two = series[24]
    n = len(two)
    if not two:
        for i in (24, 35, 36, 37, 38, 39, 40, 41):
            gaps[i] = ("无完整两年窗口", "缺少连续 25 个月末的有效价格和期间派息记录。")
        return
    _replay(rows, gaps, 24, *valuation_replay(f, two))
    _replay(rows, gaps, 40, *business_replay(f, h, two))
    losses = sum(w.net < 0 for w in two)
    worst = min(two, key=lambda w: w.net)
    rows[35] = (
        f"两年回报中位数 {median(w.net for w in two):+.2f}%",
        f"{two[0].start} 至 {two[-1].start} 共 {n} 个买入起点。持有 6、12、24 个月的回报中位数依次为 "
        + "、".join(f"{median(w.net for w in series[k]):+.2f}%" for k in (6, 12, 24))
        + "，未年化。",
    )
    rows[36] = (
        f"两年亏损 {losses}/{n} 次",
        "按 6、12、24 个月统计，亏损频率分别为 "
        + "、".join(f"{sum(w.net < 0 for w in series[k]) / n:.1%}" for k in (6, 12, 24))
        + "。",
    )
    draw = max(w.drawdown for w in two)
    rows[37] = (
        f"最深回撤 {draw:.2f}%",
        f"{n} 个两年窗口内，月末最大回撤的中位数为 {median(w.drawdown for w in two):.2f}%。未计月内低点。",
    )
    below = sum(w.underwater for w in two)
    recovered = [w.recovered for w in two if w.recovered is not None]
    rows[38] = (
        f"回本中位数 {median(recovered):g} 个月"
        if recovered
        else "两年内均未回本"
        if below
        else "月末未跌破本金",
        f"{below} 个窗口曾跌破本金，{below - len(recovered)} 个在期内未回本。只统计已回本窗口从买入到首次收复本金的月数。",
    )
    rows[39] = (
        f"最低两年回报 {worst.net:+.2f}%",
        f"{worst.start} 至 {worst.end}，价格贡献 {worst.price:+.2f} 个百分点，现金股息贡献 {worst.income:.2f} 个百分点。",
    )
    groups = []
    for label in ("上涨", "震荡", "下跌"):
        values = [w.net for w in two if w.market == label]
        if values:
            groups.append(f"{label} {len(values)} 次 {median(values):+.2f}%")
    if len(groups) >= 2:
        rows[41] = (
            "按买入前走势分组",
            f"按买入前半年{MARKETS[h.market][1]}走势分组，涨跌幅在 ±5% 内为震荡。各组两年回报中位数为"
            + "、".join(groups)
            + "。",
        )
    else:
        gaps[41] = ("市场环境样本不足", "没有至少两种可核对买入前半年指数走势的环境。")


def holding_rows(
    f: Facts, rows: Rows, *, samples: dict[int, list[Window]] | None = None
) -> tuple[Rows, str]:
    """经营覆盖与历史行情相互独立，缺少其中一种仍可保留另一种证据。"""
    gaps: Rows = {
        31: ("派息覆盖待核实", "缺少同一财年的实际派息及对应盈利或现金流。"),
    }
    _coverage(f, rows)
    if 31 not in rows and f.distribution and f.peers and f.peers.use_roe:
        gaps[31] = (
            "需核对资本约束",
            "银行和保险公司的经营现金流不能单独说明可分配金额。",
        )
    h = f.holding
    if (
        not h
        or h.market != f.security.market
        or h.symbol != f.security.symbol
        or h.day != f.day
        or h.day != f.cutoff
        or not f.close
        or h.close != float(f.close)
        or any(month(v.day) != k or k >= month(h.day) for k, v in h.months.items())
    ):
        for i in (24, 32, 33, 35, 36, 37, 38, 39, 40, 41):
            gaps[i] = (
                "持有期未核实",
                "未取得与本次收盘一致的月末价格、公司行动及市场基准。",
            )
        return gaps, ""
    _dividends(f, h, rows, gaps)
    series = windows(h)
    _statistics(f, h, rows, gaps, series)
    if samples is not None and series[24]:
        samples.update(series)
    supplement = (
        "，腾讯港股日线补核月末成交"
        if any(k.startswith("腾讯") for k in h.receipts)
        else ""
    )
    note = f"持有期回放　{h.record.source}{supplement}。最多取 48 个已有两年记录的月末起点。窗口重叠，缺月剔除。现金股息不再投资，不计税费。"
    if h.conflicts:
        note += f"有 {len(h.conflicts)} 个日期的公司行动或价格对账未通过，剔除跨越这些日期的区间。"
    return gaps, note
