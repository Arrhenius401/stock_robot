"""公告 PDF 解析为报告摘录并保存来源凭据。"""
import json
from datetime import datetime
from io import BytesIO
from itertools import islice

from pypdf import PdfReader

from stock_robot.data.cache.manager import CacheManager
from stock_robot.data.storage.source_files import SourceFileReceipt, ingest_source_file


def publish_pdf_excerpt(content: bytes, url: str, cache: CacheManager,
                        *, published_on: str | None = None, max_pages: int | None = None) -> str:
    captured = datetime.now().astimezone()

    def parse(raw: bytes, _: SourceFileReceipt) -> str:
        text = ""
        for page in islice(PdfReader(BytesIO(raw)).pages, max_pages):
            text += page.extract_text() or ""
            if len(text) >= 1000:
                break
        return text[:1000]

    def publish(text: str, receipt: SourceFileReceipt) -> SourceFileReceipt:
        payload = {"source_url": url, "published_on": published_on, "sha256": receipt.sha256, "bytes": receipt.size,
                   "fetched_at": captured.isoformat(), "parser_version": 1, "observations": int(bool(text)), "excerpt": text}
        cache.publish_source_snapshot("announcement_pdf_excerpt", url, "v1", json.dumps(payload, ensure_ascii=False),
                                      captured.timestamp(), 7 * 86400)
        return receipt

    return ingest_source_file(content, parse=parse, publish=publish)
