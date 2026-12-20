"""五组能力的业务策略：只判断有效性和结果状态，不管理缓存。"""
import math
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from stock_robot.data.freshness import price_issue
from stock_robot.data.processing.validation import financial_has_facts
from stock_robot.data.providers.hk_news import HK_TZ
from stock_robot.data.schemas import (
    DataCollectionRecord,
    IndustryData,
    NewsData,
    ResultState,
    ValuationData,
)


class CollectionPolicy(Protocol):
    kind: str
    ttl_key: str
    reference_age: int
    source_attempts: int

    def validate(self, symbol: str, rows: list[Any], now: datetime) -> bool: ...

    def classify(
        self,
        symbol: str,
        rows: list[Any],
        diagnostic: DataCollectionRecord | None,
        previous_rows: list[Any] | None,
        now: datetime,
    ) -> ResultState: ...

    def reference_rows(self, rows: list[Any], now: datetime) -> list[Any] | None: ...

    def fetch_constraints(self, previous_rows: list[Any] | None, now: datetime) -> dict[str, Any]: ...


class _Policy:
    source_attempts = 2

    def reference_rows(self, rows: list[Any], now: datetime) -> list[Any] | None:
        return rows

    def fetch_constraints(self, previous_rows: list[Any] | None, now: datetime) -> dict[str, Any]:
        return {}

    @staticmethod
    def _not_applicable(diagnostic: DataCollectionRecord | None) -> bool:
        return diagnostic is not None and diagnostic.cache_state == "not_applicable"


class IndexPolicy(_Policy):
    """指数维度只判断采集内容，不参与缓存或参考数据。"""
    ttl_key = "daily"
    reference_age = 0
    source_attempts = 1

    def __init__(self, kind: str):
        self.kind = kind

    def validate(self, symbol: str, rows: list[Any], now: datetime) -> bool:
        return bool(rows)

    def classify(self, symbol: str, rows: list[Any], diagnostic: DataCollectionRecord | None,
                 previous_rows: list[Any] | None, now: datetime) -> ResultState:
        # 按数据类型检查关键字段与来源诊断，再决定结果是完整、部分可用还是不可用。
        if not rows:
            return "not_applicable" if diagnostic and diagnostic.result_state == "not_applicable" else "failed"
        if self.kind == "index_macro" and getattr(rows[0], "local_evidence", None):
            return "complete" if len(rows[0].local_evidence) == 2 and not (
                diagnostic and diagnostic.result_state == "partial"
            ) else "partial"
        if self.kind == "index_sentiment":
            if any(title.strip() for title in getattr(rows[0], "headlines", []) if isinstance(title, str)):
                return "partial" if diagnostic and diagnostic.error_kind else "complete"
            return "failed" if diagnostic and diagnostic.error_kind else "empty"
        if self.kind == "index_price":
            valid = [row for row in rows if getattr(row, "symbol", None) == symbol
                     and isinstance(getattr(row, "close", None), (int, float))
                     and math.isfinite(row.close) and row.close > 0]
            if not valid:
                return "failed"
            degraded = diagnostic and (
                diagnostic.error_kind or diagnostic.cache_status == "stale" or diagnostic.result_state == "partial"
            )
            return "partial" if len(valid) < len(rows) or degraded else "complete"
        fields = {
            "index_valuation": ("pe_ttm", "pb", "dividend_yield"),
            "index_capital_flow": ("north_bound", "main_net_inflow", "margin_balance"),
            "index_macro": ("shibor_3m", "cpi_yoy", "pmi", "usd_cny"),
        }[self.kind]
        if self.kind == "index_capital_flow" and getattr(rows[0], "margin_date", ""):
            fields = ("margin_balance", "margin_change")
        if self.kind == "index_macro":
            dates = getattr(rows[0], "indicator_dates", {})
            if {"us_cpi_yoy", "us_10y_yield"}.intersection(dates):
                fields = ("us_cpi_yoy", "us_10y_yield")
            elif {"pmi", "shibor_3m"}.intersection(dates):
                fields = ("pmi", "shibor_3m")
        values = [getattr(rows[0], name, None) for name in fields]
        if self.kind == "index_valuation" and values[0] is None:
            values[0] = getattr(rows[0], "pe_snapshot", None)
        count = sum(isinstance(v, (int, float)) and math.isfinite(v) for v in values)
        if not count:
            return "failed"
        return "partial" if count < len(fields) or diagnostic and (
            diagnostic.error_kind or diagnostic.result_state == "partial"
        ) else "complete"

    def reference_rows(self, rows: list[Any], now: datetime) -> list[Any] | None:
        return None


INDEX_POLICIES: dict[str, CollectionPolicy] = {
    kind: IndexPolicy(kind) for kind in (
        "index_price", "index_valuation", "index_capital_flow", "index_macro", "index_sentiment")
}


def index_policy_for(kind: str) -> CollectionPolicy | None:
    return INDEX_POLICIES.get(kind)


