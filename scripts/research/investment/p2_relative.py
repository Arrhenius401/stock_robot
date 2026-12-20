"""研究 P2-E。分开同业折价与四年 8% 情景门槛，沿用原配对和现金路径。"""

from hashlib import sha256
from typing import Any

import numpy as np
import pandas as pd
from effects import KEY, OUT
from p2 import attach, inputs
from p2_margin import DEST as SOURCE
from p2_margin import TARGET, compare, freeze
from p2_safety import matches

DEST = OUT / "p2_relative"
CASE_SHA = "7cea4a5d53fd2d3e48f787a188e15999c509dc6920b84d70ee4f586c9490374e"


def design(x: Any, g: Any) -> dict[str, Any]:
    """每项比较独立匹配。保留 6,070 个起点的分位参照，不在对比组内重新排名。"""
    ratio = g.pe0 / g.ref_pe0
    assert g.passed.equals(ratio.le(1 / TARGET))
    g["relative_pe"] = ratio
    g["group"] = np.select(
        [g.passed, ratio.le(1)], ["pass", "discount"], default="premium"
    )
    discount = g.group.eq("discount")
    premium = g.group.eq("premium")
    out = {}
    for label, side in [
        ("original", g.passed),
        ("pass_vs_discount", g.passed[~premium]),
        ("pass_vs_premium", g.passed[~discount]),
        ("discount_vs_premium", discount[~g.passed]),
        ("below_vs_premium", ~premium),
    ]:
        p = matches(x, side, "margin", price=False)
        assert side.loc[p.left].all() and not side.loc[p.right].any()
        assert (
            g.loc[p.left, "relative_pe"]
            .reset_index(drop=True)
            .lt(g.loc[p.right, "relative_pe"].reset_index(drop=True))
            .all()
        )
        out[label] = p
    return out


def checked(x: Any, g: Any) -> Any:
    """复用安全边际的逐日回撤，核对锁定明细、信号、成交成本、经营结果和实际收益。"""
    source = SOURCE / "cases.csv"
    if sha256(source.read_bytes()).hexdigest() != CASE_SHA:
        raise ValueError("安全边际明细批次不符，须先复核 p2_margin")
    t = pd.read_csv(source, dtype={"code": str})
    assert len(t) == len(g) and not t.duplicated(KEY).any()
    t.index = g.index
    baseline = g.drop(columns=["group", "relative_pe"])
    pd.testing.assert_frame_equal(
        t[baseline.columns].astype({"band": "str"}),
        baseline.astype({"band": "str"}),
        check_dtype=False,
    )
    y = attach(x)
    cols = [
        "trade2",
        "trade4",
        "end2",
        "end4",
        "mult2",
        "mult4",
        "cost",
        "held",
        "filled",
        "fp4",
        "cagr4",
        "win4",
        "loss4",
    ]
    pd.testing.assert_frame_equal(t[cols], y.loc[g.index, cols], check_dtype=False)
    ok = t.trade4.eq("ok")
    assert t.depth.notna().equals(ok)
    np.testing.assert_allclose(
        t.mult4[ok], ((t.terminal + t.paid) / t.unit_cost)[ok], rtol=1e-9
    )
    for k, expected in [
        ("half", t.mult4.le(0.5)),
        ("deep", t.depth.ge(50)),
        ("win", t.win4.eq(100)),
        ("loss", t.loss4.eq(100)),
    ]:
        assert t[k].notna().equals(ok) and t.loc[ok, k].eq(expected[ok]).all()
    return t.join(g[["group", "relative_pe"]])


def main() -> None:
    x = inputs()
    g = freeze(x)
    designs = design(x, g)
    t = checked(x, g)
    pairs = []
    stats = []
    for name, initial in designs.items():
        p, s = compare(initial, t)
        if name == "original":
            # 老对照所有配对、去重标记与结果应逐项一致，不能只核对总数。
            old = pd.read_csv(SOURCE / "pairs.csv", dtype={"code": str, "other": str})
            pd.testing.assert_frame_equal(p, old, check_dtype=False)
            pd.testing.assert_frame_equal(
                s, pd.read_csv(SOURCE / "comparisons.csv"), check_dtype=False
            )
        for side in ["left", "right"]:
            p = p.join(
                t.loc[p[side], ["group", "relative_pe", "trade4"]]
                .reset_index(drop=True)
                .add_prefix(side + "_")
            )
        pairs.append(p.assign(test=name))
        stats.append(s.assign(test=name))
    result = pd.concat(stats, ignore_index=True)
    DEST.mkdir(exist_ok=True, parents=True)
    pd.concat(pairs, ignore_index=True).to_csv(DEST / "pairs.csv", index=False)
    result.to_csv(DEST / "comparisons.csv", index=False)
    t[
        [
            *KEY,
            "industry",
            "group",
            "relative_pe",
            "trade4",
            "win",
            "loss",
            "half",
            "deep",
        ]
    ].to_csv(DEST / "groups.csv", index=False)
    print(
        result[result.scope.eq("all") & result.metric.eq("half")]
        .round(4)
        .to_string(index=False)
    )


if __name__ == "__main__":
    main()
