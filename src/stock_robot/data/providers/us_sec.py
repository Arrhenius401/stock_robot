"""SEC XBRL 营业收入及已对账的公司财务事实。"""
import json
import logging
import math
import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from itertools import pairwise
from typing import Any

import requests

from stock_robot.core.paths import project_state_dir, runtime_path
from stock_robot.data.cache.analysis_cache import cached_result, observe_statement
from stock_robot.data.cache.manager import CacheManager
from stock_robot.data.collection_runtime import get
from stock_robot.data.schemas import FinancialData

logger = logging.getLogger(__name__)
SOURCE = "SEC XBRL"
BRK_CIK = "0001067983"
BRK_CONCEPT = "RevenueFromContractWithCustomerExcludingAssessedTax"
USER_AGENT = "stock-robot research local@example.com"
FINANCIAL_CIKS = {"MSFT": 789019, "JPM": 19617, "BRK.B": 1067983}
_BALANCE_TAGS = {
    "total_assets": "Assets",
    "parent_equity": "StockholdersEquity",
    "total_equity": "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
}


@dataclass(frozen=True)
class SecRevenueFact:
    start: date
    end: date
    value: float
    form: str
    filed: date
    concept: str
    currency: str
    basis: str
    cache_stale: bool = False


def _date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def parse_company_concept(payload: dict[str, Any], concept: str) -> list[SecRevenueFact]:
    # 核对概念名称及美元单位，把同一财务区间披露的收入字段整理成可追溯的记录。
    if payload.get("tag") != concept or payload.get("taxonomy") != "us-gaap":
        raise ValueError("SEC 响应概念或命名空间不匹配")
    units = payload.get("units") or {}
    rows = units.get("USD")
    if rows is None:
        raise ValueError("SEC 响应缺少 USD 单位数据")
    if not isinstance(rows, list):
        raise TypeError("SEC USD 单位数据类型异常")
    facts: dict[tuple[date, date], SecRevenueFact] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("form") not in {"10-Q", "10-K"}:
            continue
        start, end, filed = _date(row.get("start")), _date(row.get("end")), _date(row.get("filed"))
        value = row.get("val")
        if start is None or end is None or filed is None or start > end:
            continue
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value <= 0:
            continue
        fact = SecRevenueFact(start, end, float(value), str(row["form"]), filed,
                              concept, "USD", "直接披露")
        previous = facts.get((start, end))
        if previous is None or filed >= previous.filed:
            facts[(start, end)] = fact
    if not facts:
        raise ValueError("SEC 营业收入没有有效期间")
    return [facts[key] for key in sorted(facts)]


def single_quarters(facts: list[SecRevenueFact]) -> list[SecRevenueFact]:
    # 优先使用直接披露的单季金额，再用同口径累计值补出能确认的季度。
    output: dict[date, SecRevenueFact] = {}
    for fact in sorted(facts, key=lambda item: (item.end, (item.end - item.start).days)):
        days = (fact.end - fact.start).days
        if 80 <= days <= 100:
            output[fact.end] = fact
            continue
        if 170 <= days <= 190:
            q1 = next((item for item in facts if item.start == fact.start and 80 <= (item.end - item.start).days <= 100), None)
            if q1 is not None and fact.value > q1.value:
                output[fact.end] = SecRevenueFact(
                    q1.end + timedelta(days=1), fact.end, fact.value - q1.value,
                    fact.form, fact.filed, fact.concept, fact.currency, "累计差额")
            continue
        if 260 <= days <= 280:
            q1 = next((item for item in facts if item.start == fact.start and 80 <= (item.end - item.start).days <= 100), None)
            h1 = next((item for item in facts if item.start == fact.start and 170 <= (item.end - item.start).days <= 190), None)
            if q1 is not None and h1 is not None and fact.value > h1.value:
                output[fact.end] = SecRevenueFact(
                    h1.end + timedelta(days=1), fact.end, fact.value - h1.value,
                    fact.form, fact.filed, fact.concept, fact.currency, "累计差额")
            continue
        if 350 <= days <= 380:
            q3 = next((item for item in facts if item.start == fact.start and 260 <= (item.end - item.start).days <= 280), None)
            if q3 is not None and fact.value > q3.value:
                output[fact.end] = SecRevenueFact(
                    q3.end + timedelta(days=1), fact.end, fact.value - q3.value,
                    fact.form, fact.filed, fact.concept, fact.currency, "累计差额")
    for fact in facts:
        if (80 <= (fact.end - fact.start).days <= 100 and fact.end in output
                and not math.isclose(output[fact.end].value, fact.value, rel_tol=1e-9, abs_tol=1)):
            raise ValueError(f"SEC 单季直接披露与累计差额冲突：{fact.end}")
    return [output[key] for key in sorted(output)]


