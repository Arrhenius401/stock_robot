"""IndexDataCollector — 按 index_style 编排指数数据采集，只拉取原始数据"""
import logging
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, wait
from datetime import datetime
from pathlib import Path
from typing import Any

from stock_robot.core.numbers import is_positive_finite
from stock_robot.core.paths import runtime_path
from stock_robot.core.pipeline import ProgressCallback
from stock_robot.core.registry import Registry
from stock_robot.core.retry import start_network_request
from stock_robot.data.base import CollectionResult
from stock_robot.data.collection_policies import index_policy_for
from stock_robot.data.collection_runtime import (
    CollectionRuntime,
    current_runtime,
    request_deadline,
)
from stock_robot.data.collection_state import make_record
from stock_robot.data.freshness import price_issue
from stock_robot.data.processing.global_index import (
    GLOBAL_INDEX_MARKETS,
    GLOBAL_STUDY_SYMBOLS,
    market_now,
)
from stock_robot.data.providers.akshare import AkShareAdapter
from stock_robot.data.providers.nasdaq_index import latest_nasdaq_close
from stock_robot.data.schemas import (
    AnalysisTarget,
    CapitalFlowData,
    IndexAnalysisContext,
    IndexClosePriceData,
    MacroContext,
)
from stock_robot.data.storage.index_mapping import IndexMapping
from stock_robot.domains.index.profile import profile_for

logger = logging.getLogger(__name__)

_HK_PRICE_CODES = {"HSI": "00001.00", "HSCEI": "00014.00", "HSTECH": "02083.00"}
_STEP_FIELDS = {
    "index_price": "price_data", "index_valuation": "valuation_data", "index_macro": "macro",
    "index_capital_flow": "capital_flow", "index_sentiment": "news_items", "benchmark": "benchmark_prices",
}
_Step = tuple[str, str, Callable[[IndexAnalysisContext], None]]


def _record_step_failure(ctx: IndexAnalysisContext, kind: str, error_kind: str, message: str) -> None:
    """估值已有快照时保留其来源和日期，后续历史故障仅降低完整性。"""
    previous = ctx.collection_records.get(kind)
    available = kind == "index_valuation" and ctx.valuation_data is not None
    ctx.collection_records[kind] = make_record(
        previous.source if available and previous else "指数采集",
        "partial" if available else "failed", diagnostic=previous if available else None,
        collected_at=previous.collected_at if available and previous else None,
        cache_status=previous.cache_status if available and previous else "live",
        error_kind=error_kind,
        error_message=f"{message}，保留已取得的估值快照" if available else message,
    )

INDEX_COLLECT_LABELS = {
    "index_price": "采集行情数据",
    "index_valuation": "采集估值数据",
    "index_capital_flow": "采集资金流向数据",
    "index_macro": "采集宏观数据",
    "index_sentiment": "采集舆情数据",
}


def collect_etf_prices(ctx: IndexAnalysisContext, provider: Any) -> None:
    """采集输入 ETF 的独立前复权行情，失败不阻断指数分析。"""
    symbol = str((ctx.requested_instrument or {}).get("symbol", ""))
    if not symbol:
        return
    try:
        ctx.etf_prices = provider.fetch_etf_prices(symbol)
    except Exception as exc:  # noqa: BLE001 — 独立数据源隔离
        logger.warning("ETF %s 独立前复权行情采集失败: %s", symbol, exc)
    if not ctx.etf_prices:
        ctx.risk_flags.append("ETF自身前复权行情不可用；指数价格表现不能替代ETF表现")


