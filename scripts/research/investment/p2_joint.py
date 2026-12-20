"""P2-D 五类专项交叉复核。只核对同一观察的证据和假设，不合并目标或给逻辑打分。"""

from typing import Any

import numpy as np
import pandas as pd
from effects import KEY, NAMES, OUT, read
from p2 import attach, inputs
from p2_bridge import TARGET

DEST = OUT / "p2_joint"
SOURCES = {
    "cycle": "cycle",
    "turn": "turnaround",
    "value": "value",
    "income": "income",
    "growth": "growth",
}


def aligned(y: Any, name: str) -> Any:
    """核对每份独立输出的证券、观察日、未成交状态和实际回报。"""
    raw = read(OUT / ("p2_" + SOURCES[name]) / "cases.csv")
    if name == "cycle":
        raw = raw[raw.cycle]
    if name == "income":
        raw = raw[raw.income & raw.h.eq(4)].rename(
            columns={"trade": "trade4", "cagr": "cagr4", "income_spaced": "spaced"}
        )
    idx = y.index[y[name]]
    g = y.loc[idx]
    assert len(raw) == len(g) and not raw.duplicated(KEY).any()
    # 按冻结信号顺序取行，缺失键直接失败，避免把空的收益栏误认为未到期。
    s = raw.set_index(KEY, drop=False).loc[pd.MultiIndex.from_frame(g[KEY])].copy()
    s.index = idx
    assert g[KEY].equals(s[KEY]) and g.industry.equals(s.industry)
    assert s.trade4.fillna("未到期").equals(g.trade4.fillna("未到期"))
    for k in ("close", "cost", "held", "cagr4", "pe0", "ref_pe0", "p0", "mult4"):
        if k in s:
            np.testing.assert_allclose(
                g[k], s[k], equal_nan=True, atol=1e-8, rtol=1e-10
            )
    return s


def collect(y: Any) -> Any:
    """同一个公司日只保留一行。保留每项研究不同的条件，缺项不补零。"""
    z = y.loc[
        y.any_core,
        [
            *KEY,
            "industry",
            "year",
            "era",
            "hits",
            *NAMES,
            "close",
            "pe0",
            "ref_pe0",
            "trade4",
            "win4",
            "loss4",
            "cagr4",
        ],
    ].copy()
    payload = {
        "growth": ["years_peer", "duration", "streak1", "compound20"],
        "income": [
            "annual_yield",
            "average",
            "each",
            "model_price",
            "paid",
            "terminal",
            "cost_unit",
        ],
        "cycle": [
            "price_mid5",
            "price_both",
            "parent_mid5",
            "parent0",
            "same",
            "majority4",
        ],
        "turn": ["prior_price", "prior_own_price", "net2", "net0", "met2", "met4"],
        "value": [
            "norm_pe",
            "peer_norm",
            "still_low",
            "book",
            "end_pe",
            "end_pb",
            "pb0",
            "ref_pb0",
            "base_parent",
        ],
    }
    for name, cols in payload.items():
        s = aligned(y, name)
        z = z.join(s[[*cols, "spaced"]].rename(columns={"spaced": name + "_spaced"}))
    assert z[NAMES].sum(axis=1).eq(z.hits).all()
    assert (z.hits.gt(1)).sum() == 509 and len(z) == 2510
    # 价值已要求当期普通 PE 不高于同业，成长的四年 20% 情景上限也依赖这一比较。
    vg = z[z.value & z.growth]
    assert vg.pe0.le(vg.ref_pe0).all() and vg.years_peer.le(4).all()
    # 仅两套同目标、同退出倍数、同股数假设的价格可直接核对。收入价格不能混入。
    dual = z.cycle & z.turn
    np.testing.assert_allclose(z.loc[dual, "parent0"], z.loc[dual, "net0"])
    valid = dual & z.price_mid5.notna() & z.prior_price.notna()
    z["same_profit"] = pd.Series(
        np.isclose(z.parent_mid5, z.net2, rtol=1e-10, atol=0.01), index=z.index
    ).where(valid)
    z["cycle_own_price"] = (z.close * z.parent_mid5 / z.parent0 / TARGET).where(valid)
    # 用自身份额和同行倍数分别算一次，核对价格差只有情景盈利不同。
    np.testing.assert_allclose(
        (z.price_mid5 / z.prior_price)[valid], (z.parent_mid5 / z.net2)[valid]
    )
    for k, v in [
        ("cycle_peer", z.price_mid5),
        ("turn_peer", z.prior_price),
        ("cycle_own", z.cycle_own_price),
        ("turn_own", z.prior_own_price),
    ]:
        z[k] = v.ge(z.close).where(valid)
    return z


def summarize(z: Any) -> Any:
    rows = []
    for k in NAMES:
        for other in ["all", "single", *[v for v in NAMES if v != k]]:
            group = z[z[k]]
            if other == "single":
                group = group[group.hits.eq(1)]
            elif other != "all":
                group = group[group[other]]
            ok = group[group.trade4.eq("ok")]
            rows.append(
                {
                    "logic": k,
                    "with": other,
                    "n": len(group),
                    "firms": group.code.nunique(),
                    "traded": len(ok),
                    "wins": int(ok.win4.eq(100).sum()),
                    "losses": int(ok.loss4.eq(100).sum()),
                    "annual_met": int(ok.average.eq(True).sum())
                    if k == "income" or other == "income"
                    else np.nan,
                    "each_met": int(ok.each.eq(True).sum())
                    if k == "income" or other == "income"
                    else np.nan,
                }
            )
    return pd.DataFrame(rows)


def main() -> None:
    y = attach(inputs())
    z = collect(y)
    summary = summarize(z)
    dual = z[z.cycle & z.turn]
    ok = dual.dropna(subset=["same_profit"])
    example = z[z.hits.eq(5)].iloc[0]
    assert np.isclose(example.base_parent, example.net2, atol=0.01, rtol=1e-10)
    assert np.isclose(example.prior_price, example.price_mid5)
    assert example.cycle_peer and not example.cycle_own
    assert (
        example.code == "600741" and example.day == "2021-09-30" and example.same_profit
    )
    assert np.isclose(
        (example.paid + example.terminal) / example.cost_unit,
        (1 + example.cagr4 / 100) ** 4,
    )
    DEST.mkdir(parents=True, exist_ok=True)
    for name, df in [("cases", z), ("summary", summary), ("shared", dual)]:
        df.to_csv(DEST / f"{name}.csv", index=False)
    print(summary[summary["with"].eq("all")].to_string(index=False))
    print(pd.crosstab(ok.cycle_peer, ok.turn_peer))


if __name__ == "__main__":
    main()