def _source_cache() -> CacheManager:
    return CacheManager(runtime_path(project_state_dir(), "cache.db"))


def load_brk_revenue(*, refresh: bool = False) -> list[SecRevenueFact]:
    """已与原始10-Q对账的概念；保留旧成功响应及其 filed/期间。"""
    cache = _source_cache()
    saved = cache.get_entry("sec_revenue", BRK_CIK, "success-v1")
    def parse(payload: dict[str, Any]) -> list[SecRevenueFact]:
        if payload.get("cik") != int(BRK_CIK):
            raise ValueError("SEC BRK.B 身份不匹配")
        return single_quarters(parse_company_concept(payload, BRK_CONCEPT))
    if saved and not refresh and time.time() - saved.created_at <= saved.ttl_seconds:
        return parse(json.loads(saved.value))
    url = f"https://data.sec.gov/api/xbrl/companyconcept/CIK{BRK_CIK}/us-gaap/{BRK_CONCEPT}.json"
    try:
        response = get(url, headers={"User-Agent": USER_AGENT}, timeout=20)
        response.raise_for_status()
        payload = response.json()
        facts = parse(payload)
        # 2026-11-24 已与 10-Q 0001193125-26-452412 的 USD inline XBRL 对账。
        cache.put("sec_revenue", BRK_CIK, "success-v1", json.dumps(payload), ttl_seconds=86400)
        return facts
    except (requests.RequestException, OSError, TypeError, ValueError) as error:
        logger.warning("SEC 收入刷新失败：%s", type(error).__name__)
        if saved is not None:
            return [replace(fact, cache_stale=True) for fact in parse(json.loads(saved.value))]
        raise


@dataclass(frozen=True)
class _Amount:
    start: date | None
    end: date
    filed: date
    accession: str
    value: float

    def source(self, tag: str) -> str:
        return f"{SOURCE} {tag}，申报 {self.filed}，{self.accession}"


def _amounts(concepts: dict, tag: str, today: date) -> list[_Amount]:
    # 按披露概念、币种和财务期间整理 SEC 金额记录，保留重复期间的核验结果。
    usd = concepts.get(tag, {}).get("units", {}).get("USD", [])
    by_period: dict[tuple[date | None, date], list[_Amount]] = {}
    for row in usd:
        if not isinstance(row, dict) or row.get("form") not in {"10-K", "10-Q", "10-K/A", "10-Q/A"}:
            continue
        start = _date(row.get("start"))
        end, filed = _date(row.get("end")), _date(row.get("filed"))
        value, accession = row.get("val"), row.get("accn")
        if (end is None or filed is None or not end <= filed <= today or today - end > timedelta(days=1100)
                or start and start > end or not isinstance(value, (int, float)) or isinstance(value, bool)
                or not math.isfinite(value) or not isinstance(accession, str) or not accession):
            continue
        by_period.setdefault((start, end), []).append(_Amount(start, end, filed, accession, value))
    output = []
    for records in by_period.values():
        filed = max(record.filed for record in records)
        current = [record for record in records if record.filed == filed]
        if len({record.value for record in current}) == 1:
            output.append(current[0])
    return output


def _quarters(observations: list[_Amount]) -> dict[date, _Amount]:
    # 分别组织直接披露和累计值推导的季度金额，再按报告期挑选可用记录。
    direct: dict[date, list[_Amount]] = {}
    derived: dict[date, list[_Amount]] = {}
    by_start: dict[date, list[_Amount]] = {}
    for item in observations:
        if item.start is not None:
            by_start.setdefault(item.start, []).append(item)
            if 80 <= (item.end - item.start).days <= 100:
                direct.setdefault(item.end, []).append(item)
    for start, series in by_start.items():
        for previous, current in pairwise(sorted(series, key=lambda item: item.end)):
            if (80 <= (previous.end - start).days <= 280
                    and 81 <= (current.end - previous.end).days <= 101
                    and previous.filed <= current.filed):
                quarter = _Amount(previous.end + timedelta(days=1), current.end, current.filed,
                                  f"{current.accession} 减 {previous.accession}", current.value - previous.value)
                derived.setdefault(current.end, []).append(quarter)
    result = {}
    for end in direct.keys() | derived.keys():
        candidates = direct.get(end) or derived[end]
        if end in direct and any(
            item.start == candidates[0].start
            and item.filed == candidates[0].filed
            and item.value != candidates[0].value
            for item in derived.get(end, [])
        ):
            continue
        if len({(item.start, item.value) for item in candidates}) == 1:
            result[end] = candidates[0]
    return result