class IndexDataCollector:
    """按 index_style 编排采集策略，只拉取原始数据，不做衍生计算"""

    def __init__(self, registry: Registry | None = None, *, isolate_requests: bool = True,
                 cache_requests: bool | None = None, stage_budget: float | None = None):
        self.isolate_requests = isolate_requests
        self.cache_requests = isolate_requests if cache_requests is None else cache_requests
        self.stage_budget = stage_budget
        self.checkpoint_path: Path | None = None
        self._adapter = AkShareAdapter()
        if registry is not None:
            self._registry = registry
        else:
            self._registry = Registry()
            self._registry.register_data_source(self._adapter)

    def _fetch_result(self, symbol: str, *, data_type: str, refresh: bool = False, **kwargs) -> CollectionResult:
        if not self.cache_requests:
            if refresh and data_type == "index_valuation" and isinstance(self._adapter, AkShareAdapter):
                kwargs["refresh"] = True
            return self._adapter.fetch_result(symbol, data_type=data_type, **kwargs)
        from stock_robot.core.config import Config
        from stock_robot.domains.index.request_cache import IndexRequestCache
        return IndexRequestCache(runtime_path(Config().config_dir, "index_collection_cache.db")).fetch_cached(self._adapter, symbol, data_type, refresh=refresh, **kwargs)

    def _fetch_hsi_official(self, code: str, *, refresh: bool = False):
        from stock_robot.core.config import Config
        from stock_robot.data.cache.manager import CacheManager
        from stock_robot.domains.index.hk_official import HongKongOfficialProvider
        return HongKongOfficialProvider(CacheManager(runtime_path(Config().config_dir, "index_collection_cache.db"))).history(code, refresh=refresh)

    def _fetch_hk_macro(self, *, refresh: bool = False):
        from stock_robot.core.config import Config
        from stock_robot.data.cache.manager import CacheManager
        from stock_robot.domains.index.hk_official import HongKongOfficialProvider
        return HongKongOfficialProvider(CacheManager(runtime_path(Config().config_dir, "index_collection_cache.db"))).macro(
            datetime.now().astimezone().date(), max_age_days=10, refresh=refresh)

    def _fetch_hk_pe(self, symbol: str, code: str, *, refresh: bool = False):
        from stock_robot.core.config import Config
        from stock_robot.data.cache.manager import CacheManager
        from stock_robot.domains.index.hk_daily import add_daily_valuation
        from stock_robot.domains.index.hk_pe import fetch_hsi_pe
        from stock_robot.domains.index.hk_roundup import add_monthly_valuation
        cache = CacheManager(runtime_path(Config().config_dir, "index_collection_cache.db"))
        previous = fetch_hsi_pe(symbol, code, cache, refresh=refresh)
        monthly = add_monthly_valuation(symbol, code, cache, previous, refresh=refresh)
        return add_daily_valuation(symbol, code, cache, monthly, refresh=refresh)

    def _checkpoint(self, ctx: IndexAnalysisContext) -> None:
        if self.checkpoint_path is not None:
            temporary = self.checkpoint_path.with_suffix(".part")
            temporary.write_text(ctx.model_dump_json(), encoding="utf-8")
            temporary.replace(self.checkpoint_path)

    def _finish_stage(self, ctx: IndexAnalysisContext, kind: str, elapsed: float) -> None:
        # 只由收集结果的线程记一次，避免超时后后台请求晚到重复计数。
        self._checkpoint(ctx)
        if self.cache_requests and kind in ctx.collection_records:
            from stock_robot.core.config import Config
            from stock_robot.data.collection_health import observe

            observe(Config().config_dir, ctx.target.market, kind, ctx.collection_records[kind], elapsed)

    def collect(self, target: AnalysisTarget, on_progress: ProgressCallback = None, *, refresh_cache: bool = False) -> IndexAnalysisContext:
        # 可注入测试适配器无需跨进程，真实适配器在可终止进程内运行。
        if self.isolate_requests:
            from stock_robot.domains.index.collection_budget import collect_bounded
            ctx = collect_bounded(target, on_progress=on_progress, refresh_cache=refresh_cache,
                                  cache_requests=self.cache_requests)
            if on_progress:
                on_progress("collect", 1, 1, "指数数据采集完成")
            return ctx
        if current_runtime() is None:
            runtime = CollectionRuntime()
            try:
                with runtime.scope(refresh=refresh_cache):
                    return self.collect(target, on_progress, refresh_cache=refresh_cache)
            finally:
                runtime.close(wait=False)
        profile = profile_for(target.market, target.index_style)
        ctx = IndexAnalysisContext(target=target, requested_instrument=target.requested_instrument)
        if target.index_style == "strategy" and target.market != "hk":
            return self._collect_strategy(ctx, on_progress, refresh_cache=refresh_cache)

        def _fetch(symbol: str, *, data_type: str, **kwargs) -> CollectionResult:
            if refresh_cache:
                return self._fetch_result(symbol, data_type=data_type, refresh=True, **kwargs)
            return self._fetch_result(symbol, data_type=data_type, **kwargs)

        # 预计算采集步骤
        steps: list[_Step] = []

        def record(ctx: IndexAnalysisContext, kind: str, result: CollectionResult) -> list:
            # 按指数采集策略分类结果，在上下文记录实际来源、可用状态与诊断信息。
            policy = index_policy_for(kind)
            assert policy is not None
            state = policy.classify(target.symbol, result.rows, result.record, None, datetime.now().astimezone())
            source = result.record.source if result.record and result.record.source else ""
            if result.rows:
                row = result.rows[0]
                source = getattr(row, "_data_source", "") or source
                if kind == "index_valuation":
                    urls = [getattr(row, key, "") for key in ("pe_source_url", "pb_source_url", "pe_snapshot_source_url")]
                    source = "；".join(dict.fromkeys(url for url in urls if url)) or source
            if not source or source in {"AkShare", "来源未记录", "未记录"}:
                source = {"index_macro": "AkShare宏观PMI／银行间利率接口", "index_capital_flow": "上交所、深交所融资融券汇总（AkShare）", "index_sentiment": "；".join(dict.fromkeys(str(item.get("source") or "来源未记录") for row in result.rows for item in getattr(row, "index_items", [])))}.get(kind) or "来源未记录"
            collected_at = result.record.collected_at if result.record else None
            if collected_at is None and (result.record is None or result.record.cache_status != "stale"):
                collected_at = datetime.now().astimezone()
            ctx.collection_records[kind] = make_record(
                source, state, diagnostic=result.record,
                collected_at=collected_at,
                cache_status=result.record.cache_status if result.record else "live",
                error_kind="empty" if state == "failed" and not result.record else "")
            return result.rows

        def _fetch_price(ctx: IndexAnalysisContext) -> None:
            # 把目录的官方代码与市场规则映射到行情来源，再将选中的结果与来源记录写入上下文。
            known = _HK_PRICE_CODES.get(target.symbol)
            official_code = target.official_index_code or known
            result = CollectionResult([])
            if target.market == "hk" and official_code:
                official = self._fetch_hsi_official(official_code, refresh=True) if refresh_cache else self._fetch_hsi_official(official_code)
                rows = []
                previous_close = None
                for day, close in sorted(official.value or []):
                    change_pct = (close / previous_close - 1) * 100 if previous_close else None
                    item = IndexClosePriceData(symbol=target.symbol, trade_date=day, close=close,
                                               change_pct=change_pct)
                    previous_close = close
                    item._data_source = "恒生官方历史"
                    rows.append(item)
                provider_symbol = next((name for name, code in _HK_PRICE_CODES.items() if code == official_code), None)
                if rows:
                    from stock_robot.domains.index.hk_ohlc import fetch_hk_ohlc
                    from stock_robot.domains.index.hk_ranges import supplement_ranges

                    full = fetch_hk_ohlc(provider_symbol, rows) if provider_symbol else None
                    result = CollectionResult(full or supplement_ranges(official_code, rows), official.record, official.errors)
                else:
                    result = CollectionResult(rows, official.record, official.errors)
            price_market = GLOBAL_INDEX_MARKETS.get(target.market)
            nasdaq_index = False
            if target.market != "hk":
                entry = IndexMapping().lookup(target.symbol) if target.market == "us" else None
                scope = {"market": target.market} if target.market in GLOBAL_INDEX_MARKETS else {}
                if entry and entry.provider == "nasdaq":
                    scope.update(market="us", nasdaq_symbol=entry.price_symbol)
                    if entry.return_type == "price":
                        scope["nasdaq_dividends"] = "price"
                    nasdaq_index = True
                result = _fetch(target.symbol, data_type="index_price", index_style=target.index_style, **scope)
            elif (known in {"00001.00", "00014.00"} and official_code == known
                  and (not result.rows or (result.record and result.record.cache_status == "stale")
                       or price_issue(max(row.trade_date for row in result.rows), "hk", market_now()))):
                fallback = _fetch(target.symbol, data_type="index_price", index_style="overseas")
                if fallback.rows and (not result.rows or (
                    max(row.trade_date for row in fallback.rows) >= max(row.trade_date for row in result.rows)
                    and not (fallback.record and fallback.record.cache_status == "stale")
                )):
                    result = fallback
            price_result = record(ctx, "index_price", result)
            if price_result:
                ctx.price_data = price_result
                now = market_now()
                latest = max(row.trade_date for row in price_result)
                previous = ctx.collection_records["index_price"]
                issue = price_issue(latest, target.market, now)
                if issue:
                    ctx.collection_records["index_price"] = previous.model_copy(update={
                        "result_state": "partial", "cache_state": "degraded",
                        "error_kind": "stale_price",
                        "error_message": "；".join(dict.fromkeys(filter(None, (previous.error_message, issue)))),
                    })
                    return
                cutoff = None
                if nasdaq_index:
                    cutoff = latest_nasdaq_close(now)
                elif price_market is not None:
                    cutoff = price_market.latest_possible_close(now)
                if cutoff is not None:
                    previous = ctx.collection_records["index_price"]
                    if previous.cache_status != "stale" and max(row.trade_date for row in price_result) < cutoff:
                        note = "行情早于最近的常规工作日收盘，可能因当地休市或数据源延迟"
                        ctx.collection_records["index_price"] = previous.model_copy(update={
                            "result_state": "partial", "cache_state": "degraded",
                            "error_message": "；".join(filter(None, (previous.error_message, note))),
                        })

        def _fetch_valuation(ctx: IndexAnalysisContext) -> None:
            # 按市场与指数风格选取估值来源，保留已有的可用估值作为采集缺口的参考。
            if target.market == "hk":
                code = target.official_index_code or _HK_PRICE_CODES.get(target.symbol, "")
                result = self._fetch_hk_pe(target.symbol, code, refresh=True) if refresh_cache else self._fetch_hk_pe(target.symbol, code)
                ctx.collection_records["index_valuation"] = result.record
                ctx.valuation_data = result.value
                return
            from stock_robot.domains.index.valuation_data import CURRENT_NAMES

            if target.market == "a-shares" and target.symbol in CURRENT_NAMES:
                try:
                    snapshot = _fetch(target.symbol, data_type="index_valuation", current_only=True)
                    if snapshot.rows:
                        record(ctx, "index_valuation", snapshot)
                        ctx.valuation_data = snapshot.rows[0]
                except Exception as exc:  # noqa: BLE001 — 快照失败不阻断历史估值来源
                    logger.warning("指数 %s 当前估值快照失败: %s", target.symbol, exc)
            result = _fetch(
                target.symbol, data_type="index_valuation",
                **({"study_evidence": True} if target.symbol in (GLOBAL_STUDY_SYMBOLS - {"000300"}) | {"NDX", "SOX", "DJI"} else {}),
            )
            if (not result.rows or (result.record and result.record.cache_status == "stale")) and ctx.valuation_data is not None:
                diagnostic = result.record
                _record_step_failure(ctx, "index_valuation",
                                     diagnostic.error_kind if diagnostic and diagnostic.error_kind else "empty",
                                     "历史估值未完成")
            else:
                val_result = record(ctx, "index_valuation", result)
                if val_result:
                    ctx.valuation_data = val_result[0]

        def _fetch_capital_flow(ctx: IndexAnalysisContext) -> None:
            anchor = max((row.trade_date for row in ctx.price_data), default=None)
            if anchor is None or price_issue(anchor, target.market, market_now()):
                record(ctx, "index_capital_flow", CollectionResult([], make_record(
                    "沪深融资余额", "failed", error_kind="empty", error_message="没有可用行情日，未采集融资余额")))
                return
            cf_result = record(ctx, "index_capital_flow", _fetch(
                target.symbol, data_type="index_capital_flow",
                index_style=target.index_style, as_of=anchor,
            ))
            if cf_result:
                ctx.capital_flow = cf_result[0]

        def _fetch_macro(ctx: IndexAnalysisContext) -> None:
            scope = {"study_evidence": True} if target.symbol in GLOBAL_STUDY_SYMBOLS else {}
            macro_result = record(ctx, "index_macro", _fetch(
                target.symbol, data_type="index_macro",
                index_style=target.index_style, market=target.market, **scope,
            ))
            if macro_result:
                ctx.macro = macro_result[0]

        def _fetch_sentiment(ctx: IndexAnalysisContext) -> None:
            scope = {"market": target.market, "name": target.name} if profile.news_kind == "market_search" else {}
            sentiment_result = record(ctx, "index_sentiment", _fetch(
                target.symbol, data_type="index_sentiment", **scope,
            ))
            if sentiment_result and len(sentiment_result) > 0:
                news = sentiment_result[0]
                ctx.news_items = news.index_items or [
                    {"title": title, "source": "市场新闻", "published_at": None, "url": ""}
                    for title in news.headlines[:10]
                ]

        steps.append(("index_price", INDEX_COLLECT_LABELS["index_price"], _fetch_price))
        steps.append(("index_valuation", INDEX_COLLECT_LABELS["index_valuation"], _fetch_valuation))


        # 按类别采集资金流向
        if profile.capital_kind == "margin_background":
            steps.append(("index_capital_flow", INDEX_COLLECT_LABELS["index_capital_flow"], _fetch_capital_flow))

        if target.market == "hk":
            def _fetch_hk_capital(ctx: IndexAnalysisContext) -> None:
                from stock_robot.domains.index.hk_southbound import fetch_southbound
                result = fetch_southbound(datetime.now().astimezone().date(), max_age_days=10)
                ctx.collection_records["index_capital_flow"] = result.record
                if result.value is not None:
                    ctx.capital_flow = CapitalFlowData(symbol=target.symbol, date=result.value["date"],
                        southbound_sh_yi=result.value["sh"], southbound_sz_yi=result.value["sz"],
                        notes=["港股通市场背景，单位亿元，不代表指数资金流"])
            steps.append(("index_capital_flow", INDEX_COLLECT_LABELS["index_capital_flow"], _fetch_hk_capital))

        if target.market == "hk":
            def _fetch_hk_context(ctx: IndexAnalysisContext) -> None:
                result = self._fetch_hk_macro(refresh=True) if refresh_cache else self._fetch_hk_macro()
                ctx.collection_records["index_macro"] = result.record
                if result.value is not None:
                    value = result.value
                    day = value["date"]
                    ctx.macro = MacroContext(
                        symbol=target.symbol, fetch_date=day, hibor_1m=value["hibor_1m"],
                        hk_base_rate=value["base_rate"], hk_closing_balance_million=value["closing_balance_hkd_million"],
                        indicator_dates={key: day.isoformat() for key in ("hibor_1m", "hk_base_rate", "hk_closing_balance_million")},
                        notes=["香港金融管理局，数据超过10个自然日则标为过期；总结余单位为百万港元"],
                    )
            steps.append(("index_macro", INDEX_COLLECT_LABELS["index_macro"], _fetch_hk_context))

        # 按类别采集宏观数据
        if profile.macro_kind in {"cn", "us", "study"}:
            steps.append(("index_macro", INDEX_COLLECT_LABELS["index_macro"], _fetch_macro))
        elif target.market != "hk" and target.index_style == "sector":
            ctx.macro = MacroContext(symbol=target.symbol, fetch_date=datetime.now().astimezone().date())

        if target.market != "hk" and target.index_style == "sector":
            def _fetch_benchmark(ctx: IndexAnalysisContext) -> None:
                result = _fetch("000300", data_type="index_price", index_style="broad")
                ctx.benchmark_prices = result.rows
                source = getattr(result.rows[0], "_data_source", "") if result.rows else ""
                ctx.collection_records["benchmark"] = result.record or make_record(
                    source or "沪深300", "complete" if result.rows else "failed")
            steps.append(("benchmark", "采集同日比较基准", _fetch_benchmark))

        # 舆情（国内市场背景，不冒充海外指数专属新闻）
        if profile.news_kind != "none":
            steps.append(("index_sentiment", INDEX_COLLECT_LABELS["index_sentiment"], _fetch_sentiment))

        self._collect_steps(ctx, steps, profile.capital_kind == "margin_background", on_progress)

        if target.market != "hk" and target.index_style != "strategy" and ctx.requested_instrument:
            from stock_robot.domains.index.strategy_data import StrategyDataProvider

            provider = StrategyDataProvider()
            provider.refresh_cache = refresh_cache
            started = time.monotonic()
            collect_etf_prices(ctx, provider)
            ctx.risk_flags.extend(provider.refresh_notes)
            ctx.collection_records["etf"] = provider.price_records.get("etf") or make_record(
                "ETF前复权行情", "complete" if ctx.etf_prices else "failed",
                collected_at=datetime.now().astimezone() if ctx.etf_prices else None)
            self._finish_stage(ctx, "etf", time.monotonic() - started)
        return ctx

    def _collect_steps(self, ctx: IndexAnalysisContext, steps: list[_Step], margin_depends_on_price: bool,
                       on_progress: ProgressCallback) -> None:
        # 组织指数采集阶段与预算。在有时限的路径上记录各阶段完成情况，供超时后的部分结果展示。
        def run(step: _Step, stage_ctx: IndexAnalysisContext) -> None:
            kind, label, fetch = step
            try:
                fetch(stage_ctx)
            except Exception as exc:  # noqa: BLE001 — 单项采集失败不影响其余维度
                logger.warning("采集 %s 失败: %s", label, exc)
                _record_step_failure(stage_ctx, kind, "fetch_failed", "指数采集失败")

        completed = 0

        def save(kind: str, label: str, elapsed: float) -> None:
            nonlocal completed
            completed += 1
            self._finish_stage(ctx, kind, elapsed)
            if on_progress:
                on_progress("collect", completed, len(steps), label)

        budget = self.stage_budget
        if budget is None:
            for step in steps:
                started = time.monotonic()
                run(step, ctx)
                save(step[0], step[1], time.monotonic() - started)
            return

        pending: dict[Future[float], tuple[str, str, float, IndexAnalysisContext]] = {}

        def start(step: _Step, timeout: float) -> None:
            # 超时线程只持有自身结果，子进程退出时结束残余网络请求。
            stage_ctx = ctx.model_copy(update={"collection_records": {}})
            deadline = time.monotonic() + timeout
            def worker() -> float:
                try:
                    with request_deadline(deadline):
                        run(step, stage_ctx)
                except TimeoutError:
                    return float("inf")
                return time.monotonic()

            future = start_network_request(worker, name=step[0])
            pending[future] = step[0], step[1], deadline, stage_ctx

        margin_step = None
        for step in steps:
            if margin_depends_on_price and step[0] == "index_capital_flow":
                margin_step = step
            else:
                start(step, budget)

        while pending:
            next_deadline = min(item[2] for item in pending.values())
            wait(pending, timeout=max(0, next_deadline - time.monotonic()), return_when=FIRST_COMPLETED)
            now = time.monotonic()
            for future, (kind, label, deadline, stage_ctx) in list(pending.items()):
                if not future.done() and now < deadline:
                    continue
                del pending[future]
                if not future.done() or future.result() > deadline:
                    elapsed = budget
                    logger.warning("%s %s 达到单项预算 %.1f 秒", ctx.target.symbol, label, budget)
                    if kind == "index_valuation" and stage_ctx.valuation_data is not None:
                        # 与尚未退出的线程脱离，避免其迟到结果修改已交付快照。
                        ctx.valuation_data = stage_ctx.valuation_data.model_copy(deep=True)
                        if kind in stage_ctx.collection_records:
                            ctx.collection_records[kind] = stage_ctx.collection_records[kind].model_copy(deep=True)
                    _record_step_failure(ctx, kind, "timeout", f"{label}达到单项预算")
                else:
                    elapsed = future.result() - (deadline - budget)
                    field = _STEP_FIELDS[kind]
                    setattr(ctx, field, getattr(stage_ctx, field))
                    if kind in stage_ctx.collection_records:
                        ctx.collection_records[kind] = stage_ctx.collection_records[kind]
                if kind == "index_price" and margin_step is not None:
                    start(margin_step, budget)
                save(kind, label, elapsed)


    def _collect_strategy(self, ctx: IndexAnalysisContext, on_progress: ProgressCallback, *, refresh_cache: bool = False) -> IndexAnalysisContext:
        """策略仅访问适配的真实数据源，不走旧宽基估值或资金流接口。"""
        from stock_robot.domains.index.valuation_data import StrategyValuationProvider

        provider = StrategyValuationProvider()
        provider.refresh_cache = refresh_cache
        entry = IndexMapping().lookup(ctx.target.symbol)
        price_provider = entry.provider if entry and entry.provider else "csi"
        started = time.monotonic()

        def strategy_record(kind: str, available: bool, errors: list[str] | None = None) -> None:
            if kind == "etf" and "etf" in provider.price_records:
                ctx.collection_records[kind] = provider.price_records["etf"]
                self._finish_stage(ctx, kind, time.monotonic() - started)
                return
            state = "failed" if not available else "partial" if errors else "complete"
            source = ctx.strategy_data.source if kind == "strategy_data" and ctx.strategy_data else f"{price_provider}官方指数数据"
            price_rows = ctx.price_data if kind == "index_price" else ctx.benchmark_prices if kind == "benchmark" else []
            if price_rows:
                source = getattr(price_rows[0], "_data_source", "") or "原始行情来源未记录"
                history = provider.price_records.get(price_rows[0].symbol)
                if history is not None:
                    ctx.collection_records[kind] = history
                    self._finish_stage(ctx, kind, time.monotonic() - started)
                    return
            if kind == "index_valuation" and ctx.valuation_data:
                source = "；".join(dict.fromkeys(value for value in (ctx.valuation_data.pe_source_url, ctx.valuation_data.pb_source_url, ctx.valuation_data.pe_snapshot_source_url) if value)) or "估值来源未记录"
            ctx.collection_records[kind] = make_record(
                source, state, collected_at=datetime.now().astimezone(),
                error_kind="empty" if not available else "",
                error_message="；".join(errors or []))
            self._finish_stage(ctx, kind, time.monotonic() - started)

        try:
            ctx.price_data = [*provider.fetch_prices(ctx.target.symbol, provider=price_provider)]
        except Exception:  # 行情失败仍可独立取得估值及成分专项资料
            logger.warning("策略采集 index_price 失败", exc_info=True)
            ctx.price_data = []
        strategy_record("index_price", bool(ctx.price_data))
        total = 5 if ctx.requested_instrument else 4
        if on_progress:
            on_progress("collect", 1, total, "采集策略指数价格行情")
        if not ctx.price_data:
            ctx.risk_flags.append("官方与独立回退行情源均未取得真实价格")
        started = time.monotonic()
        try:
            ctx.valuation_data = provider.fetch(ctx.target.symbol, provider=price_provider)
            valuation = ctx.valuation_data
            available = valuation is not None and any(
                is_positive_finite(value) for value in (valuation.pe_ttm, valuation.pb, valuation.pe_snapshot, valuation.dividend_yield))
            degradation = [] if valuation is None else [
                note for note in valuation.valuation_notes
                if any(marker in note for marker in ("失败", "不可用", "过期", "缺失", "未披露", "拒绝", "不足", "未提供估值"))
            ]
            strategy_record("index_valuation", available, degradation)
        except Exception as exc:  # noqa: BLE001 — 估值数据源隔离，保留专项与行情分析
            logger.warning("策略指数 %s 官方估值采集失败: %s", ctx.target.symbol, exc)
            ctx.risk_flags.append("公开官方估值采集失败，稍后可重试")
            strategy_record("index_valuation", False)
        if on_progress:
            on_progress("collect", 2, total, "采集公开官方估值")
        started = time.monotonic()
        try:
            ctx.strategy_data = provider.collect(ctx.target)
            if self.checkpoint_path is not None:
                self._checkpoint(ctx)
        except Exception:  # 专项失败不抹去独立的估值和行情
            logger.warning("策略采集 strategy_data 失败", exc_info=True)
            strategy_record("strategy_data", False)
        else:
            ctx.risk_flags.extend(ctx.strategy_data.errors)
            strategy_record("strategy_data", bool(ctx.strategy_data.members), ctx.strategy_data.errors)
        if on_progress:
            on_progress("collect", 3, total, "采集官方权重及年度专项数据")
        if not ctx.price_data:
            # 没有对齐区间时，不再为无法计算的相对表现请求基准和 ETF。
            ctx.risk_flags.extend(provider.refresh_notes)
            return ctx
        benchmark = entry.base_index if entry and entry.base_index else "000300"
        started = time.monotonic()
        try:
            ctx.benchmark_prices = provider.fetch_prices(benchmark, provider="csi")
        except Exception:  # 保留提供器异常的原有传播语义
            logger.warning("策略采集 benchmark 失败", exc_info=True)
            strategy_record("benchmark", False)
            raise
        strategy_record("benchmark", bool(ctx.benchmark_prices))
        if not ctx.benchmark_prices:
            ctx.risk_flags.append("同日基准行情不可用，不能计算超额收益")
        if on_progress:
            on_progress("collect", 4, total, "采集对比基准价格行情")
        if ctx.requested_instrument:
            started = time.monotonic()
            symbol = str(ctx.requested_instrument.get("symbol", ""))
            if symbol:
                try:
                    ctx.etf_prices = provider.fetch_etf_prices(symbol)
                except Exception:  # 保留提供器异常的原有传播语义
                    logger.warning("策略采集 ETF 失败", exc_info=True)
                    strategy_record("etf", False)
                    raise
            strategy_record("etf", bool(ctx.etf_prices))
            if not ctx.etf_prices:
                ctx.risk_flags.append("ETF自身前复权行情不可用；指数价格表现不能替代ETF表现")
            if on_progress:
                on_progress("collect", 5, total, "采集ETF独立前复权行情")
        ctx.risk_flags.extend(provider.refresh_notes)
        return ctx
