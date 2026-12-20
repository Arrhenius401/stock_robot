"""按恒生官方英文目录匹配月报中的月末市盈率与股息率。"""
import json
import logging
import math
import re
import sqlite3
import time
from collections import Counter
from datetime import date, datetime
from io import BytesIO
from typing import Any

import requests
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from stock_robot.data.cache.manager import CacheManager
from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.collection_state import ValueResult, make_record
from stock_robot.data.schemas import IndexValuationData
from stock_robot.data.storage.source_files import SourceFileReceipt, ingest_source_file
from stock_robot.domains.index.hk_official import HISTORY_URL

_HOME = "https://www.hsi.com.hk"
_LIST = _HOME + "/content/wpb/hsil/en_hk/home.model.json"
_SOURCE = "恒生指数公司月报"
_ARCHIVE = "hsi_roundup_by_month"
_LATEST = ("hsi_monthly_roundup", "hk", "last-success")
logger = logging.getLogger(__name__)


def _report_paths(node: Any):
    if isinstance(node, list):
        for item in node:
            yield from _report_paths(item)
    elif isinstance(node, dict):
        if str(node.get("title", "")).startswith("Monthly Roundup ("):
            path = node.get("elements", {}).get("url", {}).get("value", "")
            if re.fullmatch(r"/content/dam/wpb/hsil/en_hk/monthly_roundup/content/\d{8}T\d{6}\.pdf", path):
                yield path
        else:
            for child in node.values():
                yield from _report_paths(child)


def _get(url, **params):
    response = collection_get(url, params=params, timeout=(3, 7))
    response.raise_for_status()
    return response


def _load_month(cache: CacheManager, previous_day: str | None) -> dict:
    links = set(_report_paths(_get(_LIST).json()))
    if not links:
        raise ValueError("官网未列出月报")
    catalog = _get(HISTORY_URL, data="allIndexes", language="en-hk").json()
    return _collect_month(_HOME + max(links), catalog, cache, refresh_latest=True, previous_day=previous_day)


def _parse_month(content: bytes, url: str, catalog: dict) -> dict:
    # 从公告正文识别月度估值的观察日期，再按指数名称提取表内字段。
    pages = [p.extract_text() or "" for p in PdfReader(BytesIO(content)).pages]
    dated = re.search(r"All information as at (\d{1,2} [A-Za-z]{3} \d{4})", " ".join(pages))
    if not dated:
        raise ValueError("月报缺少观察日")
    day = datetime.strptime(dated[1], "%d %b %Y").astimezone().date()
    if day > datetime.now().astimezone().date():
        raise ValueError("月报观察日在未来")
    by_name = {}
    for page in pages:
        if not all(key in " ".join(page.split()) for key in ("Index Name 1-Month", "PE Ratio", "Dividend Yield")):
            continue
        for line in page.splitlines():
            match = re.fullmatch(r"(.+?)\s+(?:(?:[-+]?\d+(?:\.\d+)?%|-)\s+){4}([\d.]+)\s+([\d.]+)%\s*", line)
            if match:
                by_name[match[1].strip()] = [float(match[2]), float(match[3])]
    if catalog.get("code") != "0":
        raise ValueError("恒生英文目录响应异常")
    local = [r for r in catalog["data"] if r.get("regionId") == "hongkong" and r.get("indexType") == "PI"]
    counts = Counter(r["indexName"] for r in local)
    values = {r["indexCode"]: by_name[r["indexName"]] for r in local
              if counts[r["indexName"]] == 1 and r["indexName"] in by_name}
    if not values:
        raise ValueError("月报未匹配到香港上市指数")
    return {"date": str(day), "url": url, "values": values}


def _collect_month(url: str, catalog: dict, cache: CacheManager, *,
                   refresh_latest: bool = False, previous_day: str | None = None) -> dict:
    fetched = time.time()

    def parse(raw: bytes, receipt: SourceFileReceipt) -> dict:
        data = _parse_month(raw, url, catalog)
        if previous_day is not None and previous_day > data["date"]:
            raise ValueError("官网返回的月报早于已保存的观察日")
        return {**data, "sha256": receipt.sha256, "parser_version": 1, "observations": len(data["values"])}

    def publish(data: dict, receipt: SourceFileReceipt) -> SourceFileReceipt:
        cache.publish_source_snapshot(
            _ARCHIVE, "hk", data["date"][:7], json.dumps(data), fetched, -1,
            latest_by_date=(*_LATEST, 86400) if refresh_latest else None,
        )
        return receipt

    return ingest_source_file(_get(url).content, parse=parse, publish=publish)


