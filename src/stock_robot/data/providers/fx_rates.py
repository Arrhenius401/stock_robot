"""ECB 日频参考汇率；保留实际日期，失败不猜测、不补造。"""
import csv
import json
import logging
import math
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from itertools import pairwise
from typing import Any

from stock_robot.core.paths import project_state_dir, runtime_path
from stock_robot.data.cache.manager import CacheManager
from stock_robot.data.collection_runtime import get as collection_get

logger = logging.getLogger(__name__)
SOURCE = "ECB reference rates via Frankfurter"
BASE_URL = "https://api.frankfurter.app"
ECB_SOURCE = "ECB reference rates（直接查询）"
ECB_URL = "https://data-api.ecb.europa.eu/service/data/EXR"
MAX_GAP_DAYS = 7


@dataclass(frozen=True)
class FxRate:
    currency: str
    target: str
    rate: float | None = None
    dates: tuple[date, ...] = ()
    reason: str = ""
    source: str = SOURCE

    def payload(self) -> dict[str, Any]:
        return {**asdict(self), "dates": [day.isoformat() for day in self.dates]}

    def note(self) -> str:
        if self.rate is None:
            return f"汇率未核实，未统一 CNY；源币种 {self.currency or '未核实'}；{self.reason}"
        days = "、".join(day.isoformat() for day in self.dates) if len(self.dates) < 3 else (
            f"{self.dates[0]} 至 {self.dates[-1]}，{len(self.dates)} 个日频参考值的算术平均")
        return f"展示 {self.target}；源币种 {self.currency}；汇率 {self.rate:.8g}（{days}）；{self.source}"


@lru_cache(maxsize=1)
def _source_cache() -> CacheManager:
    return CacheManager(runtime_path(project_state_dir(), "fx-rates.db"))


def _request(currency: str, target: str, window: str) -> Any:
    response = collection_get(f"{BASE_URL}/{window}", params={"from": currency, "to": target}, timeout=15)
    response.raise_for_status()
    return response.json()


def _request_ecb(currency: str, target: str, window: str) -> dict[str, Any]:
    """用同日两条 EUR 基准序列计算交叉汇率。"""
    first, separator, last = window.partition("..")
    end = date.fromisoformat(last if separator else first)
    start = date.fromisoformat(first) if separator else end - timedelta(days=MAX_GAP_DAYS)
    response = collection_get(
        f"{ECB_URL}/D.{currency}+{target}.EUR.SP00.A",
        params={"startPeriod": start.isoformat(), "endPeriod": end.isoformat(), "format": "csvdata"},
        timeout=(4, 8),
    )
    response.raise_for_status()
    by_currency: dict[str, dict[str, float]] = {currency: {}, target: {}}
    for row in csv.DictReader(response.text.splitlines()):
        base = row.get("CURRENCY", "")
        if row.get("FREQ") != "D" or row.get("CURRENCY_DENOM") != "EUR" or base not in by_currency:
            continue
        period = row.get("TIME_PERIOD", "")
        raw = row.get("OBS_VALUE") or ""
        if not raw:
            continue
        value = float(raw)
        if not math.isfinite(value) or value <= 0 or not start <= date.fromisoformat(period) <= end:
            continue
        previous = by_currency[base].setdefault(period, value)
        if previous != value:
            raise ValueError("ECB 同日参考值冲突")
    source_values = by_currency[currency]
    target_values = by_currency[target]
    return {"base": currency, "amount": 1, "rates": {
        day: {target: target_values[day] / source_values[day]}
        for day in source_values.keys() & target_values.keys()
    }}


def _load(currency: str, target: str, window: str, *, ecb: bool = False) -> dict[date, float]:
    """分别缓存各来源的参考值，保留源实际日期。"""
    cache = _source_cache()
    kind = "fx_daily_ecb" if ecb else "fx_daily"
    key = f"{currency}-{target}"
    saved = cache.get(kind, key, window)
    if saved is not None:
        payload = json.loads(saved)
    else:
        payload = (_request_ecb if ecb else _request)(currency, target, window)
    if not isinstance(payload, dict) or payload.get("base") != currency or payload.get("amount") != 1:
        raise ValueError("汇率源响应基准币种或金额异常")
    rates = payload.get("rates")
    if not isinstance(rates, dict):
        raise TypeError("汇率源缺少日频数据")
    entries = {payload["date"]: rates} if "date" in payload else rates
    result: dict[date, float] = {}
    for day, values in entries.items():
        value = values.get(target) if isinstance(values, dict) else None
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value <= 0:
            continue
        result[date.fromisoformat(day)] = float(value)
    if not result:
        raise ValueError("汇率源没有覆盖请求币种的数据")
    if saved is None:
        # 日期别名可能指向上一交易日，短缓存允许之后取得新公布值。
        cache.put(kind, key, window, json.dumps(payload), ttl_seconds=3600)
    return result


def _converted_rate(
    currency: str, target: str, start: date, end: date, *, average: bool,
) -> FxRate:
    # 根据单日或区间均价口径依次尝试汇率来源，全部失败时返回可追溯原因。
    window = f"{start}..{end}" if average else end.isoformat()
    reason = "汇率数据获取失败"
    for ecb, source in ((False, SOURCE), (True, ECB_SOURCE)):
        try:
            rows = _load(currency, target, window, ecb=ecb)
        except Exception as error:  # noqa: BLE001 — 汇率源的网络与缓存边界
            logger.warning("汇率获取失败 %s %s/%s %s: %s", source, currency, target, window, error)
            continue
        if average:
            days = tuple(sorted(day for day in rows if start <= day <= end))
            if (not days or (days[0] - start).days > MAX_GAP_DAYS or (end - days[-1]).days > MAX_GAP_DAYS
                    or any((right - left).days > MAX_GAP_DAYS for left, right in pairwise(days))):
                reason = "汇率源没有完整期间覆盖"
                continue
            return FxRate(currency, target, sum(rows[day] for day in days) / len(days), days, source=source)
        actual = max((stamp for stamp in rows if stamp <= end), default=None)
        if actual is not None:
            return FxRate(currency, target, rows[actual], (actual,), source=source)
        reason = "请求日及之前无覆盖"
    return FxRate(currency, target, reason=reason)


def rate_on(currency: str, target: str = "CNY", *, day: date) -> FxRate:
    """使用请求日或之前最近可得值，返回源日期。"""
    if currency == target and currency:
        return FxRate(currency, target, 1.0, (day,), reason="同币种直通，无需换汇")
    if currency not in {"HKD", "USD", "CNY"} or target != "CNY":
        return FxRate(currency, target, reason="源币种未核实或不支持该币对")
    return _converted_rate(currency, target, day, day, average=False)


def average_rate(currency: str, start: date, end: date, target: str = "CNY") -> FxRate:
    """期间内已公布日频参考汇率的算术平均，保留所有参与日期。"""
    if start > end or end > datetime.now().astimezone().date():
        return FxRate(currency, target, reason="汇率期间无效或尚未结束")
    if currency == target and currency:
        return FxRate(currency, target, 1.0, (start, end), reason="同币种直通，无需换汇")
    if currency not in {"HKD", "USD", "CNY"} or target != "CNY":
        return FxRate(currency, target, reason="源币种未核实或不支持该币对")
    return _converted_rate(currency, target, start, end, average=True)
