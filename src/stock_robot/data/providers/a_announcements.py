"""A 股公告正文：失败由采集边界隔离，成功正文缓存七天。"""
import re
import sqlite3
from datetime import datetime
from typing import Any

import requests

from stock_robot.core.paths import project_state_dir, runtime_path
from stock_robot.data.cache.manager import CacheManager
from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.collection_runtime import refresh_requested
from stock_robot.data.collection_state import ValueResult, make_record

CONTENT_URL = "https://np-cnotice-stock.eastmoney.com/api/content/ann"
SOURCE = "东方财富公告正文"


def extract_art_code(url: str) -> str | None:
    match = re.search(r"(AN\d{10,})", str(url or ""))
    return match[1] if match else None


def _content(art_code: str) -> str:
    response = collection_get(CONTENT_URL, params={
        "art_code": art_code, "client_source": "web", "page_index": 1,
    }, timeout=8)
    response.raise_for_status()
    payload: Any = response.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    content = data.get("notice_content") if isinstance(data, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise ValueError("公告正文为空")
    return re.sub(r"\s+", " ", content).strip()


def fetch_notice_content(art_code: str, *, cache: CacheManager | None = None) -> str:
    """按公告标识持久缓存成功正文，失败不写入缓存。"""
    store = cache if cache is not None else CacheManager(runtime_path(project_state_dir(), "cache.db"))
    cached = store.get("a_announcement_content", art_code, "v1") if not refresh_requested() else None
    if cached:
        return cached
    content = _content(art_code)
    store.put("a_announcement_content", art_code, "v1", content, ttl_seconds=7 * 86400)
    return content


def fetch_notice_content_result(art_code: str) -> ValueResult[str]:
    try:
        store = CacheManager(runtime_path(project_state_dir(), "cache.db"))
        before = store.get_entry("a_announcement_content", art_code, "v1")
        content = fetch_notice_content(art_code, cache=store)
        saved = store.get_entry("a_announcement_content", art_code, "v1")
    except (requests.RequestException, OSError, ValueError, TypeError, sqlite3.Error):
        return ValueResult(None, make_record(SOURCE, "failed", error_kind="fetch_failed",
                                            error_message="公告正文未取得或校验失败"))
    return ValueResult(content, make_record(
        SOURCE, "complete",
        collected_at=datetime.fromtimestamp(saved.created_at).astimezone() if saved else None,
        cache_status="cache" if saved and saved == before and not refresh_requested() else "live",
    ))
