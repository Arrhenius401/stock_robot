"""恒生公开月末加权市盈率快照，不推断历史分位。"""
import base64
import calendar
import json
import logging
import re
import sqlite3
import time
from datetime import date, datetime
from io import BytesIO
from zipfile import BadZipFile

import requests
from bs4 import BeautifulSoup
from openpyxl import load_workbook

from stock_robot.core.numbers import is_positive_finite
from stock_robot.data.cache.manager import CacheManager
from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.collection_state import ValueResult, make_record
from stock_robot.data.schemas import IndexValuationData
from stock_robot.data.storage.source_files import (
    SourceFileReceipt,
    ingest_source_file,
    keep_failure,
    prune_failures,
)

logger = logging.getLogger(__name__)
SOURCES = {"00001.00": ("hsi", "HSI", "Hang Seng Index"),
           "00014.00": ("hscei", "HSCEI", "Hang Seng China Enterprises Index"),
           "02083.00": ("hstech", "HSTECH", "Hang Seng TECH Index")}
HSI_MIRROR = "https://legulegu.com/stockdata/market/hsi"


def _workbook_values(content: bytes, sheet_name: str, index_name: str) -> dict[str, dict[str, float]]:
    # 先确认内容是可识别的工作簿，再以指定工作表的字段解析历史估值。
    if not content.startswith(b"PK"):
        raise ValueError("恒生估值响应不是 XLSX")
    try:
        book = load_workbook(BytesIO(content), read_only=True, data_only=True)
        try:
            if sheet_name not in book.sheetnames:
                raise ValueError("恒生估值工作表不匹配")
            rows = list(book[sheet_name].values)
        finally:
            book.close()
        if not rows or "MONTH-END WEIGHTED AVERAGE P/E RATIO" not in str(rows[0][0]):
            raise ValueError("恒生估值口径不匹配")
        header = rows[2] if len(rows) > 2 else ()
        if index_name not in header:
            raise ValueError("恒生估值指数身份不匹配")
        columns = [(str(name), i or 1) for i, name in enumerate(header) if name]
        histories: dict[str, dict[str, float]] = {name: {} for name, _ in columns}
        for row in rows[3:]:
            if not any(isinstance(v, (int, float)) for v in row[1:]):
                continue
            stamp = row[0]
            if isinstance(stamp, datetime):
                day = stamp.date()
            elif isinstance(stamp, date):
                day = stamp
            else:
                month = datetime.strptime(str(stamp).strip(), "%b %Y").astimezone()
                day = date(month.year, month.month, calendar.monthrange(month.year, month.month)[1])
            if day > datetime.now().astimezone().date():
                continue
            for name, column in columns:
                ratio = row[column]
                if ratio is None or ratio in ("-", "N/A"):
                    continue
                if not isinstance(ratio, (int, float)) or not is_positive_finite(ratio):
                    raise ValueError("恒生估值文件无效")
                key = str(day)
                if key in histories[name] and histories[name][key] != ratio:
                    raise ValueError("恒生月末估值存在冲突")
                histories[name][key] = float(ratio)
        if not histories[index_name]:
            raise ValueError("恒生估值无有效月末数据")
        return histories
    except (KeyError, IndexError, TypeError, OSError, BadZipFile) as exc:
        raise ValueError("恒生估值文件无效") from exc


def _parse_hsi_pe_history(content: bytes, sheet_name: str, index_name: str) -> dict[date, float]:
    return {date.fromisoformat(d): v for d, v in _workbook_values(content, sheet_name, index_name)[index_name].items()}


def parse_hsi_pe(content: bytes, sheet_name: str, index_name: str) -> tuple[date, float]:
    history = _parse_hsi_pe_history(content, sheet_name, index_name)
    latest = max(history)
    return latest, history[latest]


