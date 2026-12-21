"""无模型的个股深度研究。网页、下载和结构化数据共用一次判断。"""

from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from itertools import pairwise
from math import isfinite, nan
from statistics import mean, median, pstdev

from stock_robot.analysis.deep_research import (
    assess,
    dividends,
    growth,
    ratio,
    reference,
    valid,
)
from stock_robot.analysis.deep_returns import month_ends, windows
from stock_robot.data.providers.deep_research import ResearchData
from stock_robot.report.deep_history import CUTOFF, VERSION, eligible, historical

CHAPTERS = (
    "一、企业盈利与经营质量",
    "二、企业成长性",
    "三、经营恶化与风险预警",
    "四、估值与价格合理性",
    "五、同行竞争力",
    "六、分红与长期持有价值",
    "七、历史持有体验与投资风险",
    "八、综合投资价值评估",
)
ENDS = (5, 10, 17, 24, 29, 34, 41, 49)
LABELS = [
    "盈利能力分析",
    "盈利稳定性分析",
    "盈利质量分析",
    "经营现金流验证",
    "长期经营趋势",
    "营收与利润同步增长",
    "成长持续性",
    "成长加速与减速",
    "成长来源分析",
    "成长性历史参考",
    "扣非利润连续下滑",
    "营收与利润同步恶化",
    "现金流恶化预警",
    "盈利背离分析",
    "财务安全性分析",
    "经营恢复判断",
    "历史风险统计",
    "自身历史估值位置",
    "同行业估值位置",
    "PE、PB双低分析",
    "盈利质量与估值匹配",
    "低估值陷阱识别",
    "股价与基本面背离",
    "历史相似估值表现",
    "同行盈利能力排名",
    "同行成长性排名",
    "同行经营趋势比较",
    "行业相对强弱变化",
    "盈利率相近企业比价",
    "历史分红稳定性",
    "股息可持续性",
    "高股息陷阱识别",
    "近一年收益来源拆解",
    "持有风险复核",
    "不同持有期限收益统计",
    "持有期亏损频率",
    "持有期最大回撤分布",
    "历史回本时间",
    "最差买入时点复盘",
    "相似基本面历史回放",
    "不同市场环境表现",
    "企业质量",
    "当前价格",
    "买入理由",
    "反对依据",
    "历史风险收益",
    "买入时机",
    "失效条件",
    "综合投资判断",
]


def show(x: float, suffix="", digits=2) -> str:
    return f"{x:.{digits}f}{suffix}" if isfinite(x) else "—"


def pct(x: float) -> str:
    return show(x, "%")


def money(x: float) -> str:
    return show(x / 1e8)


def clean(value) -> str:
    return (
        " ".join(str(value).split())
        .replace("|", "｜")
        .replace("<", "＜")
        .replace(">", "＞")
    )


@dataclass
class Table:
    title: str
    columns: list[str]
    rows: list[list[str]]


@dataclass
class Chapter:
    title: str
    items: list[dict[str, str]] = field(default_factory=list)
    tables: list[Table] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def holding_table(series) -> Table:
    """两条路径先各自核验可用窗口，再按相同口径汇总含息表现。"""
    stats = []
    for h in (6, 12, 24):
        wins = series[h]
        if wins:
            stats.append(
                [
                    str(h),
                    str(len(wins)),
                    pct(median(w.net for w in wins)),
                    str(sum(w.net < 0 for w in wins)),
                    pct(min(w.net for w in wins)),
                    pct(max(w.net for w in wins)),
                    pct(median(w.drawdown for w in wins)),
                    pct(max(w.drawdown for w in wins)),
                ]
            )
    return Table(
        "各期限含息持有回放",
        [
            "月数",
            "起点",
            "回报中位数",
            "亏损次数",
            "最低回报",
            "最高回报",
            "回撤中位数",
            "最大回撤",
        ],
        stats,
    )