def add_monthly_valuation(symbol: str, code: str, cache: CacheManager,
                          previous: ValueResult[IndexValuationData], *, refresh: bool = False) -> ValueResult[IndexValuationData]:
    # 先用已验证的月度估值缓存，必要时刷新发布资料，再将目标指数的估值加入上下文。
    entry = cache.get_entry(*_LATEST)
    now = datetime.now().astimezone()
    saved = None
    if entry:
        try:
            raw = json.loads(entry.value)
            if (isinstance(raw, dict) and isinstance(raw.get("values"), dict) and raw["values"]
                    and isinstance(raw.get("url"), str) and raw["url"].startswith(_HOME + "/content/dam/")
                    and date.fromisoformat(raw["date"]) <= now.date()
                    and all(isinstance(v, list) and len(v) == 2 and
                            all(isinstance(n, (int, float)) and math.isfinite(n) and n >= 0 for n in v)
                            for v in raw["values"].values())):
                saved = raw
        except (ValueError, TypeError, KeyError) as error:
            logger.warning("恒生月报缓存无效：%s", error)
    fresh = bool(saved and entry and not refresh and now.timestamp() - entry.created_at < entry.ttl_seconds)
    error_message = ""
    try:
        if fresh and saved is not None:
            data = saved
        else:
            data = _load_month(cache, saved["date"] if saved else None)
    except (requests.RequestException, PdfReadError, ValueError, TypeError, KeyError, OSError, sqlite3.Error) as error:
        error_message = str(error)
        if not saved:
            if previous.value is not None:
                return ValueResult(previous.value, make_record(previous.record.source, "partial",
                                   diagnostic=previous.record, collected_at=previous.record.collected_at,
                                   cache_status=previous.record.cache_status, error_kind="fetch_failed",
                                   error_message=f"恒生月报未取得：{error_message}"))
            return ValueResult(None, make_record(_SOURCE, "failed", error_kind="fetch_failed", error_message=str(error)))
        data = saved
    pair = data["values"].get(code)
    if pair is None:
        if previous.value is not None:
            return previous
        return ValueResult(None, make_record(_SOURCE, "partial" if error_message else "empty",
                           error_message=f"{data['date']} 月报中未匹配到该指数的估值数值"))
    day = date.fromisoformat(data["date"])
    value = previous.value.model_copy(deep=True) if previous.value else IndexValuationData(symbol=symbol, date=day)
    evidence = {"as_of": str(day), "source_url": data["url"], "basis": _SOURCE}
    if value.pe_snapshot is None or (value.date.year, value.date.month) < (day.year, day.month):
        value.pe_snapshot, value.pe_snapshot_as_of = pair[0], day
        value.pe_snapshot_basis, value.pe_snapshot_source_url = _SOURCE, data["url"]
        value.pe_snapshot_period = ""
        value.external_evidence["pe"] = evidence.copy()
    else:
        value.external_evidence["pe"] = {"as_of": value.pe_snapshot_period or str(value.pe_snapshot_as_of or value.date),
                                        "source_url": value.pe_snapshot_source_url, "basis": value.pe_snapshot_basis}
    value.date = max(day, value.date)
    value.dividend_yield = pair[1]
    value.external_evidence["dy"] = evidence.copy()
    history = monthly_history(cache, code, day)
    history[day] = pair
    value.monthly_dividend_yield = {d: v[1] for d, v in history.items()}
    existing_months = {(d.year, d.month) for d in value.monthly_pe}
    value.monthly_pe.update({d: v[0] for d, v in history.items() if (d.year, d.month) not in existing_months})
    value.monthly_valuation_source = "恒生指数公司月报及月末估值表"
    value.valuation_valid = False
    collected = datetime.fromtimestamp(entry.created_at).astimezone() if entry and (fresh or error_message) else now
    return ValueResult(value, make_record(_SOURCE, "partial", collected_at=collected,
                       cache_status="stale" if error_message else "cache" if fresh else "live",
                       error_kind="fetch_failed" if error_message else "", error_message=error_message))


def monthly_history(cache: CacheManager, code: str, end: date) -> dict[date, list[float]]:
    result = {}
    for offset in range(60):
        year, month = divmod(end.year * 12 + end.month - 1 - offset, 12)
        period = f"{year:04d}-{month + 1:02d}"
        raw = cache.get(_ARCHIVE, "hk", period)
        if raw:
            try:
                data = json.loads(raw)
                day = date.fromisoformat(data["date"])
                pair = data["values"].get(code)
                if (day <= end and day.isoformat().startswith(period) and isinstance(pair, list)
                        and len(pair) == 2 and all(isinstance(n, (int, float)) and math.isfinite(n) and n >= 0 for n in pair)):
                    result[day] = pair
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                logger.warning("恒生历史月报缓存无效 %s：%s", period, error)
    return result


def backfill() -> int:
    """按编制方发布日期回填最近五年的月报，各期用 PDF 内观察日归档。"""
    from stock_robot.domains.index.global_evidence import evidence_cache

    cache = evidence_cache()
    links = sorted(set(_report_paths(_get(_LIST).json())), reverse=True)
    if not links:
        raise ValueError("恒生官网未列出月报")
    catalog = _get(HISTORY_URL, data="allIndexes", language="en-hk").json()
    failures = []
    for path in links[:60]:
        url = _HOME + path
        if cache.get("hsi_roundup_download", "hk", path):
            continue
        try:
            data = _collect_month(url, catalog, cache)
            cache.put("hsi_roundup_download", "hk", path, data["date"], ttl_seconds=-1)
        except (requests.RequestException, PdfReadError, ValueError, KeyError, TypeError, OSError, sqlite3.Error) as error:
            failures.append(path)
            logger.warning("月报未入库 %s：%s", url, error)
    print(f"已核对 {min(60, len(links))} 份公开月报，下载或解析失败 {len(failures)} 份。")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(backfill())
