"""港交所公司原始财报查询、文件校验和报表页面定位。"""
import re
import unicodedata
from datetime import date, datetime, timedelta
from html import unescape
from io import BytesIO
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import requests
from pypdf import PdfReader

from stock_robot.data.collection_runtime import (
    check_deadline,
    request_timeout,
    source_request,
)
from stock_robot.data.providers.hk_announcements import SOURCE, search_announcements

MAX_BYTES = 20 * 1024 * 1024
SOURCE_LABEL = f"{SOURCE}公司原始财报"


def pdf_url(url: str) -> bool:
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and parsed.netloc in {"www1.hkexnews.hk", "www.hkexnews.hk"}
            and parsed.path.startswith("/listedco/listconews/sehk/")
            and PurePosixPath(parsed.path).suffix.lower() == ".pdf")


def download_pdf(url: str) -> bytes:
    # 检查公告附件地址并读取 PDF，核验原始文件格式后才交给报表提取。
    if not pdf_url(url):
        raise ValueError("港交所财报地址未通过验证")
    with source_request("www1.hkexnews.hk"), requests.get(
        url, stream=True, allow_redirects=False, timeout=request_timeout(8),
    ) as response:
        response.raise_for_status()
        if response.status_code != 200 or not pdf_url(response.url):
            raise ValueError("港交所财报最终地址或响应状态未通过验证")
        if int(response.headers.get("Content-Length", "0")) > MAX_BYTES:
            raise ValueError("港交所财报超过 20 MiB")
        raw = bytearray()
        for chunk in response.iter_content(chunk_size=65536):
            check_deadline()
            if len(raw) + len(chunk) > MAX_BYTES:
                raise ValueError("港交所财报超过 20 MiB")
            raw.extend(chunk)
    if not raw.startswith(b"%PDF-"):
        raise ValueError("港交所财报内容不是 PDF")
    return bytes(raw)


def _report_kind(period: date, label: str) -> bool:
    label = unescape(label).casefold()
    kinds = ("interim/half-year report", "中期/半年度報告") if period.month == 6 else ("annual report", "年報")
    return any(f"[{part}]" in label for part in kinds)



def filing_candidates(symbol: str, period: date, as_of: datetime, *, language: str) -> list[dict[str, Any]]:
    end = min(as_of.date(), period + timedelta(days=180))
    if end < period:
        return []
    docs = search_announcements(symbol, period, end, language=language, limit=100)
    return list({doc["url"]: doc for doc in docs
                 if doc["published_at"] <= as_of and pdf_url(doc["url"])
                 and _report_kind(period, doc["type"]) and str(period.year) in doc["title"]}.values())


def validated_pdf(raw: bytes, symbol: str) -> tuple[PdfReader, str]:
    reader = PdfReader(BytesIO(raw))
    front_matter = "\n".join(
        unicodedata.normalize("NFKC", page.extract_text() or "") for page in reader.pages[:8]
    )
    code = int(symbol.removesuffix(".HK"))
    identities = {int(value) for value in re.findall(
        r"(?:stock\s+code|股份(?:代號|代碼))\s*[:：]?\s*(\d+)(?!\d)", front_matter, re.IGNORECASE,
    )}
    if identities != {code}:
        raise ValueError("原报证券代码缺失或冲突")
    return reader, front_matter


def statement_pages(front_matter: str, heading: str, page_count: int) -> list[int]:
    """目录页码仅作为定位提示，业务解析器仍需核对实际报表的标题和内容。"""
    candidates: set[int] = set()
    for line in front_matter.splitlines():
        if not re.search(heading, line, re.IGNORECASE):
            continue
        match = re.search(r"^\s*(\d{1,4})\b|\b(\d{1,4})\s*$", line)
        if match:
            printed = int(match[1] or match[2])
            candidates.update(range(max(1, printed - 2), min(page_count, printed + 5) + 1))
    return sorted(candidates)
