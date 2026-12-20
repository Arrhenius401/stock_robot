"""SEC submissions 公告，正文失败保留可追溯元数据。"""
import json
import logging
import re
from datetime import date, datetime
from typing import Any
from urllib.parse import quote

from bs4 import BeautifulSoup

from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.collection_state import ValueResult, make_record
from stock_robot.data.providers.announcement_pdf import publish_pdf_excerpt
from stock_robot.data.providers.us_sec import USER_AGENT, _source_cache

logger = logging.getLogger(__name__)
SOURCE = "SEC EDGAR 公告"


def resolve_cik(ticker: str) -> int:
    cache = _source_cache()
    saved = cache.get("sec_tickers", "all", "v1")
    if saved is None:
        response = collection_get("https://www.sec.gov/files/company_tickers.json",
                                headers={"User-Agent": USER_AGENT}, timeout=10)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("SEC ticker 映射格式异常")
        cache.put("sec_tickers", "all", "v1", json.dumps(payload), ttl_seconds=30*86400)
    else:
        payload = json.loads(saved)
    symbol = ticker.upper().replace(".", "-")
    for row in payload.values():
        if row.get("ticker", "").upper().replace(".", "-") == symbol:
            return int(row["cik_str"])
    raise ValueError(f"SEC 未找到 CIK: {ticker}")


def parse_submissions(payload: dict[str, Any], limit: int = 5) -> list[dict[str, Any]]:
    # 将 SEC 的近期公告各列对齐为逐份公告记录，再按公告时间组织结果。
    recent = payload.get("filings", {}).get("recent", {})
    cik = int(payload["cik"])
    rows = []
    for form, filed, accession, document in zip(
        *(recent.get(key, []) for key in ("form", "filingDate", "accessionNumber", "primaryDocument")),
        strict=False,
    ):
        if form not in {"8-K", "10-Q"} or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", str(accession)):
            continue
        try:
            date.fromisoformat(filed)
        except (ValueError, TypeError):
            continue
        if not document or "/" in document or "\\" in document or document in {".", ".."}:
            continue
        rows.append({"form": form, "filingDate": filed, "accessionNumber": accession,
                     "title": f"SEC {form} ({filed})", "source": "SEC EDGAR",
                     "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{quote(document)}",
                     "content": ""})
    return sorted(rows, key=lambda row: row["filingDate"], reverse=True)[:max(0, limit)]


def fetch_filings(ticker: str) -> list[dict[str, Any]]:
    # 解析证券对应的 CIK 并读取 SEC 公告列表，再为可用记录补全公告资料。
    cik = resolve_cik(ticker)
    response = collection_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json",
                            headers={"User-Agent": USER_AGENT}, timeout=10)
    response.raise_for_status()
    rows = parse_submissions(response.json())
    for row in rows:
        try:
            body = collection_get(row["url"], headers={"User-Agent": USER_AGENT}, timeout=10)
            body.raise_for_status()
            if row["url"].lower().endswith(".pdf"):
                text = publish_pdf_excerpt(body.content, row["url"], _source_cache(), published_on=row["filingDate"])
            else:
                soup = BeautifulSoup(body.content, "html.parser")
                for tag in soup(["script", "style"]):
                    tag.decompose()
                text = soup.get_text(" ", strip=True)
            row["content"] = text[:1000]
        except Exception as error:  # noqa: BLE001 — 第三方正文解析隔离，元数据仍可展示
            logger.warning("SEC 正文失败 %s: %s", row["url"], type(error).__name__)
    return rows


def fetch_filings_result(ticker: str) -> ValueResult[list[dict[str, Any]]]:
    try:
        items = fetch_filings(ticker)
    except (OSError, ValueError, TypeError, KeyError) as error:
        logger.warning("SEC 公告列表未取得 %s：%s", ticker, type(error).__name__)
        return ValueResult(None, make_record(SOURCE, "failed", error_kind="fetch_failed",
                                             error_message="SEC 公告列表未取得"))
    missing = sum(not item.get("content") for item in items)
    record = make_record(
        SOURCE, "partial" if missing else "complete" if items else "empty",
        collected_at=datetime.now().astimezone(), error_kind="partial_source" if missing else "",
        error_message=f"{missing} 条公告正文未取得" if missing else "",
    )
    record.sources = [
        {"source": SOURCE, "status": "success", "component": "公告列表"},
        *({"source": SOURCE, "status": "success" if item.get("content") else "failed",
           "component": "公告正文", "as_of": item["filingDate"]} for item in items),
    ]
    return ValueResult(items, record)