def _hsi_mirror(symbol: str, today: date) -> IndexValuationData:
    # 读取恒生镜像工作表前核对页面标题和表头，避免把错误页或其他指数数据当成估值。
    response = collection_get(HSI_MIRROR, headers={"User-Agent": "Mozilla/5.0"}, timeout=(4, 7))
    response.raise_for_status()
    page = BeautifulSoup(response.content, "html.parser")
    if page.title is None or page.title.get_text(strip=True) != "恒生指数市盈率_乐咕乐股网":
        raise ValueError("乐咕恒生指数身份不匹配")
    table = page.select_one("table#tableID")
    if table is None or [cell.get_text(strip=True) for cell in table.select("th")] != ["时间", "恒生指数", "市盈率（PE)"]:
        raise ValueError("乐咕恒生月末 PE 列不匹配")
    values: dict[date, float] = {}
    for row in table.select("tr"):
        cells = [cell.get_text(strip=True) for cell in row.select("td")]
        if len(cells) != 3:
            continue
        month = re.fullmatch(r"(\d{4})年(\d{1,2})月", cells[0])
        if month is None:
            continue
        year, number = map(int, month.groups())
        day = date(year, number, calendar.monthrange(year, number)[1])
        if not 0 <= (today - day).days <= 62:
            continue
        ratio = float(cells[-1])
        if not is_positive_finite(ratio) or values.setdefault(day, ratio) != ratio:
            raise ValueError("乐咕恒生月末 PE 金额无效或冲突")
    if not values:
        raise ValueError("乐咕恒生月末 PE 未更新")
    period = max(values)
    return IndexValuationData(
        symbol=symbol, date=period, pe_snapshot=values[period], pe_snapshot_period=period.strftime("%Y-%m"),
        pe_snapshot_basis="月末加权平均市盈率（乐咕乐股，同期已对照恒生官方表）",
        pe_snapshot_source_url=HSI_MIRROR, valuation_valid=False,
    )


