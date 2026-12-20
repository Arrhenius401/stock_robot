"""金价速查转发的东方财富 Au99.99 历史日 K。按交易日唯一，价格均为人民币元/克。"""

from __future__ import annotations

import csv
import io
import time
from datetime import UTC, date, datetime
from pathlib import Path

from stock_robot.data.collection_runtime import collection_scope, get, request_deadline
from stock_robot.data.storage.source_files import (
    SourceFileReceipt,
    keep_failure,
    prune_failures,
    publish_source_json,
)
from stock_robot.domains.gold.models import GoldBar
from stock_robot.domains.gold.sources import SourceParseError

SOURCE = "金价速查（东方财富日K）"
URL = "https://jinjia.baijiu123.com/data/au9999.csv"
_HEADER = ["日期", "开盘", "最高", "最低", "收盘", "单位"]


def _parse(content: bytes) -> list[GoldBar]:
    """原表按日期升序覆盖该站可下载全历史，禁止以结算价替换收盘价。"""
    bars: list[GoldBar] = []
    try:
        rows = csv.reader(io.StringIO(content.decode("utf-8-sig")), strict=True)
        if next(rows, None) != _HEADER:
            raise SourceParseError("金价速查日线字段不匹配")
        for row in rows:
            if len(row) != len(_HEADER) or row[-1] != "元/克":
                raise SourceParseError("金价速查日线列数或计价单位不匹配")
            day = date.fromisoformat(row[0])
            if day.isoformat() != row[0] or (bars and day <= bars[-1].trade_date):
                raise SourceParseError("金价速查日线日期无效、重复或乱序")
            bars.append(GoldBar(trade_date=day, open=float(row[1]), high=float(row[2]),
                                low=float(row[3]), close=float(row[4])))
    except SourceParseError:
        raise
    except (csv.Error, ValueError) as exc:
        raise SourceParseError("金价速查日期或开高低收数据无效") from exc
    if not bars:
        raise SourceParseError("金价速查日线为空")
    return bars


def fetch_domestic(
    cutoff: date, end: date, *, history_dir: str | None = None, timeout: float = 8,
) -> list[GoldBar]:
    """返回闭区间内的 Au99.99 日线。原件在内存中解析，凭据与实际返回的观测值原子发布。"""
    with request_deadline(time.monotonic() + timeout), collection_scope():
        response = get(URL, timeout=timeout, allow_redirects=False)
    fetched = datetime.now(UTC)
    folder = Path(history_dir) if history_dir else None
    diagnostics = folder.parent.parent if folder and folder.parts[-2:] == ("gold", "history") else folder
    content = response.content
    try:
        # CSV 无独立合约列，必须同时确认下载地址和附件品种，避免误用同表头的黄金 T+D。
        if (response.status_code != 200 or response.url != URL
                or response.headers.get("Content-Disposition") != 'attachment; filename="au9999-klines.csv"'):
            raise SourceParseError("金价速查下载地址或附件品种与 Au99.99 不匹配")
        all_bars = _parse(content)
    except SourceParseError:
        if diagnostics is not None:
            keep_failure(diagnostics, "jinjia-au9999", "parse", content)
        raise
    # 下载档可能已出现未闭合日线，取舍统一由上层上海收盘时间决定。
    bars = [bar for bar in all_bars if cutoff <= bar.trade_date <= end]
    if not bars:
        raise SourceParseError("金价速查未覆盖请求区间")
    if folder is not None and diagnostics is not None:
        prune_failures(diagnostics)
        receipt = SourceFileReceipt.from_content(content)
        publish_source_json(folder / "jinjia-au9999.json", {
            "source": SOURCE, "url": URL, "instrument": "Au99.99", "unit": "人民币元/克",
            "fetched_at": fetched.isoformat(), "parser": "jinjia-au9999-v1",
            "sha256": receipt.sha256, "size": receipt.size, "rows": len(all_bars),
            "start": bars[0].trade_date.isoformat(), "end": bars[-1].trade_date.isoformat(),
            "count": len(bars), "bars": [bar.model_dump(mode="json") for bar in bars],
        })
    return bars
