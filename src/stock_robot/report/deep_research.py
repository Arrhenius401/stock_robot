"""无模型的个股深度研究。网页、下载和结构化数据共用一次判断。"""

from dataclasses import asdict, dataclass, field
from itertools import pairwise
from math import isfinite, nan
from statistics import mean, median, pstdev

from stock_robot.analysis.deep_research import assess, growth, ratio, reference, valid
from stock_robot.analysis.deep_returns import windows
from stock_robot.data.providers.deep_research import ResearchData
from stock_robot.report.deep_history import CUTOFF, VERSION, historical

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
    "同等质量企业比价",
    "历史分红稳定性",
    "股息可持续性",
    "高股息陷阱识别",
    "长期收益来源拆解",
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

    def markdown(self):
        lines = [f"### {self.title}", ""] if self.title else []
        for row in [self.columns, ["---"] * len(self.columns), *self.rows]:
            lines.append("| " + " | ".join(map(clean, row)) + " |")
        return "\n".join(lines)


@dataclass
class Chapter:
    title: str
    items: list[dict[str, str]] = field(default_factory=list)
    tables: list[Table] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def markdown(self):
        rows = [
            [r["number"], r["item"], "**" + r["result"] + "**", r["evidence"]]
            for r in self.items
        ]
        main = Table("", ["编号", "分析项目", "分析结果", "分析依据"], rows)
        return "\n\n".join(
            [
                f"## {self.title}",
                main.markdown(),
                *(t.markdown() for t in self.tables),
                *self.notes,
            ]
        )


