"""三市场深度分析的事实报告。与沪深 300 共用章节和项目编号，不共享判断。"""

from dataclasses import asdict
from decimal import Decimal
from itertools import pairwise

from stock_robot.analysis.deep_operations import (
    Change,
    Flow,
    comparable,
    history,
    recent_quarters,
)
from stock_robot.data.providers.deep_facts import Facts, Period, closed_through
from stock_robot.report.deep_holding import holding_rows
from stock_robot.report.deep_reading import chapter as render_chapter
from stock_robot.report.deep_reading import coverage, holding_section, table
from stock_robot.report.deep_research import (
    CHAPTERS,
    ENDS,
    LABELS,
    Chapter,
    Table,
    clean,
    holding_table,
)
from stock_robot.report.deep_valuation import (
    MIN_DAYS,
    MIN_PEERS,
    comparisons,
    history_position,
)


def money(value: Decimal, currency: str) -> str:
    """正文缩写大额数字，保留币种和正负号。原始精度留在快照中。"""
    unit = {"CNY": "元", "HKD": "港元", "USD": "美元"}.get(currency, " " + currency)
    for scale, prefix in ((10**8, "亿"), (10**4, "万")):
        if abs(value) >= scale:
            return f"{value / scale:,.2f} {prefix}{unit}"
    return (
        f"{value:,.2f}".rstrip("0").rstrip(".") + f" {unit}"
        if abs(value) >= 1
        else f"{value:,f} {unit}"
    )


def _direction(value: Decimal, base: Decimal) -> str:
    return "增加" if value > base else "减少" if value < base else "持平"


def _profit_change(value: Decimal, base: Decimal) -> str:
    if base < 0:
        if value > 0:
            return "扭亏为盈"
        if value == 0:
            return "由亏损转为盈亏平衡"
        return (
            "亏损收窄" if value > base else "亏损扩大" if value < base else "亏损持平"
        )
    if value < 0:
        return "转为亏损"
    return "利润" + _direction(value, base)


def _growth(value: Decimal, base: Decimal, unit: str) -> str:
    # 负基数、零基数或跨越盈亏线时列金额，避免把亏损扩大读成增长。
    if base <= 0 or value < 0:
        return "变动 " + money(value - base, unit)
    return f" {(value - base) * 100 / base:+.2f}%"


def _pace(rows: dict[int, tuple[str, str]], changes: list[Change]) -> None:
    # 用同口径季度变化呈现经营节奏，只有连续可比较的记录才计算增速方向。
    if not changes:
        return
    count = sum(c.both_up for c in changes)
    n = len(changes)
    note = (
        "单季金额含相邻累计数的差额。"
        if any(c.current.derived or c.prior.derived for c in changes)
        else ""
    )
    rows[7] = (
        f"{n} 季中 {count} 季同步增加" if n > 1 else "仅一季可比",
        (
            f"{changes[-1].current.start} 至 {changes[0].current.end}，逐季对照上年同期收入和利润。"
            if n > 1
            else "仅最新一季有同比对照，无法判断持续性。"
        )
        + note,
    )
    if n < 2:
        return
    now, last = changes[:2]
    if (
        min(now.prior.profit, last.prior.profit) <= 0
        or min(now.current.profit, last.current.profit) < 0
    ):
        rows[8] = (
            "利润增速不可比",
            f"上季{_profit_change(last.current.profit, last.prior.profit)}，本季{_profit_change(now.current.profit, now.prior.profit)}。涉及亏损或零基数。",
        )
        return
    rates = [(c.current.profit / c.prior.profit - 1) * 100 for c in (last, now)]
    before, after = rates
    direction = "上升" if after > before else "下降" if after < before else "持平"
    evidence = f"单季利润同比由 {before:+.2f}% 变为 {after:+.2f}%。"
    if (
        min(now.prior.revenue, last.prior.revenue) > 0
        and min(now.current.revenue, last.current.revenue) >= 0
    ):
        delta = (
            now.current.revenue / now.prior.revenue
            - last.current.revenue / last.prior.revenue
        ) * 100
        evidence += f"收入同比增速变化 {delta:+.2f} 个百分点。"
    rows[8] = ("利润增速" + direction, evidence)


