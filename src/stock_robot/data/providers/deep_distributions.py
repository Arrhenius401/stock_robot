"""核对深度分析中最近完整财年的派息。每股盈利比较与现金支付分开。"""

import json
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from stock_robot.data.providers.hk_eastmoney import financial_statement
from stock_robot.data.providers.research_sources import BONUS, Sources, payouts
from stock_robot.data.storage.source_files import json_digest

if TYPE_CHECKING:
    from stock_robot.data.providers.deep_facts import Facts, Period


class Distribution(BaseModel):
    symbol: str
    start: date
    end: date
    source: str
    digest: str
    paid: Decimal = Field(gt=0)
    capex: Decimal | None = Field(default=None, ge=0)
    eps: Decimal | None = None


def _amount(value) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("派息金额异常")
    return result


def annual(facts: "Facts") -> "Period | None":
    return next(
        (
            p
            for p in facts.periods
            if p.kind == "全年" and 350 <= (p.end - p.start).days <= 375
        ),
        None,
    )


def sec_distribution(facts: "Facts", payload: dict) -> Distribution | None:
    """仅取同一 10-K 当期 USD 流量。不能把回购或优先股混入普通股股息。"""
    p = annual(facts)
    if (
        not p
        or p.cash is None
        or p.currency != "USD"
        or not p.reference.startswith("10-K")
    ):
        return None
    fields = payload["facts"]["us-gaap"]

    def value(tag: str) -> Decimal | None:
        values = {
            _amount(r["val"])
            for r in fields.get(tag, {}).get("units", {}).get("USD", [])
            if f"{r.get('form')} {r.get('accn')}" == p.reference
            and r.get("filed") == str(p.filed)
            and r.get("start") == str(p.start)
            and r.get("end") == str(p.end)
        }
        return next(iter(values)) if len(values) == 1 else None

    # 整体现金股息可能包含其他股份，必须明确口径，不能称为普通股派息。
    paid = value("PaymentsOfDividends")
    source = "SEC 现金股息总额"
    if paid is None:
        paid = value("PaymentsOfDividendsCommonStock")
        source = "SEC 普通股现金股息"
    capex = value("PaymentsToAcquirePropertyPlantAndEquipment")
    if (
        not paid
        or paid < 0
        or (capex is not None and capex < 0)
        or value("NetCashProvidedByUsedInOperatingActivities") != p.cash
    ):
        return None
    return Distribution(
        symbol=facts.security.symbol,
        start=p.start,
        end=p.end,
        source=source,
        digest=p.reference,
        paid=paid,
        capex=capex,
    )


def local_distribution(facts: "Facts", web: Sources) -> Distribution | None:
    """港股只使用已核实人民币报表。A 股按财年归属汇总已实施方案。"""
    p = annual(facts)
    if not p or p.currency != "CNY" or p.profit is None:
        return None
    symbol = facts.security.symbol
    if facts.security.market == "HK":
        if p.cash is None:
            return None
        rows = [
            r
            for r in financial_statement(symbol.removesuffix(".HK"), "现金流量表")
            if r["SECUCODE"] == symbol
            and r["START_DATE"][:10] == str(p.start)
            and r["REPORT_DATE"][:10] == str(p.end)
        ]

        def amount(code: str) -> Decimal | None:
            hits = [
                r
                for r in rows
                if r["STD_ITEM_CODE"] == code and r.get("AMOUNT") is not None
            ]
            return _amount(hits[0]["AMOUNT"]) if len(hits) == 1 else None

        paid = amount("007004")
        if paid is None or paid >= 0 or amount("003999") != p.cash:
            return None
        fixed, other = amount("005005"), amount("005007")
        # 资本开支缺任何一项，都只列经营现金流覆盖情况。
        capex = (
            -(fixed + other)
            if fixed is not None and other is not None and max(fixed, other) <= 0
            else None
        )
        return Distribution(
            symbol=symbol,
            start=p.start,
            end=p.end,
            source="东财港股现金流量表",
            digest=json_digest(rows),
            paid=-paid,
            capex=capex,
        )
    if facts.security.market != "CN":
        return None
    raw = web.fetch(
        "东方财富",
        BONUS,
        {
            "reportName": "RPT_SHAREBONUS_DET",
            "columns": "ALL",
            "source": "WEB",
            "client": "WEB",
            "filter": f'(SECURITY_CODE="{symbol}")',
            "pageNumber": 1,
            "pageSize": 500,
            "sortColumns": "REPORT_DATE",
            "sortTypes": "-1",
        },
    )
    payload = json.loads(raw)
    actions = payouts(symbol, str(facts.observation), payload)
    if not actions or any(
        bonus for d, (_, bonus) in actions.items() if d >= str(p.start)
    ):
        return None
    rows = [
        r
        for r in payload["result"]["data"]
        if str(p.start) <= r["REPORT_DATE"][:10] <= str(p.end)
        and r["ASSIGN_PROGRESS"] == "实施分配"
        and (r.get("EX_DIVIDEND_DATE") or "")[:10] in actions
    ]
    if any(
        not r.get("NOTICE_DATE")
        or date.fromisoformat(r["NOTICE_DATE"][:10]) >= facts.observation
        for r in rows
    ):
        return None
    final = [r for r in rows if r["REPORT_DATE"][:10] == str(p.end)]
    if len(final) != 1 or final[0].get("BASIC_EPS") is None:
        return None
    paid = sum((_amount(r["PRETAX_BONUS_RMB"]) / 10 for r in rows), Decimal(0))
    if paid <= 0:
        return None
    return Distribution(
        symbol=symbol,
        start=p.start,
        end=p.end,
        source="东财分红实施方案",
        digest=json_digest(rows),
        paid=paid,
        eps=_amount(final[0]["BASIC_EPS"]),
    )
