"""串行推送执行器 — 逐标的生成报告并推送，单标的失败隔离"""
import logging
import re
from typing import Literal, cast

from stock_robot.core.symbols import (
    normalize_index_symbol,
    normalize_symbol,
    resolve_name,
    validate_index_symbol,
    validate_symbol,
)
from stock_robot.data.schemas import AnalysisTarget
from stock_robot.data.storage.index_mapping import IndexMapping
from stock_robot.interfaces.push.backends import get_backend
from stock_robot.interfaces.push.models import Subscription, SubscriptionSymbol
from stock_robot.interfaces.push.summary import (
    build_index_full,
    build_index_summary,
    build_stock_full,
    build_stock_summary,
)
from stock_robot.metadata import APP_NAME
from stock_robot.report.quality import has_analysis_data, has_usable_facts
from stock_robot.report.signal import load_signal_config

logger = logging.getLogger(__name__)

OVERSEAS_PATTERN = re.compile(r"^[A-Z]{2,10}$")


class PushExecutor:
    """执行订阅推送：股票走 Pipeline，指数走 IndexPipeline，串行即推"""

    def __init__(self, core, store, config):
        self._core = core
        self._store = store
        self._config = config
        self._mapping = IndexMapping()

    def _classify(self, item: SubscriptionSymbol) -> tuple[str, str, object | None]:
        """返回 (normalized, kind, entry)；entry 为指数映射条目或 None

        kind=stock/index 为显式类型（解决 000001 指数/股票歧义），
        kind=auto 沿用自动判定：海外大写→指数、映射命中→指数、否则股票。
        """
        raw = item.symbol
        if item.kind == "stock":
            if validate_symbol(raw):
                return normalize_symbol(raw), "stock", None
            raise ValueError(f"无效的股票代码: {raw}")
        if item.kind == "index":
            if OVERSEAS_PATTERN.match(raw.strip().upper()):
                symbol = raw.strip().upper()
                return symbol, "index", self._mapping.lookup(symbol)
            if validate_index_symbol(raw):
                idx_norm = normalize_index_symbol(raw)
                entry = self._mapping.lookup(idx_norm)
                if entry is None and ":" in idx_norm:
                    raise ValueError(f"指数 {idx_norm} 不在已验证目录中，请先刷新目录")
                # 查映射表取名称/市场；未收录的 A 股指数由 _push_index 兜底
                return idx_norm, "index", entry
            raise ValueError(f"无效的指数代码: {raw}")
        if OVERSEAS_PATTERN.match(raw.strip().upper()):
            symbol = raw.strip().upper()
            return symbol, "index", self._mapping.lookup(symbol)
        idx_norm = normalize_index_symbol(raw)
        entry = self._mapping.lookup(idx_norm)
        if entry is not None:
            return idx_norm, "index", entry
        if ":" in idx_norm:
            raise ValueError(f"指数 {idx_norm} 不在已验证目录中，请先刷新目录")
        if validate_symbol(raw):
            return normalize_symbol(raw), "stock", None
        raise ValueError(f"无效的代码: {raw}")

    def run_subscription(self, sub: Subscription, run_id: int | None = None) -> dict:
        """逐标的串行推送；运行记录在首次执行前持久化。"""
        if run_id is None:
            run_id = self._store.queue_run(sub, "manual")
        run = self._store.get_run(run_id)
        if run is None:
            raise ValueError("运行记录不存在")
        sub = Subscription.model_validate(run["subscription_snapshot"])
        failures: list[str] = []
        ok = 0
        self._store.start_run(run_id)
        try:
            backend = get_backend(sub.channel, self._config)
            for item in sub.symbols:
                raw = item.symbol
                self._store.set_current(run_id, raw)
                try:
                    restricted = self._push_one(item, sub.channel, backend)
                    ok += 1
                    self._store.advance_run(run_id, success=True, restricted=raw if restricted else None)
                except Exception as exc:  # noqa: BLE001 — 单标的失败不影响整体
                    logger.error("推送 %s 失败: %s", raw, exc)
                    failure = f"{raw}: {exc}"
                    failures.append(failure)
                    self._store.advance_run(run_id, success=False, failure=failure)
        except Exception as exc:
            logger.exception("订阅 %s 运行失败", sub.id)
            failures.append(f"推送初始化失败: {exc}")
            self._store.finish_run(run_id, error=failures[-1])
            return {"run_id": run_id, "total": len(sub.symbols), "ok": ok, "failures": failures}
        self._store.finish_run(run_id)
        return {"run_id": run_id, "total": len(sub.symbols), "ok": ok, "failures": failures}

    def prefetch(self, item: SubscriptionSymbol) -> bool:
        """与推送共享标的解析，指数代码与同名股票不能互用。"""
        from stock_robot.data.precollect import index_ready, stock_ready

        symbol, kind, entry = self._classify(item)
        if kind == "stock":
            return stock_ready(self._core.pipeline, symbol, item.display_name or resolve_name(symbol) or symbol)
        return index_ready(self._index_target(symbol, entry, item.index_style))

    def _push_one(self, item: SubscriptionSymbol, channel: str, backend) -> bool:
        normalized, kind, entry = self._classify(item)
        if kind == "stock":
            return self._push_stock(normalized, channel, backend, item.display_name)
        return self._push_index(normalized, entry, item.index_style, channel, backend)

    def _push_stock(self, symbol: str, channel: str, backend, display_name: str = "") -> bool:
        # 按标的市场生成个股报告，再按推送渠道准备内容并发送。
        name = display_name or resolve_name(symbol) or symbol
        if symbol.endswith(".HK"):
            results, commentary, ctx = self._core.pipeline.run(symbol, name, market="hk")
        else:
            results, commentary, ctx = self._core.pipeline.run(symbol, name)
        if not (has_usable_facts(ctx) or has_analysis_data(results, ctx)):
            raise ValueError("未取得可展示的个股数据，已取消本次发送")
        restricted = not ctx.price_data
        signal_cfg = None if restricted else load_signal_config(self._config)
        if channel == "email":
            content = build_stock_full(symbol, name, results, commentary, ctx, signal_cfg)
            title = f"[{APP_NAME}] {name} 分析报告"
        else:
            content = build_stock_summary(symbol, name, results, ctx, signal_cfg)
            title = f"{name} 分析报告"
        if restricted:
            title += "（行情受限）"
            content = "> **行情受限** 缺少有效近期日线，仅展示已取得的资料，暂停技术评分与信号。\n\n" + content
        backend.send(title=title, content=content, content_type="markdown")
        return restricted

    @staticmethod
    def _index_target(symbol: str, entry, explicit_style: str | None) -> AnalysisTarget:
        # 先解析指数条目及风格，再生成报告并交给推送渠道。已知但不支持的条目在分析前拒绝。
        if entry is None and ":" in symbol:
            raise ValueError(f"指数 {symbol} 不在已验证目录中，请先刷新目录")
        if entry is not None and not entry.supported:
            raise ValueError(f"指数 {entry.symbol} 的市场尚未核验，暂不可分析")
        # style 优先级：显式 index_style > 映射条目 > 海外默认 overseas > broad
        if explicit_style is not None:
            style = explicit_style
            if entry is not None:
                name, market = entry.name, entry.market
            elif OVERSEAS_PATTERN.match(symbol):
                name, market = symbol, "overseas"
            else:
                name, market = symbol, "a-shares"
        elif entry is not None:
            name, market, style = entry.name, entry.market, entry.index_style
        elif OVERSEAS_PATTERN.match(symbol):
            name, market, style = symbol, "overseas", "overseas"
        else:
            name, market, style = symbol, "a-shares", "broad"
        return AnalysisTarget(
            target_type="index", symbol=symbol, name=name,
            market=market,
            index_style=cast(Literal["broad", "sector", "overseas", "strategy"], style),
            return_type=(entry.return_type or "price") if entry is not None else "unknown",
            official_index_code=entry.price_symbol if entry is not None and entry.provider == "hsi" else None,
        )

    def _push_index(self, symbol: str, entry, explicit_style: str | None,
                    channel: str, backend) -> bool:
        target = self._index_target(symbol, entry, explicit_style)
        result = self._core.index_pipeline.run([target])
        if not result.reports:
            raise RuntimeError(f"指数分析无结果: {result.errors}")
        report = result.reports[0]
        restricted = report.overview.get("latest_close") is None
        if restricted and report.data_quality.get("status") == "unavailable":
            raise ValueError("未取得可展示的指数数据，已取消本次发送")
        if channel == "email":
            content = build_index_full(report)
        else:
            content = build_index_summary(report)
        title = f"{report.name} 指数报告"
        if restricted:
            title += "（行情受限）"
            content = "> **行情受限** 缺少有效近期点位，仅展示已取得的资料。\n\n" + content
        backend.send(title=title, content=content,
                     content_type="markdown")
        return restricted