def _trend(
    rows: dict[int, tuple[str, str]], periods: list[Period], series: list[Flow]
) -> None:
    # 用历史同期序列写经营趋势，按有足够记录的指标给出盈利和利润率说明。
    if len(series) < 2:
        return
    unit = periods[0].currency
    current, prior = series[:2]
    comparison = Change(current, prior)
    n = len(series)
    span = f"{series[-1].end.year} 至 {current.end.year} 年同期"
    profitable = sum(p.profit > 0 for p in series)
    margins = [p.margin for p in reversed(series) if p.margin is not None]
    stability = f"{span}，上年同期利润 {money(prior.profit, unit)}。"
    if n == 2:
        stability += "仅两期，不能判断长期稳定性。"
    elif len(margins) == n:
        stability += (
            f"同期利润率最高与最低相差 {max(margins) - min(margins):.2f} 个百分点。"
        )
    rows[2] = (f"{n} 期中 {profitable} 期盈利", stability)
    if len(margins) == n:
        delta = margins[-1] - margins[0]
        direction = "上升" if delta > 0 else "下降" if delta < 0 else "持平"
        rows[5] = (
            "利润率" + ("同比" if n == 2 else "较首期") + direction,
            f"{span}，利润占收入比例由 {margins[0]:.2f}% 变为 {margins[-1]:.2f}%。"
            + ("仅作同比对照。" if n == 2 else ""),
        )
    source = (
        "原报上年同期数"
        if periods[0].filing and periods[0].filing.comparison
        else f" {prior.start} 至 {prior.end}"
    )
    rows[6] = (
        f"收入{_direction(current.revenue, prior.revenue)}，{_profit_change(current.profit, prior.profit)}",
        f"对照{source}，收入同比{_growth(current.revenue, prior.revenue, unit)}，利润同比{_growth(current.profit, prior.profit, unit)}。",
    )
    effects = comparison.contributions()
    if effects:
        sales, margin = effects
        driver = "收入变化" if abs(sales) > abs(margin) else "利润率变化"
        if abs(sales) == abs(margin):
            result = "两项影响相抵" if sales * margin < 0 else "两项影响相同"
        else:
            result = driver + (
                "贡献较大" if current.profit > prior.profit else "拖累较大"
            )
        rows[9] = (
            result,
            f"按上年同期利润率，收入变化影响 {money(sales, unit)}，利润率变化影响 {money(margin, unit)}。合计 {money(current.profit - prior.profit, unit)}。",
        )
    # 只回答本公司过去怎样增长，不把同一公司的少量历史当作未来概率。
    if n >= 3:
        total = sum(Change(new, old).both_up for new, old in pairwise(series))
        rows[10] = (
            f"{n - 1} 次同比中 {total} 次同步增加",
            f"{span}，统计本公司收入和利润均增加的次数，含本期。",
        )
    else:
        rows[10] = ("仅一次同比", "只有本期与上年同期可比，无法判断增长是否反复出现。")


