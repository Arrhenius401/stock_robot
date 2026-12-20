"""同花顺港股 F10 备源。按本公司、同财期、同原币的报表整包取数。"""
import json
import re
from datetime import date, datetime, timedelta
from typing import Any

from bs4 import BeautifulSoup

from stock_robot.data.collection_runtime import get
from stock_robot.data.processing.market_hours import HONG_KONG
from stock_robot.data.providers.hk_eastmoney import finite_number
from stock_robot.data.schemas import FinancialData

SOURCE = "同花顺港股财报"
_UNITS = {"CNY": {"元", "人民币元"}, "HKD": {"港元", "港币"}, "USD": {"美元"}}
_Table = dict[date, dict[str, tuple[str, Any]]]


def _table(page: BeautifulSoup, name: str) -> _Table:
    """每张表的报告期独立排列，缺季现金流不能按利润表列号套用。"""
    node = page.find("p", id=name)
    if node is None:
        return {}
    data = json.loads(node.get_text())
    titles, lines = data["title"], data["report"]
    if not lines or len(titles) != len(lines) or titles[0] != "时间\\科目":
        raise ValueError(f"同花顺港股 {name} 表头异常")
    periods = [date.fromisoformat(day) for day in lines[0]]
    if len(set(periods)) != len(periods):
        raise ValueError(f"同花顺港股 {name} 报告期重复")
    result: _Table = {day: {} for day in periods}
    for label, values in zip(titles[1:], lines[1:], strict=True):
        if not isinstance(label, list) or len(label) < 2 or not isinstance(values, list):
            raise ValueError(f"同花顺港股 {name} 科目结构异常")
        for day, value in zip(periods, values, strict=True):
            item = (label[1], value)
            if result[day].setdefault(label[0], item) != item:
                raise ValueError(f"同花顺港股 {name} 同期科目冲突")
    return result


def _parse_period(symbol: str, end: date, tables: dict[str, _Table]) -> FinancialData | None:
    key = tables["keyindex"][end]
    currency = FinancialData.normalize_report_currency(key.get("原始货币", ("", ""))[1])
    year_end = key.get("报表年结日", ("", ""))[1]
    if currency not in _UNITS or year_end not in ("03-31", "06-30", "09-30", "12-31"):
        return None
    # report 为财年累计表，非自然年公司以明示年结日确定起点。
    prior_year = end.year - int(end.strftime("%m-%d") <= year_end)
    start = date.fromisoformat(f"{prior_year}-{year_end}") + timedelta(days=1)
    for table in tables.values():
        if end in table and (
            FinancialData.normalize_report_currency(table[end].get("原始货币", ("", ""))[1]) != currency
            or table[end].get("报表年结日", ("", ""))[1] != year_end
        ):
            return None

    def amount(table: str, name: str) -> float | None:
        unit, raw = tables[table].get(end, {}).get(name, ("", None))
        if raw in (None, "", "--", "-"):
            return None
        if unit not in _UNITS[currency]:
            raise ValueError(f"同花顺港股 {end} {name} 单位与原币不符")
        return finite_number(raw)

    # 用主指标与对应原表交叉核验，避免科目改名或缩放后仍按原口径入库。
    def checked(key_name: str, table: str, name: str) -> float | None:
        value = amount(table, name)
        reference = amount("keyindex", key_name)
        if reference is not None and value is not None and value != reference:
            raise ValueError(f"同花顺港股 {end} {name} 数值冲突")
        return value

    revenue = checked("营业收入", "benefit", "*营业收入")
    profit = checked("归母净利润", "benefit", "*归属于母公司股东利润")
    if revenue is None or profit is None:
        return None
    cash = amount("cash", "*经营活动现金流量净额")
    row = FinancialData(
        symbol=symbol, fiscal_quarter=end, revenue=revenue, net_profit=profit,
        basic_eps=checked("每股收益-基本", "benefit", "基本每股收益"),
        total_assets=checked("资产合计", "debt", "*资产合计"),
        total_equity=checked("权益合计", "debt", "*权益合计"),
        operating_cash_flow=cash, cash_flow_basis="reported" if cash is not None else "unknown",
        cash_flow_period_start=start if cash is not None else None,
        period_start=start, period_basis="cumulative", reporting_basis=f"{SOURCE}按报告期",
        financial_source=SOURCE, revenue_basis="同花顺利润表营业收入",
        amount_currency_verified=True, amount_currency_reason="同花顺原始货币和同期科目单位一致",
        report_currency=currency, disclosure_currency=currency, amount_unit="currency",
    )
    # 不把归母权益当普通股权益；资本开支和自由现金流仍由港交所原报独立核验。
    for field in ("revenue", "net_profit", "basic_eps", "total_assets", "total_equity", "operating_cash_flow"):
        if getattr(row, field) is not None:
            row.field_precision[field] = "source_native"
    return row


def fetch_financials(symbol: str) -> list[FinancialData]:
    """请求同股财务页，保留近年已核验的完整或部分报表，禁止猜测币种和金额倍率。"""
    if not re.fullmatch(r"[0-9]{5}\.HK", symbol):
        raise ValueError("港股代码无效")
    code = f"HK{int(symbol[:5]):04d}"
    response = get(f"https://basic.10jqka.com.cn/{code}/finance.html",
                   headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
    response.raise_for_status()
    page = BeautifulSoup(response.content, "html.parser", from_encoding="gbk")
    if not page.title or not re.match(rf"^.+\({code}\)\s*财务分析", page.title.get_text(strip=True)):
        raise ValueError("同花顺港股财报标的或页面不匹配")
    tables = {name: _table(page, name) for name in ("keyindex", "benefit", "debt", "cash")}
    today = datetime.now(HONG_KONG).date()
    periods = sorted(end for end in tables["keyindex"] if end <= today)[-16:]
    rows = [row for end in periods if (row := _parse_period(symbol, end, tables)) is not None]
    if not rows or rows[-1].fiscal_quarter != periods[-1]:
        # 备源最近一期有冲突时不能静默跳到上一期并宣称完整。
        raise ValueError("同花顺港股财报最新报告期无法核实")
    return rows
