"""离线研究汇总，按条件匹配，任何观察日早于样本截止日均不引用。"""

from datetime import date
from math import isfinite

from stock_robot.analysis.deep_research import Assessment
from stock_robot.data.providers.deep_research import EvidenceScope, ResearchData

CUTOFF = date(2025, 12, 31)
VERSION = "hs300-20251231-v1"
# 沪深 300 非金融历史成分，2014—2023 年 5、9、11 月末 6070 次观察。
# 分组键为营收、扣非利润是否增长（2 和 1），估值分组另要求两项倍数有效。
PROFIT = ((591, 1100), (195, 356), (622, 1223), (2101, 3387))
RETURNS = (
    ((537, 0.67), (313, 2.20)),
    ((200, -2.34), (108, 1.09)),
    ((713, -1.47), (343, 0.95)),
    ((2071, -1.41), (1055, -0.04)),
)
# 2013—2025 财报事件按新公告取首次月末，分子为下一季扣非利润下降次数。
NEXT = ((1688, 5904), (809, 1503), (527, 785), (1150, 1603))
# 每类分别按四年参考价未达标、达标排列。记录成交、实际达标、亏损、年化中位数。
REALIZED = {
    "优质成长": ((557, 160, 310, -2.46), (141, 47, 55, 2.71)),
    "低估价值": ((463, 128, 239, -0.42), (585, 161, 261, 1.26)),
    "稳定分红": ((78, 34, 37, 1.70), (89, 32, 26, 4.38)),
    "困境反转": ((173, 49, 91, -1.07), (40, 14, 13, 2.86)),
    "周期修复": ((107, 30, 47, 2.53), (44, 13, 13, 4.60)),
}


def eligible(data: ResearchData) -> bool:
    """有效成员记录与样本约定缺一不可，未知时仅保留可独立核实的计算。"""
    scope = data.scope
    snap = data.stock.snapshot
    return bool(
        scope
        and data.member
        and scope.membership_digest
        and data.industry not in ("", "未分类")
        and snap.as_of >= CUTOFF
        and snap.market == "CN"
        and scope
        == EvidenceScope(
            data.stock.identity,
            snap.as_of,
            data.industry,
            scope.membership_digest,
            sample=VERSION,
        )
    )


def historical(a: Assessment, data: ResearchData) -> dict[int, tuple[str, str]]:
    # 只对满足历史回放口径的标的组装观察日证据，估值与财务字段各按其数据可用性输出。
    f = a.facts
    if not eligible(data) or not f.ordinary or f.company != data.stock:
        return {}
    result = {}
    values = [f.flow(k, i) for k in ("revenue", "adjusted") for i in (0, 4)]
    if all(map(isfinite, values)):
        s, b, p, c = values
        key = 2 * int(s > b) + int(p > c)
        hits, n = PROFIT[key]
        result[10] = (
            f"次年增长占 {hits / n:.1%}",
            f"同样营收{'增长' if s > b else '未增'}、扣非利润{'增长' if p > c else '未增'}的样本中，{hits}/{n} 次次年扣非利润增长。",
        )
        if all(map(isfinite, [f.company.pe, f.company.pb, a.ref_pe, a.ref_pb])):
            low = f.company.pe <= a.ref_pe and f.company.pb <= a.ref_pb
            tag = "估值双低" if low else "估值未双低"
            count, net = ((3521, -1.26), (1819, 0.58))[int(low)]
            result[24] = (
                f"两年中位数 {net:+.2f}%",
                f"同为{tag}的 {count} 笔两年账户，按三成仓位统计。",
            )
            count, net = RETURNS[key][int(low)]
            result[40] = (
                f"两年中位数 {net:+.2f}%",
                f"按第 10 项经营方向及{tag}匹配，三成仓位共 {count} 笔成交。未进一步限定行业。",
            )
    changes = [f.quarter(i=i) for i in range(3)]
    for i, v in enumerate(changes):
        if not isfinite(v):
            break
        if v >= 0 or i == 2:
            stage = i + int(v < 0)
            hits, n = NEXT[stage]
            label = ["本季未降", "首季下降", "连降两季", "至少连降三季"][stage]
            result[17] = (
                f"下季下降占 {hits / n:.1%}",
                f"按新公告分组，{label}的 {n} 个起点中有 {hits} 次下季扣非利润下降。",
            )
            break
    if a.matched and isfinite(a.valuation.price()) and isfinite(f.company.close):
        ok = f.company.close <= a.valuation.price()
        # 各组统计按所有命中计算，不能把顺序靠前的组解释成唯一主因。
        details = []
        loss_rate = 0.0
        for thesis in a.matched:
            n, hits, loss, net = REALIZED[thesis.name][int(ok)]
            loss_rate = loss / n
            details.append(
                f"{thesis.name}组四年测算{'达标' if ok else '未达标'}的 {n} 笔中，实际年化中位数 {net:+.2f}%，{hits} 笔达到 8%，{loss} 笔亏损（{loss / n:.1%}）。"
            )
        result[46] = (
            "多组分别统计" if len(details) > 1 else f"四年亏损占 {loss_rate:.1%}",
            "".join(details) + "各组含共同命中，不能相加。",
        )
    elif not a.matched and all(t.status != "资料不足" for t in a.theses):
        result[46] = (
            "四年亏损占 53.9%",
            "五类均未成立的 2,633 笔历史交易中，四年年化中位数为 −1.72%，713 笔达到年化 8%，1,420 笔亏损。未限定价格条件。",
        )
    return result