def _risks(
    rows: dict[int, tuple[str, str]],
    current: Period,
    prior: Period | None,
    series: list[Flow],
    changes: list[Change],
) -> None:
    """仅描述已经发生的同比变化。累计同比不能证明连续单季走弱或恢复。"""
    unit = current.currency
    pair = changes[0] if changes else None
    if not pair and len(series) >= 2:
        pair = Change(series[0], series[1])
    if pair:
        a, b = pair.current, pair.prior
        span = "单季" if changes else "报告期"
        rows[12] = (
            f"{span}收入{_direction(a.revenue, b.revenue)}，{_profit_change(a.profit, b.profit)}",
            f"{a.start} 至 {a.end}，收入同比{_growth(a.revenue, b.revenue, unit)}，利润同比{_growth(a.profit, b.profit, unit)}。",
        )

    # 原报同比列优先。不能把半年现金流误标为某一季的流量。
    comp = current.filing.comparison if current.filing else None
    previous = comp.cash if comp else prior.cash if prior else None
    cash, span = current.cash, "报告期"
    if (
        changes
        and changes[0].current.cash is not None
        and changes[0].prior.cash is not None
    ):
        cash, previous, span = changes[0].current.cash, changes[0].prior.cash, "单季"
    if cash is not None and previous is not None:
        rows[13] = (
            span + "经营现金流" + _direction(cash, previous),
            f"由上年同期 {money(previous, unit)} 变为 {money(cash, unit)}。",
        )

    # 只有累计金额可比时仍保留原有归母和扣非对照，并明确期间。
    net, delta = None, None
    span = "报告期"
    if (
        prior
        and current.adjusted is not None
        and prior.adjusted is not None
        and current.profit is not None
        and prior.profit is not None
    ):
        net = current.profit - prior.profit
        delta = current.adjusted - prior.adjusted
    if changes:
        a, b = changes[0].current, changes[0].prior
        if a.adjusted is not None and b.adjusted is not None:
            net, delta, span = a.profit - b.profit, a.adjusted - b.adjusted, "单季"
    if net is not None and delta is not None:
        rows[14] = (
            "归母与扣非反向变动" if net * delta < 0 else "未出现反向变动",
            f"{span}归母利润同比变动 {money(net, unit)}，扣非利润同比变动 {money(delta, unit)}。",
        )
    if len(changes) < 2:
        return
    latest, last = changes[:2]
    adj, base = latest.current.adjusted, latest.prior.adjusted
    before, old = last.current.adjusted, last.prior.adjusted
    if adj is not None and base is not None and before is not None and old is not None:
        evidence = f"上季扣非利润同比{_growth(before, old, unit)}，本季同比{_growth(adj, base, unit)}。"
        if old > 0 and base > 0:
            rows[11] = (
                "连续两季下降" if before < old and adj < base else "未连续两季下降",
                evidence,
            )
        else:
            rows[11] = ("扣非同比基数非正", evidence + "不据此判断连续下滑。")
    # 列示两季同比事实，不用普通利润替代扣非预警，不由此推断已走出低谷。
    if latest.current.profit <= 0:
        result = "本季仍未盈利" if last.current.profit <= 0 else "本季未盈利"
    elif last.current.profit <= 0:
        result = "本季恢复盈利"
    elif all(c.current.profit >= c.prior.profit for c in (last, latest)):
        result = "两季均盈利且同比未降"
    else:
        result = "两季均盈利，期间有同比下滑"
    rows[16] = (
        result,
        f"上季{_profit_change(last.current.profit, last.prior.profit)}，本季{_profit_change(latest.current.profit, latest.prior.profit)}。不能据此确认经营反转。",
    )


def _operations(rows: dict[int, tuple[str, str]], periods: list[Period]) -> None:
    # 先展示最新财期可用的经营事实，再用可比历史补同期趋势与季度节奏。
    if not periods:
        return
    current = periods[0]
    revenue, profit, cash = current.revenue, current.profit, current.cash
    unit = current.currency
    if revenue is not None and profit is not None:
        margin = (
            f"利润率 {100 * profit / revenue:.2f}%"
            if revenue > 0
            else "收入非正，不计算利润率"
        )
        rows[1] = (
            "本期盈利" if profit > 0 else "本期亏损" if profit < 0 else "本期盈亏平衡",
            f"本期收入 {money(revenue, unit)}，利润 {money(profit, unit)}。{margin}。",
        )
    if profit is not None:
        if current.adjusted is not None:
            diff = profit - current.adjusted
            rows[3] = (
                "归母利润高于扣非"
                if diff > 0
                else "归母利润低于扣非"
                if diff < 0
                else "归母与扣非相同",
                f"归母利润 {money(profit, unit)}，扣非利润 {money(current.adjusted, unit)}，差额 {money(diff, unit)}。",
            )
        else:
            amount = f"本期利润 {money(profit, unit)}。" if revenue is None else ""
            rows[3] = ("仅核实本期利润", amount + "未取得可比的扣非利润。")
    if cash is not None:
        evidence = f"本期经营现金流 {money(cash, unit)}。"
        if profit is not None and profit > 0:
            evidence += f"经营现金流与利润之比为 {cash / profit:.2f}。"
        rows[4] = (
            "经营现金净流入"
            if cash > 0
            else "经营现金净流出"
            if cash < 0
            else "经营现金净额为零",
            evidence,
        )
    series = history(periods)
    changes = recent_quarters(periods)
    matches = [p for p in periods[1:] if comparable(current, p)]
    prior = matches[0] if len(matches) == 1 else None
    _trend(rows, periods, series)
    _pace(rows, changes)
    _risks(rows, current, prior, series, changes)
    if prior is None:
        return
    if 2 not in rows and profit is not None and prior.profit is not None:
        rows[2] = (
            "仅两期利润可比",
            f"上年同期利润 {money(prior.profit, unit)}，本期 {money(profit, unit)}。",
        )


