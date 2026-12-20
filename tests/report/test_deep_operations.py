"""三市场经营分析使用合成的财年累计值，检查跨期、符号和报告边界。"""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from stock_robot.analysis.deep_operations import Change, history, recent_quarters
from stock_robot.data.providers.deep_facts import Facts, Period, identify
from stock_robot.report.deep_facts import build_facts


def year(year: int, sales: tuple[int, ...], profits: tuple[int, ...]) -> list[Period]:
    # 7 月开年的公司。前两季是半年累计，不能把它当作第二季金额。
    start = date(year - 1, 7, 1)
    ends = [
        date(year - 1, 9, 30),
        date(year - 1, 12, 31),
        date(year, 3, 31),
        date(year, 6, 30),
    ]
    return [
        Period(
            start=start,
            end=ends[i],
            fiscal=f"{year} {('Q1', 'Q2', 'Q3', 'FY')[i]}",
            kind="单季" if i == 0 else "全年" if i == 3 else "累计",
            currency="USD",
            basis="营业收入",
            revenue=Decimal(sales[i]),
            profit=Decimal(profits[i]),
        )
        for i in range(3, -1, -1)
    ]


def report(periods: list[Period]) -> dict[int, str]:
    facts = Facts(
        security=identify("MSFT"),
        fetched=datetime(2026, 12, 18, 22, tzinfo=UTC),
        periods=periods,
    )
    return {
        int(line[2:4]): line
        for line in build_facts(facts).splitlines()
        if line.startswith("| ") and line[2:4].isdigit() and line[4:7] == " | "
    }


def test_single_quarter_rates_and_contributions_tie_to_cumulative_profit():
    old = year(2025, (100, 200, 300, 400), (10, 20, 30, 40))
    new = year(2026, (120, 240, 360, 480), (12, 21, 32, 48))
    data = new + old
    q = recent_quarters(data)
    assert [p.current.profit for p in q] == [16, 11, 9]
    assert [p.prior.profit for p in q] == [10] * 3
    assert [p.both_up for p in q] == [True, True, False]
    assert Change(*history(data)).contributions() == (8, 0)
    rows = report(data)
    assert "2 季同步增加" in rows[7] and "+10.00%" in rows[8] and "+60.00%" in rows[8]
    assert "+20.00%" in rows[6] and "仅一次同比" in rows[10]
    assert not any("尚未验证" in rows[n] for n in range(1, 11))
    assert "扣非口径待核实" in rows[11] and "扣非口径待核实" in rows[14]
    assert "暂不能判断" in rows[49]


def test_missing_inputs_are_distinct_from_unimplemented_checks_and_missing_history():
    empty = report([])
    rows = report(year(2026, (100, 200, 300, 400), (10, 20, 30, 40)))
    # 补上本期利润只能确认盈利事实，不能据此给出质量评级或买入判断。
    assert "未取得" in empty[42] and "盈利" in rows[42]
    assert "未取得" in rows[43] and "未测算" in rows[43]
    assert all("未计算" in rows[i] for i in (15, 22, 23))
    assert all("样本" in rows[i] for i in (17, 46))
    assert "未验证" in rows[47] and "暂不能判断" in rows[49]


@pytest.mark.parametrize(
    "change",
    [
        {"currency": "CNY"},
        {"basis": "含其他收入"},
        {"profit": None},
        {"fiscal": "2025 Q3"},
    ],
)
def test_invalid_prefix_disables_quarterly_not_annual(change):
    data = year(2026, (1, 2, 3, 4), (1, 2, 3, 4)) + year(
        2025, (1, 2, 3, 4), (1, 2, 3, 4)
    )
    data[1] = data[1].model_copy(update=change)
    assert not recent_quarters(data)
    assert len(history(data)) == 2


def test_interim_and_duplicate_years_never_fill_a_gap():
    periods = [year(y, (1, 2, 3, 4), (1, 2, 3, 4))[2] for y in range(2026, 2020, -1)]
    assert not recent_quarters(periods)
    assert len(history(periods)) == 5
    assert len(history([periods[0], *periods[2:]])) == 1
    assert len(history([periods[0], periods[1], *periods[1:]])) == 1
    rows = report(periods)
    assert "5 期" in rows[2] and "4 次同比" in rows[10]
    assert "暂无法比较" in rows[7] and "暂无法比较" in rows[8]


def test_loss_and_zero_base_do_not_generate_spurious_percentages():
    old = year(2025, (100, 200, 300, 400), (-1, -2, -3, -4))
    new = year(2026, (50, 100, 150, 200), (-1, -2, -3, -3))
    rows = report(new + old)
    assert "亏损收窄" in rows[6] and "利润同比变动 1 美元" in rows[6]
    assert "利润增速不可比" in rows[8]
    assert Change(*history(new + old)).contributions() == (2, -1)
    zero = old[0].model_copy(update={"revenue": Decimal(0), "profit": Decimal(0)})
    rows = report([new[0], zero])
    assert "%" not in rows[6] and "暂无法比较" in rows[9]


