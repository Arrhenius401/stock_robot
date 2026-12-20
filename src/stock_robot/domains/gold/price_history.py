"""黄金收盘行情。仅在同一合约、同一计价单位和重叠行情一致时续接上金所历史。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

import requests

from stock_robot.domains.gold import sources
from stock_robot.domains.gold.models import GoldBar, GoldRules, GoldSeries
from stock_robot.domains.gold.policy import classify_gold
from stock_robot.domains.gold.sources import SourceParseError

_DAILY = "https://www.sge.com.cn/sjzx/quotation_daily_new"
_DAILY_EN = "https://en.sge.com.cn/data/data_daily_international_new"
_SINA = "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_XAU=/GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=XAU"
_HEADERS = (
    ["日期", "合约", "开盘价", "最高价", "最低价", "收盘价", "涨跌（元）"],
    ["Date", "Contract", "Open", "Highest", "Lowest", "Close", "Up/Down(yuan)"],
)
PRICE_ERRORS = {
    "timeout": "请求超时",
    "connection": "连接失败",
    "http": "服务返回异常",
    "invalid_data": "行情格式、合约或价格校验失败",
    "mismatch": "历史重叠数据缺失或不一致",
    "incomplete": "已收盘行情或历史样本不足",
}


class _Mismatch(SourceParseError):
    """出现可见缺口或修订时只接受全量核验，禁止拼接。"""


def _daily(url: str, start: date, end: date) -> list[GoldBar]:
    # 单页最多 20 行。本次只取 19 个自然日，避免分页截断；合约报价为人民币元/克。
    rows = sources._table_rows(sources._fetch(url, timeout=4))
    header = next((i for i, row in enumerate(rows) if row[:7] in _HEADERS), None)
    if header is None:
        raise SourceParseError("上金所日表字段不匹配")
    bars: list[GoldBar] = []
    changes: dict[date, float] = {}
    for row in rows[header + 1:]:
        if len(row) < 7 or row[1] != "Au99.99":
            raise SourceParseError("上金所合约不匹配")
        day = date.fromisoformat(row[0])
        if not start <= day <= end or day in changes:
            raise SourceParseError("日表日期重复或超出范围")
        bars.append(GoldBar(trade_date=day, open=sources._number(row[2]), high=sources._number(row[3]),
                            low=sources._number(row[4]), close=sources._number(row[5])))
        changes[day] = sources._number(row[6], positive=False)
    bars.sort(key=lambda bar: bar.trade_date)
    for previous, current in pairwise(bars):
        if abs(current.close - previous.close - changes[current.trade_date]) > 0.005:
            raise _Mismatch("相邻收盘价与公布涨跌额不符")
    if not bars:
        raise SourceParseError("上金所日表为空")
    return bars


def _extend(previous: GoldSeries, recent: list[GoldBar], start: date, cutoff: date) -> list[GoldBar]:
    old = {bar.trade_date: bar for bar in previous.bars if bar.trade_date >= cutoff}
    new = {bar.trade_date: bar for bar in recent}
    latest = max(old)
    overlap = {day: bar for day, bar in old.items() if day >= start}
    if not overlap or overlap != {day: bar for day, bar in new.items() if day <= latest}:
        raise _Mismatch("重叠区域不完整或行情有修订")
    return [old[day] for day in sorted(old)] + [bar for bar in recent if bar.trade_date > latest]


def _baseline(raw: dict[str, Any] | None, now: datetime, rules: GoldRules, start: date) -> GoldSeries | None:
    if not raw:
        return None
    try:
        old = GoldSeries.model_validate(raw)
        # 增量写入不延长全量校准周期。旧版完整缓存可用原采集时间作为首次校准时间。
        checked = datetime.fromisoformat(old.metadata.get("full_checked_at", old.fetched_at.isoformat()))
        if (old.key == "domestic" and old.name == "Au99.99" and old.parser in {"sge-json", "sge-daily"}
                and old.source_url == sources.SOURCE_INFO["domestic"][2]
                and old.as_of and old.as_of >= start and checked <= old.fetched_at <= now
                and 0 <= (now - checked).total_seconds() < rules.historical_cache_seconds
                and classify_gold(old, None, old.fetched_at, rules) == "complete"):
            return old
    except (ValueError, TypeError):
        return None
    return None


def _collect_domestic(
    series: GoldSeries, cutoff: date, rules: GoldRules, raw: dict[str, Any] | None,
    attempt: Callable[[str, Callable[[], list[GoldBar]]], list[GoldBar]],
) -> None:
    now = series.fetched_at
    local = now.astimezone(ZoneInfo("Asia/Shanghai"))
    end = local.date() - timedelta(days=int((local.hour, local.minute) < (15, 30)))
    start = end - timedelta(days=18)
    old = _baseline(raw, now, rules, start)
    query = f"?start_date={start}&end_date={end}&inst_ids=Au99.99"
    # 常规工作日只用来触发补查，不据此推断节假日或补造交易记录。
    weekday = end - timedelta(days=max(end.weekday() - 4, 0))
    attempts = series.metadata["price_attempts"]
    full_url = series.source_url
    paths = [("上金所历史日线", full_url), ("上金所中文日表", _DAILY), ("上金所英文日表", _DAILY_EN)]
    if old:
        paths = [("上金所日表增量", _DAILY), paths[0], paths[-1]]

    def read(url: str) -> list[GoldBar]:
        if url == full_url:
            bars = sources.parse_sge(sources._fetch(url, data={"instid": "Au99.99"}, timeout=7), start=cutoff)
            if bars[-1].trade_date > now.date():
                raise SourceParseError("上金所日线含未来日期")
            return [bar for bar in bars if bar.trade_date <= end]
        recent = _daily(url + query, start, end)
        return _extend(old, recent, start, cutoff) if old else recent

    # 每个接口独立验收，不能用随后超时、较旧或截断的全量响应覆盖已核对的增量。
    best: tuple[date, bool, int] | None = None
    for label, url in paths:
        if url != full_url and any(a.get("error_kind") == "mismatch" for a in attempts):
            break
        bars = attempt(label, lambda url=url: read(url))
        if not bars:
            continue
        candidate = series.model_copy(update={"bars": bars})
        complete = classify_gold(candidate, old, now, rules) == "complete"
        last = bars[-1].trade_date
        rank = (last, complete, len(bars))
        if best is None or rank > best:
            best = rank
            series.bars = bars
            series.metadata.pop("full_checked_at", None)
            if url == full_url:
                series.parser = "sge-json"
                series.metadata["request_url"] = url
                if complete:
                    series.metadata["full_checked_at"] = now.isoformat()
            else:
                series.parser = "sge-daily" if old else "sge-recent"
                series.metadata["request_url"] = url + query
                if old:
                    series.metadata["full_checked_at"] = old.metadata.get("full_checked_at", old.fetched_at.isoformat())
        # 冷启动的日表只能补近期价格，无需再请求同机构的另一份短日表。
        if last >= weekday and (complete or (not old and url != full_url)):
            break
        attempts[-1].update(status="partial", error_kind="incomplete")


def _try_backup(series: GoldSeries, cutoff: date, end: date, rules: GoldRules,
                history_dir: str | None, attempt: Callable) -> None:
    """只接替整段。主源仅有近期日表时，备源也不能倒退最新日期。"""
    from stock_robot.domains.gold import domestic_backup, international_backup

    latest = series.as_of
    expected = end - timedelta(days=max(end.weekday() - 4, 0))
    primary_complete = classify_gold(series, None, series.fetched_at, rules) == "complete"
    if latest and latest >= expected and primary_complete:
        return
    if series.key == "domestic":
        source, url, parser = domestic_backup.SOURCE, domestic_backup.URL, "eastmoney-au9999-csv"
        bars = attempt(source, lambda: domestic_backup.fetch_domestic(cutoff, end, history_dir=history_dir))
    else:
        source, url, parser = international_backup.SOURCE, international_backup.URL, "wscn-xauusd"
        bars = attempt(source, lambda: international_backup.fetch_international(cutoff, end))
    if not bars:
        return
    if series.key == "domestic" and series.bars:
        official = {bar.trade_date: bar for bar in series.bars}
        if any(bar.trade_date in official and official[bar.trade_date] != bar for bar in bars):
            series.metadata["price_attempts"][-1].update(status="rejected", error_kind="mismatch")
            return
    candidate = series.model_copy(update={"source": source, "source_url": url, "parser": parser, "bars": bars})
    state = classify_gold(candidate, None, series.fetched_at, rules)
    # 新一天的孤立报价不能替换仍在有效期内的完整历史，否则均线和区间表现会同时丢失。
    if (state == "failed" or (primary_complete and state != "complete")
            or (latest and bars[-1].trade_date < latest)
            or (latest == bars[-1].trade_date and len(bars) <= len(series.bars))):
        series.metadata["price_attempts"][-1].update(status="rejected", error_kind="incomplete")
        return
    series.source, series.source_url, series.parser, series.bars = source, url, parser, bars
    series.metadata.pop("full_checked_at", None)
    series.metadata.update(request_url=url, independent_backup=True)
    series.notes.append(f"整段使用{source}，未拼接其他报价")


def collect_prices(series: GoldSeries, cutoff: date, rules: GoldRules, raw: dict[str, Any] | None,
                   history_dir: str | None = None) -> None:
    """在原有单源进程预算内尝试补采或全量获取。诊断不携带请求参数及响应原文。"""
    now = series.fetched_at
    attempts: list[dict[str, str]] = []
    series.metadata["price_attempts"] = attempts

    def attempt(label: str, read: Callable[[], list[GoldBar]]) -> list[GoldBar]:
        try:
            bars = read()
            if not bars:
                raise SourceParseError("未取得已收盘日线")
        except _Mismatch:
            kind = "mismatch"
        except (requests.Timeout, TimeoutError):
            kind = "timeout"
        except requests.ConnectionError:
            kind = "connection"
        except requests.RequestException:
            kind = "http"
        except (ValueError, TypeError, OSError):
            kind = "invalid_data"
        else:
            attempts.append({"source": label, "status": "ok"})
            return bars
        attempts.append({"source": label, "status": "failed", "error_kind": kind})
        return []

    if series.key == "international":
        series.metadata["request_url"] = _SINA
        series.parser = "sina-jsonp"
        # AkShare 的外盘接口也是新浪同一日线服务。显式限时重试，避免将封装误作独立来源。
        completed = now.astimezone(ZoneInfo("America/New_York")).date() - timedelta(days=2)
        for label, suffix in (("新浪日线", ""), ("新浪同源重试", "&source=web")):
            bars = attempt(label, lambda suffix=suffix: sources.parse_sina(
                sources._fetch(_SINA + suffix, timeout=8), start=cutoff))
            if not bars:
                continue
            # 窗口不足时允许重试，但不得将两条不同历史混合或用更旧的响应覆盖。
            closed = [bar for bar in bars if bar.trade_date <= completed]
            prior = {bar.trade_date: bar for bar in series.bars if bar.trade_date <= completed}
            if prior and (not closed or closed[-1].trade_date < max(prior)
                          or any(prior.get(bar.trade_date, bar) != bar for bar in closed)):
                attempts[-1].update(status="failed", error_kind="mismatch")
                break
            candidate = series.model_copy(update={"bars": closed})
            if classify_gold(candidate, None, now, rules) == "complete":
                series.bars = closed
                break
            if not prior or (closed and closed[-1].trade_date > max(prior)):
                series.bars = closed
            attempts[-1].update(status="partial", error_kind="incomplete")
        _try_backup(series, cutoff, completed, rules, history_dir, attempt)
        if series.parser == "sina-jsonp":
            series.notes.append("新浪页面标注CFD参考行情，非官方基准价")
    else:
        _collect_domestic(series, cutoff, rules, raw, attempt)
        local = now.astimezone(ZoneInfo("Asia/Shanghai"))
        end = local.date() - timedelta(days=int((local.hour, local.minute) < (15, 30)))
        _try_backup(series, cutoff, end, rules, history_dir, attempt)
    if not series.bars:
        series.status = "unavailable"
