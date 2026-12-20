"""五种投资逻辑及目标回报测算。缺项不能当成零或默认通过。"""

from collections import defaultdict
from dataclasses import dataclass
from math import isfinite, nan
from statistics import mean, median

from stock_robot.data.providers.deep_research import Company, ResearchData


def ratio(a: float, b: float) -> float:
    return a / b if b > 0 else nan


def growth(a: float, b: float) -> float:
    return (ratio(a, b) - 1) * 100


def number(v) -> float:
    return nan if v is None else float(v)


@dataclass(frozen=True)
class Facts:
    company: Company

    def value(self, key: str, i: int = 0) -> float:
        qs = self.company.snapshot.quarters
        report = qs[i].report if i < len(qs) else None
        return number(report.values.get(key)) if report else nan

    def flow(self, key: str = "adjusted", i: int = 0, *, single: bool = False) -> float:
        qs = self.company.snapshot.quarters
        if i >= len(qs):
            return nan
        v = qs[i].metrics[key]
        return number(v.quarter if single else v.ttm)

    def annual(self, key: str = "adjusted", i: int = 0) -> float:
        return growth(self.flow(key, i), self.flow(key, i + 4))

    def quarter(self, key: str = "adjusted", i: int = 0) -> float:
        return growth(
            self.flow(key, i, single=True), self.flow(key, i + 4, single=True)
        )

    def rate(self, i: int = 0) -> float:
        return ratio(
            200 * self.flow(i=i), self.value("assets", i) + self.value("assets", i + 4)
        )

    @property
    def quality(self) -> float:
        return mean(self.rate(i) for i in (0, 4, 8))

    @property
    def multiple(self) -> float:
        return ratio(self.value("shares") * self.company.close, self.flow())

    @property
    def ordinary(self) -> bool:
        qs = self.company.snapshot.quarters
        return bool(qs and qs[0].report and qs[0].report.industry_type == "通用")

    @property
    def warning(self) -> bool | None:
        # 负基数不是同比下降的有效证据。任意一项已知不成立即可排除联合预警。
        flags = []
        for key, i in [("adjusted", 0), ("adjusted", 1), ("revenue", 0)]:
            now, base = (
                self.flow(key, i, single=True),
                self.flow(key, i + 4, single=True),
            )
            if (key == "adjusted" and base <= 0) or now >= base:
                return False
            flags.append(isfinite(now) and isfinite(base))
        return True if all(flags) else None


def valid(values):
    return [v for v in values if isfinite(v)]


def reference(values) -> float:
    clean = valid(values)
    return median(clean) if len(clean) >= 5 else nan


def dividends(data: ResearchData, endpoint: str | None = None) -> list[float]:
    """按指定端点的股本折算前三个完整除息年，隔离端点之后的送转。"""
    endpoint = endpoint or str(data.stock.snapshot.as_of)
    year = int(endpoint[:4])
    if data.actions is None or not data.quotes:
        return [nan] * 3
    amounts: dict[int, float] = defaultdict(float)
    units = 1.0
    for d, (cash, bonus) in sorted(data.actions.items(), reverse=True):
        if d > endpoint:
            continue
        units *= 1 + bonus
        amounts[int(d[:4])] += cash / units
    start = min(data.quotes)
    return [amounts[y] if int(start[:4]) < y else nan for y in range(year - 3, year)]


@dataclass(frozen=True)
class Thesis:
    name: str
    status: str
    reason: str
    invalid: str
    buy: str
    evaluation: str


@dataclass(frozen=True)
class Valuation:
    eps: float
    multiple: float
    dividend: float

    @property
    def terminal(self) -> float:
        return self.eps * self.multiple

    def price(self, years: int = 4, goal: int = 8) -> float:
        return (self.terminal + self.dividend * years) / (1 + goal / 100) ** years

    def scenario(
        self, years: int, factor: float, payout: float, close: float
    ) -> tuple[float, ...]:
        end = self.terminal * factor**2
        cash = years * self.dividend * payout
        multiple = ratio(end + cash, close)
        return end, cash, (multiple - 1) * 100, (multiple ** (1 / years) - 1) * 100