def test_sec_prefers_direct_quarter_without_mixing_other_filings():
    from stock_robot.data.providers.deep_facts import sec_periods

    def item(y, start, end, amount, part):
        return {
            "form": "10-Q",
            "start": f"{y}-{start}",
            "end": f"{y}-{end}",
            "filed": f"{y}-08-01",
            "fy": y,
            "fp": part,
            "accn": str(y) + part,
            "val": amount,
        }

    def values():
        return [
            row
            for y in (2024, 2025)
            for row in (
                item(y, "01-01", "06-30", 130, "Q2"),
                item(y, "04-01", "06-30", 79, "Q2"),
                item(y, "01-01", "03-31", 50, "Q1"),
            )
        ]

    revenue = values()
    payload = {
        "cik": 1,
        "facts": {
            "us-gaap": {
                "Revenues": {"units": {"USD": revenue}},
                "NetIncomeLoss": {"units": {"USD": values()}},
            }
        },
    }
    periods = sec_periods(payload, 1, date(2025, 10, 1))
    latest = recent_quarters(periods)[0]
    assert periods[0].revenue == 130 and latest.current.revenue == 79
    # 同一份申报内金额冲突时，不拿差分得到的 80 当作披露的 79。
    revenue.append(item(2025, "04-01", "06-30", 78, "Q2"))
    assert not recent_quarters(sec_periods(payload, 1, date(2025, 10, 1)))


def test_risk_rows_use_single_quarters_and_keep_cash_independent():
    old = year(2025, (100, 200, 300, 400), (10, 20, 30, 40))
    new = year(2026, (100, 250, 390, 480), (10, 26, 39, 47))
    for period in old:
        period.adjusted = period.cash = period.profit
    for p, adjusted, cash in zip(new, (42, 33, 25, 12), (61, 58, 25, 10), strict=True):
        p.adjusted = Decimal(adjusted)
        p.cash = Decimal(cash)
    rows = report(new + old)
    # 全年收入、利润、扣非均增加，但末季收入与利润同降，且单季扣非连续下滑。
    assert (
        "连续两季下降" in rows[11] and "-20.00%" in rows[11] and "-10.00%" in rows[11]
    )
    assert "单季收入减少，利润减少" in rows[12]
    assert "单季经营现金流减少" in rows[13] and "3 美元" in rows[13]
    assert "未出现反向变动" in rows[14]
    assert "本季利润减少" in rows[16]
    new[0].adjusted = Decimal(45)
    old[1].cash = None
    rows = report(new + old)
    assert "未连续两季下降" in rows[11] and "归母与扣非反向变动" in rows[14]
    assert "报告期经营现金流增加" in rows[13]
    old[0].adjusted = old[1].adjusted
    assert "基数非正" in report(new + old)[11]


def test_half_year_does_not_invent_quarterly_recovery_or_nonrecurring_profit():
    current, old = [
        year(y, (100, 200, 300, 400), (10, 20, 30, 40))[2] for y in (2026, 2025)
    ]
    current.cash = Decimal(-2)
    old.cash = Decimal(-8)
    rows = report([current, old])
    assert "报告期" in rows[12] and "报告期经营现金流增加" in rows[13]
    assert "暂无法比较" in rows[16]
    assert "扣非口径待核实" in rows[11] and "扣非口径待核实" in rows[14]

    # 两期有累计扣非值时可做背离分析，但仍无从判断逐季走势。
    current.adjusted, old.adjusted = Decimal(3), Decimal(4)
    rows = report([current, old])
    assert "报告期归母利润" in rows[14] and "暂无法比较" in rows[11]


def test_reported_quarter_requires_same_dates_for_derived_cash():
    from stock_robot.data.providers.deep_facts import ReportedQuarter

    current = year(2026, (100, 200, 300, 400), (-5, -12, -18, -20))[1:]
    old = year(2025, (100, 200, 300, 400), (-5, -12, -11, -22))[1:]
    for p in current + old:
        p.cash = p.revenue
    # 累计两年均亏损，但上年单季盈利、本年单季亏损。
    current[0].quarter = ReportedQuarter(
        start=date(2026, 1, 1), revenue=Decimal(101), profit=Decimal(-6)
    )
    data = current + old
    assert "转为亏损" in report(data)[12]
    flow = recent_quarters(data)[0].current
    assert flow.revenue == 101 and flow.cash == 100
    current[0].quarter.start = date(2026, 1, 2)
    assert recent_quarters(data)[0].current.cash is None
    assert "报告期经营现金流" in report(data)[13]
