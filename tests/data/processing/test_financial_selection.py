"""财务整包选择与严格等效补位规则。"""

from dataclasses import replace
from datetime import date

import pytest

from stock_robot.data.processing.financial_selection import (
    FinancialPackage,
    FinancialSelection,
    Position,
    select_financial,
)
from stock_robot.data.schemas import FinancialData

PERIOD = date(2026, 6, 30)
REQUIRED = frozenset({"revenue", "net_profit"})


def package(source="主源", revenue: float | None = 100.0, profit: float | None = 10.0, **changes):
    row = FinancialData(symbol="600519", fiscal_quarter=PERIOD, revenue=revenue, net_profit=profit, total_assets=200)
    positions = {
        field: Position(
            definition=field, unit="元", currency="CNY", start=date(2026, 1, 1),
            basis="cumulative", scope="合并", accounting="CAS", revision="2026中报原始版",
        ) for field in REQUIRED
    }
    return FinancialPackage(source=source, rows=[row], positions={PERIOD: positions}, **changes)


def select(*packages):
    return select_financial([(p.source, lambda p=p: p) for p in packages], symbol="600519", required=REQUIRED)


def selected_row(result: FinancialSelection) -> FinancialData:
    assert result.package is not None
    return result.package.rows[0]


def test_equivalent_partial_packages_can_fill_only_missing():
    primary = package(profit=None)
    backup = package("备用", revenue=None)
    result = select(primary, backup)
    assert selected_row(result).net_profit == 10
    assert selected_row(result).revenue == 100
    assert result.supplements == {PERIOD: {"net_profit": "备用"}}
    assert primary.rows[0].net_profit is None
    assert result.complete


@pytest.mark.parametrize("field,value", [
    ("unit", "万元"),
    ("currency", "USD"),
    ("scope", "母公司"),
    ("revision", "修订版"),
])
def test_mismatched_or_unknown_position_is_not_supplemented(field, value):
    primary = package(profit=None)
    donor = package("备用", revenue=None)
    donor.positions[PERIOD]["net_profit"] = replace(donor.positions[PERIOD]["net_profit"], **{field: value})
    result = select(primary, donor)
    assert selected_row(result).net_profit is None
    assert not result.complete


def test_duplicate_period_is_rejected_instead_of_last_wins():
    primary = package(profit=None)
    donor = package("备用")
    donor.rows.append(donor.rows[0].model_copy(update={"net_profit": 99}))
    assert selected_row(select(primary, donor)).net_profit is None


def test_missing_evidence_does_not_prevent_whole_package_selection():
    primary = package()
    primary.positions.clear()
    assert select(primary).package is primary


def test_candidate_cannot_shrink_required_period_window_to_claim_complete():
    candidate = package()
    result = select_financial(
        [(candidate.source, lambda: candidate)], symbol="600519", required=REQUIRED,
        required_periods=frozenset({date(2026, 3, 31), PERIOD}),
    )
    assert not result.complete
    assert selected_row(result).revenue == 100


@pytest.mark.parametrize("value", [0, -10])
def test_partial_primary_zero_or_negative_survives_supplementation(value):
    primary, donor = package(revenue=value, profit=None), package("备用", revenue=999, profit=10)
    result = select_financial(
        [(p.source, lambda p=p: p) for p in (primary, donor)], symbol="600519",
        required=REQUIRED | {"basic_eps"},
    )
    assert selected_row(result).revenue == value
    assert selected_row(result).net_profit == 10


def test_cash_flow_supplement_keeps_basis_and_period():
    primary, donor = package(profit=None), package("备用", revenue=None)
    donor.rows[0].operating_cash_flow = 0
    donor.rows[0].cash_flow_basis = "reported"
    donor.rows[0].cash_flow_period_start = date(2026, 1, 1)
    for p in (primary, donor):
        p.positions[PERIOD]["operating_cash_flow"] = replace(
            p.positions[PERIOD]["net_profit"], definition="经营活动现金流量净额", calculation="reported",
        )
    result = select(primary, donor)
    assert selected_row(result).operating_cash_flow == 0
    assert selected_row(result).cash_flow_basis == "reported"
    assert selected_row(result).cash_flow_period_start == date(2026, 1, 1)
    assert result.supplements[PERIOD]["operating_cash_flow"] == "备用"


@pytest.mark.parametrize("conflict", ["currency", "start"])
def test_all_missing_dependency_group_cannot_mix_contexts(conflict):
    primary, donor = package(revenue=None, profit=None), package("备用")
    changed = {
        "revision": "修订版", "currency": "USD", "scope": "母公司",
        "accounting": "IFRS", "start": date(2026, 4, 1), "basis": "single",
    }[conflict]
    for p in (primary, donor):
        p.positions[PERIOD]["net_profit"] = replace(p.positions[PERIOD]["net_profit"], **{conflict: changed})
    result = select_financial(
        [(p.source, lambda p=p: p) for p in (primary, donor)], symbol="600519",
        required=REQUIRED | {"basic_eps"}, dependencies=(REQUIRED,),
    )
    assert selected_row(result).revenue is None
    assert selected_row(result).net_profit is None


def test_estimated_cash_flow_cannot_claim_reported_position():
    primary, donor = package(profit=None), package("备用", revenue=None)
    donor.rows[0].operating_cash_flow = 30
    donor.rows[0].cash_flow_basis = "estimated"
    for p in (primary, donor):
        p.positions[PERIOD]["operating_cash_flow"] = replace(
            p.positions[PERIOD]["net_profit"], definition="经营活动现金流量净额", calculation="reported",
        )
    assert selected_row(select(primary, donor)).operating_cash_flow is None


def test_newer_metadata_only_package_cannot_hide_older_facts():
    empty = FinancialPackage("主源", [FinancialData(symbol="600519", fiscal_quarter=date(2026, 9, 30))], {})
    donor = package("备用")
    result = select(empty, donor)
    assert result.package is donor
    assert selected_row(result).revenue == 100


def test_trailing_partial_row_with_real_zero_keeps_new_period_protection():
    primary = package(profit=None)
    primary.rows.append(FinancialData(symbol="600519", fiscal_quarter=date(2026, 9, 30), revenue=0))
    result = select(primary, package("备用"))
    assert result.package is not None
    assert max(row.fiscal_quarter for row in result.package.rows) == date(2026, 9, 30)
    assert not result.complete
