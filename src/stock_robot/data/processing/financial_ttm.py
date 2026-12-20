"""跨市场财务期间计算，缺失不补造。"""
from datetime import date, timedelta
from itertools import pairwise

from stock_robot.core.numbers import is_finite_number
from stock_robot.data.schemas import FinancialData


def hk_filing_position(row: FinancialData, field: str) -> dict[str, str]:
    position = row.field_positions.get(field, {})
    return position if position.get("source_kind") == "hkex_filing" else {}


def _hk_verified(rows: list[FinancialData], field: str) -> bool:
    currencies = set()
    for row in rows:
        position = row.field_positions.get(field, {})
        if hk_filing_position(row, field):
            currency = position.get("currency")
            if not currency or position.get("unit") != "currency":
                return False
        else:
            if (not row.amount_currency_verified or not row.report_currency
                    or position.get("unit", row.amount_unit) not in {"", "currency"}
                    or (row.display_currency and row.amount_unit != "currency")):
                return False
            currency = row.display_currency or row.report_currency
        currencies.add(currency)
    return len(currencies) == 1


def _hk_start(row: FinancialData, field: str) -> date | None:
    position = hk_filing_position(row, field)
    if not position:
        return row.period_start
    try:
        return date.fromisoformat(position["start"])
    except (KeyError, ValueError):
        return None


def financial_ttm(rows: list[FinancialData], field: str, market: str, *,
                  require_precision: bool = False) -> float | None:
    # 按市场区分累计财报和单季披露口径，只在期间能接续且精度符合要求时计算 TTM。
    ordered = sorted(rows, key=lambda row: row.fiscal_quarter)
    if not ordered:
        return None
    latest = ordered[-1]
    from stock_robot.data.processing.financial_metrics import native_amounts

    def usable(selected: list[FinancialData]) -> bool:
        return not require_precision or native_amounts(selected, (field,))
    if market == "us":
        recent = ordered[-4:]
        if any(row.financial_source == "SEC XBRL" for row in recent) and any(
            after.period_start != before.fiscal_quarter + timedelta(days=1)
            for before, after in pairwise(recent)
        ):
            return None
        values = [getattr(row, field) for row in recent]
        return sum(values) if len(recent) == 4 and usable(recent) and all(is_finite_number(value) for value in values) else None
    end = latest.fiscal_quarter
    if market == "hk" and (latest_start := _hk_start(latest, field)):
        def is_annual(row: FinancialData) -> bool:
            start = _hk_start(row, field)
            return start is not None and 350 <= (row.fiscal_quarter - start).days <= 380

        if is_annual(latest):
            value = getattr(latest, field)
            return value if _hk_verified([latest], field) and usable([latest]) and is_finite_number(value) else None
        annual_row = next((row for row in reversed(ordered) if is_annual(row)
                           and row.fiscal_quarter + timedelta(days=1) == latest_start), None)
        previous_row = next((row for row in reversed(ordered)
                             if row.period_basis == "cumulative" or hk_filing_position(row, field)
                             if latest.period_basis == "cumulative" or hk_filing_position(latest, field)
                             if (start := _hk_start(row, field)) is not None
                             and (row.fiscal_quarter.month, row.fiscal_quarter.day) == (end.month, end.day)
                             and row.fiscal_quarter.year == end.year - 1
                             and start.year == latest_start.year - 1
                             and (start.month, start.day) == (latest_start.month, latest_start.day)), None)
        if annual_row is None or previous_row is None:
            return None
        selected = [latest, annual_row, previous_row]
        values = [getattr(row, field) for row in selected]
        return (values[0] + values[1] - values[2] if _hk_verified(selected, field) and usable(selected)
                and all(is_finite_number(value) for value in values) else None)
    if end.month == 12:
        if market == "hk" and not _hk_verified([latest], field):
            return None
        return getattr(latest, field) if usable([latest]) else None
    annual = next((row for row in reversed(ordered)
                   if row.fiscal_quarter.year == end.year - 1 and row.fiscal_quarter.month == 12), None)
    previous = next((row for row in reversed(ordered)
                     if row.fiscal_quarter.year == end.year - 1 and row.fiscal_quarter.month == end.month), None)
    if annual is None or previous is None:
        return None
    selected = [latest, annual, previous]
    if market == "hk" and not _hk_verified(selected, field):
        return None
    values = [getattr(row, field) for row in selected]
    return values[0] + values[1] - values[2] if usable(selected) and all(is_finite_number(value) for value in values) else None