@dataclass(frozen=True)
class QualityReview:
    qualifies: bool | None
    result: str
    evidence: str
    price_view: str


@dataclass(frozen=True)
class HoldingRisk:
    result: str
    evidence: str


def _quality_review(f: Facts, peers: list[Facts], target: float) -> QualityReview:
    """独立描述经营质量，不进入五类买入信号或历史交易分组。"""
    if not f.ordinary:
        if f.company.snapshot.quarters and f.company.snapshot.quarters[0].report:
            return QualityReview(None, "模型不适用", "仅适用于普通企业。", "模型不适用")
        return QualityReview(None, "资料不足", "缺少可用财报。", "无法判断")

    periods = (8, 4, 0)
    profits = [f.flow(i=i) for i in periods]
    sales = [f.flow("revenue", i) for i in periods]
    cash = [f.flow("cashflow", i) for i in periods]
    if len(peers) < 5 or not isfinite(f.quality):
        return QualityReview(
            None, "资料不足", "需要本公司及至少五家同行的三年同期盈利率。", "无法判断"
        )
    if not all(map(isfinite, profits + sales + cash)) or f.warning is None:
        return QualityReview(
            None,
            "资料不足",
            "需核对三年营收、扣非利润、经营现金流和单季预警数据。",
            "无法判断",
        )

    # 三期均用观察日的同一组公司，盈利率并列按代码排序。
    ranks = []
    for i in periods:
        own = (-f.rate(i), f.company.snapshot.symbol)
        ranks.append(
            1 + sum((-p.rate(i), p.company.snapshot.symbol) < own for p in peers)
        )
    count = 1 + len(peers)
    limit = count // 3
    coverage = ratio(sum(cash), sum(profits))
    revenue_up = 0 < sales[0] < sales[1] < sales[2]
    profit_up = 0 < profits[0] < profits[1] < profits[2]
    gaps = []
    if f.warning:
        gaps.append("已触发经营预警")
    if max(ranks) > limit:
        gaps.append("未连续三年居前")
    if not revenue_up:
        gaps.append("营收未持续增长")
    if not profit_up:
        gaps.append("扣非利润未持续增长")
    if sum(profits) > 0 and coverage < 0.8:
        gaps.append("累计现金覆盖不足")

    ranking = (
        f"近三年同期资产盈利率在 {count} 家公司中均排第 {ranks[0]} 名"
        if len(set(ranks)) == 1
        else f"近三年同期资产盈利率在 {count} 家公司中依次排第 {ranks[0]}、{ranks[1]}、{ranks[2]} 名"
    )
    evidence = (
        ranking
        + f"，要求每年进入前 {limit} 名。"
        + (
            "营收和扣非利润均逐年增长。"
            if revenue_up and profit_up
            else "营收和扣非利润须均为正且逐年增长。"
        )
        + (
            f"三年累计现金覆盖率 {coverage:.1%}，研究门槛为 80%。"
            if isfinite(coverage)
            else "三年累计扣非利润非正，无法计算覆盖率。"
        )
    )
    if gaps:
        return QualityReview(
            False,
            gaps[0],
            evidence + "未达标的原因是" + "、".join(gaps) + "。",
            "不适用",
        )
    price = f.company.close
    if not isfinite(price + target) or price <= 0:
        view = "无法估价"
    elif price > target:
        view = "等待更好价格"
    else:
        view = "仅作质量参考"
    return QualityReview(True, "符合优质复利特征", evidence, view)