class Report:
    def __init__(self, data: ResearchData):
        self.data = data
        self.a = assess(data)
        self.rows = historical(self.a, data)
        self.history = set(self.rows)
        self.rules: dict[int, bool | None] = {}
        self.chapters = [Chapter(s) for s in CHAPTERS]
        self.f = self.a.facts
        self.yield_base = nan
        self.profit_timing_gap = ""
        self.no_match = False
        self.metrics: dict = {}

    def put(self, i: int, result: str, evidence: str, *, met: bool | None = None):
        if met is not None:
            self.rules[i] = met
        self.rows[i] = (result, evidence)

    def financial(self):
        # 将最新与历年财务数据组织到前三章，按公司类型和可比样本决定可评价的指标。
        f = self.f
        p = f.flow()
        rate = f.rate()
        rates = [f.rate(i) for i in range(16, -1, -4)]
        ref = self.a.ref_rate
        qs = f.company.snapshot.quarters
        c1, c2, c3 = self.chapters[:3]
        if not qs:
            return
        c1.tables.append(
            Table(
                "近五年同期 · 滚动四季金额（亿元）",
                ["截至", "营收", "扣非利润", "扣非净利率", "资产盈利率", "经营现金流"],
                [
                    [
                        str(qs[i].period),
                        money(f.flow("revenue", i)),
                        money(f.flow(i=i)),
                        pct(100 * ratio(f.flow(i=i), f.flow("revenue", i))),
                        pct(f.rate(i)),
                        money(f.flow("cashflow", i)),
                    ]
                    for i in range(16, -1, -4)
                    if i < len(qs)
                ],
            )
        )
        if not f.ordinary:
            c1.notes.append("该报表不适用普通企业盈利、经营现金流和五类买入规则。")
            return
        if isfinite(rate):
            label = (
                ("盈利率低于同行" if rate < ref else "盈利率不低于同行")
                if isfinite(ref)
                else "缺同行对照"
            )
            self.put(
                1,
                label,
                f"近四季扣非利润除以期初期末平均总资产为 {pct(rate)}，同行中位数 {pct(ref)}。",
                met=rate >= ref if isfinite(ref) else None,
            )
        if len(valid(rates)) == 5:
            self.put(
                2,
                "盈利率连续下降"
                if all(a > b for a, b in pairwise(rates))
                else f"波动 {pstdev(rates):.2f} 个百分点",
                f"本期较上年同期变化 {rate - f.rate(4):+.2f} 个百分点。五期均值 {pct(mean(rates))}，总体标准差 {pstdev(rates):.2f} 个百分点。",
            )
        q = f.flow(single=True)
        profit = f.flow("profit", single=True)
        if isfinite(q + profit):
            self.put(
                3,
                "归母利润高于扣非" if profit > q else "归母未高于扣非",
                f"本季归母利润 {money(profit)} 亿元，扣非利润 {money(q)} 亿元，差额 {money(profit - q)} 亿元。具体来源须查附注。",
            )
        cf = f.flow("cashflow")
        if isfinite(cf + p):
            self.put(
                4,
                "扣非利润未转正"
                if p <= 0
                else "现金流覆盖利润"
                if cf >= p
                else "现金流覆盖不足",
                f"近四季经营现金流 {money(cf)} 亿元，扣非利润 {money(p)} 亿元，覆盖比 {show(ratio(cf, p))}。",
                met=p > 0 and cf >= p,
            )
        sales = f.flow("revenue")
        old = f.flow("revenue", 8)
        margin, prior = ratio(p, sales), ratio(f.flow(i=8), old)
        if isfinite(margin + prior):
            self.put(
                5,
                "利润率上升"
                if margin > prior
                else "利润率下降"
                if margin < prior
                else "利润率持平",
                f"两年间滚动营收由 {money(old)} 变为 {money(sales)} 亿元，扣非净利率由 {pct(100 * prior)} 变为 {pct(100 * margin)}。",
            )
        # 收入和利润率按同一滚动期间拆分，不能用单季变化解释全年。
        base_sales, base_profit = f.flow("revenue", 4), f.flow(i=4)
        if (
            sales > 0
            and base_sales > 0
            and isfinite(p + base_profit + sales + base_sales)
        ):
            revenue_effect = (sales - base_sales) * base_profit / base_sales
            self.metrics["bridge"] = [
                p - base_profit,
                revenue_effect,
                p - base_profit - revenue_effect,
            ]
        sr, pr = f.annual("revenue"), f.annual()
        if isfinite(sr + pr):
            self.put(
                6,
                ("营收增长" if sr > 0 else "营收下降" if sr < 0 else "营收持平")
                + (
                    "，利润增长" if pr > 0 else "，利润下降" if pr < 0 else "，利润持平"
                ),
                f"近四季营收同比 {pct(sr)}，扣非利润同比 {pct(pr)}。",
            )
        recent = [(f.quarter("revenue", i), f.quarter(i=i)) for i in range(3)]
        c2.tables.append(
            Table(
                "单季同比变化",
                ["报告期", "营收", "归母利润", "扣非利润", "经营现金流"],
                [
                    [
                        str(qs[i].period),
                        pct(s),
                        pct(f.quarter("profit", i)),
                        pct(v),
                        pct(f.quarter("cashflow", i)),
                    ]
                    for i, (s, v) in enumerate(recent[: len(qs)])
                ],
            )
        )
        if all(isfinite(s + v) for s, v in recent):
            count = sum(s > 0 and v > 0 for s, v in recent)
            self.put(
                7,
                f"{count} 季同步增长",
                "最近三季由早到晚，营收和扣非利润"
                + "、".join(
                    "同增"
                    if x > 0 and y > 0
                    else "同降"
                    if x < 0 and y < 0
                    else "未同步增长"
                    for x, y in reversed(recent)
                )
                + "。",
            )
        (s, v), (s1, v1), _ = recent
        if isfinite(s + v + s1 + v1):
            self.put(
                8,
                "利润增速回升"
                if v > v1
                else "利润增速放缓"
                if v < v1
                else "利润增速持平",
                f"相比上季，营收同比增速变化 {s - s1:+.2f} 个百分点，扣非利润增速变化 {v - v1:+.2f} 个百分点。",
            )
        revenue = f.flow("revenue", single=True)
        base = f.flow("revenue", 4, single=True)
        adj = f.flow(i=4, single=True)
        if base > 0 and revenue > 0 and isfinite(q + adj):
            volume = (revenue - base) * adj / base
            effect = q - adj - volume
            self.put(
                9,
                "本季增收抵消利润率下滑"
                if q > adj and effect < 0 and revenue > base and adj > 0
                else f"单季扣非利润变化 {money(q - adj)} 亿元",
                f"固定上年同期利润率，收入变化影响 {money(volume)} 亿元，利润率变化影响 {money(effect)} 亿元，合计 {money(q - adj)} 亿元。成本与售价原因待核实。",
            )
        if isfinite(v + v1):
            self.put(
                11,
                "连续两季下降" if v < 0 and v1 < 0 else "未连续两季下降",
                f"上季和本季扣非利润同比为 {pct(v1)}、{pct(v)}。",
                met=v < 0 and v1 < 0,
            )
        if f.warning is not None:
            self.put(
                12,
                "触发经营预警" if f.warning else "未触发联合预警",
                "联合预警要求单季扣非利润连续两季在正基数上同比下降，且本季营收同比下降。",
                met=f.warning,
            )
        flow = f.quarter("cashflow")
        if isfinite(flow):
            self.put(
                13,
                "经营现金流收缩" if flow < 0 else "经营现金流未降",
                f"单季经营现金流同比 {pct(flow)}，扣非利润同比 {pct(v)}。",
            )
        elif isfinite(f.flow("cashflow", single=True)):
            self.put(
                13,
                "现金流同比不可比",
                f"本季经营现金流 {money(f.flow('cashflow', single=True))} 亿元，上年同期缺失或非正。",
            )
        net = f.quarter("profit")
        if isfinite(net + v):
            self.put(
                14,
                "归母与扣非背离" if net * v < 0 else "未出现反向变化",
                f"单季归母利润同比 {pct(net)}，扣非利润同比 {pct(v)}，相差 {abs(net - v):.2f} 个百分点。",
            )
        debt = [
            100 * (1 - ratio(f.value("equity", i), f.value("assets", i)))
            for i in [4, 0]
        ]
        detail = (
            f"资产负债率从 {pct(debt[0])} 变为 {pct(debt[1])}。"
            if isfinite(sum(debt))
            else ""
        )
        liquid = self.data.liquidity
        if liquid:
            # 年内经营净现金不是期末可动用资金，流动负债也不是短期有息债务。
            span = {3: "一季度", 6: "上半年", 9: "前三季", 12: "全年"}[
                qs[0].period.month
            ]
            detail += (
                f"期末流动比率 {liquid.current_ratio:.2f} 倍，速动比率 {liquid.quick_ratio:.2f} 倍。"
                f"{span}经营净现金 {money(liquid.operating_cash)} 亿元，"
                f"与期末流动负债（估算 {money(liquid.current_liabilities)} 亿元）之比为 {liquid.operating_cash / liquid.current_liabilities:.2f}。"
            )
        self.put(
            15,
            "短债覆盖待核实",
            detail + "缺少短债到期表和受限资金明细，无法确认到期时有多少现金可用。",
        )
        if isfinite(v + v1):
            self.put(
                16,
                "达到恢复条件" if min(v, v1) >= 0 else "未达到恢复条件",
                "近两季扣非利润须为正且同比不降。本项只检查恢复条件，不推断经营低谷。",
                met=min(v, v1) >= 0,
            )
        c3.notes.append("同比增速仅比较正基数。表中 — 表示缺数据或口径不可比。")

    def earnings_evidence(self) -> str:
        """比较利润的现金兑现和同期利润率，不能把同行盈利水平当成盈利质量。"""
        f = self.f
        cover = ratio(f.flow("cashflow"), f.flow())
        parts = []
        if isfinite(cover):
            parts.append(f"近四季经营现金流为扣非利润的 {cover:.2f} 倍。")
        elif f.flow() <= 0:
            parts.append("近四季扣非利润非正，不计算现金覆盖倍数。")
        else:
            parts.append("缺可比的近四季现金流或扣非利润。")
        before, now = (100 * ratio(f.flow(i=i), f.flow("revenue", i)) for i in (4, 0))
        if isfinite(before + now):
            parts.append(f"扣非净利率从上年同期的 {pct(before)} 变为 {pct(now)}。")
        return "".join(parts)

    def comparison(self):
        # 把个股估值历史与同行参考填入比较章节。样本不足时分别保留已有指标与限制说明。
        a, f = self.a, self.f
        co = f.company
        pe, pb = co.pe, co.pb
        c4, c5 = self.chapters[3:5]
        trail = [self.data.quotes[d] for d in sorted(self.data.quotes)[-720:]]
        ranks = []
        valuation = []
        for j, (label, x, r) in enumerate(
            [("PE", pe, a.ref_pe), ("PB", pb, a.ref_pb)], 1
        ):
            values = valid(row[j] for row in trail)
            percentile = (
                100 * sum(v <= x for v in values) / len(values)
                if len(values) >= 120 and isfinite(x)
                else nan
            )
            ranks.append(percentile)
            valuation.append(
                [label, show(x), show(r), pct(percentile), str(len(values))]
            )
        self.metrics["valuation_days"] = [
            len(valid(row[j] for row in trail)) for j in (1, 2)
        ]
        c4.tables.append(
            Table(
                "观察日估值与历史分位",
                ["倍数", "本公司", "同行中位数", "历史分位", "有效交易日"],
                valuation,
            )
        )
        if isfinite(sum(ranks)):
            self.put(
                18,
                "两项均处低位" if max(ranks) <= 25 else "未同时处低位",
                f"最近至多 720 个交易日正值中，PE、PB 分位为 {pct(ranks[0])}、{pct(ranks[1])}。低位取最低四分之一。",
                met=max(ranks) <= 25,
            )
        if not f.ordinary:
            return
        ok = all(map(isfinite, [pe, pb, a.ref_pe, a.ref_pb]))
        low = ok and pe <= a.ref_pe and pb <= a.ref_pb
        if ok:
            self.put(
                19,
                "均不高于同行"
                if low
                else "两项均高于同行"
                if pe > a.ref_pe and pb > a.ref_pb
                else "仅市盈率高于同行"
                if pe > a.ref_pe
                else "仅市净率高于同行",
                f"与同行中位数相比，PE 相差 {growth(pe, a.ref_pe):+.2f}%，PB 相差 {growth(pb, a.ref_pb):+.2f}%。",
                met=low,
            )
            self.put(
                20,
                "同行双低" if low else "未达同行双低",
                f"要求 PE 不高于 {a.ref_pe:.2f} 倍，PB 不高于 {a.ref_pb:.2f} 倍。",
                met=low,
            )
            trend = f.annual()
            warning = (
                "经营预警资料不全。"
                if f.warning is None
                else "已触发联合经营预警。"
                if f.warning
                else "未触发联合经营预警。"
            )
            if isfinite(trend):
                warning += f"近四季扣非利润同比 {pct(trend)}。"
            elif f.flow() <= 0:
                warning += "近四季扣非利润非正。"
            warning += (
                "若利润下降快于股价，市盈率仍可能上升。"
                if trend < 0 and f.flow() > 0
                else "仅凭估值倍数不能排除盈利恶化风险。"
            )
            self.put(
                22,
                "双低伴随经营预警"
                if low and f.warning
                else "折价需核实"
                if low
                else "未满足双低条件",
                f"PE {pe:.2f} 倍、PB {pb:.2f} 倍。" + warning,
            )
        peers = a.peers
        near = [
            v
            for v in peers
            if abs(v.rate() - f.rate()) <= 1 and isfinite(v.company.pe + v.company.pb)
        ]
        count = f"{len(peers)} 家同期有效同行中，{len(near)} 家盈利率相差不超过 1 个百分点且 PE、PB 可用。"
        quality = self.earnings_evidence()
        if not near or not isfinite(pe + pb):
            if peers and not near and isfinite(f.rate()):
                self.no_match = True
                nearest = min(abs(v.rate() - f.rate()) for v in peers)
                if nearest > 1:
                    count += f"最接近的同行仍相差 {nearest:.2f} 个百分点。"
                self.put(29, "无匹配同行", count)
            if isfinite(pe + a.ref_pe):
                quality += f"PE 与同行中位数相差 {growth(pe, a.ref_pe):+.2f}%。"
            self.put(
                21,
                "盈利领先，溢价缺少对照"
                if f.rate() > a.ref_rate and pe > a.ref_pe and self.no_match
                else "估值匹配待核实",
                quality + "缺少可比的估值或盈利率相近的同行。",
            )
        if near and isfinite(pe + pb):
            mid = median(v.company.pe for v in near)
            n = sum(v.company.pe < pe and v.company.pb < pb for v in near)
            self.put(
                21,
                "样本较少，仅作描述"
                if len(near) < 5
                else "匹配后仍有折价"
                if pe < mid
                else "匹配后无折价",
                quality
                + count
                + f"匹配组 PE 中位数 {mid:.2f} 倍，本公司相差 {growth(pe, mid):+.2f}%。仅作描述。",
            )
            self.put(
                29,
                f"{n} 家同行两项更低",
                count + f"其中 {n} 家 PE、PB 均低于本公司。未控制规模及负债。",
            )
        if len(peers) < 5:
            c5.notes.append(
                f"同日、同报告期且三年盈利率完整的同行仅 {len(peers)} 家，至少 5 家才计算同行基准。"
            )
            return

        def rank(x, values):
            return 1 + sum(v > x for v in values)

        if isfinite(f.rate()):
            place = rank(f.rate(), [v.rate() for v in peers])
            self.put(
                25,
                f"第 {place}/{len(peers) + 1} 名",
                f"扣非资产盈利率 {pct(f.rate())}，同行中位数 {pct(a.ref_rate)}。按盈利率从高到低排名。",
            )
        group = [v for v in peers if isfinite(v.quarter() + v.quarter("revenue"))]
        if len(group) >= 5 and isfinite(f.quarter() + f.quarter("revenue")):
            s = rank(f.quarter("revenue"), [v.quarter("revenue") for v in group])
            p = rank(f.quarter(), [v.quarter() for v in group])
            self.put(
                26,
                f"营收第 {s}，利润第 {p}",
                f"含本公司共 {len(group) + 1} 家单季同比可比企业，按增速降序排名，同值并列。",
            )
        differences = []
        for i in (2, 1, 0):
            differences.append(
                f.quarter(i=i) - reference(v.quarter(i=i) for v in peers)
            )
        if isfinite(differences[-1]):
            self.put(
                27,
                "增速落后同行" if differences[-1] < 0 else "增速不低于同行",
                f"本季扣非利润同比 {pct(f.quarter())}，相对同行中位数相差 {differences[-1]:+.2f} 个百分点。",
            )
        if all(map(isfinite, differences)):
            self.put(
                28,
                "相对表现改善"
                if differences[-1] > differences[0]
                else "相对表现未改善",
                "近三季扣非利润增速与同行相差 "
                + "、".join(f"{v:+.2f}" for v in differences)
                + f" 个百分点。最近一季差距变化 {differences[-1] - differences[-2]:+.2f} 个百分点。",
            )
        c5.tables.append(
            Table(
                "本公司与同报告期同行",
                [
                    "代码",
                    "盈利率",
                    "三年均值",
                    "单季营收同比",
                    "单季扣非同比",
                    "PE",
                    "PB",
                ],
                [
                    [
                        v.company.snapshot.symbol,
                        pct(v.rate()),
                        pct(v.quality),
                        pct(v.quarter("revenue")),
                        pct(v.quarter()),
                        show(v.company.pe),
                        show(v.company.pb),
                    ]
                    for v in [f, *peers]
                ],
            )
        )

    def holding(self):
        # 计算可用持有窗口并汇总分红与风险证据，说明哪些月份或窗口因资料不足被排除。
        data, a, f = self.data, self.a, self.f
        c6, c7 = self.chapters[5:7]
        paid = a.paid
        excluded: Counter[str] = Counter()
        series, last = windows(data, excluded)
        ends = month_ends(data)
        self.metrics["holding"] = {
            "cutoff": ends[max(ends)] if ends else "",
            "count": len(series[24]),
            "starts": sorted({w.start for group in series.values() for w in group}),
        }
        if data.invalid_months:
            c7.notes.append(
                "基准日线缺少已确认的月末交易日，已剔除相关窗口　"
                + "、".join(data.invalid_months)
                + "。"
            )
        if ends:
            c7.notes.append(f"满期统计截至 {ends[max(ends)]}，最新价另按观察日列示。")
        if excluded:
            c7.notes.append(
                "剔除窗口　"
                + "，".join(f"{k} {v} 个" for k, v in sorted(excluded.items()))
                + "。"
            )
        day = data.stock.snapshot.as_of
        if all(map(isfinite, paid)):
            self.put(
                30,
                "连续三年派息" if min(paid) > 0 else "过去三年派息有中断",
                f"{day.year - 3}—{day.year - 1} 年按除息日计算，送转折算后每股派息依次为 "
                + "、".join(show(v, "", 3) for v in paid)
                + " 元。",
            )
            c6.tables.append(
                Table(
                    "按完整自然年归集的税前现金股息",
                    ["除息年", "折算每股股息（元）"],
                    [
                        [str(day.year - 3 + i), show(v, "", 4)]
                        for i, v in enumerate(paid)
                    ],
                )
            )
        if f.ordinary and f.flow() <= 0:
            self.put(
                31, "扣非利润未转正", "扣非利润非正，不能用盈利覆盖率推算可持续股息。"
            )
        elif f.ordinary and isfinite(f.flow() + f.flow("cashflow")):
            # 估价用的每股股息并非同一期间实际支付的现金总额。
            self.put(
                31,
                "派息覆盖待核实",
                f"近四季经营现金流为扣非利润的 {show(ratio(f.flow('cashflow'), f.flow()))} 倍。"
                "缺同期实际派息总额和资本开支，无法确认自由现金流能否覆盖派息。",
            )
        if last:
            interval = f"{last.start} 至 {last.end}，"
            if f.ordinary and isfinite(f.annual()):
                qs = data.stock.snapshot.quarters
                current = qs[0].report
                assert current is not None
                # 同比涉及八个单季。最早一季不是一季度时，拆累计数还需前一期。
                needed = 8 if current.period.month == 12 else 9
                notices = [q.report.notice for q in qs[:needed] if q.report]
                price = interval + f"含送转的价格回报 {pct(last.price)}。"
                if len(notices) < needed:
                    self.profit_timing_gap = (
                        price + "扣非利润总额同比所需公告日未核全。"
                    )
                elif str(max(notices)) >= last.end:
                    self.profit_timing_gap = (
                        price + f"扣非利润总额同比所需的最晚公告日为 {max(notices)}，"
                        "未早于价格终点，不能判断同期方向。"
                    )
                else:
                    change = f.annual()
                    # 总利润方向始终单列。只在同期末股数相同且未发生送转时作每股对照。
                    shares = f.value("shares")
                    old_shares = f.value("shares", 4)
                    basis = "缺可比股本或送转记录，未按每股折算。"
                    if (
                        isfinite(shares + old_shares)
                        and min(shares, old_shares) > 0
                        and data.actions is not None
                    ):
                        if shares == old_shares and not any(
                            bonus
                            for d, (_, bonus) in data.actions.items()
                            if min(str(qs[4].period), last.start) < d <= last.end
                        ):
                            basis = f"两期末股数相同，按期末股数折算的每股扣非利润同比 {pct(change)}，未采用加权平均股数。"
                        else:
                            basis = "股数变化或期间有送转，未核实可比每股增速。"
                    self.put(
                        23,
                        "股价或利润持平"
                        if last.price * change == 0
                        else "股价与利润反向"
                        if last.price * change < 0
                        else "未出现反向变动",
                        price
                        + f"截至 {current.period}（公告日 {current.notice}）近四季扣非利润总额同比 {pct(change)}。"
                        + basis,
                    )
            self.put(
                33,
                f"近一年回报 {pct(last.net)}",
                interval
                + f"价格贡献 {last.price:+.2f} 个百分点，税前股息贡献 {last.income:.2f} 个百分点。",
            )
            # 两个端点分别取价和股息，比较每股变化时再统一到终点股本。
            first, final = (dividends(data, d)[-1] for d in (last.start, last.end))
            self.yield_base = first
            if isfinite(first + final) and first > 0:
                old = data.quotes[last.start][0]
                units = 1.0
                for d, (_, bonus) in (data.actions or {}).items():
                    if last.start < d <= last.end:
                        units *= 1 + bonus
                y0 = first / old
                y1 = final / data.quotes[last.end][0]
                change = growth(final, first / units)
                self.put(
                    32,
                    "股价下跌推高股息率"
                    if y1 > y0 and change <= 0
                    else "需结合股息变化",
                    interval
                    + f"分别按上一完整自然年股息与对应收盘价计算，股息率由 {pct(y0 * 100)} 变为 {pct(y1 * 100)}，每股股息变化 {change:+.2f}%。",
                )
        if data.actions is None:
            c6.notes.append("分红送转记录缺失，未按零派息估计股息或含息回报。")
        self.put(
            34,
            a.holding_risk.result,
            a.holding_risk.evidence
            + "未读取个人仓位或原始买入理由，复查条件见第 48 项。",
        )
        summary = holding_table(series)
        stats = summary.rows
        if stats:
            c7.tables.append(summary)
            self.put(
                35,
                "各期回报中位数均为负"
                if all(median(w.net for w in series[int(row[0])]) < 0 for row in stats)
                else f"{max(stats, key=lambda row: median(v.net for v in series[int(row[0])]))[0]} 个月中位数最高",
                "累计收益中位数按持有期列示，期限不同，未作年化换算。",
            )
            self.put(
                36,
                f"两年亏损 {sum(w.net < 0 for w in series[24]) / len(series[24]):.1%}"
                if series[24]
                else "两年样本不足",
                "，".join(f"{row[0]} 个月亏损 {row[3]}/{row[1]} 次" for row in stats)
                + "。",
            )
        two = series[24]
        if not two:
            c7.notes.append(
                "无完整两年窗口。需有分红送转、指数月末日期和连续可用的个股月末收盘价。"
            )
            return
        self.put(
            37,
            f"最深回撤 {pct(max(w.drawdown for w in two))}",
            f"两年最大回撤中位数 {pct(median(w.drawdown for w in two))}，月末观察无法反映月内低点。",
        )
        below = sum(w.underwater for w in two)
        recovered = [w.recovered for w in two if w.recovered is not None]
        self.put(
            38,
            f"{len(recovered)} 次回本" if below else "未发生月末浮亏",
            f"曾浮亏的 {below} 个窗口中，{below - len(recovered)} 个未在两年内回本。"
            + (
                f"已回本窗口从买入到首次回本的中位数为 {median(recovered):g} 个月。中途回本后仍可能再次亏损。"
                if recovered
                else ""
            ),
        )
        worst = min(two, key=lambda w: w.net)
        self.put(
            39,
            f"最低回报 {pct(worst.net)}",
            f"{worst.start} 至 {worst.end}，价格回报 {pct(worst.price)}，股息贡献 {worst.income:.2f} 个百分点，最大回撤 {pct(worst.drawdown)}。",
        )
        medians = {
            tag: median(group)
            for tag in ("上涨", "震荡", "下跌")
            if (group := [w.net for w in two if w.market == tag])
        }
        if medians:
            best = max(medians, key=lambda tag: (medians[tag], tag))
            self.put(
                41,
                "各组中位数均为负"
                if len(medians) >= 2 and max(medians.values()) < 0
                else best + "组中位数最高"
                if len(medians) >= 2
                else "缺少其他环境对照",
                "买前半年沪深 300 涨跌超过 ±5% 分为上涨或下跌，其余为震荡。两年回报中位数为"
                + "、".join(f"{k}组 {pct(v)}" for k, v in medians.items())
                + "。",
            )

    def judgment(self):
        # 把质量复核、估值和持有证据汇入最终判断章节，各项结论连同判断依据一起保留。
        a = self.a
        f = self.f
        ch = self.chapters[-1]
        stock = f.company
        val = a.valuation
        review = a.quality_review
        ch.tables.append(
            Table(
                "五种买入逻辑与优质复利特征",
                ["投资逻辑", "逻辑评价", "买入评价", "持有复查条件", "分析依据"],
                [
                    [
                        t.name,
                        t.evaluation,
                        "符合测算条件" if t.buy == "满足买入条件" else t.buy,
                        t.invalid
                        if t.status not in {"资料不足", "模型不适用"}
                        else t.status,
                        t.reason,
                    ]
                    for t in a.theses
                ]
                + [
                    [
                        "优质复利",
                        "符合研究条件" if review.qualifies else review.result,
                        review.price_view,
                        "跟踪盈利排名、增长和累计现金覆盖。"
                        if review.qualifies is not None
                        else review.result,
                        review.evidence,
                    ]
                ],
            )
        )
        ch.notes.append(
            "五类均要求近四季扣非利润为正且未触发经营预警。逻辑成立后，统一用第 43 项四年年化 8% 参考价判断价格。多项成立时全部列出，未验证哪一项最能解释未来收益。持有复查条件仅供核对原买入理由，不代表卖出信号。"
        )
        ch.notes.append(
            "优质复利只评价经营质量，不单独触发买入。按观察日同一组公司比较三个年度的同期资产盈利率，前三分之一向下取整，并列按股票代码排序。三年累计现金覆盖率为三期经营现金流合计除以扣非利润合计。80% 为研究假设，还须未触发经营预警。"
        )
        evidence = review.evidence
        if f.ordinary and isfinite(a.ref_rate + f.rate() + f.quality):
            evidence += f"本期资产盈利率 {pct(f.rate())}，三年均值 {pct(f.quality)}，同行对应中位数为 {pct(a.ref_rate)} 和 {pct(reference(v.quality for v in a.peers))}。"
        quality = review.result
        if (
            f.ordinary
            and f.rate() > a.ref_rate
            and (f.annual() < 0 or f.annual("revenue") < 0)
        ):
            quality = "盈利率领先，增长中断"
        self.put(42, quality, evidence, met=review.qualifies)
        if isfinite(val.price() + stock.close):
            crossed = missing = 0
            alternatives = []
            for index in range(len(a.peers)):
                remaining = (p.multiple for j, p in enumerate(a.peers) if j != index)
                price = replace(val, multiple=reference(remaining)).price()
                if not isfinite(price):
                    missing += 1
                else:
                    alternatives.append(price)
                    if (stock.close <= price) != (stock.close <= val.price()):
                        crossed += 1
            bounds = (
                f"可测算的四年参考价范围为 {min(alternatives):.2f} 至 {max(alternatives):.2f} 元。"
                if alternatives
                else ""
            )
            ch.notes.append(
                f"同行敏感性　逐一移除 {len(a.peers)} 家同行，{crossed} 次改变价格是否达标的判断，{missing} 次因有效同行少于 5 家无法估价。"
                + bounds
            )
            if stock.close > 0 and val.price() > 0:
                self.metrics["price"] = {
                    "close": float(stock.close),
                    "reference": val.price(),
                    "premium": growth(stock.close, val.price()),
                    "change": growth(val.price(), stock.close),
                    "base_return": val.scenario(4, 1, 1, stock.close)[3],
                    "dividend": val.dividend,
                    "dividend_threshold": val.dividend / 0.03,
                }
            goals = [5, 8, 10, 15]
            ch.tables.append(
                Table(
                    "目标年化回报对应的观察日参考价（元）",
                    ["期限", *[str(g) + "%" for g in goals]],
                    [
                        [f"{y} 年", *[show(val.price(y, g)) for g in goals]]
                        for y in (2, 4)
                    ],
                )
            )
            scenarios = []
            for years in (2, 4):
                for tag, k, d in [("悲观", 0.7, 0.5), ("基准", 1, 1), ("乐观", 1.2, 1)]:
                    end, div, total, cagr = val.scenario(years, k, d, stock.close)
                    scenarios.append(
                        [str(years), tag, show(end), show(div), pct(total), pct(cagr)]
                    )
            ch.tables.append(
                Table(
                    "每股价格与含息回报情景",
                    [
                        "年数",
                        "情景",
                        "期末价（元）",
                        "股息（元）",
                        "累计回报",
                        "年化回报",
                    ],
                    scenarios,
                )
            )
            self.put(
                43,
                "满足四年测算目标" if stock.close <= val.price() else "高于四年参考价",
                f"收盘价 {stock.close:.2f} 元。按股本不变、基准每股扣非盈利 {val.eps:.2f} 元、年股息 {val.dividend:.2f} 元和期末估值 {val.multiple:.2f} 倍测算，两年和四年年化 8% 参考价分别为 {val.price(2):.2f}、{val.price():.2f} 元。",
                met=stock.close <= val.price(),
            )
            ch.notes.append(
                f"固定股本。当前与三年同期扣非利润中位数取低，折合每股 {val.eps:.4f} 元，期末估值采用同行正扣非市盈率中位数 {val.multiple:.2f} 倍。前三完整年平均股息随盈利下降下调，以上期至本期利润比例折算且不超过当前每股扣非盈利。未连续派息则不计股息，基准每年 {val.dividend:.4f} 元。"
            )
            ch.notes.append(
                "悲观情景将利润及倍数各下调 30%，股息减半。乐观情景两项各上调 20%，股息不变。参考价为期末股价加累计股息按目标年化折现，未计税费和再投资。过高的同行倍数会高估全部情景，损失可能超过悲观测算。"
            )
        elif f.ordinary and f.flow() <= 0:
            self.put(
                43, "不适用正盈利估值", "近四季扣非利润非正，未使用正盈利估值模型。"
            )
        else:
            self.put(
                43,
                "无法估价",
                "需有效收盘价、普通企业正盈利、正的三年同期利润中位数、股本、股息记录和至少五家有效同行扣非市盈率。",
            )
        matches = a.matched
        self.put(
            44,
            a.coverage,
            "符合条件的逻辑包括" + "、".join(t.name for t in matches) + "。"
            if matches
            else "、".join(t.name + "：" + t.evaluation for t in a.theses) + "。",
        )
        if matches or not any(t.status in ("资料不足", "模型不适用") for t in a.theses):
            self.rules[44] = bool(matches)
        if self.decision not in ("暂不能判断", "模型不适用"):
            self.rules[47] = self.rules[49] = self.decision == "符合测算条件"
        risks = []
        if f.warning:
            risks.append("触发联合经营预警")
        if f.ordinary and f.flow("cashflow") < f.flow():
            risks.append("现金流低于扣非利润")
        if f.ordinary and f.annual() < 0:
            risks.append("滚动扣非利润下滑")
        if stock.close > val.price():
            risks.append("价格高于四年参考价")
        headline = risks[0] if risks else "风险尚难量化"
        if isfinite(val.price() + stock.close):
            if not risks:
                headline = "复核盈利与估值假设"
            # 当前盈利可能高于估价采用的三年中位数。反推增长要从实际每股盈利出发。
            actual = ratio(f.flow(), f.value("shares"))
            need = (stock.close * 1.08**4 - 4 * val.dividend) / val.multiple
            # 期末后已除权时，收盘价与旧股数对应的每股盈利不可直接比较。
            period = str(stock.snapshot.quarters[0].period)
            if any(
                bonus
                for day, (_, bonus) in (self.data.actions or {}).items()
                if day > period
            ):
                headline = "股本变化，需复核估价"
                risks.append(
                    "财报期末后有送转，第 43 项仍按原股本假设测算，不用除权后的股价推算盈利增幅"
                )
            elif need > 0 and actual > 0:
                # 只改变退出倍数，固定股本和派息。用实际盈利作增长起点。
                target = stock.close * 1.08**4 - 4 * val.dividend
                self.metrics["requirements"] = {
                    "actual": actual,
                    "flat_multiple": target / actual,
                    "cases": [
                        [
                            multiple,
                            target / multiple,
                            ((target / multiple / actual) ** 0.25 - 1) * 100,
                        ]
                        for multiple in (
                            val.multiple * 0.7,
                            val.multiple,
                            val.multiple * 1.2,
                        )
                    ],
                }
                gap = growth(need, actual)
                if headline == "滚动扣非利润下滑" and gap > 0:
                    headline = f"盈利下滑，达标需增长 {gap:.1f}%"
                risks.append(
                    f"维持股本、年股息和基准期末倍数，按收盘价买入要达到四年年化 8%，"
                    f"期末每股扣非盈利需达 {need:.3f} 元，较当前 {actual:.2f} 元累计变化 {gap:+.1f}%"
                )
            elif need <= 0:
                risks.append("仅假设股息已覆盖回报目标，仍需核实派息可持续性")
            stress = val.scenario(4, 0.7, 0.5, stock.close)[2]
            risks.append(f"悲观情景四年回报 {pct(stress)}")
        self.put(
            45,
            headline,
            "。".join(risks) + "。"
            if risks
            else "需核对盈利、现金流和可比估值，未覆盖的风险仍然存在。",
        )
        # 原等待实验另有入组要求，未能逐项核实前不引用该频率。
        wait = a.reason
        if self.decision == "暂不支持买入":
            if f.warning or f.flow() <= 0:
                wait = (
                    "先复查滚动扣非能否保持为正、联合预警是否解除。再看五种逻辑和价格。"
                )
            elif not matches:
                wait = "价格变化时重算股息率和同行双低。财报更新时复查增长、现金流及参考价。"
            else:
                wait = (
                    "确认原有逻辑仍成立，再用更新后的盈利、股息和同行倍数重算参考价。"
                )
        self.put(47, self.decision, wait)
        self.put(
            48,
            "复查" + "、".join(t.name for t in matches)
            if matches
            else "核对原买入理由",
            "".join(t.invalid for t in matches) + " 任一逻辑还需复查盈利和联合预警。"
            if matches
            else "未读取原买入理由。可对照下表复查，当前不满足买入条件不能单独作为卖出理由。",
        )
        synthesis = f"{quality}。{a.reason}{a.holding_risk.result}。"
        if (
            self.decision == "暂不支持买入"
            and "requirements" in self.metrics
            and f.annual() < 0
            and f.rate() > a.ref_rate
        ):
            growth_needed = self.metrics["requirements"]["cases"][1][2]
            if growth_needed > 0:
                synthesis = (
                    f"资产盈利率领先同行，但近四季扣非利润同比 {pct(f.annual())}。"
                    f"基准股息与倍数下，四年年化 8% 仍需每股扣非利润年均增长 {growth_needed:.2f}%。"
                    f"{a.coverage}。{a.holding_risk.result}。"
                )
        self.put(49, self.decision, synthesis)

    def item(self, i: int, label: str) -> dict[str, str]:
        """资料、条件和验证范围分开。仅描述事实的行无需二元判断。"""
        f, a, data = self.f, self.a, self.data
        qs = data.stock.snapshot.quarters
        status = "可用"
        scope = (
            "样本内回放"
            if i in self.history or (35 <= i <= 41 and i in self.rows)
            else "仅计算"
        )
        result, evidence = self.rows.get(i, ("资料不足", ""))
        if (
            not f.ordinary
            and qs
            and qs[0].report
            and i not in (18, 30, 32, 33, 35, 36, 37, 38, 39, 41)
        ):
            status = result = "模型不适用"
            evidence = "该企业不适用普通企业模型，需按所属行业另行核实。"
        elif i not in self.rows:
            status = "缺资料"
            if i in (10, 17, 24, 40, 46):
                scope = "未验证"
                if not eligible(data):
                    status, result = "不可比", "历史样本不适用"
                evidence = (
                    "市场、成分资格、行业、统计版本或观察日未满足历史样本要求。"
                    if not eligible(data)
                    else "缺少匹配本组所需的同期经营或估值数据，未引用历史频率。"
                )
            elif i in (23, 30, 31, 32, 33, 35, 36, 37, 38, 39, 41):
                if i == 23 and self.profit_timing_gap:
                    status, result, evidence = (
                        "不可比",
                        "公告与价格未对齐",
                        self.profit_timing_gap,
                    )
                elif i == 23 and not isfinite(f.annual()):
                    evidence = "缺少本期或上年同期可比的近四季扣非利润总额。"
                    if f.flow(i=4) <= 0:
                        status, result = "不可比", "同比基数非正"
                        evidence = "上年同期扣非利润总额非正，不能按同比增速比较方向。"
                elif i == 31:
                    evidence = (
                        "需可比的近四季经营现金流、扣非利润、实际派息总额和资本开支。"
                    )
                elif data.actions is None:
                    evidence = "缺少分红送转记录，不能按零派息计算。"
                elif i == 30:
                    evidence = "行情未覆盖三个完整除息年度。"
                elif i == 32 and self.yield_base == 0:
                    status, result, evidence = (
                        "不可比",
                        "上期未派息",
                        "上期每股派息为零，不能计算股息增长率。",
                    )
                else:
                    evidence = (
                        "缺少完整月末、连续报价或相应期间的可比数据，见持有回放。"
                    )
            elif i in (19, 20, 21, 22, 25, 26, 27, 28, 29):
                evidence = f"同期有效同行 {len(a.peers)} 家。需核实公司及同行的对应倍数或同比数据，同行基准至少需要 5 家。"
            elif i == 18:
                evidence = "需当日有效 PE、PB 及各至少 120 个交易日的正值。"
            else:
                evidence = {
                    1: "需近四季扣非利润及期初期末总资产。",
                    2: "需连续五年同期资产盈利率。",
                    3: "需本季归母利润与扣非利润。",
                    4: "需近四季经营现金流及扣非利润。",
                    5: "需本期与两年前同期营收和扣非利润。",
                    6: "需滚动营收、扣非利润及同期正基数。",
                    7: "需三季营收与扣非同比。",
                    8: "需连续两季营收与扣非同比。",
                    9: "需本季与上年同期正营收及扣非利润。",
                    11: "需连续两季扣非同比。",
                    12: "需本季营收同比和连续两季扣非变化。",
                    13: "需当季经营现金流。",
                    14: "需同季归母与扣非利润同比。",
                    16: "需连续两季扣非同比。",
                }.get(i, "需核实本期财报和同期可比数据。")
                bases = {
                    6: [f.flow(k, 4) for k in ("revenue", "adjusted")],
                    7: [
                        f.flow(k, j + 4, single=True)
                        for j in range(3)
                        for k in ("revenue", "adjusted")
                    ],
                    8: [
                        f.flow(k, j + 4, single=True)
                        for j in range(2)
                        for k in ("revenue", "adjusted")
                    ],
                    9: [f.flow("revenue", 4, single=True)],
                    14: [f.flow(k, 4, single=True) for k in ("profit", "adjusted")],
                }
                if any(
                    v <= 0
                    for v in bases.get(
                        i,
                        [f.flow(i=j, single=True) for j in (4, 5)]
                        if i in (11, 16)
                        else [],
                    )
                ):
                    status, result = "不可比", "同比基数非正"
        elif i in (31, 43) and f.flow() <= 0 or i in (21, 29) and self.no_match:
            status = "不可比"
        elif i == 13 and not isfinite(f.quarter("cashflow")):
            status = "不可比" if f.flow("cashflow", 4, single=True) <= 0 else "缺资料"
        elif (
            (i == 1 and not isfinite(a.ref_rate))
            or i == 15
            or (
                i == 21
                and (29 not in self.rows or not isfinite(f.flow() + f.flow("cashflow")))
            )
            or i == 31
            or (i == 42 and a.quality_review.qualifies is None)
            or (i == 43 and not isfinite(a.valuation.price() + data.stock.close))
            or (i == 44 and i not in self.rules)
            or (i in (47, 49) and self.decision == "暂不能判断")
            or (i == 34 and result in ("资料不足", "现金流待核实"))
        ):
            status = "缺资料"
        rule = ""
        if i in self.rules:
            rule = "成立" if self.rules[i] else "不成立"
        elif i in (1, 4, 11, 12, 16, 18, 19, 20, 42, 43, 44, 47, 49):
            rule = "无法判断"
        return {
            "number": f"{i:02d}",
            "item": label,
            "result": result,
            "evidence": evidence,
            "data_status": status,
            "rule": rule,
            "evidence_scope": scope,
        }

    @property
    def decision(self) -> str:
        return {"基准假设下满足买入条件": "符合测算条件", "无法判断": "暂不能判断"}.get(
            self.a.decision, self.a.decision
        )

    def structured(self) -> dict:
        """冻结分析结果，独立复算不加载展示层。"""
        # 同一实例可先取结构化结果再生成正文，避免重复累加条目和附表。
        self.chapters = [Chapter(s) for s in CHAPTERS]
        self.metrics = {}
        self.financial()
        self.comparison()
        self.holding()
        self.judgment()
        data, f = self.data, self.f
        snap = data.stock.snapshot
        current = snap.quarters[0].report if snap.quarters else None
        for i, label in enumerate(LABELS, 1):
            chapter = self.chapters[next(j for j, end in enumerate(ENDS) if i <= end)]
            chapter.items.append(self.item(i, label))
        changes = {
            key: value
            for key, value in {
                "rate": f.rate(),
                "peer_rate": self.a.ref_rate,
                "sales": f.annual("revenue"),
                "profit": f.annual(),
                "cash": f.quarter("cashflow"),
                "margin": 100 * ratio(f.flow(), f.flow("revenue")),
            }.items()
            if f.ordinary and isfinite(value)
        }
        self.metrics.update(
            changes=changes,
            ordinary=f.ordinary,
            no_match=self.no_match,
            peer_count=len(self.a.peers),
            growth_peers=sum(
                isfinite(v.quarter() + v.quarter("revenue")) for v in self.a.peers
            ),
            member=bool(data.member and data.scope),
            traded=str(snap.as_of) in data.quotes and data.stock.close > 0,
            benchmark=str(snap.as_of) in data.benchmark,
            dividends=all(map(isfinite, self.a.paid)),
            period=str(current.period) if current else "",
            notice=str(current.notice) if current else "",
            missing=sorted(k for k, v in current.values.items() if v is None)
            if current
            else [],
            history_cutoff=str(CUTOFF) if self.history else "",
        )
        matches = [t.name for t in self.a.matched]
        return {
            "version": "deep-research-v3",
            "name": clean(data.name),
            "industry": clean(data.industry),
            "latest": bool(data.provenance),
            "issues": list(data.issues),
            "coverage_notes": list(data.coverage_notes),
            "warnings": list(snap.warnings),
            "metrics": self.metrics.copy(),
            "reason": self.a.reason,
            "theses": [asdict(t) for t in self.a.theses],
            "symbol": snap.symbol,
            "as_of": str(snap.as_of),
            "dataset": snap.dataset_id,
            "decision": self.decision,
            "matches": matches,
            "security": asdict(data.stock.identity),
            "history_version": VERSION if self.history else None,
            "quality_review": asdict(self.a.quality_review),
            "holding_risk": asdict(self.a.holding_risk),
            # 多种逻辑并存时，列表顺序不代表对收益的解释力。
            "primary": matches[0] if len(matches) == 1 else None,
            "chapters": [asdict(c) for c in self.chapters],
        }

    def build(self) -> dict:
        """先形成冻结结果，再将副本交给独立版本的 Markdown 展示层。"""
        from copy import deepcopy

        from stock_robot.data.storage.source_files import json_digest
        from stock_robot.report.deep_reading import EDITION, render

        result = self.structured()
        markdown = render(deepcopy(result))
        return {
            **result,
            "markdown": markdown,
            "presentation": {
                "edition": EDITION,
                "digest": json_digest([EDITION, markdown]),
            },
        }
