"""按披露易公告标题核实停牌及业绩延期。只提供公告证据，不推断实时交易状态。"""

import json
import logging
import re
from datetime import date, datetime, timedelta
from html import unescape
from typing import Any

from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.collection_state import ValueResult, make_record
from stock_robot.data.providers.hk_announcements import (
    BASE,
    SOURCE,
    parse_announcements,
)
from stock_robot.data.providers.hk_news import HK_TZ

logger = logging.getLogger(__name__)
_YEAR = str.maketrans("零〇一二三四五六七八九", "00123456789")
_DELAY = re.compile(r"(?:延遲|延期|推遲)(?:刊發|公佈|公布|發表|披露)(20\d{2})年(中期|全年|年度|度)業績")
_UNCERTAIN = re.compile(r"可能|或會|預期|建議|擬於|考慮|風險|毋須|不會|無須|並無|否認")
_WITHDRAWN = re.compile(r"撤回|撤銷|撤消|作廢|取消|除牌|更正公告|澄清公告")
_RESULTS = re.compile(r"中期業績|全年業績|年度業績|末期業績|年報|中期報告|業績公告")
_NO_EVENT: dict[str, dict | None] = {"suspension": None, "delay": None}


def _issuer(code: str) -> tuple[int, str]:
    # 前缀搜索还会返回窝轮等其他代码，不能默认取第一项。
    response = collection_get(BASE + "/search/prefix.do", params={
        "callback": "callback", "lang": "ZH", "type": "A", "name": code, "market": "SEHK",
    }, timeout=5)
    response.raise_for_status()
    callback = re.fullmatch(r"callback\((.*)\);?", response.text.strip(), re.DOTALL)
    if not callback:
        raise ValueError("披露易代码查询格式异常")
    matches = [item for item in json.loads(callback[1])["stockInfo"] if item["code"] == code]
    if len(matches) != 1 or not matches[0]["name"].strip():
        raise ValueError("未唯一匹配证券代码")
    return int(matches[0]["stockId"]), matches[0]["name"].strip()


def _notices(code: str, end: date) -> ValueResult[list[dict[str, Any]]]:
    """只取一次标题列表。分页不完整、证券身份不清或无法排序时不采信旧公告。"""
    start = end - timedelta(days=300)
    try:
        stock_id, company = _issuer(code)
        response = collection_get(BASE + "/search/titleSearchServlet.do", params={
            "sortDir": "0", "sortByOptions": "DateTime", "category": "0", "market": "SEHK",
            "stockId": str(stock_id), "r": "1", "lang": "ZH", "rowRange": "100",
            "fromDate": start.strftime("%Y%m%d"), "toDate": end.strftime("%Y%m%d"),
            "searchType": "0", "documentType": "-1", "t1code": "-2", "t2Gcode": "-2",
            "t2code": "-2", "title": "",
        }, timeout=6)
        response.raise_for_status()
        payload = response.json()
        rows = json.loads(payload["result"])
        if (payload["hasNextRow"] is not False or int(payload["recordCnt"]) != len(rows)
                or len(rows) > 100 or any(row["STOCK_CODE"] != code or row["STOCK_NAME"].strip() != company
                                         or not isinstance(row.get("LONG_TEXT"), str) for row in rows)):
            raise ValueError("公告列表不完整或证券身份不一致")
        items = parse_announcements(payload, limit=100)
        if len(items) != len(rows):
            raise ValueError("公告日期或链接校验失败")
        now = datetime.now(HK_TZ)
        for item in items:
            if not re.fullmatch(re.escape(BASE) + r"/listedco/listconews/sehk/[\d/]+_c\.(?:pdf|html?)", item["url"]):
                raise ValueError("公告链接格式异常")
            item["company"] = company
            item["title"] = " ".join(unescape(item["title"]).split())
        valid = [item for item in items if start <= item["published_at"].date() <= end and item["published_at"] <= now]
        return ValueResult(valid, make_record(SOURCE, "complete" if valid else "empty", collected_at=now))
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        logger.warning("港股 %s 公告核验未完成：%s", code, type(exc).__name__)
        return ValueResult(None, make_record(SOURCE, "failed", error_kind="fetch_failed",
                                             error_message="未取得可核验的完整公告列表"))


