"""用恒生全市场日报补充已核验收盘记录的日内高低点。"""
import json
import logging
import math
import sqlite3
import zlib
from datetime import date
from io import BytesIO
from pathlib import Path

import pandas as pd
import requests
import xlrd

from stock_robot.core.config import Config
from stock_robot.core.paths import runtime_path
from stock_robot.data.cache.manager import CacheManager
from stock_robot.data.schemas import IndexClosePriceData, IndexRangePriceData
from stock_robot.data.storage.source_files import SourceFileReceipt, ingest_source_file
from stock_robot.domains.index.hk_daily import _BASE, _request

logger = logging.getLogger(__name__)

# 日报与官方历史接口对相同收益版本使用两种英文写法。
_REPORT_NAMES = {
    f"{code}.{suffix}": (f"Hang Seng Index - {sector} {history_version}",
                         f"Hang Seng Index - {sector} ({report_version})")
    for suffix, sector in (("01", "Finance"), ("02", "Utilities"), ("03", "Properties"), ("04", "Commerce & Industry"))
    for code, history_version, report_version in (
        ("10068", "Total Return Index", "Gross Total Return Index"),
        ("20068", "Net Total Return Index", "Net Total Return Index"),
    )
}
_REPORT_NAMES.update({
    "12083.00": ("Hang Seng TECH Index (Gross Total Return Index)", "Hang Seng TECH Index Total Return Index"),
    "22083.00": ("Hang Seng TECH Index (Net Total Return Index)", "Hang Seng TECH Index Net Total Return Index"),
})


def report_name(code: str, official_name: str) -> str:
    names = _REPORT_NAMES.get(code)
    return names[1] if names and names[0] == official_name else official_name


def read_ranges(content: bytes, day: date) -> list[tuple]:
    table = pd.read_excel(BytesIO(content), header=1)
    selected = table.loc[(table["Trade Date"] == int(day.strftime("%Y%m%d")))
                         & (table["Constituents Listing Place"] == "Hong Kong-listed")]
    selected = selected.drop_duplicates("Index", keep=False)
    result = []
    for name, low, close, high in selected[["Index", "Daily Low", "Index Close", "Daily High"]].itertuples(index=False, name=None):
        try:
            low, close, high = float(low), float(close), float(high)
        except (TypeError, ValueError):
            continue
        if isinstance(name, str) and 0 < low <= close <= high and math.isfinite(high):
            result.append((str(day), name, low, close, high))
    if not result:
        raise ValueError("恒生日报未提供对应交易日的香港上市指数区间")
    return result


def _connect(folder: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(runtime_path(folder, "hsi_daily_ranges.db", writable=True), timeout=5)
    conn.execute("CREATE TABLE IF NOT EXISTS ranges (day TEXT, name TEXT, low REAL, close REAL, high REAL, PRIMARY KEY(name,day))")
    conn.execute("CREATE INDEX IF NOT EXISTS ranges_day ON ranges(day)")
    conn.execute("""CREATE TABLE IF NOT EXISTS daily_sources (
        day TEXT, sha256 TEXT, resource TEXT NOT NULL, parser INTEGER NOT NULL,
        imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, observations INTEGER NOT NULL,
        cells BLOB NOT NULL, PRIMARY KEY(day, sha256))""")
    return conn


def workbook_cells(content: bytes) -> bytes:
    """保留工作表名、原始双语表头及所有单元格值，以便重算成交额等指标。"""
    book = xlrd.open_workbook(file_contents=content)
    data = {s.name: [s.row_values(i) for i in range(s.nrows)] for s in book.sheets()}
    return zlib.compress(json.dumps(data, ensure_ascii=False, allow_nan=False).encode())


def store_day(conn: sqlite3.Connection, day: date, content: bytes) -> None:
    def parse(raw: bytes, _: SourceFileReceipt) -> tuple[list[tuple], bytes]:
        return read_ranges(raw, day), workbook_cells(raw)

    def publish(parsed: tuple[list[tuple], bytes], receipt: SourceFileReceipt) -> SourceFileReceipt:
        rows, cells = parsed
        with conn:
            conn.execute("""INSERT OR IGNORE INTO daily_sources(day,sha256,resource,parser,observations,cells)
                           VALUES(?,?,?,1,?,?)""",
                         (str(day), receipt.sha256, _resource(day), len(rows), cells))
            conn.execute("DELETE FROM ranges WHERE day=?", (str(day),))
            conn.executemany("INSERT INTO ranges VALUES (?,?,?,?,?)", rows)
        return receipt

    ingest_source_file(content, parse=parse, publish=publish)


def _resource(day: date) -> str:
    month = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")[day.month - 1]
    filename = f"Index_Performance_Summary_{day.day}{month}{day:%y}.xls"
    return f"/public-website/webapp/contents/en/indexes/{filename}"


def _fetch_day(day: date) -> bytes:
    return _request(_BASE + "/content/gcs/download", resource=_resource(day)).content


def supplement_ranges(code: str, rows: list[IndexClosePriceData]) -> list[IndexClosePriceData]:
    # 用恒生官方历史补齐目标观察日所需的行情区间，保留已有行情记录的日期边界。
    if not rows:
        return rows
    folder = Config().config_dir
    cache = CacheManager(runtime_path(folder, "index_collection_cache.db"))
    raw = cache.get_stale("恒生官方历史", code, "v1")
    if not raw:
        return rows
    try:
        items = json.loads(raw)["data"]
        if len(items) != 1 or items[0]["indexCode"] != code:
            return rows
        name = report_name(code, items[0]["indexName"])
        conn = _connect(folder)
        try:
            day = rows[-1].trade_date
            if not conn.execute("SELECT 1 FROM ranges WHERE day=? LIMIT 1", (str(day),)).fetchone():
                try:
                    store_day(conn, day, _fetch_day(day))
                except (requests.RequestException, ValueError, OSError) as error:
                    logger.info("恒生日报 %s 更新失败：%s", day, error)
            ranges = {d: (low, close, high) for d, low, close, high in conn.execute(
                "SELECT day,low,close,high FROM ranges WHERE name=? AND day BETWEEN ? AND ?",
                (name, str(rows[0].trade_date), str(day)))}
        finally:
            conn.close()
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as error:
        logger.info("恒生日报区间未取得 %s：%s", code, error)
        return rows
    result = []
    for row in rows:
        values = ranges.get(str(row.trade_date))
        if values:
            low, close, high = values
            if low <= row.close <= high and abs(row.close - close) <= 0.005:
                ranged = IndexRangePriceData(**row.model_dump(), low=low, high=high)
                ranged._data_source = "恒生官方历史及全市场行情日报"
                result.append(ranged)
                continue
        result.append(row)
    return result


def backfill() -> None:
    """按恒生官方交易日回填近一年仍可公开下载的全市场日报。"""
    from stock_robot.domains.index.hk_official import HISTORY_URL, parse_history

    days = parse_history(_request(HISTORY_URL, data="valueHistoryPub", indexCodes="00001.00", language="en-hk").json(), "00001.00")
    conn = _connect(Config().config_dir)
    try:
        end = max(day for day, _ in days)
        for day, _ in sorted(days, reverse=True):
            if (end - day).days > 366:
                break
            if conn.execute("SELECT 1 FROM ranges WHERE day=? LIMIT 1", (str(day),)).fetchone():
                continue
            try:
                store_day(conn, day, _fetch_day(day))
            except (requests.RequestException, ValueError, KeyError, OSError) as error:
                logger.warning("历史日报未取得 %s：%s", day, error)
    finally:
        conn.close()


if __name__ == "__main__":
    backfill()
