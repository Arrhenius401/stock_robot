"""深度分析的三市场事实采集。只返回已核对的原币事实，不进入沪深 300 估值。"""

import hashlib
import json
import logging
import re
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from math import isfinite
from pathlib import Path
from time import monotonic
from typing import Literal

from pydantic import BaseModel

from stock_robot.core.symbols import is_us_symbol, normalize_symbol
from stock_robot.data.cache.manager import CacheManager
from stock_robot.data.collection_runtime import CollectionRuntime, get, request_deadline
from stock_robot.data.collection_state import ValueResult, make_record
from stock_robot.data.providers.akshare import AkShareAdapter
from stock_robot.data.providers.deep_distributions import (
    Distribution,
    local_distribution,
    sec_distribution,
)
from stock_robot.data.providers.deep_hk import Filing, original
from stock_robot.data.providers.deep_holding import Holding, collect_holding
from stock_robot.data.providers.deep_peers import Pool, collect_pool
from stock_robot.data.providers.deep_research import Security
from stock_robot.data.providers.hk_hsics_peers import HKIndustryAdapter
from stock_robot.data.providers.research_sources import CHINA, Sources
from stock_robot.data.providers.us_filings import resolve_cik
from stock_robot.data.providers.us_sec import BRK_CONCEPT, USER_AGENT
from stock_robot.data.providers.us_stock import (
    US_TZ,
    us_market_early_closes,
    us_market_holidays,
)
from stock_robot.data.schemas import FinancialData, PriceData, ValuationData
from stock_robot.data.storage.financial_history import normalize
from stock_robot.data.storage.source_files import json_digest

logger = logging.getLogger(__name__)

# 在现有响应中保留最多五年的季报，供同一财年位置的盈利和增长对照。
HISTORY_LIMIT = 5 * 4


def identify(raw: str) -> Security:
    """代码先分市场。未知交易所或柜台保留未知，不能由财报币种推定。"""
    value = raw.strip().upper()
    if re.fullmatch(r"(?:HK)?[0-9]{5}(?:\.HK)?", value):
        return Security("HK", "XHKG", normalize_symbol(value), "未核实", "未核实")
    m = re.fullmatch(r"(SH|SZ|BJ)?([0-9]{6})", value)
    if m:
        prefix, code = m.groups()
        if code.startswith(("4", "8", "920")):
            expected = "BJ"
        elif code.startswith(("60", "68")):
            expected = "SH"
        elif code.startswith(("00", "30")):
            expected = "SZ"
        else:
            raise ValueError("无法识别 A 股交易所")
        if prefix and prefix != expected:
            raise ValueError("股票代码与交易所不一致")
        if expected == "BJ":
            return Security("CN", "XBSE", code, "A", "CNY")
        return Security.mainland(code)
    if is_us_symbol(value) and not re.match(r"^(SH|SZ|BJ|HK)\d", value):
        ticker = normalize_symbol(value)
        return Security(
            "US", "未核实", ticker, ticker.partition(".")[2] or "未核实", "USD"
        )
    raise ValueError("请提供六位 A 股代码、五位港股代码或美股代码")


class ReportedQuarter(BaseModel):
    """原报直列的单季。截止日、币种、会计标签及申报编号与所属期间一致。"""

    start: date
    revenue: Decimal | None
    profit: Decimal | None


class Period(BaseModel):
    """同一报告期间的金额，单位统一为原币元。未验证的字段留空。"""

    start: date
    end: date
    kind: Literal["累计", "单季", "全年"]
    currency: str
    basis: str
    revenue: Decimal | None = None
    profit: Decimal | None = None
    adjusted: Decimal | None = None
    cash: Decimal | None = None
    filed: date | None = None
    revised: date | None = None
    reference: str = ""
    fiscal: str = ""
    filing: Filing | None = None
    quarter: ReportedQuarter | None = None

    def has_original(self, symbol: str) -> bool:
        """只允许同一标的、同一期间的原报凭据放行非人民币金额，旧快照默认无凭据。"""
        f = self.filing
        return bool(
            f
            and f.symbol == symbol
            and f.end == self.end
            and self.start == date(self.end.year, 1, 1)
            and self.kind == "累计"
            and f.currency == self.currency
            and self.filed == f.published_at.astimezone(CHINA).date()
            and self.reference == f.sha256
            and f.observations
            == 2
            + int(self.cash is not None)
            + 2 * int(f.comparison is not None)
            + int(f.comparison is not None and f.comparison.cash is not None)
        )


