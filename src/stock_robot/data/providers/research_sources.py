"""最近收盘研究的公开数据源。只返回身份和观察日期核对过的数据。"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from threading import Event
from typing import Any

import requests

from stock_robot.data.collection_runtime import CollectionRuntime, request_timeout
from stock_robot.data.providers.a_financial_sources import _EM_MAIN, _em_rows, _market
from stock_robot.data.providers.deep_research import positive
from stock_robot.data.storage.financial_history import normalize
from stock_robot.data.storage.source_files import keep_failure
from stock_robot.domains.radar.provider_request import (
    ProviderRequestError,
    bounded_provider_call,
)

CHINA = timezone(timedelta(hours=8))
CSI = "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/cons/000300cons.xls"
SW = "https://www.swsresearch.com/swindex/pdf/SwClass2021/"
FILES = ("StockClassifyUse_stock.xls", "SwClassCode_2021.xls")
BONUS = "https://datacenter-web.eastmoney.com/api/data/v1/get"
INDEX = "sh.000300"


def _bao_query(start: str, end: str, symbols: list[str]) -> dict:
    """子进程内共用一次匿名会话，逐页读完，避免只拿到首段行情。"""
    import baostock as bs

    def rows(result):
        if result is None:
            raise ConnectionError("BaoStock 拒绝请求")
        output = []
        while result.next():
            output.append(result.get_row_data())
        if result.error_code != "0":
            raise ConnectionError(f"BaoStock 查询失败 {result.error_code}")
        return output

    with redirect_stdout(StringIO()):
        if bs.login().error_code != "0":
            raise ConnectionError("BaoStock 登录失败")
    try:
        if not symbols:
            return dict(rows(bs.query_trade_dates(start_date=start, end_date=end)))
        result = {}
        for symbol in symbols:
            fields = "date,code,close,volume"
            if symbol != INDEX:
                fields += ",tradestatus,peTTM,pbMRQ"
            result[symbol] = rows(
                bs.query_history_k_data_plus(
                    symbol,
                    fields,
                    start_date=start,
                    end_date=end,
                    frequency="d",
                    adjustflag="3",
                )
            )
        return result
    finally:
        with redirect_stdout(StringIO()):
            bs.logout()


def bao(start: str, end: str, symbols: list[str]) -> dict:
    for attempt in range(2):
        try:
            return bounded_provider_call(
                __name__, "_bao_query", args=(start, end, symbols), timeout=15
            )
        except ProviderRequestError as exc:
            if attempt or request_timeout(2) < 2:
                raise ProviderRequestError(f"BaoStock {start} 至 {end} {exc}") from exc
            time.sleep(2)
    raise RuntimeError("BaoStock 请求未执行")


def trade_day(calendar: dict, now: datetime) -> str:
    now = now.astimezone(CHINA)
    d = now.date()
    if now.hour < 15:
        d -= timedelta(days=1)
    for _ in range(32):
        status = calendar.get(d.isoformat())
        if status == "1":
            return d.isoformat()
        if status != "0":
            break
        d -= timedelta(days=1)
    raise ValueError("交易日历不完整，无法确定最近收盘日")


def ticker(code: str) -> str:
    return f"{_market(code)}.{code}"


def prices(symbol: str, rows: list, start: str, day: str) -> dict:
    """只收不复权行情，显式记录停牌，不能以前收代替当日收盘。"""
    result = {}
    for row in rows:
        d, actual, close, volume, *other = row
        if (
            not start <= d <= day
            or d in result
            or actual != symbol
            or date.fromisoformat(d).isoformat() != d
        ):
            raise ValueError("行情日期或代码异常")
        if symbol == INDEX:
            pe = pb = None
        else:
            status, pe, pb = other
            if status not in ("0", "1"):
                raise ValueError("交易状态异常")
            if status == "0" or float(volume or 0) == 0:
                result[d] = None
                continue
            if not math.isfinite(float(volume)) or float(volume) < 0:
                raise ValueError("成交量异常")
        if not math.isfinite(positive(close)):
            raise ValueError("无有效收盘价")
        for multiple in (pe, pb):
            if multiple not in ("", None) and not math.isfinite(float(multiple)):
                raise ValueError("估值倍数异常")
        result[d] = [close, pe, pb]
    if day not in result:
        raise ValueError(f"{symbol} 尚未取得 {day} 的收盘行情")
    return result


def _sheet(raw: bytes):
    import xlrd

    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("表格超过 8 MiB")
    try:
        return xlrd.open_workbook(file_contents=raw).sheet_by_index(0)
    except xlrd.biffh.XLRDError as exc:
        raise ValueError("来源文件不是可读的工作表") from exc


def constituents(raw: bytes, day: str) -> dict:
    # 校验官方成分表的表头和股票数量，再建立代码到公司名称的映射。
    sheet = _sheet(raw)
    headers = sheet.row_values(0)
    if not all(
        str(headers[i]).startswith(name)
        for i, name in [
            (0, "日期"),
            (1, "指数代码"),
            (4, "成份券代码"),
            (5, "成份券名称"),
        ]
    ):
        raise ValueError("中证成分表列定义变化")
    members = {}
    for i in range(1, sheet.nrows):
        d, index, _, _, code, name = sheet.row_values(i)[:6]
        if d != day.replace("-", "") or index != "000300":
            raise ValueError(f"中证成分表日期或指数不符，要求 {day} 沪深 300")
        if (
            not re.fullmatch("[036][0-9]{5}", code)
            or not name.strip()
            or code in members
        ):
            raise ValueError("成分股身份异常")
        members[code] = name.strip()
    if len(members) != 300:
        raise ValueError("当日成分股数量不等于 300")
    return members


def industries(history: bytes, taxonomy: bytes, day: str, members: dict) -> dict:
    # 将行业代码表与历史归属表关联，并用工作簿自身的日期格式解析行业变更时间。
    import xlrd

    table, codes = _sheet(history), _sheet(taxonomy)
    if table.row_values(0)[:4] != [
        "股票代码",
        "计入日期",
        "行业代码",
        "更新日期",
    ] or codes.row_values(0)[:2] != ["行业代码", "一级行业名称"]:
        raise ValueError("申万原表列定义变化")
    names = dict(zip(codes.col_values(0)[1:], codes.col_values(1)[1:]))
    if table.book is None:
        raise ValueError("申万日期格式未知")
    datemode = table.book.datemode

    def stamp(value):
        return xlrd.xldate_as_datetime(value, datemode).date().isoformat()

    last = max(stamp(v) for v in table.col_values(3)[1:])
    if not 0 <= (date.fromisoformat(day) - date.fromisoformat(last)).days <= 30:
        raise ValueError(f"申万行业表更新日 {last} 不在收盘日前 30 天内")
    latest: dict[str, tuple[str, set[str]]] = {}
    for i in range(1, table.nrows):
        code, when, key, _ = table.row_values(i)[:4]
        if code not in members:
            continue
        d = stamp(when)
        if d > day:
            continue
        if code not in latest or d > latest[code][0]:
            latest[code] = (d, set())
        if latest[code][0] == d:
            latest[code][1].add(names.get(key, ""))
    if latest.keys() != members.keys() or any(
        len(v) != 1 or "" in v for _, v in latest.values()
    ):
        raise ValueError("申万一级行业存在冲突或未覆盖全部当日成分股")
    return {
        "updated": last,
        "groups": {c: next(iter(v)) for c, (_, v) in latest.items()},
    }


def reports(code: str, day: str, payload: dict) -> list[str]:
    rows = _em_rows(payload, code, main=True)
    visible = []
    for period, row in sorted(rows.items(), reverse=True):
        notice = (row["NOTICE_DATE"] or "")[:10]
        date.fromisoformat(notice)
        if notice >= day:
            continue
        raw = json.dumps(row, ensure_ascii=False, allow_nan=False)
        normalize(
            code, str(period), notice, (row.get("UPDATE_DATE") or "")[:10] or None, raw
        )
        visible.append(raw)
        if len(visible) == 26:
            break
    if not visible:
        raise ValueError(f"{code} 缺少收盘日前已公告的财报")
    return visible


def payouts(code: str, day: str, payload: dict) -> dict:
    # 将派息记录筛到指定观察日，按期间累计可用金额并去除重复条目。
    if payload.get("code") == 9201 and payload.get("message") == "返回数据为空":
        return {}
    result = payload["result"]
    if (
        not payload.get("success")
        or result["pages"] != 1
        or result["count"] != len(result["data"])
    ):
        raise ValueError("分红送转记录不完整")
    amounts: dict[str, list[float]] = {}
    seen = set()
    for row in result["data"]:
        if row["SECURITY_CODE"] != code:
            raise ValueError("分红证券代码不符")
        d = (row["EX_DIVIDEND_DATE"] or "")[:10]
        if (
            row["ASSIGN_PROGRESS"] != "实施分配"
            or not d
            or date.fromisoformat(d) > date.fromisoformat(day)
        ):
            continue
        key = (row["REPORT_DATE"], d)
        if key in seen:
            raise ValueError("分红记录重复")
        seen.add(key)
        values = amounts.setdefault(d, [0.0, 0.0])
        for i, field in enumerate(("PRETAX_BONUS_RMB", "BONUS_IT_RATIO")):
            amount = float(row[field] or 0) / 10
            if not math.isfinite(amount) or amount < 0:
                raise ValueError("分红送转数值异常")
            values[i] += amount
    return dict(sorted(amounts.items()))


class Sources:
    """共享公开 HTTP 执行器。限流时停止本批的同源请求。"""

    def __init__(
        self, runtime: CollectionRuntime, deadline: float, state: Path | None = None
    ):
        self.state = state
        self.runtime = runtime
        self.deadline = deadline
        self.members: dict[str, str] = {}
        self.limited = {key: Event() for key in ("中证", "申万", "东方财富")}

    def fetch(self, provider: str, url: str, params: dict | None = None) -> bytes:
        # 带来源标识执行请求，暂时性错误后使用有限次数重试，最终错误交给上层记录。
        for attempt in range(2):
            if self.limited[provider].is_set():
                raise ValueError(f"{provider} 本批已限流")
            try:
                r = self.runtime.call_bounded(
                    lambda: self.runtime.get(
                        url, params=params, timeout=15, allow_redirects=False
                    ),
                    min(self.deadline, time.monotonic() + 15),
                )
                if r.status_code != 200:
                    raise ValueError(f"{provider} 响应状态 {r.status_code}")
                return r.content
            except (requests.RequestException, TimeoutError) as exc:
                if (
                    isinstance(exc, requests.RequestException)
                    and exc.response is not None
                    and exc.response.status_code == 429
                ):
                    self.limited[provider].set()
                    raise ValueError(f"{provider} 请求限流") from exc
                if isinstance(exc, requests.exceptions.SSLError):
                    raise ConnectionError(f"{provider}在线文件证书校验失败") from exc
                if attempt or time.monotonic() + 2 >= self.deadline:
                    raise ValueError(
                        f"{provider} 请求失败（{type(exc).__name__}）"
                    ) from exc
                time.sleep(2)
        raise RuntimeError("来源请求未执行")

    def download(self, kind: str, code: str, day: str) -> tuple[Any, dict]:
        # 根据资料类型请求对应来源，再将解析结果与本次源文件凭据一起返回。
        if kind == "members":
            raw = self.fetch("中证", CSI)
            try:
                return constituents(raw, day), receipt(CSI, raw)
            except (ValueError, IndexError, TypeError, OverflowError) as exc:
                if self.state:
                    keep_failure(self.state, CSI, type(exc).__name__, raw)
                raise
        if kind == "industry":
            raw, names = (self.fetch("申万", SW + name) for name in FILES)
            try:
                return industries(raw, names, day, self.members), {
                    k: receipt(SW + k, v) for k, v in zip(FILES, (raw, names))
                }
            except (ValueError, IndexError, TypeError, OverflowError) as exc:
                if self.state:
                    for name, value in zip(FILES, (raw, names)):
                        keep_failure(self.state, SW + name, type(exc).__name__, value)
                raise
        if kind == "finance":
            params = {
                "type": "RPT_F10_FINANCE_MAINFINADATA",
                "sty": "ALL",
                "filter": f'(SECUCODE="{code}.{_market(code).upper()}")',
                "p": "1",
                "ps": "32",
                "sr": "-1",
                "st": "REPORT_DATE",
                "source": "HSF10",
                "client": "PC",
            }
            raw = self.fetch("东方财富", _EM_MAIN, params)
            return reports(code, day, json.loads(raw)), receipt(_EM_MAIN, raw, params)
        if kind != "dividend":
            raise ValueError("采集类型不明确")
        params = {
            "reportName": "RPT_SHAREBONUS_DET",
            "columns": "ALL",
            "source": "WEB",
            "client": "WEB",
            "filter": f'(SECURITY_CODE="{code}")',
            "pageNumber": 1,
            "pageSize": 500,
            "sortColumns": "REPORT_DATE",
            "sortTypes": "-1",
        }
        raw = self.fetch("东方财富", BONUS, params)
        return payouts(code, day, json.loads(raw)), receipt(BONUS, raw, params)


def receipt(url: str, raw: bytes, params: dict | None = None) -> dict:
    return {
        "url": url,
        "params": params,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
    }