def _valuation(
    rows: dict[int, tuple[str, str]], data: Facts, days: dict[str, int]
) -> None:
    """在对应项目列一次估值，逐项保留日期，排除观察日之后的快照。"""
    v = data.visible_valuation()
    if v is None:
        return
    position = history_position(data, days=days)
    if position:
        rows[18] = position

    day, value = v.dividend_yield_as_of, v.dividend_yield
    if value is not None:
        basis = v.dividend_yield_basis or "口径未核实"
        rows[30] = (
            "仅有股息率快照",
            f"{day} 股息率 {value:.2f}%，{basis}。不据此推断连续派息。",
        )


def _context(
    rows: dict[int, tuple[str, str]],
    gaps: dict[int, tuple[str, str]],
    periods: list[Period],
    data: Facts,
) -> None:
    """补充本股能核实的事实。保留同行不足的状态，不套用沪深 300 交易条件。"""
    if not periods or periods[0].profit is None:
        return
    current = periods[0]
    profit = current.profit
    assert profit is not None
    group = history(periods)
    span = ""
    if len(group) >= 2:
        span = f"最近 {len(group)} 个财年同期中有 {sum(p.profit > 0 for p in group)} 期盈利。"
    rows[42] = (
        "仅核对盈利事实",
        f"本期利润 {money(profit, current.currency)}。"
        + span
        + "未据此评定长期经营质量。",
    )
    # 银行、保险需要资本与流动性指标。没有行业信息时不推断现金覆盖能力。
    known_industry = bool(
        data.peers
        and data.peers.symbol == data.security.symbol
        and data.peers.market == data.security.market
        and data.peers.industry
        and data.day == data.peers.day == data.cutoff
    )
    if not known_industry:
        quality = "同行分类未核实，不用经营现金流推断估值是否合理。"
    elif data.peers and data.peers.use_roe:
        quality = "需另查资本约束和资产质量。"
    elif current.cash is None:
        quality = "缺少同期经营现金流。"
    elif profit > 0:
        quality = f"本期经营现金流为利润的 {current.cash / profit:.2f} 倍。"
    else:
        quality = "本期利润非正，现金流与利润的比值不适合评价盈利质量。"
    source = rows if 21 in rows else gaps
    if 21 in source:
        title, basis = source[21]
        source[21] = (title, quality + basis)
    concerns = []
    if profit <= 0:
        concerns.append(f"本期利润 {money(profit, current.currency)}")
    if len(group) >= 2 and group[0].profit < group[1].profit:
        concerns.append(
            f"利润较上年同期减少 {money(group[1].profit - group[0].profit, current.currency)}"
        )
    if (
        current.cash is not None
        and current.cash < 0
        and known_industry
        and data.peers
        and not data.peers.use_roe
    ):
        concerns.append(f"经营净现金为 {money(current.cash, current.currency)}")
    if 20 in rows:
        change = rows[6][0] + "。" if 6 in rows else "缺少可比的同期经营数据。"
        rows[22] = (
            "仅核对估值与经营变化",
            rows[20][0]
            + "。"
            + change
            + "尚不能判断折价能否持续或是否存在低估值陷阱。",
        )
    rows[45] = (
        "经营变化需复查" if concerns else "反对依据待核实",
        "。".join(concerns) + "。这些变化不能单独决定买卖。"
        if concerns
        else quality + "缺少经验证的价格条件，不能排除估值风险。",
    )


