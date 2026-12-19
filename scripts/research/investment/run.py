"""在仓库根目录运行，逐项重算投资研究中的历史对照。数据与结果均不入库。"""

import json
from hashlib import file_digest
from pathlib import Path

import audit
import cases
import effects
import numpy as np
from effects import BASE, NAMES, OUT, read


def verify_inputs() -> None:
    """锁定历史样本，禁止在缺文件或批次不符时拼入新数据。"""
    path = Path(__file__).with_name("inputs.json")
    errors = []
    for name, expected in json.loads(path.read_bytes()).items():
        file = Path(name)
        if not file.is_file():
            errors.append(f"缺少 {name}")
            continue
        with file.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != expected:
                errors.append(f"内容不符 {name}")
    if errors:
        raise ValueError("请核对历史输入批次\n" + "\n".join(errors))


def timing() -> None:
    """B2 先按公司平均再等权，避免出现次数多的公司支配结果。"""
    plans = read(BASE.parents[1] / "b2continuous/b3_plans.csv")
    assert len(plans) == 1896 and plans.code.nunique() == 29
    for model in ("vol_only", "joint", "directional"):
        delayed = plans[model]
        assert delayed.notna().all()
        means = []
        for field in ("risk", "net"):
            series = plans[field + "0"].where(~delayed, plans[field + "1"])
            assert series.notna().all()
            means.append(series.groupby(plans.code).mean().mean())
        print(
            model,
            "推迟",
            delayed.sum(),
            "改变",
            (delayed != plans.vol_only).sum(),
            "深跌率和净收益",
            *(f"{v:.3%}" for v in means),
        )


def portfolio() -> None:
    """D18 在同一资金规则与候选池内比较名次，回撤列记录正数幅度。"""
    accounts = read(BASE.parent / "combined/accounts.csv")
    for rule in ("dynamic", "fixed"):
        data = accounts[(accounts.scenario == "base") & (accounts.rule == rule)]
        reference = data[data.method == "old"].set_index("seed").ann
        assert len(reference) == 100 and reference.index.is_unique
        for method in ("old", "simple", "growth"):
            g = data[data.method == method].set_index("seed")
            assert g.index.is_unique and set(g.index) == set(reference.index)
            assert g[["ann", "dd"]].notna().all().all()
            wins = (g.ann > reference.reindex(g.index)).sum()
            print(
                rule,
                method,
                "年化和回撤中位数（%）",
                round(g.ann.median(), 2),
                round(g.dd.median(), 2),
                "双达标",
                (g.ann.ge(14) & g.dd.le(15)).sum(),
                "胜过分红",
                wins,
            )


def exits() -> None:
    """每个逻辑单独按同一事件相减，不能合并为独立交易总数。"""
    events = read(BASE / "exit_pairs.csv")
    # year 表示触发后随访年数。混合期限会掩盖周期修复组的方向反转。
    for years in (1, 2):
        for name in NAMES:
            group = events[(events.logic == name) & (events.year == years)]
            assert len(group) and not group.duplicated(["code", "trigger"]).any()
            for action in ("fast", "wait"):
                delta = group[action] - group.hold
                assert np.allclose(delta, group[action + "_delta"])
                print(
                    years,
                    "年",
                    name,
                    action,
                    len(group),
                    "平均收益差（百分点）",
                    round(delta.mean(), 2),
                )


def overlap() -> None:
    """仅使用四年完整成交，分别列出多重命中与单独成立的价格达标数。"""
    data = read(BASE / "outcomes.csv")
    print("至少一项、同时多项", data.hits.gt(0).sum(), data.hits.gt(1).sum())
    for name in NAMES:
        group = data[data[name] & data.test4 & data.trade4.eq("ok")]
        print(name, "四年通过价格、其中仅本项", len(group), group.hits.eq(1).sum())


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("研究校验依赖断言，请关闭 Python 优化模式")
    verify_inputs()
    timing()
    portfolio()
    exits()
    audit.main()
    effects.main()
    overlap()
    cases.main()
    print("复核完成", OUT)