def _holding_risk(f: Facts) -> HoldingRisk:
    """现金流只细分经营预警，单独覆盖不足时只作观察提示。"""
    if not f.ordinary:
        if f.company.snapshot.quarters and f.company.snapshot.quarters[0].report:
            return HoldingRisk("模型不适用", "需按相应行业复查经营状况。")
        return HoldingRisk("资料不足", "缺少可用财报。")
    profit, cash = f.flow(), f.flow("cashflow")
    if f.warning or profit <= 0:
        trigger = (
            "扣非利润连降两季且本季营收下降。"
            if f.warning
            else "近四季扣非利润未转正。"
        )
        if not isfinite(cash):
            return HoldingRisk("经营风险预警", trigger + "现金流资料不足。")
        if cash <= 0:
            return HoldingRisk(
                "经营预警，重点复查现金流",
                trigger + "近四季经营现金流非正，需核查回款和资金占用。",
            )
        if cash < profit:
            return HoldingRisk(
                "经营预警，现金覆盖不足",
                trigger + "近四季经营现金流为正，低于扣非利润。",
            )
        return HoldingRisk(
            "经营风险预警", trigger + "经营现金流为正，仍需跟踪盈利恢复。"
        )
    if f.warning is None or not isfinite(profit):
        return HoldingRisk("资料不足", "缺少排查经营预警所需的利润或营收数据。")
    if not isfinite(cash):
        return HoldingRisk("现金流待核实", "未触发经营预警，缺少近四季经营现金流。")
    if cash < profit:
        return HoldingRisk(
            "关注现金流覆盖",
            f"未触发经营预警，近四季经营现金流为扣非利润的 {cash / profit:.1%}。",
        )
    return HoldingRisk("未触发经营预警", "近四季扣非利润为正，经营现金流覆盖扣非利润。")


@dataclass
class Assessment:
    facts: Facts
    peers: list[Facts]
    paid: list[float]
    ref_pe: float
    ref_pb: float
    ref_rate: float
    valuation: Valuation
    theses: list[Thesis]
    quality_review: QualityReview
    holding_risk: HoldingRisk
    decision: str
    reason: str

    @property
    def matched(self):
        return [t for t in self.theses if t.status == "成立"]

    @property
    def coverage(self) -> str:
        if self.matched:
            return "、".join(t.name for t in self.matched) + "成立"
        if any(t.status == "模型不适用" for t in self.theses):
            return "模型不适用"
        if any(t.status == "资料不足" for t in self.theses):
            return "部分或全部逻辑无法判断"
        return "五种逻辑均未成立"


