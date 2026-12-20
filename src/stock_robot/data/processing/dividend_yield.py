"""三市场个股股息率：优先使用可直接核验的公开字段，并保留来源与口径。"""
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from io import StringIO
from typing import Any
from zoneinfo import ZoneInfo

import akshare as ak
import requests
from pandas import isna, read_html

from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.providers.hk_eastmoney import finite_number

logger = logging.getLogger(__name__)
A_SOURCE = "东方财富分红送配"
SINA_DIVIDEND_SOURCE = "新浪分红明细"
SINA_CLOSE_SOURCE = "新浪不复权收盘"
HK_SOURCE = "东方财富港股F10"
US_SOURCE = "腾讯美股快照"
HK_HISTORY_SOURCE = "新浪港股分红明细／腾讯港股不复权收盘"
US_YIELD_SOURCE = "Nasdaq 年化股息及常规行情"


@dataclass(frozen=True)
class DividendYield:
    value: float | None
    as_of: date | None
    source: str
    basis: str
    reason: str = ""


def _date(value: Any) -> date | None:
    if isna(value):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


_STOCK_ONLY = re.compile(r"10(?:[送转]\d+(?:\.\d+)?股?)+")

A_TTM_BASIS = "近12个月已实施且除息的每股现金分红／不复权收盘价"