class Releases(BaseModel):
    """回放用原报版本，按证券和发行人隔离。不能替换最新报表或写入前瞻样本。"""

    symbol: str
    issuer: str
    periods: list[Period] = []
    excluded: dict[date, str] = {}


class Facts(BaseModel):
    security: Security
    fetched: datetime
    cutoff: date | None = None
    name: str = ""
    issuer: str = ""
    periods: list[Period] = []
    day: date | None = None
    close: Decimal | None = None
    quote_basis: str = ""
    valuation: ValuationData | None = None
    traded: list[date] = []
    peers: Pool | None = None
    holding: Holding | None = None
    distribution: Distribution | None = None
    releases: Releases | None = None
    sources: dict[str, str] = {}
    gaps: list[str] = []

    @property
    def observation(self) -> date:
        """停牌或行情滞后时，以最后有成交的收盘日为准。"""
        return self.day or self.cutoff or closed_through(self.security, self.fetched)

    def visible_valuation(self) -> ValuationData | None:
        """同一快照的各指标可能异日更新。完整性检查和正文共用可见范围。"""
        v = self.valuation
        limit = self.observation
        if v is None or v.date > limit:
            return None

        def visible(value: float | None, as_of: date | None) -> float | None:
            if as_of and as_of <= limit and value is not None and isfinite(value):
                return value
            return None

        return v.model_copy(
            update={
                "pe_ttm": visible(v.pe_ttm, v.pe_as_of),
                "pb": visible(v.pb, v.pb_as_of),
                "dividend_yield": visible(v.dividend_yield, v.dividend_yield_as_of),
            }
        )


