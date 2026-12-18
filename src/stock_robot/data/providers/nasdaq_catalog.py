"""按已核验身份同步 Nasdaq 美国股票指数目录。"""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from typing import Any

from stock_robot.data.collection_runtime import post as collection_post
from stock_robot.data.providers.index_catalog_sources import CatalogEntry
from stock_robot.data.storage.index_mapping import IndexMapping

_DIRECTORY_URL = "https://indexes.nasdaq.com/Index/DirectoryData"
# Nasdaq、PHLX、美国其他、全球系列美洲区、红利、美股风格、KBW。
_CATEGORIES = (33, 34, 42, 48, 51, 5068, 5073)


def load_verified_catalog() -> list[CatalogEntry]:
    mapping = IndexMapping(csv_path=IndexMapping.bundled_path())
    return [
        CatalogEntry(identity=f"nasdaq:{entry.symbol}", code=entry.symbol,
                     name=entry.aliases[0] if entry.aliases else entry.name, provider="nasdaq", market="us",
                     return_type=entry.return_type)
        for entry in mapping.entries() if entry.provider == "nasdaq" and entry.verified_at
    ]


def _fetch_category(category: int) -> list[dict[str, Any]]:
    response = collection_post(_DIRECTORY_URL, data={"categoryID": category}, timeout=(4, 10))
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("aaData") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows or len(rows) != payload.get("iTotalRecords"):
        raise ValueError("Nasdaq 指数目录分类响应不完整")
    if any(not isinstance(row, dict) for row in rows):
        raise TypeError("Nasdaq 指数目录分类行无效")
    return rows


def _fetch_directory_rows() -> list[dict[str, Any]]:
    with ThreadPoolExecutor(max_workers=3) as executor:
        pages = [executor.submit(copy_context().run, _fetch_category, category) for category in _CATEGORIES]
        return [row for page in pages for row in page.result()]


def fetch_nasdaq_catalog() -> list[CatalogEntry]:
    verified = load_verified_catalog()
    identities = {(row.get("Symbol"), row.get("Name"), row.get("Currency"))
                  for row in _fetch_directory_rows()}
    missing = [item.code for item in verified if (item.code, item.name, "USD") not in identities]
    if missing:
        raise ValueError(f"Nasdaq 目录身份缺失或发生变化：{'、'.join(missing)}")
    return verified
