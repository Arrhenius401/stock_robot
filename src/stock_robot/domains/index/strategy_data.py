"""策略指数公开数据采集：有限并发、请求超时及一天缓存。"""
import hashlib
import json
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import date, datetime, timedelta
from io import BytesIO
from itertools import pairwise
from pathlib import Path
from typing import Any

import pandas as pd

from stock_robot.core.paths import runtime_path
from stock_robot.data.cache.manager import CacheEntry, CacheManager
from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.collection_state import make_record
from stock_robot.data.freshness import crossed_close, price_issue
from stock_robot.data.processing.industry_classifier import IndustryClassifier
from stock_robot.data.schemas import (
    AnalysisTarget,
    AnnualFinancialSnapshot,
    ConstituentSnapshot,
    DataCollectionRecord,
    IndexPriceData,
    StrategySnapshot,
)
from stock_robot.data.storage.index_mapping import IndexMapping
from stock_robot.data.storage.source_files import SourceFileReceipt, ingest_source_file

logger = logging.getLogger(__name__)


class _EmptyWeights(ValueError):
    """刷新结果缺少可用成分，继续使用已保存的权重。"""


def _price_cache_valid(entry: CacheEntry, end: date, now: datetime) -> bool:
    # 明确请求的历史切片不会受今天收盘影响，盘中预采则应在收盘后重新取数。
    if entry.ttl_seconds >= 0 and time.time() - entry.created_at > entry.ttl_seconds:
        return False
    sampled = datetime.fromtimestamp(entry.created_at).astimezone()
    return end < now.date() or not crossed_close(sampled, "a-shares", now)


def finite_number(value: Any) -> float | None:
    """非有限值和缺失符号不能作为零参与指标。"""
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        text = str(value)[:10]
        if len(text) == 8 and text.isdigit():
            return datetime.strptime(text, "%Y%m%d").astimezone().date()
        return date.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def _available(row: dict) -> date | None:
    notice = _date(row.get("NOTICE_DATE"))
    update = _date(row.get("UPDATE_DATE"))
    # 若接口提供更晚修订日期，当前版本数据只能在修订后使用。
    return max(notice, update) if notice and update else notice


def _annual_rows(rows: list[dict], symbol: str, as_of: date) -> dict[int, dict]:
    found: dict[int, dict] = {}
    for row in rows:
        report = _date(row.get("REPORT_DATE"))
        available = _available(row)
        if str(row.get("SECURITY_CODE", "")).zfill(6) != symbol or not report or not available:
            continue
        if (report.month, report.day) != (12, 31) or available > as_of or report >= as_of:
            continue
        if report.year < as_of.year - 4:
            continue
        current = found.get(report.year)
        if current is None or available >= (_available(current) or date.min):
            found[report.year] = row
    return found