class Report:
    def __init__(self, data: ResearchData):
        self.data = data
        self.a = assess(data)
        self.rows = historical(self.a)
        self.chapters = [Chapter(s) for s in CHAPTERS]
        self.f = self.a.facts

    def put(self, i: int, result: str, evidence: str):
        self.rows[i] = (result, evidence)

    def financial(self):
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
            )
        if len(valid(rates)) == 5:
            self.put(
                2,
                "盈利率连续下降"
                if all(a > b for a, b in pairwise(rates))
                else f"波动 {pstdev(rates):.2f} 个百分点",
                f"五期均值 {pct(mean(rates))}，总体标准差 {pstdev(rates):.2f} 个百分点。",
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
        sr, pr = f.annual("revenue"), f.annual()
        if isfinite(sr + pr):
            self.put(
                6,
                ("增收" if sr > 0 else "营收未增") + ("增利" if pr > 0 else "不增利"),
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
                    for i, (s, v) in enumerate(recent)
                ],
            )
        )
        if all(isfinite(s + v) for s, v in recent):
            count = sum(s > 0 and v > 0 for s, v in recent)
            self.put(
                7,
                f"{count} 季同步增长",
                "统计最近三季营收和扣非利润同时同比增长的次数。",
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
                "利润率拖累利润"
                if effect < 0
                else "利润率拉动利润"
                if effect > 0
                else "利润率影响为零",
                f"固定上年同期利润率，收入变化影响 {money(volume)} 亿元，利润率变化影响 {money(effect)} 亿元，合计 {money(q - adj)} 亿元。成本与售价原因待核实。",
            )
        if isfinite(v + v1):
            self.put(
                11,
                "连续两季下降" if v < 0 and v1 < 0 else "未连续两季下降",
                f"上季和本季扣非利润同比为 {pct(v1)}、{pct(v)}。",
            )
        if f.warning is not None:
            self.put(
                12,
                "触发经营预警" if f.warning else "未触发联合预警",
                "联合预警要求单季扣非利润连续两季在正基数上同比下降，且本季营收同比下降。",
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
        self.put(
            15,
            "短期偿债能力待核实",
            f"资产负债率从 {pct(debt[0])} 变为 {pct(debt[1])}。缺少短债期限和受限资金明细。",
        )
        if isfinite(v + v1):
            self.put(
                16,
                "达到恢复条件" if min(v, v1) >= 0 else "未达到恢复条件",
                "近两季扣非利润须为正且同比不降。本项只检查恢复条件，不推断经营低谷。",
            )
        c3.notes.append("同比增速仅比较正基数。表中 — 表示缺数据或口径不可比。")

    def comparison(self):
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
            )
        if not f.ordinary:
            return
        ok = all(map(isfinite, [pe, pb, a.ref_pe, a.ref_pb]))
        low = ok and pe <= a.ref_pe and pb <= a.ref_pb
        if ok:
            self.put(
                19,
                "均不高于同行" if low else "未全部低于同行",
                f"与同行中位数相比，PE 相差 {growth(pe, a.ref_pe):+.2f}%，PB 相差 {growth(pb, a.ref_pb):+.2f}%。",
            )
            self.put(
                20,
                "同行双低" if low else "未达同行双低",
                f"要求 PE 不高于 {a.ref_pe:.2f} 倍，PB 不高于 {a.ref_pb:.2f} 倍。",
            )
            self.put(
                22,
                "双低伴随经营预警"
                if low and f.warning
                else "折价需核实"
                if low
                else "未满足双低条件",
                "相对估值无法证明低估。需同时检查扣非利润、现金流及可比同行的盈利水平。",
            )
        peers = a.peers
        near = [
            v
            for v in peers
            if abs(v.rate() - f.rate()) <= 1 and isfinite(v.company.pe + v.company.pb)
        ]
        if near and isfinite(pe + pb):
            mid = median(v.company.pe for v in near)
            n = sum(v.company.pe < pe and v.company.pb < pb for v in near)
            self.put(
                21,
                "匹配后仍有折价" if pe < mid else "匹配后无折价",
                f"盈利率相差不超过 1 个百分点的 {len(near)} 家同行 PE 中位数 {mid:.2f} 倍，本公司相差 {growth(pe, mid):+.2f}%。仅作描述。",
            )
            self.put(
                29,
                f"{n} 家同行两项更低",
                f"{len(near)} 家盈利率相近的同行中，{n} 家 PE、PB 均低于本公司。未控制规模及负债。",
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
                f"共 {len(group) + 1} 家单季同比可比企业，按增速降序排名，同值并列。",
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
                f"本季扣非利润增速相对同行中位数相差 {differences[-1]:+.2f} 个百分点。",
            )
        if all(map(isfinite, differences)):
            self.put(
                28,
                "相对表现改善"
                if differences[-1] > differences[0]
                else "相对表现未改善",
                "近三季扣非利润增速与同行相差 "
                + "、".join(f"{v:+.2f}" for v in differences)
                + " 个百分点。",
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
        data, a, f = self.data, self.a, self.f
        c6, c7 = self.chapters[5:7]
        paid = a.paid
        series, last = windows(data)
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
        if f.ordinary and isfinite(a.valuation.dividend + f.flow("cashflow")):
            self.put(
                31,
                "经营现金流覆盖利润"
                if f.flow("cashflow") >= f.flow()
                else "现金覆盖不足",
                f"近四季经营现金流为扣非利润的 {show(ratio(f.flow('cashflow'), f.flow()))} 倍。模型每股年股息 {a.valuation.dividend:.4f} 元。缺资本开支明细，不能确认自由现金流覆盖。",
            )
        if last:
            if f.ordinary and isfinite(f.annual()):
                self.put(
                    23,
                    "股价与利润反向"
                    if last.price * f.annual() < 0
                    else "未出现反向变动",
                    f"近一年含送转的价格回报 {pct(last.price)}，近四季扣非利润同比 {pct(f.annual())}。",
                )
            self.put(
                33,
                f"近一年回报 {pct(last.net)}",
                f"价格贡献 {last.price:+.2f} 个百分点，税前股息贡献 {last.income:.2f} 个百分点。",
            )
            if min(paid[-2:]) > 0 and isfinite(sum(paid[-2:]) + data.stock.close):
                old = data.quotes[last.start][0]
                units = 1.0
                for d, (_, bonus) in (data.actions or {}).items():
                    if last.start < d <= last.end:
                        units *= 1 + bonus
                y0 = paid[-2] * units / old
                y1 = paid[-1] / data.stock.close
                self.put(
                    32,
                    "股价下跌推高股息率"
                    if y1 > y0 and paid[-1] <= paid[-2]
                    else "需结合股息变化",
                    f"按已结束年度股息与对应观察价计算，股息率由 {pct(y0 * 100)} 变为 {pct(y1 * 100)}，每股股息变化 {growth(paid[-1], paid[-2]):+.2f}%。",
                )
        if data.actions is None:
            c6.notes.append("分红送转记录缺失，未按零派息估计股息或含息回报。")
        self.put(
            34,
            a.holding_risk.result,
            a.holding_risk.evidence
            + "未读取个人仓位或原始买入理由，复查条件见第 48 项。",
        )
        c7.notes.append(
            "取最近至多 48 个已有两年行情的月末起点，按收盘价买入，股息留存、送转调整，未计税费。按月末净值计算回撤。缺报价的窗口剔除，窗口重叠。"
        )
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
        if stats:
            c7.tables.append(
                Table(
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
            )
            self.put(
                35,
                f"{max(stats, key=lambda row: median(v.net for v in series[int(row[0])]))[0]} 个月中位数最高",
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
                f"已回本窗口从买入到首次回本的中位数为 {median(recovered):g} 个月。"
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
        groups = []
        for tag in ("上涨", "震荡", "下跌"):
            group = [v.net for v in two if v.market == tag]
            groups.append(
                [
                    tag,
                    str(len(group)),
                    pct(median(group)) if group else "—",
                    str(sum(v < 0 for v in group)),
                ]
            )
        c7.tables.append(
            Table(
                "买入前六个月沪深 300 走势与两年回报",
                ["环境", "起点", "中位数", "亏损次数"],
                groups,
            )
        )
        known = [w for w in two if w.market != "缺指数"]
        if known:
            best = max(
                {w.market for w in known},
                key=lambda tag: (median(w.net for w in known if w.market == tag), tag),
            )
            self.put(
                41,
                best + "组中位数最高"
                if len({w.market for w in known}) >= 2
                else "缺少其他环境对照",
                "指数涨幅超过 5% 为上涨，跌幅超过 5% 为下跌，其余为震荡。缺前期指数的窗口不参与比较。",
            )

    def judgment(self):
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
                        t.buy,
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
            "五类均要求近四季扣非利润为正且未触发经营预警。逻辑成立后，统一用第 43 项四年年化 8% 参考价判断价格。多项成立时按表中顺序说明主因，顺序不代表收益排名。持有复查条件仅供核对原买入理由，不代表卖出信号。"
        )
        ch.notes.append(
            "优质复利只评价经营质量，不单独触发买入。按观察日同一组公司比较三个年度的同期资产盈利率，前三分之一向下取整，并列按股票代码排序。三年累计现金覆盖率为三期经营现金流合计除以扣非利润合计。80% 为研究假设，还须未触发经营预警。"
        )
        evidence = review.evidence
        if f.ordinary and isfinite(a.ref_rate + f.rate() + f.quality):
            evidence += f"本期资产盈利率 {pct(f.rate())}，三年均值 {pct(f.quality)}，同行对应中位数为 {pct(a.ref_rate)} 和 {pct(reference(v.quality for v in a.peers))}。"
        self.put(42, review.result, evidence)
        if isfinite(val.price() + stock.close):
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
            need = (stock.close * 1.08**4 - 4 * val.dividend) / val.multiple
            self.put(
                43,
                "满足四年测算目标" if stock.close <= val.price() else "高于四年参考价",
                f"观察价 {stock.close:.2f} 元，两年和四年年化 8% 参考价分别为 {val.price(2):.2f}、{val.price():.2f} 元。四年折价 {pct(100 * (1 - stock.close / val.price()))}，维持股息与倍数需期末每股盈利 {max(0, need):.3f} 元。",
            )
            ch.notes.append(
                f"固定股本。当前与三年同期扣非利润中位数取低，折合每股 {val.eps:.4f} 元，期末估值采用同行正扣非市盈率中位数 {val.multiple:.2f} 倍。前三完整年平均股息随盈利下降下调，以上期至本期利润比例折算且不超过当前每股扣非盈利。未连续派息则不计股息，基准每年 {val.dividend:.4f} 元。"
            )
            ch.notes.append(
                "悲观情景将利润及倍数各下调 30%，股息减半。乐观情景两项各上调 20%，股息不变。参考价为期末股价加累计股息按目标年化折现，未计税费和再投资。过高的同行倍数会高估全部情景，损失可能超过悲观测算。"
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
            else "各项条件与买入评价见下表。",
        )
        risks = []
        if f.warning:
            risks.append("触发联合经营预警")
        if f.ordinary and f.flow("cashflow") < f.flow():
            risks.append("现金流低于扣非利润")
        if f.annual() < 0:
            risks.append("滚动扣非利润下滑")
        if stock.close > val.price():
            risks.append("价格高于四年参考价")
        if isfinite(val.price() + stock.close):
            stress = val.scenario(4, 0.7, 0.5, stock.close)[2]
            risks.append(f"悲观情景四年回报 {pct(stress)}")
        self.put(
            45,
            risks[0] if risks else "风险尚难量化",
            "，".join(risks) + "。"
            if risks
            else "需核对盈利、现金流和可比估值，未覆盖的风险仍然存在。",
        )
        waiting = (
            "历史双低组等两成折价仅 73/217 次成交，等待可能错失上涨。"
            if stock.snapshot.as_of >= CUTOFF and f.ordinary
            else ""
        )
        self.put(
            47,
            a.decision,
            a.reason + waiting,
        )
        self.put(
            48,
            "复查" + matches[0].name if matches else "核对原买入理由",
            matches[0].invalid + " 任一逻辑还需复查盈利和联合预警。"
            if matches
            else "未读取原买入理由。可对照下表复查，当前不满足买入条件不能单独作为卖出理由。",
        )
        self.put(
            49, a.decision, f"{review.result}。{a.reason}{a.holding_risk.result}。"
        )

    def build(self):
        self.financial()
        self.comparison()
        self.holding()
        self.judgment()
        data = self.data
        snap = data.stock.snapshot
        current = snap.quarters[0].report if snap.quarters else None
        label = "收盘日" if data.provenance else "历史观察日"
        meta = f"{label} {snap.as_of}　｜　{clean(data.industry)}　｜　{'当日在池' if data.member else '历史成分，观察日已不在池'}"
        if current:
            meta += f"　｜　报告期 {current.period}　｜　公告日 {current.notice}"
        basis = f"按观察日收盘价 {show(data.stock.close)} 元及此前公告测算，不代表实时行情。扣非利润指扣除非经常性损益后的归母净利润。"
        title = f"# {clean(data.name)}（{snap.symbol}）个股深度研究"
        summary = f"**买入价值　{self.a.decision}。** {self.a.reason}"
        review = self.a.quality_review
        quality = f"**企业质量　{review.result}。**"
        if review.qualifies:
            quality += " 近三年盈利率持续位居行业前列，营收和扣非利润逐年增长。"

        risk = self.a.holding_risk
        parts = [
            title,
            meta,
            summary,
            quality,
            f"**持有风险　{risk.result}。** {risk.evidence}",
            basis,
        ]
        if data.provenance:
            parts.append(
                "**数据说明**　"
                + "".join(clean(v) for v in (*data.issues, *data.coverage_notes))
            )
        for i, label in enumerate(LABELS, 1):
            chapter = self.chapters[next(j for j, end in enumerate(ENDS) if i <= end)]
            unavailable = (
                "缺少可比较且已到期的历史样本。"
                if i in (10, 17, 24, 40, 46)
                else "本批次缺少可比财报、行情或足够同行，或普通企业口径不适用。"
            )
            result, evidence = self.rows.get(i, ("资料不足", unavailable))
            chapter.items.append(
                {
                    "number": f"{i:02d}",
                    "item": label,
                    "result": result,
                    "evidence": evidence,
                }
            )
        parts.extend(c.markdown() for c in self.chapters)
        source = (
            f"行情、指数和成分股对齐至 {snap.as_of}。财报按公告日严格早于收盘日筛选，分红送转按实际除权除息日计入。下列采集时间均为北京时间，复用资料保留原采集时间。"
            if data.provenance
            else f"行情、财报及除息记录来自本地沪深 300 发布批次 {clean(data.version)}，"
        )
        notes = [
            f"{source}摘要 {snap.dataset_id[:12]}。{snap.limitation}",
            *(["\n".join(data.provenance)] if data.provenance else []),
            *snap.warnings,
        ]
        if data.provenance and current:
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
            missing = [fields.get(k, k) for k, v in current.values.items() if v is None]
            if missing:
                notes = [v for v in notes if v != "最新报告有字段缺失"]
                notes.append(
                    "本期财报来源未提供" + "、".join(missing) + "，未用其他口径填补。"
                )
        if snap.as_of >= CUTOFF and self.f.ordinary:
            notes.append(
                f"历史汇总 {VERSION}，截至 {CUTOFF}。第 10、24、40、46 项来自 2014—2023 年 5、9、11 月末非金融历史成分，四年窗口截至 2021 年起算。第 17 项按 2013—2025 年新公告统计，第 47 项为另一组两年等待实验。"
            )
            notes.append(
                "第 46 项按投入股票的成本含买入费用与税前股息核算。五类合并后，四年测算达标的 702 笔成交中仅 209 笔实际达标，301 笔亏损。历史频率不能视为个股未来概率。"
            )
        parts.extend(["### 资料来源与限制", *notes])
        return {
            "version": "deep-research-v1",
            "symbol": snap.symbol,
            "as_of": str(snap.as_of),
            "dataset": snap.dataset_id,
            "decision": self.a.decision,
            "quality_review": asdict(self.a.quality_review),
            "holding_risk": asdict(self.a.holding_risk),
            "primary": self.a.matched[0].name if self.a.matched else None,
            "chapters": [asdict(c) for c in self.chapters],
            "markdown": "\n\n".join(parts) + "\n",
        }