class FinancialPolicy(_Policy):
    kind = "financial"
    ttl_key = "quarterly"
    reference_age = 30 * 86400

    def __init__(self, market: str):
        self.market = market

    def validate(self, symbol: str, rows: list[Any], now: datetime) -> bool:
        today = now.astimezone(HK_TZ).date()
        if not rows or any(row.symbol != symbol for row in rows):
            return False
        if not financial_has_facts(rows, symbol):
            return False
        if len({row.fiscal_quarter for row in rows}) != len(rows):
            return False
        return all(row.fiscal_quarter <= today for row in rows)

    def classify(
        self,
        symbol: str,
        rows: list[Any],
        diagnostic: DataCollectionRecord | None,
        previous_rows: list[Any] | None,
        now: datetime,
    ) -> ResultState:
        # 先校验财务记录，再用最新财期的选择状态区分完整、部分可用与不适用。
        if self._not_applicable(diagnostic) and not rows:
            return "not_applicable"
        if not self.validate(symbol, rows, now):
            return "failed"
        if self._not_applicable(diagnostic):
            return "not_applicable"
        latest = max(rows, key=lambda row: row.fiscal_quarter)
        if latest.financial_selection_status == "complete":
            return "complete"
        if latest.financial_selection_status == "partial":
            return "partial"
        from stock_robot.data.processing.financial_selection import FinancialPackage
        if self.market == "hk":
            from stock_robot.data.processing.hk_financial_policy import package_complete
        else:
            from stock_robot.data.processing.a_financial_policy import package_complete
        package = FinancialPackage("缓存", rows, {})
        return "complete" if package_complete(package) else "partial"


class PricePolicy(_Policy):
    kind = "price"
    ttl_key = "daily"
    reference_age = 7 * 86400

    def __init__(self, market: str):
        self.market = market

    def validate(self, symbol: str, rows: list[Any], now: datetime) -> bool:
        today = now.astimezone(HK_TZ).date()
        if not rows or any(row.symbol != symbol for row in rows):
            return False
        if len({row.trade_date for row in rows}) != len(rows):
            return False
        return all(
            row.trade_date <= today
            and all(math.isfinite(value) and value >= 0 for value in
                    (row.open, row.high, row.low, row.close, row.volume))
            and min(row.open, row.close, row.low) > 0
            and row.high >= max(row.open, row.close, row.low)
            and row.low <= min(row.open, row.close, row.high)
            for row in rows
        )

    def _requirements(self, previous_rows: list[Any] | None, now: datetime) -> tuple[int, date | None]:
        if not previous_rows:
            return 60, None
        today = now.astimezone(HK_TZ).date()
        start = today - timedelta(days=365 if self.market in {"hk", "us"} else 250)
        periods = [row.trade_date for row in previous_rows if start <= row.trade_date <= today and row.volume > 0]
        if not periods:
            return 60, None
        return max(60, len(periods)), max(periods)

    def classify(
        self,
        symbol: str,
        rows: list[Any],
        diagnostic: DataCollectionRecord | None,
        previous_rows: list[Any] | None,
        now: datetime,
    ) -> ResultState:
        # 用行情行数和最新交易日检查覆盖范围，区分局部缺口与满足请求的结果。
        if self._not_applicable(diagnostic) and not rows:
            return "not_applicable"
        if not self.validate(symbol, rows, now):
            return "failed"
        if self._not_applicable(diagnostic):
            return "not_applicable"
        minimum_points, minimum_end = self._requirements(previous_rows, now)
        traded = [row.trade_date for row in rows if row.volume > 0]
        if price_issue(max(traded, default=None), self.market, now):
            return "partial"
        if len(traded) < minimum_points:
            return "partial"
        if minimum_end is not None and max(traded) < minimum_end:
            return "partial"
        return "complete"

    def fetch_constraints(self, previous_rows: list[Any] | None, now: datetime) -> dict[str, Any]:
        points, end = self._requirements(previous_rows, now)
        result: dict[str, Any] = {"minimum_points": points}
        if end is not None:
            result["minimum_end_date"] = end
        return result


class NewsPolicy(_Policy):
    kind = "news"
    ttl_key = "news"
    reference_age = 86400

    def validate(self, symbol: str, rows: list[Any], now: datetime) -> bool:
        today = now.astimezone(HK_TZ).date()
        if len(rows) != 1:
            return False
        news = rows[0]
        if not isinstance(news, NewsData) or news.symbol != symbol or news.date > today:
            return False
        raw = news._raw_sentiment
        if raw is None or raw.symbol != symbol:
            return False
        return all(item.publish_date <= today for item in raw.items)

    def classify(
        self,
        symbol: str,
        rows: list[Any],
        diagnostic: DataCollectionRecord | None,
        previous_rows: list[Any] | None,
        now: datetime,
    ) -> ResultState:
        # 根据舆情原始记录和采集诊断区分无事件、采集失败以及有可用材料三种情况。
        if self._not_applicable(diagnostic) and not rows:
            return "not_applicable"
        if not self.validate(symbol, rows, now):
            return "failed"
        if self._not_applicable(diagnostic):
            return "not_applicable"
        raw = rows[0]._raw_sentiment
        assert raw is not None
        has_error = bool(diagnostic and (diagnostic.error_kind or diagnostic.error_message))
        if not raw.items:
            return "failed" if has_error else "empty"
        return "partial" if has_error else "complete"

    def reference_rows(self, rows: list[Any], now: datetime) -> list[Any] | None:
        if not rows:
            return None
        news = rows[0].model_copy(deep=True)
        raw = news._raw_sentiment
        if raw is None:
            return None
        end = now.astimezone(HK_TZ).date()
        raw.items = [
            item for item in raw.items
            if end - timedelta(days=29) <= item.publish_date <= end
        ]
        news.headlines = [item.title for item in raw.items]
        return [news]


