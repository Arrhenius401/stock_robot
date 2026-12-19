"""普通指数分源请求缓存：成功产物保留，失败状态短缓存。"""
import json
import math
import time
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from stock_robot.data.base import CollectionResult
from stock_robot.data.cache.manager import CacheManager
from stock_robot.data.collection_policies import index_policy_for
from stock_robot.data.collection_state import make_record
from stock_robot.data.processing.global_index import (
    GLOBAL_INDEX_MARKETS,
    STOXX_PRICE_SOURCE,
)
from stock_robot.data.providers.nasdaq_index import is_nasdaq_trading_day
from stock_robot.data.schemas import (
    CapitalFlowData,
    DataCollectionRecord,
    IndexClosePriceData,
    IndexPriceData,
    IndexRangePriceData,
    IndexValuationData,
    MacroContext,
    NewsData,
)

_MODELS = {'index_price': IndexPriceData, 'index_valuation': IndexValuationData, 'index_capital_flow': CapitalFlowData, 'index_macro': MacroContext, 'index_sentiment': NewsData}


def _cached_rows(kind: str, raw: dict, *, nasdaq_price: bool = False) -> list:
    rows = []
    for row in raw["rows"]:
        model = _MODELS[kind]
        if kind == "index_price" and "open" not in row:
            model = IndexRangePriceData if "high" in row and "low" in row else IndexClosePriceData
        rows.append(model.model_validate(row))
    if nasdaq_price:
        valid = [row for row in rows if is_nasdaq_trading_day(row.trade_date)]
        if len(valid) != len(rows):
            if valid:
                valid[0].change_pct = None
            for previous, current in pairwise(valid):
                current.change_pct = (current.close / previous.close - 1) * 100
        return valid if len(valid) >= 2 else []
    return rows


def _extend_global_history(
    current: CollectionResult, saved: dict, *, preserve_newer: bool = False,
) -> tuple[CollectionResult, bool]:
    # 按交易日合并指数新旧行情，并在来源或更新时间不兼容时避免拼接。
    previous = {r.trade_date: r for r in _cached_rows("index_price", saved, nasdaq_price=preserve_newer)}
    fresh = {r.trade_date: r for r in current.rows}
    if not previous or not fresh:
        return current, True
    old_record = DataCollectionRecord.model_validate(saved["record"])
    record = current.record
    if record is None:
        return current, False
    if old_record.source.startswith(STOXX_PRICE_SOURCE) and not record.source.startswith(STOXX_PRICE_SOURCE):
        message = "本次未取得同日 STOXX 官方日线，沿用原截止日的官方收盘历史"
        reference = old_record.model_copy(update={
            "result_state": "partial", "cache_status": "stale",
            "error_kind": "fetch_failed", "error_message": message,
        })
        return CollectionResult(list(previous.values()), reference, [message]), False
    if preserve_newer and max(fresh) < max(previous):
        message = "本次 Nasdaq 日线截止早于缓存，保留原日期成功快照"
        reference = old_record.model_copy(update={
            "result_state": "partial", "cache_state": "degraded", "cache_status": "stale",
            "error_kind": "source_delayed", "error_message": message,
        })
        return CollectionResult(list(previous.values()), reference, [message]), False
    if min(previous) >= min(fresh):
        return current, True
    common = set(previous) & set(fresh)
    if len(common) < 5 or any(not math.isclose(previous[d].close, fresh[d].close, rel_tol=0.005) for d in common):
        record = make_record(record.source, "partial", diagnostic=record, collected_at=record.collected_at,
                             error_kind="source_conflict", error_message="新旧行情重叠不足或点位差异较大，本期只使用当前来源")
        return CollectionResult(current.rows, record, current.errors), False
    recorded_source = record.source
    old_source = old_record.source.split("；", 1)[0]
    if old_source != recorded_source:
        recorded_source = f"{old_source}；{recorded_source}（已核验重叠，保留较早缓存）"
    start = min(fresh)
    rows = {**{day: row for day, row in previous.items() if day < start}, **fresh}
    ordered = [rows[d] for d in sorted(rows)]
    for prev, row in pairwise(ordered):
        row.change_pct = (row.close / prev.close - 1) * 100
    return CollectionResult(ordered, record.model_copy(update={"source": recorded_source}), current.errors), True