def assess(data: ResearchData) -> Assessment:
    # 先校验标的与同行的数据口径，再组织估值、经营和分红证据，供后续各项研判复用。
    data.check_basis()
    f = Facts(data.stock)
    peers = [v for p in data.peers if (v := Facts(p)).ordinary and isfinite(v.quality)]
    price = data.stock.close
    p, b, c = (f.flow(i=i) for i in (0, 4, 8))
    cash = f.flow("cashflow")
    shares = f.value("shares")
    sales, old = f.flow("revenue"), f.flow("revenue", 4)
    paid = dividends(data)
    dividend = nan
    if all(map(isfinite, [*paid, p, b, shares])) and shares > 0 and p > 0:
        dividend = min(mean(paid) * p / max(p, b), p / shares) if min(paid) > 0 else 0.0
    ref_pe = reference(x.company.pe for x in peers)
    ref_pb = reference(x.company.pb for x in peers)
    ref_rate = reference(x.rate() for x in peers)
    quality = reference(x.quality for x in peers)
    mult = reference(x.multiple for x in peers)
    eps = nan
    if all(map(isfinite, [p, b, c])) and p > 0 and median([p, b, c]) > 0 and f.ordinary:
        eps = ratio(min(p, median([p, b, c])), shares)
    valuation = Valuation(eps, mult, dividend)
    target = valuation.price()
    warning = f.warning
    theses: list[Thesis] = []

    def buy_rating(status: str) -> str:
        if status == "模型不适用":
            return "模型不适用"
        if warning or p <= 0:
            return "暂不支持买入"
        if status == "资料不足":
            return "无法判断"
        if status == "不符合":
            return "暂不支持买入"
        if status == "条件未齐":
            return "等待经营改善"
        if not isfinite(target + price) or price <= 0:
            return "无法判断"
        return "满足买入条件" if price <= target else "等待更好价格"

    def add(
        name: str,
        known: list[float],
        watch: bool,
        confirmed: bool,
        reason: str,
        invalid: str,
        unmet: str,
    ) -> None:
        # 统一登记每条投资判断及其佐证。条件不齐时保留状态和理由，供报告解释该判断的边界。
        if (
            not f.ordinary
            and f.company.snapshot.quarters
            and f.company.snapshot.quarters[0].report
        ):
            status = "模型不适用"
            reason = "当前企业类型不适用普通企业模型。"
        elif not f.ordinary or not all(map(isfinite, known)) or warning is None:
            status = "资料不足"
            if not f.ordinary:
                reason = "缺少可用财报。"
            elif warning is None:
                reason = "单季同比资料不足，不能排除联合预警。"
            else:
                reason = {
                    "优质成长": "需要正基数、三年盈利率及至少五家同报告期同行。",
                    "低估价值": "需要有效正倍数、经营现金流及至少五家可比同行。",
                }.get(name, "缺少" + reason)
        elif not watch:
            status = "不符合"
        elif p <= 0 or warning or not confirmed:
            status = "条件未齐"
        else:
            status = "成立"
        evaluation = status
        if status in {"不符合", "条件未齐"}:
            evaluation = (
                "触发经营预警" if warning else "扣非利润未转正" if p <= 0 else unmet
            )
        theses.append(
            Thesis(name, status, reason, invalid, buy_rating(status), evaluation)
        )

    decline = ratio(sum(x.flow(i=4) < x.flow(i=8) for x in peers), len(peers))
    rise = ratio(sum(x.flow() > x.flow(i=4) for x in peers), len(peers))
    if len(peers) < 5:
        decline = rise = nan
    add(
        "周期修复",
        [decline, rise, p, b, cash, sales, old],
        decline > 0.5 and rise > 0.5 and p > b,
        sales > old and cash > 0,
        f"同行前期利润下降占 {decline:.1%}，近期增长占 {rise:.1%}，均须过半。公司须增收、利润改善且现金流为正，见第 4、6 项。"
        if isfinite(rise)
        and all(map(isfinite, [p, b, cash, sales, old]))
        and warning is not None
        else "五家完整同行或公司经营数据。",
        "同行利润增长不再过半，或公司营收、利润停止改善。",
        "行业未普遍下滑"
        if decline <= 0.5
        else "行业修复未过半"
        if rise <= 0.5
        else "公司利润未改善"
        if p <= b
        else "营收或现金流未达标",
    )
    changes = [f.flow(i=i, single=True) - f.flow(i=i + 4, single=True) for i in (0, 1)]
    add(
        "困境反转",
        [p, b, c, sales, old, cash, *changes],
        c > 0 and b <= 0.8 * c and p > b,
        sales > old and cash > 0 and min(changes) > 0,
        "三年同期利润、营收、现金流和单季数据。"
        if not all(map(isfinite, [p, b, c, sales, old, cash, *changes]))
        or warning is None
        else f"近三年同期扣非利润依次为 {c / 1e8:.2f}、{b / 1e8:.2f}、{p / 1e8:.2f} 亿元，须从正值下降至少两成再回升。近两季有 {sum(v > 0 for v in changes)} 季同比改善，要求两季均改善、增收且经营现金流为正。",
        "利润重新下降、营收停止增长或经营现金流不再为正。",
        "前期未满足下滑条件"
        if c <= 0 or b > 0.8 * c
        else "利润尚未回升"
        if p <= b
        else "反转尚未确认",
    )
    y = ratio(dividend, price)
    add(
        "稳定分红",
        [*paid, y if p > 0 else 0.0, cash, p],
        p > 0 and min(paid) > 0 and mean(paid) >= price * 0.03,
        cash >= p and y >= 0.03,
        f"近三年有 {sum(v > 0 for v in paid)} 年派息，调整前后股息率为 {mean(paid) / price:.2%}、{y:.2%}，须连续派息且两者均达 3%。经营现金流为扣非利润的 {cash / p:.2f} 倍，须至少 1 倍。"
        if all(map(isfinite, [y, cash, p])) and p > 0 and warning is not None
        else (
            "扣非利润未转正，无法用盈利估算股息。"
            if p <= 0
            else "连续分红记录、现金流、可比盈利或有效价格。"
        ),
        "派息中断、覆盖不足或估算股息率低于 3%。",
        "派息有中断"
        if min(paid) <= 0
        else "股息率和现金覆盖均不足"
        if y < 0.03 and cash < p
        else "现金覆盖不足"
        if cash < p
        else "股息率未达标",
    )
    growth_met = old > 0 and b > 0 and sales * 10 >= old * 11 and p * 5 >= b * 6
    add(
        "优质成长",
        [sales, old, p, b, f.rate(), ref_rate, f.quality, quality],
        growth_met,
        f.rate() >= ref_rate and f.quality >= quality,
        (
            f"营收增长 {growth(sales, old):.2f}%，扣非利润增长 {growth(p, b):.2f}%，门槛分别为 10%、20%。"
            if old > 0 and b > 0
            else "上年同期营收和扣非利润须均为正。"
        )
        + f"本期盈利率 {f.rate():.2f}% 对同行 {ref_rate:.2f}%，三年均值 {f.quality:.2f}% 对 {quality:.2f}%，两者均须不低于同行。",
        "增速未达标或盈利率落后同行。",
        "增长未达标" if not growth_met else "盈利率未达标",
    )
    pe, pb = data.stock.pe, data.stock.pb
    add(
        "低估价值",
        [pe, pb, ref_pe, ref_pb, cash, p],
        pe <= ref_pe and pb <= ref_pb,
        cash > 0,
        f"PE {pe:.2f} 倍、PB {pb:.2f} 倍，同行分别为 {ref_pe:.2f}、{ref_pb:.2f} 倍。两项均须不高于同行。经营现金流{'为正' if cash > 0 else '未达正值要求'}。",
        "估值不再双低或经营现金流不再为正。",
        "估值未达双低" if pe > ref_pe or pb > ref_pb else "经营现金流非正",
    )
    review = _quality_review(f, peers, target)
    matches = [t for t in theses if t.status == "成立"]
    missing = [t.name for t in theses if t.status == "资料不足"]
    pending = [t.name for t in theses if t.status == "条件未齐"]
    if not f.ordinary:
        decision, reason = theses[0].buy, theses[0].reason
    elif warning:
        decision, reason = (
            "暂不支持买入",
            "扣非利润连续两季下滑且本季营收下降，触发经营预警。",
        )
    elif p <= 0:
        decision, reason = (
            "暂不支持买入",
            "近四季扣非利润未转正，五种逻辑均要求正盈利。",
        )
    elif matches:
        decision = matches[0].buy
        reason = (
            ("同时符合" if len(matches) > 1 else "符合")
            + "、".join(t.name for t in matches)
            + "。"
        )
        if decision == "无法判断":
            reason += "无法完整核对价格、股息、正盈利或至少五家同行的扣非估值。"
        elif decision == "满足买入条件":
            decision = "基准假设下满足买入条件"
    elif missing:
        decision = "无法判断"
        reason = (
            "、".join(missing) + "所需资料不足，其余已核对的逻辑未成立。"
            if len(missing) < len(theses)
            else "五种逻辑均缺少必要资料，详见第八章。"
        )
    elif review.qualifies and not pending:
        if isfinite(price + target) and price > target:
            decision, reason = (
                "等待更好价格",
                "五种买入逻辑均未成立。即使价格回落，也要重新核对买入条件。",
            )
        elif not isfinite(price + target) or price <= 0:
            decision, reason = (
                "暂不支持买入",
                "企业符合优质复利特征，五种买入逻辑均未成立，且暂时无法估价。",
            )
        else:
            decision, reason = (
                "暂不支持买入",
                "五种买入逻辑均未成立。仅达到参考价不足以支持买入。",
            )
    elif pending:
        decision, reason = (
            "等待经营改善",
            "、".join(pending) + "仅满足部分条件，五种逻辑均未成立。",
        )
    else:
        decision, reason = "暂不支持买入", "五种逻辑均未成立。"
        if f.rate() > ref_rate and f.quality >= quality:
            reason = "盈利率高于同行，" + reason
        if 0 < old < sales and 0 < b < p and not growth_met:
            reason += "营收和扣非利润均有增长，增速未达到优质成长要求。"
    if f.ordinary and isfinite(target + price) and price > 0:
        relation = "高于" if price > target else "不高于"
        reason += f"观察价 {price:.2f} 元{relation}四年年化 8% 参考价 {target:.2f} 元。"
    return Assessment(
        f,
        peers,
        paid,
        ref_pe,
        ref_pb,
        ref_rate,
        valuation,
        theses,
        review,
        _holding_risk(f),
        decision,
        reason,
    )