def _amount(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    amount = Decimal(str(value))
    return amount if amount.is_finite() else None


def sec_periods(
    payload: dict, cik: int, cutoff: date, *, releases: Releases | None = None
) -> list[Period]:
    """按同一份申报的实际累计区间对齐，不用自然季末替换财年截止日。"""
    if payload.get("cik") != cik:
        raise ValueError("申报主体与证券映射不符")
    concepts = payload["facts"]["us-gaap"]
    # 同一申报的本期流量才可并列，禁止把比较期、单季与年初累计拼成一期。
    grouped: dict[tuple, dict[str, set[Decimal]]] = {}
    # 银行净收入是扣除利息支出后的总收入，单项手续费和利息收入不能代替。
    # 口径写入期间，后续只在定义一致的财年间比较。
    revenue_tags = {
        "Revenues": "营业收入",
        "RevenuesNetOfInterestExpense": "净收入（已扣利息支出）",
        BRK_CONCEPT: "客户合同收入（不含代收税款）",
    }
    for tag in (
        "NetIncomeLoss",
        *revenue_tags,
        "NetCashProvidedByUsedInOperatingActivities",
    ):
        for row in concepts.get(tag, {}).get("units", {}).get("USD", []):
            if row.get("form") not in (
                "10-K",
                "10-Q",
                "10-K/A",
                "10-Q/A",
            ) or not row.get("start"):
                continue
            start, end, filed = (
                date.fromisoformat(row[k]) for k in ("start", "end", "filed")
            )
            amount = _amount(row.get("val"))
            if (
                not start <= end <= filed < cutoff
                or amount is None
                or not row.get("accn")
            ):
                continue
            key = (
                end,
                filed,
                row["accn"],
                start,
                row["form"],
                row.get("fy"),
                row.get("fp"),
            )
            grouped.setdefault(key, {}).setdefault(tag, set()).add(amount)
    max_end: dict[str, date] = {}
    quarters: dict[tuple, list[tuple]] = {}
    for key in grouped:
        end, filed, accession, start, form, year, part = key
        max_end[accession] = max(end, max_end.get(accession, date.min))
        if 80 <= (end - start).days + 1 <= 100:
            quarters.setdefault((end, filed, accession, form, year, part), []).append(
                key
            )
    periods: dict[date, Period] = {}
    by_filing: dict[tuple[date, str], Period] = {}
    for key in sorted(grouped, key=lambda k: (k[0], k[1], -k[3].toordinal())):
        end, filed, accession, start, form, year, part = key
        fields = grouped[key]

        # 原报中同一标签若有两个不同金额，拒绝该字段。只保留实际当期的最长区间。
        def one(tag: str, fields=fields) -> Decimal | None:
            values = fields.get(tag, set())
            return next(iter(values)) if len(values) == 1 else None

        if "NetIncomeLoss" not in fields or end != max_end[accession]:
            continue
        annual = form.startswith("10-K")
        if annual and (end - start).days < 300:
            continue
        revenue = next((tag for tag in revenue_tags if tag in fields), "")
        # 同份申报直接列示的单季优先。不同期原报可能分别取整，差分未必等于单季。
        quarter = None
        if (end - start).days > 110:
            candidates = [
                k
                for k in quarters.get((end, filed, accession, form, year, part), [])
                if k[3] > start
                and (revenue in grouped[k] or "NetIncomeLoss" in grouped[k])
            ]
            if candidates:
                # 保留冲突或缺项状态，禁止用差分绕过歧义。
                values = grouped[candidates[0]] if len(candidates) == 1 else {}
                quarter = ReportedQuarter(
                    start=candidates[0][3],
                    revenue=one(revenue, values),
                    profit=one("NetIncomeLoss", values),
                )
        periods[end] = Period(
            start=start,
            quarter=quarter,
            end=end,
            kind="全年" if annual else "累计" if (end - start).days > 110 else "单季",
            currency="USD",
            basis="US GAAP · " + revenue_tags.get(revenue, "收入口径未核实"),
            revenue=one(revenue),
            profit=one("NetIncomeLoss"),
            cash=one("NetCashProvidedByUsedInOperatingActivities"),
            filed=filed,
            reference=f"{form} {accession}",
            fiscal=f"{year} {part}" if year and part else "",
        )
        # 同份申报只保留本期最长区间。修订与首次申报分开，避免事后覆盖原版本。
        if releases is not None and (cutoff - end).days <= 8 * 366:
            by_filing[end, accession] = periods[end]
    if releases is not None:
        releases.periods = list(by_filing.values())
    return [periods[k] for k in sorted(periods, reverse=True)[:HISTORY_LIMIT]]


def hk_periods(rows: list[FinancialData], symbol: str, cutoff: date) -> list[Period]:
    """按来源实际起止日保留累计和半年披露，禁止用估算现金或异期金额补表。"""
    periods = []
    for row in sorted(rows, key=lambda r: r.fiscal_quarter, reverse=True):
        if row.symbol != symbol:
            raise ValueError("港股财报证券不符")
        start, end = row.period_start, row.fiscal_quarter
        if (
            not start
            or not start <= end <= cutoff
            or row.period_basis == "unknown"
            or row.disclosed_on
            and row.disclosed_on >= cutoff
            or row.version_on
            and row.version_on >= cutoff
        ):
            continue
        # 东财港股长表的 AMOUNT 可能已折算，目录与指标同时写港元也不能证明原币。
        # 保留最新一期的位置，避免跳过本期后把旧期误报为最新。
        scale = {
            "currency": 1,
            "million_currency": 10**6,
            "billion_currency": 10**9,
        }.get(row.amount_unit)
        if (
            not row.amount_currency_verified
            or row.disclosure_currency != "CNY"
            or row.report_currency != "CNY"
        ):
            scale = None

        def value(v: float | None, scale=scale) -> Decimal | None:
            amount = _amount(v)
            return None if amount is None or scale is None else amount * scale

        periods.append(
            Period(
                start=start,
                end=end,
                kind="单季"
                if row.period_basis == "single"
                else "全年"
                if 350 <= (end - start).days <= 375
                else "累计",
                currency=row.disclosure_currency or "未核实",
                basis=row.reporting_basis + " · " + row.revenue_basis,
                revenue=value(row.revenue),
                profit=value(row.net_profit),
                cash=value(row.operating_cash_flow)
                if row.cash_flow_basis == "reported"
                and row.cash_flow_period_start == start
                else None,
                filed=row.disclosed_on,
                revised=row.version_on,
                reference=row.financial_source,
            )
        )
    return periods[:HISTORY_LIMIT]


def _request(data: Facts, kind: str, market: str) -> ValueResult[list]:
    """深度分析唯一的共享适配器入口，保留成功来源和降级情况。"""
    symbol = data.security.symbol
    adapter = (
        HKIndustryAdapter()
        if kind == "industry" and market == "hk"
        else AkShareAdapter()
    )
    result = adapter.fetch_result(symbol, data_type=kind, market=market)
    if not result.rows or any(v.symbol != symbol for v in result.rows):
        raise ValueError("未取得同一证券的有效记录")
    source = result.rows[-1]._data_source or "来源未标明"
    stamp = make_record(
        source, "complete", diagnostic=result.record, collected_at=datetime.now(UTC)
    )
    if result.record and result.record.error_kind:
        data.sources[
            {
                "price": "行情",
                "financial": "财报",
                "valuation": "估值",
                "industry": "同行",
            }[kind]
            + "采集说明"
        ] = f"部分来源未成功，采用 {source}。"
    return ValueResult(result.rows, stamp)


def financial(data: Facts, web: Sources, cutoff: date) -> None:
    """美股按 SEC 映射核对主体，港股沿用目录核验，A 股复用原始财报校验。"""
    security = data.security
    symbol = security.symbol
    if security.market == "US":
        cik = resolve_cik(symbol)
        url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
        response = get(url, headers={"User-Agent": USER_AGENT}, timeout=(5, 10))
        response.raise_for_status()
        payload = response.json()
        data.issuer = f"CIK {cik:010d}"
        releases = Releases(symbol=symbol, issuer=data.issuer)
        data.periods = sec_periods(payload, cik, cutoff, releases=releases)
        data.releases = releases
        data.name = payload.get("entityName", "")
        data.sources["财报"] = (
            f"SEC XBRL {url} · {hashlib.sha256(response.content).hexdigest()}"
        )
        try:
            data.distribution = sec_distribution(data, payload)
        except (ValueError, ArithmeticError, KeyError, TypeError) as exc:
            logger.warning("%s 年报股息核对失败 %s", symbol, exc)
    elif security.market == "HK":
        result = _request(data, "financial", "hk")
        data.periods = hk_periods(result.value or [], symbol, cutoff)
        data.sources["财报"] = "东方财富港股财报 · " + json_digest(
            [p.model_dump(mode="json") for p in data.periods]
        )
    else:
        rows, receipt = web.download("finance", symbol, str(cutoff))
        for text in rows:
            raw = json.loads(text)
            report = normalize(
                symbol,
                raw["REPORT_DATE"][:10],
                raw["NOTICE_DATE"][:10],
                (raw.get("UPDATE_DATE") or "")[:10] or None,
                text,
            )
            if report.updated and report.updated >= cutoff:
                continue
            if not data.periods:
                data.name = raw.get("SECURITY_NAME_ABBR") or ""
                data.issuer = report.issuer
            if report.issuer != data.issuer:
                data.gaps.append("历史期间发行人不同，未跨主体拼接。")
                break
            v = report.values
            revenue = "revenue" if v.get("revenue") is not None else "total_revenue"
            data.periods.append(
                Period(
                    start=date(report.period.year, 1, 1),
                    end=report.period,
                    kind="全年" if report.period.month == 12 else "累计",
                    currency=report.currency,
                    basis=report.industry_type
                    + " · "
                    + ("营业收入" if revenue == "revenue" else "营业总收入"),
                    revenue=v.get(revenue),
                    profit=v.get("profit"),
                    adjusted=v.get("adjusted"),
                    cash=v.get("cashflow"),
                    filed=report.notice,
                    revised=report.updated,
                    reference=report.digest,
                )
            )
        data.sources["财报"] = "东方财富财报 · " + receipt["sha256"]
    if not data.periods:
        data.gaps.append("未取得期间、币种与主体均可核对的财报。")


def closed_through(security: Security, now: datetime) -> date:
    """可采纳日线的最晚日期。实际观察日仍由返回的已成交记录确定。"""
    if now.tzinfo is None:
        raise ValueError("观察时间必须带时区")
    us = security.market == "US"
    local = now.astimezone(US_TZ if us else CHINA)
    d = local.date()
    close = time(15)
    if us:
        close = time(13) if d in us_market_early_closes(d.year) else time(16)
    elif security.market == "HK":
        close = time(16, 10)
    if local.time() < close:
        d -= timedelta(days=1)
    while d.weekday() >= 5 or us and d in us_market_holidays(d.year):
        d -= timedelta(days=1)
    return d


def _supplement_hk(data: Facts, deadline: float) -> None:
    """仅对首期被拦截的外币金额补查一次原报，失败时不影响其他来源。"""
    if data.security.market != "HK" or not data.periods:
        return
    current = data.periods[0]
    if (
        current.currency not in ("HKD", "USD", "未核实")
        or current.kind != "累计"
        or (current.end.month, current.end.day) not in ((6, 30), (9, 30))
        or current.start != date(current.end.year, 1, 1)
    ):
        return
    try:
        # 留出子进程启动、结果序列化和退出的时间。
        with request_deadline(deadline - 12):
            table, filing = original(
                data.security.symbol, current.end, data.observation
            )
        if current.currency not in ("未核实", table.currency):
            raise ValueError("原报与目录币种冲突")
        updated = current.model_copy(
            update={
                "currency": table.currency,
                "basis": "港交所原报 · " + table.basis,
                "revenue": table.revenue,
                "profit": table.profit,
                "cash": table.cash,
                "filed": filing.published_at.astimezone(CHINA).date(),
                "revised": None,
                "reference": filing.sha256,
                "filing": filing,
            }
        )
        if (
            not updated.has_original(data.security.symbol)
            or not updated.filed
            or updated.filed >= data.observation
        ):
            raise ValueError("公告日或原报凭据不符")
    except Exception as exc:  # noqa: BLE001 — 隔离公告查询、下载和第三方 PDF 解析错误
        logger.warning("%s 港交所原报核对失败 %s", data.security.symbol, exc)
        return
    data.periods[0] = updated
    data.sources["财报目录"] = data.sources.get("财报", "")
    data.sources["财报"] = "港交所原报 · " + filing.url


def _supplement_peers(
    data: Facts, market: str, runtime: CollectionRuntime, deadline: float
) -> None:
    """行业成分是采集时快照，不能与停牌前或滞后的行情拼接。"""
    limit = min(monotonic() + 45, deadline - 12)
    if not data.day or data.day != data.cutoff or limit <= monotonic():
        return
    try:
        with request_deadline(limit):
            group = (_request(data, "industry", market).value or [])[0]
            current = data.periods[0] if data.periods else None
            data.peers = collect_pool(
                group,
                data.security.market,
                data.security.symbol,
                data.day,
                current.start if current else None,
                current.end if current else None,
                data.visible_valuation(),
                Sources(runtime, limit),
                limit,
            )
    except Exception as exc:  # noqa: BLE001 — 同行服务不可用时仍需保留目标公司的独立事实
        logger.warning("%s 同行对照不可用 %s", data.security.symbol, exc)


def _supplement_holding(
    data: Facts, runtime: CollectionRuntime, deadline: float
) -> None:
    """独立补查年度派息和月末行情。某项失败不影响原来的财报与同行比较。"""
    if not data.day or data.day != data.cutoff or not data.close:
        return
    limit = min(deadline - 12, monotonic() + 25)
    if data.security.market != "US":
        try:
            with request_deadline(min(limit, monotonic() + 7)):
                data.distribution = local_distribution(data, Sources(runtime, limit))
        except Exception as exc:  # noqa: BLE001 — 分红实施记录或现金流表可能独立缺失
            logger.warning("%s 派息记录未核实 %s", data.security.symbol, exc)
    try:
        with request_deadline(limit):
            result = collect_holding(data.security, data.day, float(data.close))
            data.holding = result.value
    except Exception as exc:  # noqa: BLE001 — 缺少可核对行情时禁止将缺失股息当成零
        logger.warning("%s 持有期未核实 %s", data.security.symbol, exc)
        # 临时断流时另存部分报告，不能覆盖此前已算出持有期的同日版本。
        data.gaps.append("未核实历史行情、公司行动或当地市场基准，未计算持有期回报。")


def collect(security: Security, now: datetime) -> Facts:
    """在独立的深度研究工作目录内执行。各来源失败仅影响依赖该来源的项目。"""
    symbol = security.symbol
    market = {"CN": "a-shares", "US": "us", "HK": "hk"}[security.market]
    cutoff = closed_through(security, now)
    data = Facts(security=security, fetched=now, cutoff=cutoff)
    deadline = monotonic() + 120
    with (
        CollectionRuntime(3) as runtime,
        runtime.scope(cache=CacheManager(Path("sources.db"))),
        request_deadline(deadline),
    ):
        for kind, label in (
            # 先确定实际观察日，避免在停牌期间引入稍后公告或修订的财报。
            ("price", "行情"),
            ("financial", "财报"),
            ("valuation", "估值"),
        ):
            try:
                if kind == "financial":
                    financial(data, Sources(runtime, deadline), data.observation)
                    continue
                result = _request(data, kind, market)
                rows = result.value or []
                if kind == "price":
                    quote: PriceData = max(
                        (
                            v
                            for v in rows
                            if v.trade_date <= cutoff
                            and v.volume > 0
                            and isfinite(v.close)
                            and v.close > 0
                        ),
                        key=lambda v: v.trade_date,
                    )
                    data.close = _amount(quote.close)
                    data.day = quote.trade_date
                    # 部分估值曲线在休市日沿用上一交易日数值，只接受真实成交日。
                    data.traded = sorted(
                        {
                            v.trade_date
                            for v in rows
                            if v.trade_date <= data.day
                            and v.volume > 0
                            and isfinite(v.close)
                            and v.close > 0
                        }
                    )
                    data.quote_basis = quote._data_source or "复权口径未确认"
                    data.sources[label] = (
                        data.quote_basis
                        + " · "
                        + json_digest(quote.model_dump(mode="json"))
                    )
                else:
                    valuation: ValuationData = max(
                        (v for v in rows if v.date <= data.observation),
                        key=lambda v: v.date,
                    )
                    data.valuation = valuation
                    data.sources[label] = (
                        (valuation._data_source or "来源未标明")
                        + " · "
                        + json_digest(valuation.model_dump(mode="json"))
                    )
            except Exception as exc:  # noqa: BLE001 — 隔离单项第三方数据源故障，其他事实仍可用
                if kind == "financial":
                    # 逐行核对失败时不能把尚未校验完整的半批财报写入报告。
                    data.periods.clear()
                logger.warning("%s %s 取数失败 %s", symbol, label, type(exc).__name__)
                data.gaps.append(f"{label}未取得可核实的同一证券记录。")
        _supplement_hk(data, deadline)
        _supplement_peers(data, market, runtime, deadline)
        _supplement_holding(data, runtime, deadline)
        if data.holding and data.periods and security.market != "US":
            from stock_robot.data.providers.deep_releases import collect_releases

            limit = min(deadline - 12, monotonic() + 24)
            if limit > monotonic():
                try:
                    with request_deadline(limit):
                        history = collect_releases(data, Sources(runtime, limit), limit)
                        # 子进程以 __main__ 运行，统一按当前快照类型校验附属模块返回的原报。
                        data.releases = Releases.model_validate(history.model_dump())
                except Exception as exc:  # noqa: BLE001 — 历史核验超时不影响本次独立的财报和行情
                    logger.warning("%s 历史原报不可用 %s", security.symbol, exc)
                    data.gaps.append("历史原报采集失败，第 40 项无法回放。")
    if not data.periods and data.day is None and data.valuation is None:
        raise ValueError("未取得该证券的可核实资料")
    if data.day and data.day < cutoff:
        data.gaps.append(f"行情最后有效日期为 {data.day}，未确认 {cutoff} 是否有成交。")
    if data.periods and any(
        x is None
        for x in (data.periods[0].revenue, data.periods[0].profit, data.periods[0].cash)
    ):
        if data.periods[0].filing:
            data.gaps.append("原报已核实收入和归母利润，未核实同期经营现金流。")
        elif security.market == "HK" and data.periods[0].currency != "CNY":
            data.gaps.append("财报金额可能已折算，未核实原币金额，暂不列示。")
        else:
            data.gaps.append("最新报表的部分金额缺失或口径未核实。")
    if data.valuation is not None:
        v = data.visible_valuation()
        if v is None or (v.pe_ttm is None and v.pb is None):
            data.gaps.append("未取得截至观察日可核实的估值倍数。")
        if v is None or v.dividend_yield is None:
            data.gaps.append("截至观察日的股息率未核实。")
    data.fetched = datetime.now(UTC)
    return data


if __name__ == "__main__":
    import sys

    # 现有采集器有按工作目录保存的缓存。子进程只写临时目录，隔离普通个股分析。
    snapshot = collect(identify(sys.argv[1]), datetime.now(UTC))
    Path("facts.json").write_text(snapshot.model_dump_json(), encoding="utf8")