def _period(title: str, category: str, latest: date | None, published: date) -> str | None:
    """只识别标题中明确延期的业绩期别；不将开会、寄发年报或潜在延期等同于业绩延期。"""
    if "延遲發表業績公告" not in category or re.search(r"(?:已|正式)(?:刊發|公佈|公布|發表|披露)", title):
        return None
    for clause in re.split(r"[；;。]", title.translate(_YEAR)):
        match = _DELAY.search(clause)
        if not match or _UNCERTAIN.search(clause):
            continue
        year = int(match[1])
        interim = match[2] == "中期"
        # 没有公司财年终止日时只识别年度/中期标签，不把推算日期作为公告数据输出。
        if year not in (published.year, published.year - 1):
            continue
        if latest and (latest >= published or latest.year > year
                       or (latest.year == year and latest.month >= (6 if interim else 12))):
            continue
        return f"{year}年{'中期' if interim else '年度'}"
    return None


def _matches_delay(title: str, delay: dict | None) -> bool:
    """不同年度或期别的公告不能解除已有延期。未标明期别的冲突仍从严处理。"""
    if delay is None:
        return True
    period = delay["period"]
    years = re.findall(r"(20\d{2})年", title.translate(_YEAR))
    if years and period[:4] not in years:
        return False
    interim = bool(re.search(r"中期業績|中期報告", title))
    annual = bool(re.search(r"全年業績|年度業績|末期業績|年報", title))
    return interim == annual or interim == period.endswith("中期")


def collect_disclosure_status(symbol: str, as_of: date, latest_fiscal: date | None) -> dict:
    """返回截止日可核验的最近两类公告，日期是公告日。None 仅表示无可靠证据。"""
    return disclosure_result(symbol, as_of, latest_fiscal).value or _NO_EVENT.copy()


def disclosure_result(symbol: str, as_of: date, latest_fiscal: date | None) -> ValueResult[dict]:
    """将未查到相关事件与公告采集失败分开记录。"""
    code = symbol.removesuffix(".HK")
    if not re.fullmatch(r"\d{5}", code):
        return ValueResult(None, make_record(SOURCE, "failed", error_kind="invalid_symbol"))
    end = min(as_of, datetime.now(HK_TZ).date())
    notices = _notices(code, end)
    result = _NO_EVENT.copy()
    blocked: dict[str, datetime] = {}
    # 按香港发布时间更新两类证据。同一时刻存在相反证据时，无论来源排序如何都不下结论。
    for item in sorted(notices.value or [], key=lambda v: v["published_at"]):
        stamp = item["published_at"]
        title = re.sub(r"\s+", "", item["title"])
        category = unescape(item["type"])
        evidence = {"source": SOURCE, "symbol": f"{code}.HK", "company": item["company"],
                    "title": item["title"], "date": stamp.date().isoformat(),
                    "published_at": stamp.isoformat(), "url": item["url"]}
        if _WITHDRAWN.search(title) or re.search(r"撤回|撤銷|作廢", category):
            # 取消会议、撤回其他议案不等于撤回停牌或延期。仅无法区分对象的公告撤回同时失效。
            generic = re.fullmatch(r"(?:撤回|撤銷|撤消|作廢|取消)(?:先前|此前|早前)?公告|更正公告|澄清公告", title)
            if generic or re.search(r"停牌|暫停買賣|復牌|除牌", title + category):
                result["suspension"] = None
                blocked["suspension"] = stamp
            if generic or ((_RESULTS.search(title) or "延遲發表業績公告" in category)
                           and _matches_delay(title, result["delay"])):
                result["delay"] = None
                blocked["delay"] = stamp
            continue
        # “復牌進度季度更新；及繼續暫停買賣”不是复牌，反之实际复牌或冲突标题使旧停牌证据失效。
        resumed = re.search(r"復牌(?!進度|指引|條件|計劃)|恢復(?:股份)?(?:買賣|交易)", title)
        if resumed or "復牌" in category or "恢復買賣" in category:
            result["suspension"] = None
            blocked["suspension"] = stamp
        elif ("停牌" in category and not _UNCERTAIN.search(title)
              and re.search(r"(?:繼續|持續)暫停買賣|^(?:交易所通告[-－])?(?:暫停買賣|停牌|短暫停牌)$", title)
              and blocked.get("suspension") != stamp):
            result["suspension"] = evidence
        period = _period(title, category, latest_fiscal, stamp.date())
        if period and blocked.get("delay") != stamp:
            result["delay"] = {**evidence, "period": period}
        elif ((_RESULTS.search(title) or re.search(r"中期業績|末期業績|年度業績|財務報表", category))
              and _matches_delay(title, result["delay"])):
            result["delay"] = None
            blocked["delay"] = stamp
    return ValueResult(result, notices.record)