def fetch_hsi_pe(symbol: str, code: str, cache: CacheManager, *, refresh: bool = False) -> ValueResult[IndexValuationData]:
    # 读取恒生指数官方估值工作簿，并用同一解析口径校验缓存和新下载内容。
    if isinstance(cache, CacheManager):
        prune_failures(cache.folder)
    source = SOURCES.get(code)
    if source is None:
        return ValueResult(None, make_record("恒生官方月末估值", "failed", error_kind="unavailable", error_message="未验证此指数的官方估值文件"))
    series, sheet, name = source
    url = f"https://www.hsi.com.hk/content/dam/wpb/hsil/index_operation/historical_pe/en_hk/{series}/{series}.xlsx"
    entry = cache.get_entry("hsi_pe", code, "xlsx")
    def parse(saved: str) -> IndexValuationData:
        payload = json.loads(saved)
        if payload["source"] != url or payload["version"] != 1:
            raise ValueError("恒生估值缓存身份无效")
        history = {date.fromisoformat(d): v for d, v in payload["values"][name].items()}
        if not history or not all(is_positive_finite(v) for v in history.values()):
            raise ValueError("恒生估值缓存无有效月末数据")
        day = max(history)
        value = history[day]
        month_only = code == "02083.00"
        return IndexValuationData(symbol=symbol, date=day, pe_snapshot=value, pe_snapshot_as_of=None if month_only else day,
            pe_snapshot_period=day.strftime("%Y-%m") if month_only else "",
            pe_snapshot_basis="月末加权平均市盈率", pe_snapshot_source_url=url, valuation_valid=False,
            monthly_pe=history if code in {"00001.00", "00014.00"} else {},
            monthly_valuation_source="恒生指数公司",
            valuation_notes=["官方月频快照，未提供可用于长期分位的完整历史"])
    def parse_workbook(raw: bytes, receipt: SourceFileReceipt) -> tuple[str, IndexValuationData]:
        values = _workbook_values(raw, sheet, name)
        saved = json.dumps({"version": 1, "source": url, "sha256": receipt.sha256,
                            "unit": "倍", "basis": "月末加权平均市盈率", "values": values}, ensure_ascii=False)
        return saved, parse(saved)

    def parse_download(raw: bytes, receipt: SourceFileReceipt) -> tuple[str, IndexValuationData]:
        try:
            return parse_workbook(raw, receipt)
        except ValueError as exc:
            keep_failure(cache.folder, "hsi_pe/" + code, str(exc), raw)
            raise

    old: IndexValuationData | None = None
    if entry:
        try:
            if entry.value.startswith("{"):
                old = parse(entry.value)
            else:
                legacy_entry = entry

                def publish_legacy(parsed: tuple[str, IndexValuationData], receipt: SourceFileReceipt) -> SourceFileReceipt:
                    nonlocal old
                    saved, old = parsed
                    cache.publish_source_snapshot("hsi_pe", code, "xlsx", saved,
                                                  legacy_entry.created_at, legacy_entry.ttl_seconds,
                                                  legacy_value=legacy_entry.value)
                    return receipt

                try:
                    ingest_source_file(base64.b64decode(entry.value, validate=True),
                                       parse=parse_workbook, publish=publish_legacy)
                except sqlite3.Error as error:
                    logger.warning("恒生估值迁移暂未写入，沿用原观测 %s：%s", code, error)
        except (ValueError, TypeError, KeyError):
            logger.warning("恒生估值缓存无效: %s", code)
    if old is not None and entry is not None and not refresh and time.time() - entry.created_at <= entry.ttl_seconds:
        return ValueResult(old, make_record("恒生官方月末估值", "complete", cache_status="cache",
            collected_at=datetime.fromtimestamp(entry.created_at).astimezone()))
    try:
        fetched = time.time()
        response = collection_get(url, timeout=10)
        response.raise_for_status()

        def publish_download(parsed: tuple[str, IndexValuationData], receipt: SourceFileReceipt) -> SourceFileReceipt:
            cache.publish_source_snapshot("hsi_pe", code, "xlsx", parsed[0], fetched, 86400)
            return receipt

        _, value = ingest_source_file(response.content, parse=parse_download, publish=publish_download)
        return ValueResult(value, make_record("恒生官方月末估值", "complete", collected_at=datetime.now().astimezone()))
    except Exception as exc:  # noqa: BLE001 — 官方网络及工作簿解析边界，失败保留旧快照
        logger.warning("恒生估值采集失败 %s: %s", code, exc)
        parse_reasons = {
            "恒生估值响应不是 XLSX", "恒生估值工作表不匹配", "恒生估值口径不匹配",
            "恒生估值指数身份不匹配", "恒生估值无有效月末数据", "恒生估值文件无效",
        }
        if isinstance(exc, ValueError) and str(exc) in parse_reasons:
            reason = str(exc)
        else:
            reason = "官方估值请求超时" if isinstance(exc, requests.exceptions.Timeout) else "官方估值请求失败"
        if code == "00001.00":
            try:
                current = datetime.now().astimezone()
                mirror = _hsi_mirror(symbol, current.date())
                if old is None or mirror.pe_snapshot_period > old.date.strftime("%Y-%m"):
                    return ValueResult(mirror, make_record("乐咕乐股恒生月末估值", "partial", collected_at=current,
                                       error_kind="fetch_failed", error_message=reason))
            except (requests.RequestException, OSError, ValueError, TypeError) as error:
                logger.warning("乐咕恒生估值备源不可用：%s", type(error).__name__)
        if old is not None and entry is not None:
            return ValueResult(old, make_record("恒生官方月末估值", "partial", cache_status="stale",
                collected_at=datetime.fromtimestamp(entry.created_at).astimezone(),
                error_kind="fetch_failed", error_message=f"刷新失败，保留原日期估值：{reason}"))
        return ValueResult(None, make_record("恒生官方月末估值", "failed", error_kind="fetch_failed", error_message=f"未取得有效官方估值：{reason}"))
