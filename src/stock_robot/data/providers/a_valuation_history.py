"""A 股东财日频估值历史；只返回可核实字段，不做跨源拼接。"""
import json
import logging
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import akshare as ak
import pandas as pd

from stock_robot.core.numbers import is_finite_number
from stock_robot.core.paths import project_state_dir, runtime_path
from stock_robot.data.cache.analysis_cache import cached_result
from stock_robot.data.cache.manager import CacheManager
from stock_robot.data.collection_state import ValueResult, make_record
from stock_robot.data.schemas import DataCollectionRecord

logger = logging.getLogger(__name__)
SOURCE = "东方财富日频估值历史"
BAOSTOCK_SOURCE = "BaoStock 日频估值历史"
_REQUIRED = {"数据日期", "PE(TTM)", "市净率", "市销率", "总市值", "总股本"}


@dataclass(frozen=True)
class ValuationHistoryRow:
    trade_date: date
    close: float | None
    pe_ttm: float | None
    pb: float | None
    ps_ttm: float | None
    market_cap: float | None
    total_shares: float | None


def _date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if is_finite_number(number) else None


def parse_history(frame: Any, today: date | None = None) -> list[ValuationHistoryRow]:
    # 验证估值历史表的必需列，并按观察截止日处理日期重复与冲突记录。
    if frame is None or getattr(frame, "empty", True):
        raise ValueError("东财估值历史为空")
    missing = _REQUIRED - set(frame.columns)
    if missing:
        raise ValueError(f"东财估值历史缺少列：{', '.join(sorted(missing))}")
    cutoff = today or datetime.now().astimezone().date()
    rows: dict[date, ValuationHistoryRow] = {}
    conflicts: set[date] = set()
    for record in frame.to_dict("records"):
        day = _date(record.get("数据日期"))
        if day is None or day > cutoff:
            continue
        row = ValuationHistoryRow(
            trade_date=day,
            close=_number(record.get("当日收盘价")),
            pe_ttm=_number(record.get("PE(TTM)")),
            pb=_number(record.get("市净率")),
            ps_ttm=_number(record.get("市销率")),
            market_cap=_number(record.get("总市值")),
            total_shares=_number(record.get("总股本")),
        )
        previous = rows.get(day)
        if previous is not None and previous != row:
            conflicts.add(day)
            continue
        rows[day] = row
    for day in conflicts:
        rows.pop(day, None)
    if not rows:
        raise ValueError("东财估值历史没有有效日期")
    return [rows[key] for key in sorted(rows)]


def load_history(symbol: str, *, refresh: bool = False) -> ValueResult[list[ValuationHistoryRow]]:
    # 先尝试恢复已保存的估值历史，刷新失败时用可用旧记录并注明当前状态。
    if len(symbol) != 6 or not symbol.isdigit():
        return ValueResult(None, make_record(
            SOURCE, "failed", error_kind="invalid_symbol",
            error_message="A 股代码必须为六位数字"))
    cache = _source_cache()
    saved = cache.get_entry("a_valuation_history", symbol, "success-v1")
    def restore(status: str, error: Exception | None = None) -> ValueResult[list[ValuationHistoryRow]]:
        if saved is None:
            raise ValueError("东财估值成功缓存不存在")
        rows = parse_history(pd.DataFrame(json.loads(saved.value)))
        record = DataCollectionRecord.model_validate_json(saved.metadata or "{}")
        record = record.model_copy(update={"cache_status": status,
            "result_state": "partial" if error else "complete", "cache_state": "degraded" if error else "complete",
            "error_kind": type(error).__name__ if error else "",
            "error_message": f"东财估值历史刷新失败（{type(error).__name__}），保留旧成功缓存及原日期" if error else ""})
        return ValueResult(rows, record)
    if saved and not refresh and time.time() - saved.created_at <= saved.ttl_seconds:
        return restore("cache")
    try:
        frame = ak.stock_value_em(symbol=symbol)
        rows = parse_history(frame)
        record = make_record(SOURCE, "complete", collected_at=datetime.now().astimezone())
        cache.put("a_valuation_history", symbol, "success-v1",
                  json.dumps(frame.to_dict("records"), default=str), ttl_seconds=86400,
                  metadata=record.model_dump_json())
        return ValueResult(rows, record)
    except Exception as error:  # noqa: BLE001 — 第三方估值历史边界
        logger.warning("东财估值历史失败 %s: %s", symbol, type(error).__name__)
        if saved is not None:
            return restore("stale", error)
        return ValueResult(None, make_record(
            SOURCE, "failed", error_kind=type(error).__name__,
            error_message="东财估值历史暂不可用"), [str(error)])


def _source_cache() -> CacheManager:
    """独立保留该来源成功数据，失败不覆盖；缓存时间不冒充数据日期。"""
    return CacheManager(runtime_path(project_state_dir(), "cache.db"))


def _query_baostock(code: str, start: date, end: date) -> list:
    output = subprocess.run(
        [sys.executable, "-m", "stock_robot.data.providers.a_baostock", code, start.isoformat(), end.isoformat()],
        capture_output=True, check=True, timeout=10, encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(output.stdout)


def load_baostock_history(symbol: str, end: date, *, refresh: bool = False) -> list[ValuationHistoryRow]:
    """限定连接与读取的总时间，保留交易日和已核对的估值字段。"""
    if len(symbol) != 6 or not symbol.isdigit() or symbol[0] not in "036":
        return []
    code = ("sh." if symbol.startswith("6") else "sz.") + symbol
    start = end - timedelta(days=1827)

    def parse(raw: list) -> list[ValuationHistoryRow]:
        rows: dict[date, ValuationHistoryRow] = {}
        for record in raw:
            if not isinstance(record, list) or len(record) != 7 or record[1] != code:
                raise ValueError("BaoStock 行情身份或字段不匹配")
            day = _date(record[0])
            if day is None or not start <= day <= end or day.weekday() >= 5:
                raise ValueError("BaoStock 行情日期无效")
            if record[3] != "1":
                continue
            close, pe, pb, ps = map(_number, (record[2], *record[4:7]))
            if close is None or close <= 0 or all(value is None for value in (pe, pb, ps)):
                continue
            row = ValuationHistoryRow(day, close, pe, pb, ps, None, None)
            if rows.setdefault(day, row) != row:
                raise ValueError("BaoStock 同日报价或估值冲突")
        if not rows or (end - max(rows)).days > 14:
            raise ValueError("BaoStock 缺少近期有效日频估值")
        return [rows[day] for day in sorted(rows)]

    def fetch() -> list:
        raw = _query_baostock(code, start, end)
        parse(raw)
        return raw

    result = cached_result(_source_cache(), "bao_valuation_history", symbol, {"end": end.isoformat()},
                           86400, fetch, lambda raw: isinstance(raw, list) and bool(parse(raw)),
                           refresh=refresh, order_key=lambda rows: max(row[0] for row in rows))
    return parse(result.value)
