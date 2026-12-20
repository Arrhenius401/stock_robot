"""将恒生官方日报的估值快照与已有月末历史合并。"""
import csv
import json
import logging
import math
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

import requests

from stock_robot.data.cache.manager import CacheManager
from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.collection_state import ValueResult, make_record
from stock_robot.data.schemas import IndexValuationData
from stock_robot.domains.index.hk_official import HISTORY_URL

logger = logging.getLogger(__name__)
_BASE = HISTORY_URL.split("/product-data/")[0]
_SOURCE = "恒生指数公司日报"


def _request(url: str, **params: str):
    response = collection_get(url, params=params, timeout=(3, 6))
    response.raise_for_status()
    return response


def _identities(cache: CacheManager) -> dict:
    key = ("hsi_daily_catalog", "hk", "en")
    saved = cache.get(*key)
    if saved:
        return json.loads(saved)
    payload = _request(HISTORY_URL, data="allIndexes", language="en-hk").json()
    if payload["code"] != "0":
        raise ValueError("恒生目录响应异常")
    result = {r["indexCode"]: [r["indexSeriesCode"], r["indexName"]] for r in payload["data"]
              if r.get("indexType") == "PI" and r.get("regionId") == "hongkong"}
    if result:
        cache.put(*key, json.dumps(result), ttl_seconds=86400)
    return result


def _daily_table(series: str, cache: CacheManager, refresh: bool) -> dict:
    # 按恒生日报所属系列读取最新发布数据，优先复用仍适用的缓存。
    key = ("hsi_index_bulletin", series, "latest")
    saved = None if refresh else cache.get(*key)
    if saved:
        return json.loads(saved)
    groups = _request(_BASE + "/product-data/pub/series/metadata/v2", data="dailyReport", seriesCode=series).json()
    today = datetime.now(ZoneInfo("Asia/Hong_Kong")).date()
    reports = [r for group in groups if group["seriesCode"] == series
               for item in group["reportList"] if item["reportType"] == "idx" for r in item["reportDate"]
               if date.fromisoformat(r["date"]) <= today and r["url"].endswith(".csv")]
    if not reports:
        return {}
    report = max(reports, key=lambda r: r["date"])
    response = _request(_BASE + "/content/gcs/download", resource=report["url"])
    lines = [line for line in response.content.decode("utf-16").splitlines() if line.strip()]
    rows = csv.DictReader(lines[1:], delimiter="\t")
    values = {}
    for row in rows:
        if row["Trade Date"] != report["date"].replace("-", ""):
            raise ValueError("日报数据日期不符")
        name = re.split(r"\s+(?=[\u3400-\u9fff])", row["Index"], maxsplit=1)[0].strip()
        if name in values:
            raise ValueError("日报指数名称重复")
        pair = []
        for col in ("PE Ratio (times)", "Dividend Yield (%)"):
            try:
                val = float(row.get(col) or "")
            except (TypeError, ValueError):
                val = math.nan
            valid = val > 0 if col == "PE Ratio (times)" else val >= 0
            pair.append(val if math.isfinite(val) and valid else None)
        values[name] = pair
    result = {"day": report["date"], "url": response.url, "values": values}
    if values:
        cache.put(*key, json.dumps(result), ttl_seconds=3600)
    return result


def add_daily_valuation(symbol: str, code: str, cache: CacheManager,
                        previous: ValueResult[IndexValuationData], *, refresh: bool = False) -> ValueResult[IndexValuationData]:
    # 从恒生官方日报补充每日估值，保留原有估值字段及相关来源说明。
    try:
        identity = _identities(cache).get(code)
        if not identity:
            return previous
        table = _daily_table(identity[0], cache, refresh)
        pair = table.get("values", {}).get(identity[1])
        if not pair or all(x is None for x in pair):
            return previous
        day = date.fromisoformat(table["day"])
        if previous.value and day < previous.value.date:
            return previous
        value = previous.value.model_copy(deep=True) if previous.value else IndexValuationData(symbol=symbol, date=day)
        evidence = {"as_of": str(day), "source_url": table["url"], "basis": _SOURCE}
        if pair[0] is not None and pair[0] > 0:
            value.pe_snapshot, value.pe_snapshot_as_of = pair[0], day
            value.pe_snapshot_source_url, value.pe_snapshot_basis, value.pe_snapshot_period = table["url"], _SOURCE, ""
            value.external_evidence["pe"] = evidence.copy()
        if pair[1] is not None:
            value.dividend_yield = pair[1]
            value.external_evidence["dy"] = evidence.copy()
        value.date = day
        return ValueResult(value, make_record(_SOURCE, "partial"))
    except (requests.RequestException, KeyError, TypeError, ValueError, AttributeError, csv.Error) as error:
        logger.info("恒生指数日报未取得 %s：%s", code, error)
        if previous.value is None:
            return ValueResult(None, make_record(_SOURCE, "failed", error_kind="fetch_failed", error_message=str(error)))
        return previous
