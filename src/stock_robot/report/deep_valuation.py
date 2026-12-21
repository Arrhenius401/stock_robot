"""深度事实报告的估值与同行比较。只描述样本位置，不推断价格或收益。"""

from datetime import timedelta
from statistics import median

from stock_robot.data.processing.peer_comparison_rules import finite, metric_summary
from stock_robot.data.providers.deep_facts import Facts
from stock_robot.data.providers.deep_peers import SCOPES, Pool, same_market

Rows = dict[int, tuple[str, str]]
MIN_DAYS = 60
MIN_PEERS = 5
COMPARISONS = (19, 20, 21, 25, 26, 27, 28, 29)


def history_position(
    data: Facts, *, days: dict[str, int] | None = None
) -> tuple[str, str] | None:
    """曲线终值和历史值必须同源。剔除观察日、休市日、非正倍数及无成交日。"""
    v = data.visible_valuation()
    if not v:
        return None
    day = data.day
    traded = set(data.traded)
    results, evidence = [], []
    for label, value, stamp, curve in (
        ("PE", v.pe_ttm, v.pe_as_of, v.pe_history),
        ("PB", v.pb, v.pb_as_of, v.pb_history),
    ):
        if value is None:
            continue
        name = "市盈率 TTM" if label == "PE" else "市净率"
        quote = f"{name} {value:.2f} 倍（{stamp}）"
        if value <= 0:
            evidence.append(quote + "，非正倍数不计算分位")
            continue
        point = finite(curve.get(day)) if day else None
        if not day or day != stamp or day not in traded or point is None or point <= 0:
            evidence.append(quote + "，未对齐当日成交与估值曲线")
            continue
        valid = [
            n
            for d, raw in curve.items()
            if day - timedelta(days=365) <= d < day
            and d in traded
            and (n := finite(raw)) is not None
            and n > 0
        ]
        count = len(valid)
        if days is not None:
            days[label] = count
        if count < MIN_DAYS:
            evidence.append(f"{quote}，近一年仅 {count} 个有效交易日，需 {MIN_DAYS} 日")
            continue
        rank = 100 * (sum(n < point for n in valid) + valid.count(point) / 2) / count
        results.append(f"{label} 第 {rank:.1f} 分位")
        # 不用另一来源的快照倍数替换曲线终值。
        different = (
            f"曲线当日 {point:.2f} 倍，" if f"{value:.2f}" != f"{point:.2f}" else ""
        )
        evidence.append(f"{quote}，{different}对比此前一年 {count} 个有效交易日")
    if not evidence:
        return None
    return "、".join(results) or "仅列已披露估值", "。".join(evidence) + "。"


def _valid(pool: Pool, *keys: str) -> dict[str, dict[str, float]]:
    """按本项所需指标取交集。亏损公司仍可参与增长和盈利能力比较。"""
    result = {}
    for code, member in pool.members.items():
        row = {}
        for key in keys:
            value = finite(getattr(member, key))
            if value is None or (key in ("pe_ttm", "pb") and value <= 0):
                break
            row[key] = value
        else:
            result[code] = row
    return result


def _sample(
    pool: Pool, *keys: str
) -> tuple[dict[str, float], list[dict[str, float]], str]:
    group = _valid(pool, *keys)
    target = group.pop(pool.symbol, {})
    others = list(group.values())
    if not target:
        reason = "本公司缺少同期指标。"
        if "pe_ttm" in keys and pool.symbol not in _valid(pool, "pe_ttm", "pb"):
            reason = "本公司同日 PE、PB 需齐全且均为正。"
    elif len(others) < MIN_PEERS:
        reason = f"符合本项条件的同行仅 {len(others)} 家，至少需 {MIN_PEERS} 家。"
    else:
        reason = ""
    return target, others, reason


def _prices(pool: Pool, rows: Rows, gaps: Rows, counts: dict[str, int]) -> None:
    # 分别比较目标与同行的 PE、PB，并记录每项指标的样本覆盖与展示依据。
    target = pool.members[pool.symbol]
    peers = [dict(symbol=code, **v.model_dump()) for code, v in pool.members.items()]
    results, details = [], []
    for key, label in (("pe_ttm", "PE"), ("pb", "PB")):
        stats = metric_summary(key, getattr(target, key), peers, pool.symbol)
        if stats["status"] == "ok":
            results.append(f"{label} 第 {stats['percentile']:.1f} 分位")
            details.append(
                f"{label} {stats['target']:.2f} 倍，{stats['sample_count']} 家中位数 {stats['median']:.2f} 倍"
            )
        else:
            details.append(f"{label} {stats['reason']}")
    detail = "。".join(details) + "。"
    if results:
        rows[19] = ("、".join(results), detail)
    else:
        gaps[19] = ("暂无法比较", detail)
    ref, group, reason = _sample(pool, "pe_ttm", "pb")
    if ref:
        counts["估值"] = len(group)
    if reason:
        gaps[20] = ("暂无法比较", reason)
        return
    pe, pb = (median(v[k] for v in group) for k in ("pe_ttm", "pb"))
    low = ref["pe_ttm"] <= pe and ref["pb"] <= pb
    rows[20] = (
        "两项均不高于同行中位数" if low else "未达同行双低",
        f"两项均为正的 {len(group)} 家同行，PE 中位数 {pe:.2f} 倍，PB 中位数 {pb:.2f} 倍。",
    )