class IndexRequestCache:
    def __init__(self, path: Path):
        self.cache = CacheManager(path)

    def fetch_cached(self, adapter: Any, symbol: str, kind: str, *, refresh: bool = False, **kwargs: Any) -> CollectionResult:
        # 按指数风格和请求口径区分缓存。估值快照、历史行情等不同请求分别记录来源与可用状态。
        now = datetime.now().astimezone()
        key = f'{symbol}:{kwargs.get("index_style", "")}'
        if kind == "index_valuation" and kwargs.get("current_only"):
            key = f"{key}:current"
        nasdaq_price = kind == "index_price" and bool(kwargs.get("nasdaq_symbol"))
        global_price = kind == "index_price" and (kwargs.get("market") in GLOBAL_INDEX_MARKETS or nasdaq_price)
        if nasdaq_price:
            key = f'{key}:nasdaq:{kwargs["nasdaq_symbol"]}'
        elif global_price:
            key = f'{key}:{kwargs["market"]}'
        if kwargs.get("study_evidence"):
            key = f"{key}:study-evidence"
        # 先读新鲜成功或最近失败状态，均不驱逐旧成功产物。
        status = self.cache.get_entry(kind, key, 'status')
        if not refresh and status is not None and time.time() - status.created_at < status.ttl_seconds:
            raw = json.loads(status.value)
            record = DataCollectionRecord.model_validate(raw['record']) if raw.get('record') else None
            if record and record.cache_status != 'stale':
                record = record.model_copy(update={'cache_status': 'cache'})
            rows = _cached_rows(kind, raw, nasdaq_price=nasdaq_price)
            if record and record.source in {"", "来源未记录", "未记录"}:
                source = "AkShare宏观PMI／银行间利率接口" if kind == "index_macro" else ""
                if kind == "index_sentiment":
                    from stock_robot.domains.index.news import normalize_news_item
                    items = [normalize_news_item(item) for row in rows for item in getattr(row, "index_items", [])]
                    known = [item["source"] for item in items if item["source"] != "未记录"]
                    hosts = [urlparse(item["url"]).hostname or "" for item in items]
                    source = "；".join(dict.fromkeys(known))
                    if not source and any(host == "caixin.com" or host.endswith(".caixin.com") for host in hosts):
                        source = "财新要闻（缓存原始链接）"
                if source:
                    record = record.model_copy(update={"source": source})
            if not nasdaq_price or rows or record is None or record.result_state == "failed":
                return CollectionResult(rows, record, raw.get('errors', []))
        if refresh and kind == "index_valuation":
            from stock_robot.data.providers.akshare import AkShareAdapter

            if isinstance(adapter, AkShareAdapter):
                kwargs["refresh"] = True
        result = adapter.fetch_result(symbol, data_type=kind, **kwargs)
        source = getattr(result.rows[0], "_data_source", "") if result.rows else ""
        if source and result.record is None:
            result = CollectionResult(result.rows, make_record(source, "complete", diagnostic=result.record), result.errors)
        policy = index_policy_for(kind)
        state = policy.classify(symbol, result.rows, result.record, None, now) if policy else "failed"
        if not source and result.rows and kind == "index_valuation":
            source = "；".join(dict.fromkeys(getattr(result.rows[0], field, "") for field in ("pe_source_url", "pb_source_url", "pe_snapshot_source_url") if getattr(result.rows[0], field, "")))
        if not source and kind == "index_macro" and kwargs.get("market") != "us" and not kwargs.get("study_evidence"):
            source = "AkShare宏观PMI／银行间利率接口"
        if not source and kind == "index_sentiment":
            source = "；".join(dict.fromkeys(str(item.get("source") or "") for row in result.rows for item in getattr(row, "index_items", []) if item.get("source") not in (None, "", "未记录")))
        diagnostic = result.record
        stale = diagnostic if diagnostic is not None and diagnostic.cache_status == "stale" else None
        result = CollectionResult(result.rows, make_record(
            source or (diagnostic.source if diagnostic else "来源未记录"),
            state, diagnostic=diagnostic, collected_at=stale.collected_at if stale is not None else now,
            cache_status="stale" if stale is not None else "live",
        ), result.errors)
        failed_notes = any("请求失败" in note for row in result.rows for note in getattr(row, "valuation_notes", []))
        successful = state in ("complete", "partial") and not (result.record and result.record.error_kind) and not failed_notes
        has_study_macro = kind == "index_macro" and kwargs.get("study_evidence") and result.rows
        if (refresh or global_price) and not successful and not has_study_macro:
            old = self.cache.get_entry(kind, key, 'last-success')
            if old is None:
                legacy = self.cache.get_entry(kind, symbol, 'last-success')
                # 旧快照未保存类别；仅在同类别状态与旧快照完全一致时才可证明身份。
                if legacy is not None and status is not None and legacy.value == status.value:
                    old = legacy
            if old is not None:
                raw = json.loads(old.value)
                rows = _cached_rows(kind, raw, nasdaq_price=nasdaq_price)
                if rows:
                    previous = DataCollectionRecord.model_validate(raw['record']) if raw.get('record') else None
                    if previous is not None:
                        previous = previous.model_copy(update={'result_state': 'partial', 'cache_state': 'degraded', 'cache_status': 'stale',
                            'error_kind': 'fetch_failed', 'error_message': '刷新失败，保留原日期成功快照'})
                    if global_price and previous:
                        raw.update(record=previous.model_dump(mode='json'), errors=['刷新失败，保留原日期成功快照'])
                        self.cache.put(kind, key, 'status', json.dumps(raw, ensure_ascii=False), 300)
                    return CollectionResult(rows, previous, ['刷新失败，保留原日期成功快照'])
        save_history = successful
        if global_price and successful:
            old = self.cache.get_entry(kind, key, 'last-success')
            if old:
                result, save_history = _extend_global_history(
                    result, json.loads(old.value), preserve_newer=nasdaq_price,
                )
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        ttl = max(1, int((midnight - now).total_seconds())) if successful else 300
        if global_price:
            ttl = 900 if save_history else 300
        value = json.dumps({'rows': [row.model_dump(mode='json') for row in result.rows], 'record': result.record.model_dump(mode='json') if result.record else None, 'errors': result.errors}, ensure_ascii=False)
        self.cache.put(kind, key, 'status', value, ttl)
        if save_history:
            self.cache.put(kind, key, 'last-success', value, -1)
        return result