def a_share_dividend_records(symbol: str) -> list[dict[str, Any]]:
    """区分东财明确无记录和接口失败。"""
    try:
        frame: Any = ak.stock_fhps_detail_em(symbol=symbol)
    except (KeyError, TypeError, ValueError):
        response = collection_get(
            "https://datacenter-web.eastmoney.com/api/data/v1/get",
            params={
                "reportName": "RPT_SHAREBONUS_DET", "columns": "ALL", "source": "WEB", "client": "WEB",
                "pageSize": "1", "filter": f'(SECURITY_CODE="{symbol}")',
            },
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("code") == 9201 and payload.get("message") == "返回数据为空":
            return []
        raise
    return frame.to_dict("records")


def _previous_year(day: date) -> date:
    try:
        return day.replace(year=day.year - 1)
    except ValueError:
        return day.replace(year=day.year - 1, day=28)


def _sina_dividends(symbol: str, as_of: date) -> list[dict[str, Any]]:
    # 先核验响应确实属于请求股票，再按除息日筛选派息。要求历史覆盖计算窗口的起点。
    if not re.fullmatch(r"\d{6}", symbol):
        raise ValueError("无效 A 股代码")
    response = collection_get(
        f"https://vip.stock.finance.sina.com.cn/corp/go.php/vISSUE_ShareBonus/stockid/{symbol}.phtml",
        timeout=(4, 8), headers={"Referer": "https://finance.sina.com.cn/", "User-Agent": "Mozilla/5.0"},
    )
    response.raise_for_status()
    if not response.url.endswith(f"/stockid/{symbol}.phtml"):
        raise ValueError("新浪分红证券标识不匹配")
    html = response.content.decode("gb18030")
    frames = read_html(StringIO(html), attrs={"id": "sharebonus_1"})
    if len(frames) != 1:
        raise ValueError("新浪分红缺少唯一明细表")
    start = _previous_year(as_of)
    history_starts_before_window = False
    amounts: dict[date, float] = {}
    for row in frames[0].to_dict("records"):
        announced = _date(row[("分红", "公告日期", "公告日期")])
        if announced is None:
            raise ValueError("新浪分红公告日期无效")
        if announced > as_of:
            continue
        history_starts_before_window |= announced <= start
        status = str(row[("分红", "进度", "进度")]).strip()
        if status not in {"实施", "实施分配"}:
            if status not in {"预案", "股东大会通过", "董事会通过", "不分配", "取消"} and announced > start:
                raise ValueError("新浪分红实施状态未核实")
            continue
        ex_date = _date(row[("分红", "除权除息日", "除权除息日")])
        cash = finite_number(row[("分红", "分红方案(每10股)", "派息(税前)(元)")])
        if ex_date is None and cash != 0:
            raise ValueError("新浪已实施分红缺少除息日")
        if ex_date is None or not start < ex_date <= as_of:
            continue
        if cash is None or cash < 0:
            raise ValueError("新浪已实施现金分红金额无效")
        if amounts.setdefault(ex_date, cash) != cash:
            raise ValueError("新浪同一除息日的金额冲突")
    if not history_starts_before_window or not any(amounts.values()):
        raise ValueError("新浪明细未能核实近十二个月实施记录")
    return [{"方案进度": "实施分配", "现金分红-现金分红比例": cash, "除权除息日": day}
            for day, cash in amounts.items()]


def a_share_dividend_yield(
    symbol: str, *, as_of: date, close: float | None, close_source: str = SINA_CLOSE_SOURCE,
) -> DividendYield:
    """用除息日过滤已实施方案，东财现金分红比例为每十股金额。"""
    if close is None or close <= 0:
        return DividendYield(None, None, A_SOURCE, "", "缺少不复权收盘价")
    try:
        rows = a_share_dividend_records(symbol)
    except Exception as error:  # noqa: BLE001 — 第三方分红接口边界
        logger.warning("A 股股息率获取失败 %s: %s", symbol, type(error).__name__)
        primary = DividendYield(None, None, A_SOURCE, "", "东财分红送配暂不可用")
    else:
        primary = a_share_dividend_yield_from_records(rows, as_of=as_of, close=close, close_source=close_source)
        if primary.value is not None:
            return primary
    try:
        backup = _sina_dividends(symbol, as_of)
    except Exception as error:  # noqa: BLE001 — 第三方分红页面和字段解析边界
        logger.warning("新浪分红明细不可用 %s: %s", symbol, type(error).__name__)
        return DividendYield(None, None, primary.source, "", f"{primary.reason}，新浪实施记录未核实")
    return a_share_dividend_yield_from_records(
        backup, as_of=as_of, close=close, dividend_source=SINA_DIVIDEND_SOURCE, close_source=close_source,
    )


def a_share_dividend_yield_from_records(
    rows: list[dict[str, Any]], *, as_of: date, close: float,
    dividend_source: str = A_SOURCE, close_source: str = SINA_CLOSE_SOURCE,
) -> DividendYield:
    """以同一计算口径处理正式报告和缓存的历史分红明细。"""
    start = _previous_year(as_of)
    total = 0.0
    for row in rows:
        if str(row.get("方案进度") or "").strip() != "实施分配":
            continue
        cash = finite_number(row.get("现金分红-现金分红比例"))
        description = str(row.get("现金分红-现金分红比例描述") or "").strip()
        if cash is None and _STOCK_ONLY.fullmatch(description):
            cash = 0.0
        day = _date(row.get("除权除息日"))
        if (day is None and cash != 0) or (day is not None and start < day <= as_of and cash is None):
            return DividendYield(None, None, dividend_source, "", "已实施方案的现金金额或除息日不完整")
        if day is not None and start < day <= as_of and cash is not None:
            total += cash / 10
    return DividendYield(total / close * 100, as_of, dividend_source + "／" + close_source, A_TTM_BASIS)


def _hk_f10_dividend_yield(code: str) -> DividendYield:
    """东财港股 F10 报告期股息率；字段单位已为百分比。"""
    try:
        response = collection_get(
            "https://datacenter.eastmoney.com/securities/api/data/v1/get",
            params={
                "reportName": "RPT_HKF10_FN_MAININDICATOR",
                "columns": "SECUCODE,SECURITY_CODE,REPORT_DATE,DIVIDEND_RATE",
                "filter": f'(SECUCODE="{code}.HK")',
                "pageNumber": 1,
                "pageSize": 20,
                "sortColumns": "REPORT_DATE",
                "sortTypes": -1,
                "source": "F10",
                "client": "PC",
            },
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
        result = payload.get("result") if isinstance(payload, dict) and payload.get("success") is True else None
        rows = result.get("data") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            raise TypeError("港股 F10 股息率响应失败")
    except (requests.RequestException, ValueError, TypeError) as error:
        logger.warning("港股股息率获取失败 %s: %s", code, type(error).__name__)
        return DividendYield(None, None, HK_SOURCE, "", "东财港股F10股息率暂不可用")
    candidates: list[tuple[date, float]] = []
    for row in rows:
        if not isinstance(row, dict) or str(row.get("SECUCODE") or "") != f"{code}.HK":
            continue
        value = finite_number(row.get("DIVIDEND_RATE"))
        day = _date(row.get("REPORT_DATE"))
        if value is None or value < 0 or day is None:
            continue
        candidates.append((day, value))
    if not candidates:
        return DividendYield(None, None, HK_SOURCE, "", "港股F10未提供有效股息率")
    day, value = max(candidates, key=lambda item: item[0])
    return DividendYield(value, day, HK_SOURCE, "东财F10报告期股息率（口径未声明）")


def _hk_sina_dividend_amount(code: str, as_of: date) -> float:
    # 核对港股派息页面的标的和表结构，再按日期汇总可确认的金额，并记录历史覆盖边界。
    url = f"https://stock.finance.sina.com.cn/hkstock/dividends/{int(code)}.html"
    response = collection_get(url, timeout=(4, 8))
    response.raise_for_status()
    html = response.content.decode("gb18030")
    if response.url != url or not re.search(rf"<title>[^<]+\({code}\)_分红派息_", html):
        raise ValueError("新浪港股分红证券身份不匹配")
    tables = read_html(StringIO(html), attrs={"class": "tab05"}, header=0)
    expected = {"公布日期", "派息内容", "方式", "除净日", "派息日期"}
    if len(tables) != 1 or not expected <= set(tables[0].columns):
        raise ValueError("新浪港股分红表缺失或格式错误")
    start = _previous_year(as_of)
    periods: list[date] = []
    covered = False
    amounts: dict[date, tuple[date, float]] = {}
    for row in tables[0].to_dict("records"):
        period = _date(row["公布日期"])
        if period is None:
            raise ValueError("新浪港股分红缺少期间")
        periods.append(period)
        description = str(row["派息内容"]).strip()
        if description == "不派息":
            continue
        ex_date, paid_on = _date(row["除净日"]), _date(row["派息日期"])
        if ex_date is None or paid_on is None or paid_on < ex_date:
            if period > start:
                raise ValueError("新浪港股分红缺少可核实的实施日期")
            continue
        covered |= ex_date <= start
        if not start < ex_date <= paid_on <= as_of:
            continue
        match = re.fullmatch(
            r"(?:末期|中期|特别|第[一二三四]季度)(?:股息|息)(\d+(?:\.\d+)?)港元;?(?:相当于\d+(?:\.\d+)?人民币;?)?",
            description,
        )
        if row["方式"] != "现金" or match is None:
            raise ValueError("新浪港股分红存在未核实的每股港元金额")
        amount = finite_number(match[1])
        if amount is None or amount <= 0 or amounts.setdefault(ex_date, (paid_on, amount)) != (paid_on, amount):
            raise ValueError("新浪港股分红同日记录冲突或金额无效")
    if not covered or not amounts or not any(0 <= (as_of - period).days <= 270 for period in periods):
        raise ValueError("新浪港股分红缺少近十二个月覆盖证据")
    return sum(amount for _, amount in amounts.values())


def hk_dividend_yield(code: str) -> DividendYield:
    # 优先使用港股股息率主源，主源无法给值时才按可确认的分派和收盘价补算。
    primary = _hk_f10_dividend_yield(code)
    if primary.value is not None or not re.fullmatch(r"\d{5}", code) or not 1 <= int(code) <= 2799:
        return primary
    from stock_robot.data.providers.hk_alternatives import tencent_history

    today = datetime.now(ZoneInfo("Asia/Hong_Kong")).date()
    cutoff = today - timedelta(days=1)
    start = cutoff - timedelta(days=7)
    try:
        closes: dict[date, float] = {}
        for row in tencent_history(code, start.isoformat(), cutoff.isoformat(), 10):
            day, close = _date(row[0]), finite_number(row[2])
            if (day is not None and start <= day <= cutoff and close is not None and close > 0
                    and closes.setdefault(day, close) != close):
                raise ValueError("腾讯同日港股收盘价冲突")
        if not closes:
            return DividendYield(None, None, primary.source, "", "缺少近期有效的不复权收盘价，暂无法计算股息率")
        as_of = max(closes)
        amount = _hk_sina_dividend_amount(code, as_of)
    except Exception as error:  # noqa: BLE001 — 第三方分红页面及行情接口独立降级
        logger.warning("港股股息率备源不可用 %s: %s", code, type(error).__name__)
        return DividendYield(None, None, primary.source, "", f"{primary.reason}，备源金额或行情未核实")
    return DividendYield(amount / closes[as_of] * 100, as_of, HK_HISTORY_SOURCE,
                         "近12个月已除净且派发的每股港元现金股息／港元不复权收盘价")


def _tencent_us_dividend_yield(ticker: str) -> DividendYield:
    """腾讯美股快照第 52 位为股息率百分比；校验代码、币种与行情时间。"""
    # 2026-11-24 实测 AAPL/MSFT/JPM/KO/XOM/PG 的字段 52 与公开股息率一致；
    # 这是未文档化第三方字段，口径未声明，报告必须保留来源与日期。
    try:
        response = collection_get(f"https://qt.gtimg.cn/q=us{ticker}", timeout=10)
        response.raise_for_status()
        text = response.content.decode("gbk", errors="replace")
        matched = re.search(rf'v_us{re.escape(ticker)}="([^"]*)"', text, re.IGNORECASE)
        if matched is None:
            raise ValueError("腾讯美股快照代码不匹配")
        fields = matched.group(1).split("~")
        if len(fields) < 53 or fields[35] != "USD":
            raise ValueError("腾讯美股快照字段不足或币种不是 USD")
        expected = ticker.upper().replace("_", ".").split(".")[0]
        actual = fields[2].upper().replace("_", ".").split(".")[0]
        if actual != expected:
            raise ValueError("腾讯美股快照证券身份不匹配")
        quoted_at = _date(fields[30][:10])
        value = finite_number(fields[52])
        if quoted_at is None or value is None or value < 0:
            raise ValueError("腾讯美股快照股息率或行情日期无效")
    except (requests.RequestException, ValueError, TypeError, IndexError) as error:
        logger.warning("美股股息率获取失败 %s: %s", ticker, type(error).__name__)
        return DividendYield(None, None, US_SOURCE, "", "腾讯美股快照股息率暂不可用")
    return DividendYield(value, quoted_at, US_SOURCE, "腾讯美股快照股息率字段（口径未声明）")


def us_dividend_yield(ticker: str) -> DividendYield:
    primary = _tencent_us_dividend_yield(ticker)
    if primary.value is not None:
        return primary
    from stock_robot.data.providers.us_nasdaq import indicated_dividend_yield
    from stock_robot.data.providers.us_stock import US_TZ

    try:
        value, stamp = indicated_dividend_yield(ticker, now=datetime.now(US_TZ))
    except (requests.RequestException, OSError, ValueError, TypeError) as error:
        logger.warning("Nasdaq 股息率备源不可用 %s: %s", ticker, type(error).__name__)
        return DividendYield(None, None, primary.source, "", f"{primary.reason}，Nasdaq 年化股息或行情未核实")
    return DividendYield(value, stamp.date(), US_YIELD_SOURCE, "美元年化现金股息／美元常规时段价格（指示股息率）")
