"""HKEXnews 公告：元数据优先，PDF 失败独立降级。"""
import json
import logging
import re
import time
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urljoin, urlsplit

from stock_robot.core.paths import project_state_dir, runtime_path
from stock_robot.data.cache.manager import CacheManager
from stock_robot.data.collection_runtime import current_cache
from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.collection_state import ValueResult, make_record
from stock_robot.data.providers.announcement_pdf import publish_pdf_excerpt
from stock_robot.data.providers.hk_news import HK_TZ

logger = logging.getLogger(__name__)
BASE = "https://www1.hkexnews.hk"
SOURCE = "港交所披露易"
_STOCK_IDS: dict[str, tuple[float, int]] = {}


def parse_stock_id(text: str) -> int:
    match = re.search(r'"stockId"\s*:\s*(\d+)', text)
    if match is None:
        raise ValueError("HKEXnews 未返回证券 ID")
    return int(match[1])


def lookup_stock_id(code: str) -> int:
    code = code.removesuffix(".HK")
    if not re.fullmatch(r"\d{5}", code):
        raise ValueError("港股代码必须为五位数字")
    cached = _STOCK_IDS.get(code)
    if cached and time.monotonic() - cached[0] < 30 * 86400:
        return cached[1]
    response = collection_get(BASE + "/search/prefix.do", params={
        "callback": "callback", "lang": "ZH", "type": "A", "name": code, "market": "SEHK"}, timeout=12)
    response.raise_for_status()
    stock_id = parse_stock_id(response.text)
    _STOCK_IDS[code] = (time.monotonic(), stock_id)
    return stock_id


def parse_announcements(payload: dict[str, Any], *, limit: int = 20) -> list[dict[str, Any]]:
    rows = json.loads(payload["result"])
    if not isinstance(rows, list):
        raise TypeError("HKEXnews 公告列表格式异常")
    items = []
    for row in rows[:limit]:
        try:
            url = urljoin(BASE, row["FILE_LINK"])
            if urlsplit(url).hostname != "www1.hkexnews.hk" or urlsplit(url).scheme != "https":
                continue
            stamp = datetime.strptime(row["DATE_TIME"], "%d/%m/%Y %H:%M").replace(tzinfo=HK_TZ)
            if row["TITLE"].strip():
                items.append({"title": row["TITLE"], "type": row.get("LONG_TEXT", ""),
                              "published_at": stamp, "url": url})
        except (ValueError, KeyError, TypeError) as exc:
            logger.debug("跳过无效公告：%s", exc)
    return items


def fetch_announcement_text(url: str, *, published_on: str | None = None) -> str:
    try:
        if urlsplit(url).hostname != "www1.hkexnews.hk" or urlsplit(url).scheme != "https":
            return ""
        response = collection_get(url, timeout=12)
        response.raise_for_status()
        cache = current_cache() or CacheManager(runtime_path(project_state_dir(), "cache.db"))
        return publish_pdf_excerpt(response.content, url, cache, published_on=published_on, max_pages=5)
    except Exception as exc:  # noqa: BLE001 — PDF/网络边界，正文失败保留元数据
        logger.warning("公告正文提取失败 %s：%s", url, type(exc).__name__)
        return ""


def search_announcements(code: str, start: date, end: date, *, language: str = "ZH",
                         limit: int = 20) -> list[dict[str, Any]]:
    stock_id = lookup_stock_id(code)
    response = collection_get(BASE + "/search/titleSearchServlet.do", params={
        "sortDir": "0", "sortByOptions": "DateTime", "category": "0", "market": "SEHK",
        "stockId": str(stock_id), "r": "1", "lang": language, "rowRange": str(limit),
        "fromDate": start.strftime("%Y%m%d"), "toDate": end.strftime("%Y%m%d"),
        "searchType": "0", "documentType": "-1", "t1code": "-2", "t2Gcode": "-2",
        "t2code": "-2", "title": ""}, timeout=12)
    response.raise_for_status()
    items = [item for item in parse_announcements(response.json(), limit=limit)
             if start <= item["published_at"].date() <= end]
    return sorted(items, key=lambda item: item["published_at"], reverse=True)


def fetch_announcements(code: str, days: int = 45) -> list[dict[str, Any]]:
    now = datetime.now(HK_TZ)
    items = [item for item in search_announcements(code, (now - timedelta(days=days)).date(), now.date())
             if item["published_at"] <= now]
    for item in items[:5]:
        item["content"] = fetch_announcement_text(item["url"], published_on=item["published_at"].date().isoformat())
    return items


def fetch_announcements_result(code: str) -> ValueResult[list[dict[str, Any]]]:
    try:
        items = fetch_announcements(code)
    except (OSError, ValueError, TypeError, KeyError) as error:
        logger.warning("HKEXnews 公告查询失败：%s", type(error).__name__)
        return ValueResult(None, make_record(SOURCE, "failed", error_kind="fetch_failed",
                                             error_message="港交所公告列表未取得"))
    missing = sum(not item.get("content") for item in items[:5])
    return ValueResult(items, make_record(
        SOURCE, "partial" if missing else "complete" if items else "empty",
        collected_at=datetime.now(HK_TZ), error_kind="partial_source" if missing else "",
        error_message=f"{missing} 条公告正文未取得" if missing else "",
    ))