def build_facts(data: Facts) -> str:
    """逐项列明能核实的事实。空缺、缺少可比对象与未验证规则分开。"""
    security = data.security
    cutoff = data.cutoff or closed_through(security, data.fetched)
    if (data.day and data.day > cutoff) or (
        data.valuation and data.valuation.symbol != security.symbol
    ):
        raise ValueError("行情日期或估值证券不匹配")
    limit = data.observation
    periods = data.periods
    if any(
        p.end > limit
        or p.start > p.end
        or (p.filed and p.filed >= limit)
        or (p.revised and p.revised >= limit)
        for p in periods
    ):
        raise ValueError("财报期间或可见日期不匹配")
    # 旧版港股快照也可能带有折算金额，不能在重建时恢复为原币事实。
    if security.market == "HK":
        periods = [
            p
            if p.currency == "CNY" or p.has_original(security.symbol)
            else p.model_copy(
                update={
                    "revenue": None,
                    "profit": None,
                    "cash": None,
                    "adjusted": None,
                    "quarter": None,
                }
            )
            for p in periods
        ]
    chapters = [Chapter(title) for title in CHAPTERS]
    current = periods[0] if periods else None
    facts: dict[int, tuple[str, str]] = {}
    _operations(facts, periods)
    days: dict[str, int] = {}
    _valuation(facts, data, days)
    counts: dict[str, int] = {}
    peer_gaps, peer_note = comparisons(data, facts, counts=counts)
    samples = {}
    holding_gaps, holding_note = holding_rows(data, facts, samples=samples)
    if data.day and data.close:
        currency = (
            security.counter if security.counter != "未核实" else "报价币种未核实"
        )
        basis = f"，{data.quote_basis}" if data.quote_basis else ""
        facts[43] = (
            "仅核实收盘价",
            f"{data.day} 收盘 {data.close}（{currency}）{basis}。未测算合理买入价。",
        )
    _context(facts, peer_gaps, periods, data)
    if current and current.cash is not None and current.profit is not None:
        facts[34] = (
            "利润与经营现金方向相反"
            if current.cash * current.profit < 0
            else "仅核对经营现金流",
            "仅凭本期利润和经营现金流无法判断持有风险。",
        )
    chapters[-1].tables.append(
        Table(
            "五种投资逻辑",
            ["投资逻辑", "尚需核实", "判断结果"],
            [
                [name, why, "**未评估**"]
                for name, why in (
                    ("周期修复", "同口径行业利润周期"),
                    ("困境反转", "连续单季可比盈利和反转条件"),
                    ("稳定分红", "逐次派息、股本变化与现金覆盖"),
                    ("优质成长", "持续增长与同类企业盈利率"),
                    ("低估价值", "正估值倍数与同类企业基准"),
                )
            ],
        )
    )
    # 事实层不能复用 A 股扣非模型、历史收益频率或交易实验。
    requirements = {
        1: "本期可核实的收入和利润",
        2: "两期可比利润",
        5: "两期同口径利润和正收入",
        11: "连续两季及上年同季的单季扣非利润",
        12: "两期同口径收入和利润",
        14: "两期同口径的归母和扣非利润",
        16: "连续两季及上年同季的可比利润",
        18: "有明确日期的市盈率或市净率",
        30: "不晚于观察日的股息率或完整派息记录，未按零派息处理",
        34: "同一期间的利润与经营现金流",
        3: "原表利润及其定义",
        4: "与利润表同期的经营现金流",
        6: "去年同期同币种、同会计口径的收入和利润",
        7: "本季与上年同季的独立金额，累计数须能按相邻期间拆分",
        8: "连续两季的单季同比数据",
        9: "两期同口径利润和正收入，才能拆分利润变动",
        10: "本公司连续财年同期的收入与利润",
        13: "同期同口径的两期经营现金流",
    }
    # 事实报告未执行的计算、缺少的历史样本和未经验证的规则分别说明。
    # 缺少股价或利润时，仍要交代即使取到数据也未开放的判断。
    limits = {
        15: (
            "未计算短债覆盖率",
            "缺少短债到期结构及可动用资金明细。",
            "缺资料",
            "未实现",
        ),
        17: (
            "缺少可比样本",
            "尚未将同类企业的公告与下一财季的盈利变化配对。",
            "缺少样本",
            "未统计",
        ),
        22: (
            "未计算",
            "尚未联合检查低估值与经营恶化。仅凭低倍数无法排除风险。",
            "未实现",
            "未计算",
        ),
        23: (
            "未计算背离程度",
            "尚未对齐股本变化、股价区间与当时已公告的利润。",
            "未实现",
            "未计算",
        ),
        42: (
            "未取得本期利润",
            "缺少可核实的盈利记录。尚未评价企业质量。",
            "缺资料",
            "未评估",
        ),
        43: (
            "未取得收盘价",
            "缺少已收盘且有成交的价格。未测算合理买入价。",
            "缺资料",
            "未计算",
        ),
        44: (
            "未评估买入理由",
            "尚未逐项判断五种投资逻辑是否成立。",
            "未实现",
            "未评估",
        ),
        45: (
            "未评估反对依据",
            "尚未结合经营、估值与现金流核对买入理由。",
            "未实现",
            "未评估",
        ),
        46: (
            "缺少可比样本",
            "没有按同一买入规则入组且已到期的收益样本。",
            "缺少样本",
            "未统计",
        ),
        47: (
            "暂不能判断",
            "参考价与入场规则对本类企业的适用性尚未验证。",
            "未评估",
            "未验证",
        ),
        48: (
            "无原买入条件可复核",
            "本报告未确定买入理由，无法判断哪些变化会使其失效。",
            "缺少前提",
            "未评估",
        ),
        49: (
            "暂不能判断",
            "五种投资逻辑与买入价格条件尚未针对本组企业独立验证。",
            "未评估",
            "未验证",
        ),
    }
    for i, label in enumerate(LABELS, 1):
        chapter = next(j for j, n in enumerate(ENDS) if i <= n)
        if i in facts:
            result, evidence = facts[i]
            status, scope = "可用", "事实核对"
        elif i in peer_gaps:
            result, evidence = peer_gaps[i]
            status, scope = "不可比", "事实核对"
        elif i in holding_gaps:
            result, evidence = holding_gaps[i]
            status, scope = "不可比", "事实核对"
            if i == 31 and data.distribution and data.peers and data.peers.use_roe:
                # 银行和保险的可分配金额不能单靠普通企业现金流口径判断。
                status = "模型不适用"
        elif i == 18:
            result, evidence = "估值待核实", "未取得截至观察日的市盈率或市净率。"
            status, scope = "缺资料", "事实核对"
        elif (
            security.market == "HK"
            and current
            and current.currency != "CNY"
            and not current.has_original(security.symbol)
            and i in (1, 3, 4)
        ):
            result, evidence = (
                "原币金额待核实",
                {
                    1: "报表金额可能已折算，无法确认收入和利润的原币数值。",
                    3: "暂不比较利润口径。",
                    4: "暂不判断经营现金净流向。",
                }[i],
            )
            status, scope = "缺资料", "事实核对"
        elif i in (11, 14) and current and current.adjusted is None:
            result, evidence = (
                "扣非口径待核实",
                "未取得可比的扣非利润，不能用普通净利润替代。",
            )
            status, scope = "缺资料", "事实核对"
        elif i in requirements:
            needs_pair = i in (2, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 16)
            result, evidence = (
                "暂无法比较" if needs_pair else "未取得",
                "需要" + requirements[i] + "。",
            )
            status, scope = (
                ("不可比" if needs_pair else "缺资料"),
                "事实核对",
            )
        else:
            result, evidence, status, scope = limits[i]
        chapters[chapter].items.append(
            {
                "number": f"{i:02d}",
                "item": label,
                "result": result,
                "evidence": evidence,
                "data_status": status,
                "rule": "",
                "evidence_scope": scope,
            }
        )
    title = (
        f"{clean(data.name)}（{security.symbol}）个股深度研究"
        if data.name and data.name != security.symbol
        else f"{security.symbol} 个股深度研究"
    )
    meta = [security.market, f"收盘日 {data.day}" if data.day else "收盘价未核实"]
    if current:
        meta.extend(
            [
                f"报告期 {current.start} 至 {current.end}（{current.kind}）",
                f"公告日 {current.filed}" if current.filed else "公告日未核实",
            ]
        )
    # 只引用已经通过市场、时点和币种校验的行，财年分红与当期经营分开。
    summary = [["经营变化", facts.get(6, facts.get(1, ("本期经营数据待核实", "")))[0]]]
    if peer_note and data.peers and data.peers.use_roe:
        summary.append(
            ["金融企业", "需核对资本约束和资产质量，不能用经营现金流判断可分配金额。"]
        )
    elif 13 in facts:
        summary.append(["现金变化", "。".join(facts[13])])
    if 31 in facts:
        summary.append(["派息覆盖", "。".join(facts[31])])
    if 45 in facts:
        summary.append(["复查重点", facts[45][1]])
    parts = [
        f"# {title}",
        "　｜　".join(meta),
        "**买入价值　暂不能判断。** 本报告仅核对事实，未运行五种买入逻辑及参考价模型。",
        table(["重点", "事实与限制"], summary),
    ]
    if data.gaps:
        parts.append("**部分资料未核实，受影响的判断见第九章。**")
    for i, section in enumerate(chapters, 1):
        parts.append(render_chapter(asdict(section)))
        if i == 7 and samples:
            parts.append(
                holding_section(
                    holding_table(samples).rows, [w.start for w in samples[24]]
                )
            )
        parts.extend(table(**asdict(t)) for t in section.tables)
        parts.extend(section.notes)

    def source(key: str) -> str:
        return data.sources.get(key, "").split(" · ")[0].split(" https://")[0]

    pool, holding, dist = data.peers, data.holding, data.distribution
    financial_source = source("财报")
    if current and current.has_original(security.symbol) and current.filing:
        pages = "、".join(str(n) for n in current.filing.pages)
        financial_source = f"[港交所原报第 {pages} 页]({current.filing.url})"

    # 不展示一般口径和采集过程。只从已核实的回放、同行快照引用异常。
    limits = []
    for gap in data.gaps:
        dimension = next(
            (
                name
                for key, name in (
                    ("历史行情", "历史回放"),
                    ("行情", "行情数据"),
                    ("估值", "估值数据"),
                    ("股息", "分红记录"),
                    ("同行", "同行比较"),
                    ("原报", "财务报表"),
                    ("财报", "财务报表"),
                    ("报表", "财务报表"),
                    ("现金流", "财务报表"),
                )
                if key in gap
            ),
            "资料核验",
        )
        limits.append((dimension, gap.replace("，详见原币财务表", "")))
    if current and not current.filed:
        limits.append(("财务报表", "公告日期未核实"))
    if data.day and security.counter == "未核实":
        limits.append(("行情数据", "报价币种未核实，不能直接与报表金额比较"))
    if holding_note and holding and holding.conflicts:
        limits.append(
            (
                "历史回放",
                f"{len(holding.conflicts)} 个日期的公司行动或价格对账未通过，已剔除相关持有区间",
            )
        )
    if holding_note and 35 in holding_gaps:
        limits.append(("历史回放", holding_gaps[35][1]))
    if current:
        if current.adjusted is None:
            limits.append(("财务报表", "缺少可比扣非利润数据"))
        limits.append(
            ("偿债能力", "缺少短债到期结构及可动用资金明细，无法核实短债覆盖率")
        )
    if 30 in facts and facts[30][0] == "仅有股息率快照":
        limits.append(("分红记录", "仅取得股息率快照，无法确认派息连续性"))
    if 31 not in facts:
        limits.append(("分红能力", holding_gaps[31][1]))
    if holding_note and 40 in holding_gaps:
        reason = holding_gaps[40][1]
        if "原报" in reason:
            reason = "缺少可比的历史原报，无法回放相似基本面下的持有表现"
        limits.append(("历史回放", reason))
    for key, value in data.sources.items():
        if key.endswith("采集说明"):
            name = key.removesuffix("采集说明")
            name = {
                "财报": "财务报表",
                "同行": "行业分类",
                "行情": "行情数据",
                "估值": "估值数据",
            }.get(name, "资料核验")
            value = value.replace(
                "部分来源未成功，采用 ", "部分数据源获取失败，采用"
            ).replace("（BELONG_INDUSTRY）", "")
            limits.append((name, value))
    visible = data.visible_valuation()
    # 行情不可核实或两项口径不同日时，保留已披露的单项而不声称同日齐全。
    dates = []
    if visible:
        if visible.pe_ttm is not None:
            dates.append(f"市盈率 {visible.pe_as_of}")
        if visible.pb is not None:
            dates.append(f"市净率 {visible.pb_as_of}")
    end = str(current.end) if current else ""
    series = history(periods)
    span = (
        f"{series[-1].end.year}—{series[0].end.year} 年，{len(series)} 个财年同期"
        if series
        else ""
    )
    growth = (
        f"{len(recent_quarters(periods))} 个单季及本期收入、利润同比"
        if 6 in facts
        else "同期数据不全"
    )
    partial = "partial" if current else "unavailable"
    valuation = (
        f"{data.day} 估值"
        if visible
        and data.day
        and len(dates) == 2
        and visible.pe_as_of == visible.pb_as_of == data.day
        else "，".join(dates)
    )
    if days:
        if len(days) == 2 and len(set(days.values())) == 1:
            valuation += f"，此前一年 {days['PE']} 个交易日"
        else:
            valuation += "，此前一年 " + "、".join(
                f"{k} {v} 日" for k, v in days.items()
            )
    peer_status, peer_info, peer_source = "unavailable", "", ""
    if peer_note and pool:
        peer_source = pool.source
        peer_info = f"{pool.industry}，同行 {len(pool.members) - 1} 家"
        if "估值" in counts:
            valuation += f"，{counts.pop('估值')} 家同行两项倍数均有效"
        for label, count in counts.items():
            peer_info += f"，{label} {count} 家"
        if 25 in facts and 26 in facts:
            peer_status = "ok"
        elif counts and min(counts.values()) < MIN_PEERS:
            peer_status = "insufficient_sample"
            peer_info += f"，至少需 {MIN_PEERS} 家"
        else:
            peer_status = "partial"
        if peer_status == "insufficient_sample":
            limits.append(
                ("同行比较", f"同期可比同行不足 {MIN_PEERS} 家，部分排名无法计算")
            )
        elif peer_status != "ok":
            for item in (25, 26):
                if item in peer_gaps:
                    limits.append(("同行比较", peer_gaps[item][1]))
    complete = bool(
        visible
        and data.day
        and visible.pe_as_of == visible.pb_as_of == data.day
        and len(days) == 2
        and min(days.values()) >= MIN_DAYS
        and 21 in facts
        and not data.sources.get("估值采集说明")
    )
    dividend = []
    sources = []
    if dist and 31 in facts:
        dividend.append(f"{dist.end} 财年派息覆盖")
        sources.append(dist.source)
    if 30 in facts:
        if visible and facts[30][0] == "仅有股息率快照":
            dividend.append(f"{visible.dividend_yield_as_of} 股息率快照")
            sources.append(visible.dividend_yield_basis or source("估值"))
        else:
            dividend.append("前三年派息记录")
            if holding:
                sources.append(holding.record.source)
    replay_end = (
        str(max(v.day for v in holding.months.values()))
        if holding and holding_note and holding.months
        else ""
    )
    overview = [f"{data.day} 收盘价"] if data.day and data.close else []
    if end:
        overview.append(end + " 经营事实")
    rows = [
        (
            "ok"
            if current and current.filed and all(i in facts for i in range(1, 6))
            else partial,
            span,
            end,
            financial_source,
        ),
        (
            "ok" if all(i in facts for i in range(6, 11)) else partial,
            growth if current else "",
            end,
            financial_source,
        ),
        (partial, "经营风险，短债覆盖未核实" if current else "", end, financial_source),
        (
            "ok" if complete else "partial" if dates else "unavailable",
            valuation,
            "",
            "、".join(filter(None, [source("估值"), peer_source])),
        ),
        (
            peer_status,
            peer_info,
            str(pool.day) if pool and peer_note else "",
            peer_source,
        ),
        (
            "ok"
            if 31 in facts
            and dist
            and dist.capex is not None
            and 30 in facts
            and facts[30][0] != "仅有股息率快照"
            else "partial"
            if dividend
            else "unavailable",
            "，".join(dividend),
            "",
            "、".join(filter(None, sources)),
        ),
        (
            "ok"
            if samples
            and holding
            and not holding.conflicts
            and 40 in facts
            and 41 in facts
            else "partial"
            if samples
            else "insufficient_sample"
            if holding_note
            else "unavailable",
            f"{len(samples.get(24, []))} 个有效两年期买点" if holding_note else "",
            replay_end,
            holding.record.source if holding and holding_note else "",
        ),
        (
            "partial" if overview else "unavailable",
            "，".join([*overview, "未运行买入模型"]),
            "",
            "、".join(filter(None, [source("行情"), financial_source])),
        ),
    ]
    parts.append(coverage(rows, limits))
    return "\n\n".join(parts) + "\n"