def merge_annual_financials(symbol: str, as_of: date, cashflows: list[dict],
                            balances: list[dict], incomes: list[dict], dividends: list[dict],
                            quotes: dict[str, dict]) -> list[AnnualFinancialSnapshot]:
    """仅合并12月31日累计年报；分红含同年度中期及末期已实施派息。"""
    cf = _annual_rows(cashflows, symbol, as_of)
    bs = _annual_rows(balances, symbol, as_of)
    inc = _annual_rows(incomes, symbol, as_of)
    dividends_by_year: dict[int, list[dict]] = {}
    seen: set[tuple] = set()
    for row in dividends:
        report = _date(row.get("REPORT_DATE"))
        available = _available(row)
        ex_date = _date(row.get("EX_DIVIDEND_DATE"))
        if str(row.get("SECURITY_CODE", "")).zfill(6) != symbol or not report or not available:
            continue
        if available > as_of or not ex_date or ex_date > as_of or report.year < as_of.year - 4:
            continue
        if row.get("ASSIGN_PROGRESS") != "实施分配":
            continue
        bonus = finite_number(row.get("PRETAX_BONUS_RMB"))
        if bonus is None or bonus < 0:
            continue
        key = (report, ex_date, bonus)
        if key in seen:
            continue
        seen.add(key)
        dividends_by_year.setdefault(report.year, []).append(row)
    quote = quotes.get(symbol, {})
    quote_date = _date(quote.get("date"))
    valid_quote = bool(quote_date and quote_date <= as_of)
    records = []
    for year in sorted(set(cf) | set(bs) | set(inc) | set(dividends_by_year))[-4:]:
        if year >= as_of.year:
            continue
        c, b, i = cf.get(year, {}), bs.get(year, {}), inc.get(year, {})
        ds = dividends_by_year.get(year, [])
        known = [_available(r) for r in [c, b, i, *ds] if r]
        available_dates = [d for d in known if d is not None]
        if not available_dates:
            continue
        # 参考企业价值采用总负债减货币资金，与有息债务估算明确区分。
        debt = finite_number(b.get("TOTAL_LIABILITIES"))
        records.append(AnnualFinancialSnapshot(
            report_date=date(year, 12, 31), available_date=max(available_dates),
            operating_cash_flow=finite_number(c.get("NETCASH_OPERATE")),
            capital_expenditure=finite_number(c.get("CONSTRUCT_LONG_ASSET")),
            net_profit=finite_number(i.get("PARENT_NETPROFIT")),
            cash=finite_number(b.get("MONETARYFUNDS")), total_debt=debt,
            dividend_per_share=sum(float(d["PRETAX_BONUS_RMB"]) / 10 for d in ds) if ds else None,
            market_cap=finite_number(quote.get("market_cap")) if valid_quote else None,
            close_price=finite_number(quote.get("close")) if valid_quote else None,
            market_cap_date=quote_date if valid_quote else None,
        ))
    return records


def parse_price_rows(symbol: str, rows: list[dict], provider: str = "csi") -> list[IndexPriceData]:
    """统一日期升序去重，百分数保持公开源口径。"""
    by_date: dict[date, IndexPriceData] = {}
    for row in rows:
        day = _date(row.get("tradeDate", row.get("日期", row.get("date"))))
        close = finite_number(row.get("close", row.get("收盘", row.get("收盘价"))))
        if day is None or close is None or close <= 0:
            continue
        def value(en: str, cn: str, cn2: str, row: dict = row, close: float = close) -> float:
            number = finite_number(row.get(en, row.get(cn, row.get(cn2))))
            return number if number is not None and number >= 0 else close
        pct = finite_number(row.get("changePct", row.get("涨跌幅", row.get("change_pct"))))
        if provider == "cni" and pct is not None:
            pct *= 100
        volume = finite_number(row.get("tradingVol", row.get("volume", row.get("成交量"))))
        turnover = finite_number(row.get("tradingValue", row.get("成交额")))
        by_date[day] = IndexPriceData(
            symbol=symbol, trade_date=day, close=close,
            open=value("open", "开盘", "开盘价"), high=value("high", "最高", "最高价"),
            low=value("low", "最低", "最低价"), volume=int(max(volume or 0, 0)),
            change_pct=pct, turnover=turnover,
        )
    result = sorted(by_date.values(), key=lambda p: p.trade_date)
    for previous, current in pairwise(result):
        if current.change_pct is None:
            current.change_pct = (current.close / previous.close - 1) * 100
    return result