POLICIES: dict[tuple[str, str], CollectionPolicy] = {
    ("a-shares", "financial"): FinancialPolicy("a-shares"),
    ("hk", "financial"): FinancialPolicy("hk"),
    ("a-shares", "price"): PricePolicy("a-shares"),
    ("hk", "price"): PricePolicy("hk"),
    ("a-shares", "news"): NewsPolicy(),
}


def policy_for(market: str, kind: str) -> CollectionPolicy | None:
    return POLICIES.get((market, kind))


class HKNewsPolicy(_Policy):
    kind = "news"
    ttl_key = "news"
    reference_age = 0
    source_attempts = 1

    def validate(self, symbol: str, rows: list[Any], now: datetime) -> bool:
        if len(rows) != 1 or not isinstance(rows[0], NewsData):
            return False
        news = rows[0]
        snapshot = news.hk_news
        return (news.symbol == symbol and news.date <= now.astimezone(HK_TZ).date()
                and snapshot is not None and snapshot.fetched_at.utcoffset() is not None
                and snapshot.fetched_at <= now)

    def classify(self, symbol: str, rows: list[Any], diagnostic: DataCollectionRecord | None,
                 previous_rows: list[Any] | None, now: datetime) -> ResultState:
        if not self.validate(symbol, rows, now):
            return "failed"
        snapshot = rows[0].hk_news
        assert snapshot is not None
        if snapshot.query_errors:
            return "partial"
        return "empty" if not snapshot.items else "complete"

    def reference_rows(self, rows: list[Any], now: datetime) -> list[Any] | None:
        return None


class ValuationPolicy(_Policy):
    kind = "valuation"
    ttl_key = "daily"
    reference_age = 0
    source_attempts = 2

    def __init__(self, market: str):
        self.market = market

    def validate(self, symbol: str, rows: list[Any], now: datetime) -> bool:
        return len(rows) == 1 and isinstance(rows[0], ValuationData) and rows[0].symbol == symbol

    def classify(self, symbol: str, rows: list[Any], diagnostic: DataCollectionRecord | None,
                 previous_rows: list[Any] | None, now: datetime) -> ResultState:
        if not self.validate(symbol, rows, now):
            return "failed"
        item = rows[0]
        values = [value for value in (item.pe_ttm, item.pb, item.ps_ttm)
                  if isinstance(value, (int, float)) and not isinstance(value, bool)
                  and math.isfinite(value)]
        if not values:
            return "failed"
        if self.market == "hk":
            return "complete" if any(value > 0 for value in values) and not item.cache_degraded else "partial"
        if self.market == "us":
            return "partial" if item.cache_degraded else "complete"
        return "complete" if any(
            value is not None and math.isfinite(value) for value in (item.pe_ttm, item.pb)
        ) else "failed"

    def reference_rows(self, rows: list[Any], now: datetime) -> list[Any] | None:
        return None


class IndustryPolicy(_Policy):
    kind = "industry"
    ttl_key = "quarterly"
    reference_age = 0
    source_attempts = 1

    def __init__(self, market: str):
        self.market = market

    def validate(self, symbol: str, rows: list[Any], now: datetime) -> bool:
        return (len(rows) == 1 and isinstance(rows[0], IndustryData)
                and rows[0].symbol == symbol and rows[0].industry not in ("", "未知"))

    def classify(self, symbol: str, rows: list[Any], diagnostic: DataCollectionRecord | None,
                 previous_rows: list[Any] | None, now: datetime) -> ResultState:
        if not self.validate(symbol, rows, now):
            return "failed"
        item = rows[0]
        if item.comparison_snapshot.get("errors"):
            return "partial"
        return "complete" if item.comparison_ready else "partial"

    def reference_rows(self, rows: list[Any], now: datetime) -> list[Any] | None:
        return None


DEDICATED_POLICIES: dict[tuple[str, str], CollectionPolicy] = {
    ("hk", "news"): HKNewsPolicy(),
    ("a-shares", "valuation"): ValuationPolicy("a-shares"),
    ("hk", "valuation"): ValuationPolicy("hk"),
    ("us", "valuation"): ValuationPolicy("us"),
    ("a-shares", "industry"): IndustryPolicy("a-shares"),
    ("hk", "industry"): IndustryPolicy("hk"),
}


def dedicated_policy_for(market: str, kind: str) -> CollectionPolicy | None:
    return DEDICATED_POLICIES.get((market, kind))