def parse_financials(payload: dict, ticker: str, today: date, max_periods: int) -> list[FinancialData]:
    """同一申报实体的美元单季金额，保留原始申报日期和字段来源。"""
    if payload.get("cik") != FINANCIAL_CIKS[ticker]:
        raise ValueError("SEC 财报实体不匹配")
    concepts = payload.get("facts", {}).get("us-gaap")
    if not isinstance(concepts, dict):
        raise TypeError("SEC 财报缺少 US GAAP 事实")
    tags = {
        "net_profit": "NetIncomeLoss",
        "operating_cash_flow": "NetCashProvidedByUsedInOperatingActivities",
    }
    if ticker == "MSFT":
        tags["revenue"] = BRK_CONCEPT
    elif ticker == "BRK.B":
        tags["reported_revenue"] = BRK_CONCEPT
    amounts = {key: _quarters(_amounts(concepts, tag, today)) for key, tag in tags.items()}
    balances = {key: {item.end: item for item in _amounts(concepts, tag, today) if item.start is None}
                for key, tag in _BALANCE_TAGS.items()}
    output = []
    for end in sorted(amounts["net_profit"])[-max_periods:]:
        profit = amounts["net_profit"][end]
        row = FinancialData(symbol=ticker, fiscal_quarter=end, period_start=profit.start,
                            period_basis="single", report_currency="USD", amount_currency_verified=True,
                            financial_source=SOURCE, reporting_basis="US GAAP", precision_version=1,
                            disclosed_on=profit.filed)
        for field, series in (amounts | balances).items():
            fact = series.get(end)
            if fact is None or (field in amounts and fact.start != profit.start):
                continue
            setattr(row, field, fact.value)
            row.field_sources[field] = fact.source((tags | _BALANCE_TAGS)[field])
            row.field_precision[field] = "source_native"
        if row.operating_cash_flow is not None:
            row.cash_flow_basis = "reported"
            row.cash_flow_period_start = profit.start
        if row.reported_revenue is not None:
            row.reported_revenue_source = row.field_sources["reported_revenue"]
            row.reported_revenue_basis = "ASC 606 营业收入（不含投资损益）"
            row.reported_revenue_period = f"{profit.start} 至 {end}"
        output.append(row)
    if not output:
        return []
    recent = output[-4:]
    latest = output[-1]
    consecutive = len(recent) == 4 and all(
        b.period_start == a.fiscal_quarter + timedelta(days=1) for a, b in pairwise(recent)
    )
    if ticker == "BRK.B" and consecutive and all(row.reported_revenue is not None for row in recent):
        latest.reported_revenue_ttm = sum(row.reported_revenue for row in recent if row.reported_revenue is not None)
    complete = (
        consecutive
        and all(None not in (row.revenue, row.net_profit, row.operating_cash_flow) for row in recent)
        and latest.total_assets is not None and (latest.total_equity is not None or latest.parent_equity is not None)
    )
    latest.financial_selection_status = "complete" if complete else "partial"
    latest.financial_selection_note = "SEC 申报实体整体财报，字段保留申报日期及原始 USD 口径"
    return output


def load_financials(ticker: str, *, refresh: bool = False, max_periods: int = 8) -> list[FinancialData]:
    cik = FINANCIAL_CIKS.get(ticker)
    if cik is None:
        return []
    today = datetime.now().astimezone().date()

    def fetch() -> list[dict]:
        response = get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json",
                       headers={"User-Agent": USER_AGENT}, timeout=(5, 10))
        response.raise_for_status()
        return [row.model_dump(mode="json") for row in parse_financials(response.json(), ticker, today, max_periods)]

    result = cached_result(
        _source_cache(), "sec_financial", ticker, {"cik": cik, "periods": max_periods, "version": 1},
        86400, fetch, lambda rows: isinstance(rows, list) and bool(rows),
        refresh=refresh, order_key=lambda rows: max(row["fiscal_quarter"] for row in rows),
    )
    if result.value:
        observe_statement(result, ticker, "三表", source=SOURCE)
    return [FinancialData.model_validate(row) for row in result.value]