def _ranking(
    pool: Pool,
    rows: Rows,
    gaps: Rows,
    number: int,
    key: str,
    label: str,
    counts: dict[str, int],
) -> None:
    # 在可比同行范围内计算目标估值位置，同时给出同行中位数。
    ref, group, reason = _sample(pool, key)
    if ref:
        counts[label] = len(group)
    if reason:
        gaps[number] = ("暂无法排名", label + "对照中，" + reason)
        if number == 26:
            gaps[27] = ("暂无法比较", reason)
        return
    values = [v[key] for v in group]
    value = ref[key]
    mid = median(values)
    rank = 1 + sum(v > value for v in values)
    rows[number] = (
        f"{label} 第 {rank}/{len(values) + 1} 名",
        f"本公司 {value:.2f}%，{len(values)} 家同行中位数 {mid:.2f}%。同值并列。",
    )
    if number == 26:
        gap = value - mid
        rows[27] = (
            "增速不低于同行" if gap >= 0 else "增速落后同行",
            f"本期营收同比增速相对 {len(values)} 家同行中位数相差 {gap:+.2f} 个百分点。",
        )


def _trend(pool: Pool, rows: Rows, gaps: Rows) -> None:
    ref, group, reason = _sample(pool, "previous_growth", "revenue_growth_yoy")
    if reason:
        gaps[28] = ("两期对照不足", "需本期与上年同期的营收同比增速。" + reason)
        return
    before, now = (
        ref[k] - median(v[k] for v in group)
        for k in ("previous_growth", "revenue_growth_yoy")
    )
    rows[28] = (
        "相对增速上升"
        if now > before
        else "相对增速下降"
        if now < before
        else "相对增速持平",
        f"与同一组 {len(group)} 家同行中位数相比，营收增速差从上年同期 {before:+.2f} 变为本期 {now:+.2f} 个百分点。",
    )


def _matching(pool: Pool, rows: Rows, gaps: Rows, key: str, label: str) -> None:
    # 先按盈利率筛选，再比较估值。空组不能当作有可比同行但更便宜的家数为零。
    ref, group, reason = _sample(pool, "pe_ttm", "pb", key)
    if reason:
        gaps[21] = gaps[29] = (
            "暂无法比价",
            f"需同日正 PE、PB 和同期{label}。" + reason,
        )
        return
    near = [v for v in group if abs(ref[key] - v[key]) <= 1]
    count = f"{len(group)} 家同行中，有 {len(near)} 家的{label}与本公司相差不超过 1 个百分点。"
    if not near:
        gaps[21] = ("无匹配同行", count + "无法比较匹配组的 PE。")
        gaps[29] = ("无匹配同行", count + "无法统计 PE 和 PB 均更低的家数。")
        return
    mid = median(v["pe_ttm"] for v in near)
    rows[21] = (
        "PE 不高于匹配组" if ref["pe_ttm"] <= mid else "PE 高于匹配组",
        count + f"匹配组 PE 中位数 {mid:.2f} 倍。盈利率相近不能证明盈利质量相同。",
    )
    lower = sum(v["pe_ttm"] < ref["pe_ttm"] and v["pb"] < ref["pb"] for v in near)
    rows[29] = (
        f"{lower} 家两项均更低",
        f"在上述 {len(near)} 家匹配同行中，同时比较 PE 和 PB。",
    )


def comparisons(
    data: Facts, rows: Rows, *, counts: dict[str, int] | None = None
) -> tuple[Rows, str]:
    """成功项写入事实，条件不足单列原因，旧快照不推测同行名单。"""
    pool = data.peers
    if (
        not pool
        or pool.market != data.security.market
        or pool.symbol != data.security.symbol
        or pool.day != data.day
        or pool.day != data.cutoff
        or pool.symbol not in pool.members
        or pool.scope != SCOPES.get(pool.market)
        or not pool.industry
        or not all(same_market(s, pool.market) for s in pool.members)
    ):
        reason = (
            "未取得与收盘日匹配的同行快照。" if data.day else "未核实本公司收盘日。"
        )
        return {i: ("暂无法比较", reason) for i in COMPARISONS}, ""
    gaps: Rows = {}
    # 覆盖表复用实际参与排名的有效样本量，期间错位时只保留估值样本。
    if counts is None:
        counts = {}
    _prices(pool, rows, gaps, counts)
    current = data.periods[0] if data.periods else None
    scope = "美股 F10 同行业样本" if pool.market == "US" else pool.scope
    note = f"同行范围　{scope} · {pool.industry}（{pool.source}）。"
    if (
        not current
        or not pool.start
        or not pool.end
        or pool.end != current.end
        or (pool.market != "US" and pool.start != current.start)
        or (
            pool.market == "US"
            and (pool.basis != "TTM" or not 357 <= (pool.end - pool.start).days <= 373)
        )
    ):
        gaps.update(
            {
                i: ("期间未对齐", "未取得与本公司最新财报对应的同行经营指标。")
                for i in (21, 25, 26, 27, 28, 29)
            }
        )
    else:
        key, label = ("net_margin", "净利率")
        if pool.use_roe or (
            pool.members[pool.symbol].net_margin is None
            and pool.members[pool.symbol].roe is not None
        ):
            key, label = "roe", "ROE"
        _ranking(pool, rows, gaps, 25, key, label, counts)
        _ranking(pool, rows, gaps, 26, "revenue_growth_yoy", "营收增速", counts)
        _trend(pool, rows, gaps)
        _matching(pool, rows, gaps, key, label)
        basis = (
            "近四季"
            if pool.market == "US"
            else pool.basis
            if label == "ROE"
            else "累计"
        )
        note += f"经营指标采用{basis}口径，{pool.start} 至 {pool.end}。"
    return gaps, note + "采用采集时可见的名单和数据，仅作横向比较。"