class StrategyDataProvider:
    """公开数据边界；HTTP均有超时，错误也短期缓存，避免持续打满上游。"""
    def __init__(self, cache_path: Path | None = None, timeout: float = 12, max_workers: int = 4):
        if cache_path is None:
            from stock_robot.core.config import Config
            cache_path = runtime_path(Config().config_dir, "strategy_cache.db")
        self._cache = CacheManager(cache_path)
        self.timeout = timeout
        self.max_workers = min(max(max_workers, 1), 4)
        self.refresh_cache = False
        self.refresh_notes: list[str] = []
        self.price_records: dict[str, DataCollectionRecord] = {}

    def _get_json(self, url: str, params: dict | None = None) -> dict:
        response = collection_get(url, params=params, timeout=self.timeout)
        response.raise_for_status()
        return response.json()

    def _read_cached(self, kind: str, key: str) -> Any:
        if kind == "csi_history_status":
            # 中证历史本身也有缓存，外层换源后不能从内层再取回收盘前的产物。
            entry = self._cache.get_entry(kind, key, "v2")
            end = date.fromisoformat(key.rsplit(":", 1)[-1])
            if entry and _price_cache_valid(entry, end, datetime.now().astimezone()):
                return json.loads(entry.value)
            return None
        raw = self._cache.get(kind, key, "v2")
        return json.loads(raw) if raw is not None else None

    def _read_refresh_cached(self, kind: str, key: str) -> Any:
        raw = self._cache.get_stale(kind, key, "v2") if self.refresh_cache else None
        return json.loads(raw) if raw is not None else self._read_cached(kind, key)

    def _write_cached(self, kind: str, key: str, value: Any, ttl: int = 86400) -> None:
        self._cache.put(kind, key, "v2", json.dumps(value, ensure_ascii=False, default=str), ttl)

    def _official_prices(self, symbol: str, provider: str, end: date) -> list[IndexPriceData]:
        start = end - timedelta(days=400)
        if provider == "cni":
            data = self._get_json("https://hq.cnindex.com.cn/market/market/getIndexDailyDataWithDataFormat", {
                "indexCode": symbol, "startDate": start.isoformat(), "endDate": end.isoformat(), "frequency": "day",
            }).get("data", {})
            rows = []
            for values in data.get("data", []):
                rows.append({"date": values[0], "high": values[2], "open": values[3], "low": values[4], "close": values[5],
                             "changePct": finite_number(str(values[7]).replace("%", "")), "volume": values[9]})
            # 国证原始HTTP百分号已是百分数，区别于AkShare返回的小数。
            return parse_price_rows(symbol, rows, provider="csi")
        rows = self.fetch_official_history(symbol, end)
        return parse_price_rows(symbol, [row for row in rows if (_date(row.get("tradeDate")) or date.min) >= start])

    def fetch_official_history(self, symbol: str, end: date) -> list[dict]:
        """CSI 同时提供行情与滚动 PE，统一缓存后供各消费方切片。"""
        from stock_robot.domains.index.official_history import OfficialHistoryStore
        return OfficialHistoryStore(self).fetch(symbol, end)

    def _fallback_prices(self, symbol: str, provider: str, end: date) -> list[IndexPriceData]:
        # 独立的东财行情源；失败不会阻止官方源，日期范围一致。
        secid = f"0.{symbol}" if provider == "cni" else f"{'1' if symbol == '000015' else '2'}.{symbol}"
        return self._eastmoney_prices(symbol, secid, end, adjust="0")

    def _eastmoney_prices(self, symbol: str, secid: str, end: date, adjust: str) -> list[IndexPriceData]:
        data = self._get_json("https://push2his.eastmoney.com/api/qt/stock/kline/get", {
            "secid": secid, "klt": "101", "fqt": adjust, "beg": (end-timedelta(days=400)).strftime("%Y%m%d"),
            "end": end.strftime("%Y%m%d"), "fields1": "f1,f2,f3,f4,f5,f6", "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        }).get("data") or {}
        rows = []
        for line in data.get("klines", []):
            v = line.split(",")
            if len(v) >= 9:
                rows.append({"date": v[0], "open": v[1], "close": v[2], "high": v[3], "low": v[4], "volume": v[5], "changePct": v[8]})
        return parse_price_rows(symbol, rows)

    def fetch_prices(self, symbol: str, provider: str = "csi", end: date | None = None) -> list[IndexPriceData]:
        # 以指数来源、代码和截止日定位行情缓存，复用失败时才尝试其他数据源。
        end = end or datetime.now().astimezone().date()
        key = f"{provider}:{symbol}:{end}"
        entry = self._cache.get_entry("strategy_price", key, "v2")
        # 截止日键用于同日复用。跨日只读取同一编制方和标的的上次成功产物，
        # 不让回放请求看见之后采集的交易日，也不回写为今天的成功状态。
        group = f"{provider}:{symbol}"
        last = self._cache.get_entry("strategy_price", group, "last-success")
        last_end = _date(last.metadata) if last else None
        same_day = entry is not None
        if not entry and last and last_end and last_end < end:
            entry = last
        cached = [IndexPriceData.model_validate(v) for v in json.loads(entry.value)] if entry else []
        if any(row.symbol != symbol or row.trade_date > end for row in cached):
            entry, cached = None, []
        now = datetime.now().astimezone()
        # 以请求截止日评估历史回放，不能用今天否定明确指定的历史区间。
        clock = now if end == now.date() else datetime.combine(end, datetime.max.time(), tzinfo=now.tzinfo)

        def restore(failure: str = "") -> list[IndexPriceData]:
            assert entry is not None
            raw = self._cache.get_stale("strategy_price_source", key if same_day else f"{group}:{last_end}", "v2")
            source = json.loads(raw) if raw else "既有缓存，原始行情来源未记录"
            for row in cached:
                row._data_source = source
            self.price_records[symbol] = make_record(
                source, "partial" if failure else "complete",
                collected_at=datetime.fromtimestamp(entry.created_at).astimezone(),
                cache_status="stale" if failure else "cache",
                error_kind="fetch_failed" if failure else "", error_message=failure)
            return cached

        if (same_day and entry and not self.refresh_cache and _price_cache_valid(entry, end, now)
                and not (cached and price_issue(max(row.trade_date for row in cached), "a-shares", clock))):
            return restore() if cached else []
        notes_before = len(self.refresh_notes)
        delayed: list[IndexPriceData] = []
        for number, source in enumerate((self._official_prices, self._fallback_prices)):
            try:
                prices = source(symbol, provider, end)
                if prices and all(row.symbol == symbol and row.trade_date <= end for row in prices):
                    source_label = f"{provider}官方指数历史" if number == 0 else "东方财富指数历史（官方源回退）"
                    for price in prices:
                        price._data_source = source_label
                    # 中证历史内部也可能从旧产物恢复，不能二次写为本次成功。
                    latest = max(row.trade_date for row in prices)
                    if ((number == 0 and len(self.refresh_notes) > notes_before)
                            or price_issue(latest, "a-shares", clock)
                            or (cached and (latest < max(row.trade_date for row in cached)
                                           or len(prices) < min(60, len(cached))))):
                        if not delayed or latest > max(row.trade_date for row in delayed):
                            delayed = prices
                        continue
                    self._write_cached("strategy_price_source", key, source_label)
                    payload = [v.model_dump(mode="json") for v in prices]
                    self._write_cached("strategy_price", key, payload)
                    if last_end is None or last_end <= end:
                        self._cache.put("strategy_price", group, "last-success",
                                        json.dumps(payload), ttl_seconds=-1, metadata=end.isoformat())
                    self.price_records[symbol] = make_record(source_label, "complete", collected_at=now)
                    return prices
            except Exception as exc:  # noqa: BLE001 — 独立网络源失败逐个降级
                logger.warning("策略价格源 %s 失败 %s: %s", source.__name__, symbol, exc)
        if cached or delayed:
            note = f"{symbol} 策略行情刷新失败或来源数据不完整，仅作历史参考"
            self.refresh_notes.append(note)
            if cached:
                return restore(note)
            self.price_records[symbol] = make_record(delayed[0]._data_source, "partial",
                cache_status="stale", error_kind="incomplete", error_message=note)
            return delayed
        self._write_cached("strategy_price", key, [], ttl=300)
        return []

    def fetch_etf_prices(self, symbol: str, end: date | None = None) -> list[IndexPriceData]:
        # 按 ETF 代码和前复权口径读取行情，保留与跟踪指数序列各自的采集范围。
        now = datetime.now().astimezone()
        end = end or now.date()
        clock = now if end == now.date() else datetime.combine(end, datetime.max.time(), tzinfo=now.tzinfo)
        key = f"{symbol}:qfq:{end}"
        entry = self._cache.get_entry("strategy_etf_price", key, "v2")
        cached = [IndexPriceData.model_validate(v) for v in json.loads(entry.value)] if entry else []
        if any(row.symbol != symbol or row.trade_date > end for row in cached):
            entry, cached = None, []
        previous_end = max((row.trade_date for row in cached), default=None)
        if (entry and not self.refresh_cache and _price_cache_valid(entry, end, now)
                and not (cached and price_issue(previous_end, "a-shares", clock))):
            self.price_records["etf"] = make_record(entry.metadata or "ETF前复权行情", "complete" if cached else "failed",
                collected_at=datetime.fromtimestamp(entry.created_at).astimezone(), cache_status="cache")
            return cached
        attempts = []
        delayed: list[IndexPriceData] = []
        for label, source in (("腾讯ETF前复权行情", self._tencent_etf_prices),
                              ("东方财富ETF前复权行情（腾讯回退）", self._eastmoney_etf_prices)):
            try:
                prices = source(symbol, end)
            except Exception as exc:  # noqa: BLE001 — 独立ETF源逐个降级
                logger.warning("ETF复权行情源 %s 失败 %s: %s", label, symbol, exc)
                attempts.append(f"{label}请求失败（{type(exc).__name__}）")
                continue
            if not prices or any(row.symbol != symbol or row.trade_date > end for row in prices):
                attempts.append(f"{label}无有效日线")
                continue
            prices.sort(key=lambda row: row.trade_date)
            for row in prices:
                row._data_source = label
            latest = prices[-1].trade_date
            issue = price_issue(latest, "a-shares", clock)
            if previous_end and (latest < previous_end or len(prices) < min(60, len(cached))):
                issue = issue or "日线覆盖较上次成功快照缩短"
            if issue:
                attempts.append(f"{label}：{issue}")
                if not delayed or latest > delayed[-1].trade_date:
                    delayed = prices
                continue
            payload = [v.model_dump(mode="json") for v in prices]
            self._cache.put("strategy_etf_price", key, "v2", json.dumps(payload), ttl_seconds=86400, metadata=label)
            self.price_records["etf"] = make_record(label, "complete", collected_at=now)
            return prices

        # 失败或过期响应不续写全天成功缓存，也不覆盖原本能作历史参考的交易日。
        note = "；".join([*attempts, "ETF行情刷新失败"])
        if cached and entry:
            note += "，使用原日期缓存，仅作历史参考"
            self.refresh_notes.append(note)
            self.price_records["etf"] = make_record(entry.metadata or "ETF前复权行情", "partial",
                collected_at=datetime.fromtimestamp(entry.created_at).astimezone(), cache_status="stale",
                error_kind="fetch_failed", error_message=note)
            return cached
        self.refresh_notes.append(note)
        self.price_records["etf"] = make_record(
            delayed[0]._data_source if delayed else "ETF前复权行情", "partial" if delayed else "failed",
            cache_status="stale" if delayed else "live", collected_at=now,
            error_kind="incomplete" if delayed else "fetch_failed", error_message=note)
        self._write_cached("strategy_etf_price", key, [], ttl=300)
        return delayed

    def _eastmoney_etf_prices(self, symbol: str, end: date) -> list[IndexPriceData]:
        secid = f"{'1' if symbol.startswith('5') else '0'}.{symbol}"
        return self._eastmoney_prices(symbol, secid, end, adjust="1")

    def _tencent_etf_prices(self, symbol: str, end: date) -> list[IndexPriceData]:
        code = f"{'sh' if symbol.startswith('5') else 'sz'}{symbol}"
        start = end - timedelta(days=400)
        data = self._get_json("https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get", {
            "param": f"{code},day,{start.isoformat()},{end.isoformat()},640,qfq",
        }).get("data", {}).get(code, {})
        raw = data.get("qfqday")
        if not raw:
            raise ValueError("腾讯ETF前复权序列不可用；不能使用未复权day替代")
        rows = [{"date": v[0], "open": v[1], "close": v[2], "high": v[3], "low": v[4], "volume": v[5]} for v in raw if len(v) >= 6]
        return [p for p in parse_price_rows(symbol, rows) if start <= p.trade_date <= end]

    def _members(self, symbol: str, provider: str) -> tuple[list[ConstituentSnapshot], date]:
        # 按指数供应商获取成分，缓存内继续保留所属来源及观察时点。
        key = f"{provider}:{symbol}"
        cached = self._read_refresh_cached("strategy_members", key)
        if cached is not None and not self.refresh_cache:
            return [ConstituentSnapshot.model_validate(v) for v in cached["members"]], date.fromisoformat(cached["as_of"])
        fetched = time.time()
        if provider == "cni":
            url = "https://www.cnindex.com.cn/sample-detail/download-history"
            response = collection_get(url, params={"indexcode": symbol}, timeout=self.timeout)
            columns = ["日期", "symbol", "name", "industry", "market_cap", "weight"]
        else:
            url = f"https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/closeweight/{symbol}closeweight.xls"
            response = collection_get(url, timeout=self.timeout)
            columns = ["日期", "index", "index_name", "index_en", "symbol", "name", "name_en", "exchange", "exchange_en", "weight"]
        response.raise_for_status()

        def parse(raw: bytes, _: SourceFileReceipt) -> tuple[list[ConstituentSnapshot], date]:
            members, as_of = self._parse_members(raw, columns, provider)
            if not members and self.refresh_cache and cached and cached.get("members"):
                raise _EmptyWeights("成分权重刷新为空")
            return members, as_of

        def publish(parsed: tuple[list[ConstituentSnapshot], date], receipt: SourceFileReceipt) -> SourceFileReceipt:
            members, as_of = parsed
            saved = {"members": [v.model_dump(mode="json") for v in members], "as_of": as_of.isoformat(),
                     "source_url": url, "sha256": receipt.sha256, "parser_version": 1, "observations": len(members)}
            self._cache.publish_source_snapshot("strategy_members", key, "v2", json.dumps(saved), fetched, 86400)
            return receipt

        try:
            return ingest_source_file(response.content, parse=parse, publish=publish)
        except _EmptyWeights:
            assert cached is not None
            self.refresh_notes.append("成分权重刷新为空，使用原日期缓存")
            return [ConstituentSnapshot.model_validate(v) for v in cached["members"]], date.fromisoformat(cached["as_of"])

    @staticmethod
    def _parse_members(raw: bytes, columns: list[str], provider: str) -> tuple[list[ConstituentSnapshot], date]:
        # 校验成分工作表的字段布局，再解析权重日期与行业分类，防止错列影响权重。
        df: Any = pd.read_excel(BytesIO(raw))
        if len(df.columns) != len(columns):
            raise ValueError("官方权重文件列结构变化")
        df.columns = columns
        classifier = IndustryClassifier()
        dates = [_date(v) for v in df["日期"]]
        known_dates = [v for v in dates if v is not None]
        if not known_dates:
            raise ValueError("官方权重缺少有效日期")
        as_of = max(known_dates)
        by_symbol = {}
        for row in df.to_dict("records"):
            if _date(row["日期"]) != as_of:
                continue
            weight = finite_number(row["weight"])
            code = str(row["symbol"]).split(".")[0].zfill(6)
            if weight is None or weight < 0 or weight > 100 or len(code) != 6 or not code.isdigit():
                continue
            classification = classifier.lookup(code)
            raw_industry = row.get("industry")
            industry = (str(raw_industry).strip() if pd.notna(raw_industry) else "") if provider == "cni" else classification.sw_level1 if classification.is_verified else ""
            by_symbol[code] = ConstituentSnapshot(symbol=code, name=str(row["name"]), weight=weight, industry=industry or None)
        return list(by_symbol.values()), as_of

    def _cached_report(self, report: str, symbols: list[str], as_of: date) -> tuple[list[dict], list[str]]:
        # 按财报类型、成分范围和截点定位缓存，避免把另一批标的的记录混进当前分析。
        digest = hashlib.sha256(",".join(sorted(symbols)).encode()).hexdigest()[:20]
        key = f"{report}:{digest}:{as_of}"
        cached = self._read_refresh_cached("strategy_financial", key)
        if cached is not None and not self.refresh_cache:
            return cached["rows"], cached["errors"]
        rows: list[dict] = []
        errors: list[str] = []
        codes = ",".join(f'"{s}"' for s in symbols)
        params = {"reportName": report, "columns": "ALL", "filter": f'(SECURITY_CODE in ({codes}))(REPORT_DATE>=\'{as_of.year - 4}-01-01\')',
                  "pageSize": "500", "pageNumber": "1", "sortColumns": "REPORT_DATE", "sortTypes": "-1"}
        try:
            for page in range(1, 21):
                params["pageNumber"] = str(page)
                response = self._get_json("https://datacenter-web.eastmoney.com/api/data/v1/get", params)
                result = response.get("result") or {}
                if not response.get("success", bool(result)):
                    raise ValueError(str(response.get("message", "公开财务接口失败")))
                rows.extend(result.get("data") or [])
                if page >= int(result.get("pages", 1)):
                    break
            else:
                errors.append("年度财务分页超出上限，样本可能不完整")
        except Exception as exc:  # noqa: BLE001 — 财务网络边界保留缺失原因
            logger.warning("公开财务采集失败 %s: %s", report, exc)
            labels = {"RPT_DMSK_FN_CASHFLOW": "年度现金流", "RPT_F10_FINANCE_GBALANCE": "年度资产负债", "RPT_DMSK_FN_INCOME": "年度利润", "RPT_SHAREBONUS_DET": "已实施分红"}
            errors.append(f"{labels.get(report, '公开财务')}数据不可用（{type(exc).__name__}），请稍后重试")
        if errors and cached and cached.get("rows"):
            return cached["rows"], [*errors, "年度财务刷新失败，使用原日期缓存"]
        self._write_cached("strategy_financial", key, {"rows": rows, "errors": errors}, ttl=86400 if rows else 300)
        return rows, errors

    def _tencent_quotes(self, symbols: list[str], as_of: date) -> dict[str, dict]:
        """腾讯公开行情：股价元，总市值亿元；二者同一时间戳。"""
        codes = ",".join(f"{'sh' if s.startswith('6') else 'bj' if s.startswith(('4', '8', '9')) else 'sz'}{s}" for s in symbols)
        response = collection_get(f"https://qt.gtimg.cn/q={codes}", timeout=self.timeout)
        response.raise_for_status()
        quotes = {}
        for line in response.text.split(";"):
            if '="' not in line:
                continue
            parts = line.split('="', 1)[1].rstrip('"').split("~")
            if len(parts) <= 45:
                continue
            sampled = _date(parts[30][:8])
            price, cap = finite_number(parts[3]), finite_number(parts[45])
            if sampled and sampled <= as_of and (as_of - sampled).days <= 14 and price is not None and price > 0 and cap is not None and cap > 0:
                quotes[parts[2]] = {"close": price, "market_cap": cap * 1e8, "date": sampled.isoformat()}
        return quotes

    def _eastmoney_quotes(self, symbols: list[str], as_of: date) -> dict[str, dict]:
        secids = ",".join(f"{'1' if s.startswith('6') else '0'}.{s}" for s in symbols)
        data = self._get_json("https://push2.eastmoney.com/api/qt/ulist.np/get", {"secids": secids, "fields": "f12,f2,f20,f124", "fltt": "2"}).get("data") or {}
        quotes = {}
        for row in data.get("diff", []):
            timestamp = finite_number(row.get("f124"))
            sampled = datetime.fromtimestamp(timestamp).astimezone().date() if timestamp else None
            if sampled and sampled <= as_of and (as_of - sampled).days <= 14:
                quotes[str(row["f12"])] = {"close": finite_number(row.get("f2")), "market_cap": finite_number(row.get("f20")), "date": sampled.isoformat()}
        return quotes

    def _quotes(self, symbols: list[str], as_of: date) -> tuple[dict[str, dict], list[str]]:
        # 给同一批成分取同一观察日的行情，并分别记录缺失或失败的标的。
        key = hashlib.sha256((str(as_of)+",".join(sorted(symbols))).encode()).hexdigest()[:24]
        cached = self._read_refresh_cached("strategy_quotes", key)
        if cached is not None and not self.refresh_cache:
            return cached["quotes"], cached["errors"]
        quotes: dict[str, dict] = {}
        errors: list[str] = []
        for offset in range(0, len(symbols), 50):
            chunk = symbols[offset:offset + 50]
            failures = []
            for source in (self._tencent_quotes, self._eastmoney_quotes):
                try:
                    found = source([s for s in chunk if s not in quotes], as_of)
                    quotes.update(found)
                    if all(s in quotes for s in chunk):
                        break
                except Exception as exc:  # noqa: BLE001 — 独立同日报价源逐个降级
                    logger.warning("同日报价源 %s 失败: %s", source.__name__, exc)
                    failures.append(f"{source.__name__}: {type(exc).__name__}")
            missing = [s for s in chunk if s not in quotes]
            if missing:
                errors.append(f"{len(missing)}只成分股同日市值/价格缺失；{'、'.join(failures)}")
        if errors and cached and cached.get("quotes"):
            return cached["quotes"], [*errors, "成分报价刷新失败，使用原日期缓存"]
        self._write_cached("strategy_quotes", key, {"quotes": quotes, "errors": errors}, ttl=86400 if quotes else 300)
        return quotes, errors

    def collect(self, target: AnalysisTarget) -> StrategySnapshot:
        # 先确认策略指数成分及权重日期，再按成分范围收集策略计算依赖的数据。
        entry = IndexMapping().lookup(target.symbol)
        provider = entry.provider if entry and entry.provider else "csi"
        kind = entry.strategy_kind if entry else ""
        errors: list[str] = []
        today = datetime.now().astimezone().date()
        try:
            members, weight_as_of = self._members(target.symbol, provider)
            as_of = today
        except Exception as exc:  # noqa: BLE001 — 官方成分边界失败仍返回可审计快照
            logger.warning("策略成分权重失败 %s: %s", target.symbol, exc)
            old = self._read_refresh_cached("strategy_members", f"{provider}:{target.symbol}")
            if self.refresh_cache and old and old.get("members"):
                members = [ConstituentSnapshot.model_validate(v) for v in old["members"]]
                weight_as_of = date.fromisoformat(old["as_of"])
                as_of = today
                errors.append("成分权重刷新失败，使用原日期缓存")
            else:
                return StrategySnapshot(source=provider, as_of=today, strategy_kind=kind or "", errors=["官方成分权重暂不可用，请稍后重试"])
        if not members:
            return StrategySnapshot(source=provider, as_of=as_of, strategy_kind=kind or "", errors=["官方成分权重为空"])
        if (today - weight_as_of).days > 7:
            errors.append(f"官方权重较旧：{weight_as_of}，使用最新公开权重而非当日成分")
        symbols = [m.symbol for m in members]
        reports = ["RPT_DMSK_FN_CASHFLOW", "RPT_F10_FINANCE_GBALANCE", "RPT_DMSK_FN_INCOME", "RPT_SHAREBONUS_DET"]
        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            futures = [pool.submit(copy_context().run, self._cached_report, report, symbols, as_of) for report in reports]
            datasets = []
            for future in futures:
                rows, failures = future.result()
                datasets.append(rows)
                errors.extend(failures)
        quotes, failures = self._quotes(symbols, as_of)
        errors.extend(failures)
        for member in members:
            member.annual_financials = merge_annual_financials(member.symbol, as_of, datasets[0], datasets[1], datasets[2], datasets[3], quotes)
        return StrategySnapshot(source=f"{provider}官方成分权重；东方财富公开年度财务及实施分红", as_of=as_of,
                                weight_as_of=weight_as_of, members=members, coverage={"member_weight_pct": sum(m.weight for m in members)},
                                errors=errors, strategy_kind=kind or "")
