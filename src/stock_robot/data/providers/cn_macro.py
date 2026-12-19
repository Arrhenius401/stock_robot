"""A 股宏观指标的官方公开备源。"""
import re
from datetime import date
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from stock_robot.core.numbers import is_finite_number, parse_cn_number
from stock_robot.data.collection_runtime import get

PMI_SOURCE = "国家统计局"
SHIBOR_SOURCE = "中国货币网"
PMI_INDEX = "https://www.stats.gov.cn/sj/zxfb/"
SHIBOR_URL = "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-shibor/ShiborHis"
_PMI_TITLE = re.compile(r"(\d{4})年(\d{1,2})月中国采购经理指数运行情况")
_PMI_VALUE = re.compile(r"制造业采购经理指数[（(]\s*PMI\s*[）)]\s*为\s*(\d+(?:\.\d+)?)\s*%")


def pmi_period(value: str, today: date) -> str:
    matched = re.fullmatch(r"(\d{4})[-年]?(\d{1,2})(?:月份?|[-/]\d{1,2})?", value.strip())
    if matched is None:
        return ""
    year, month = map(int, matched.groups())
    if not 1 <= year <= 9999 or not 1 <= month <= 12:
        return ""
    period = date(year, month, 1)
    return period.strftime("%Y-%m") if period <= today else ""


def pmi(today: date) -> tuple[str, float]:
    # 从官方 PMI 目录识别有效发布期，再读取最近一期制造业数据。
    response = get(PMI_INDEX, timeout=(3, 4))
    response.raise_for_status()
    page = BeautifulSoup(response.content, "html.parser", from_encoding="utf-8")
    candidates = {}
    for anchor in page.find_all("a", href=True):
        matched = _PMI_TITLE.fullmatch(anchor.get_text(strip=True))
        if matched is None:
            continue
        url = urljoin(PMI_INDEX, str(anchor.get("href")))
        link = urlparse(url)
        if link.scheme != "https" or link.hostname != "www.stats.gov.cn":
            continue
        dated = re.fullmatch(r"/sj/zxfb/\d{6}/t(\d{8})_\d+\.html", link.path)
        if dated is None:
            continue
        published = date.fromisoformat(dated[1])
        period = pmi_period("-".join(matched.groups()), today)
        if period and published <= today:
            candidates[period] = url
    if not candidates:
        raise ValueError("国家统计局发布目录缺少制造业 PMI")
    period = max(candidates)
    response = get(candidates[period], timeout=(3, 4))
    response.raise_for_status()
    article = BeautifulSoup(response.content, "html.parser", from_encoding="utf-8")
    found = _PMI_VALUE.search(article.get_text(" ", strip=True))
    if found is None or not 0 < float(found[1]) < 100:
        raise ValueError("国家统计局正文缺少有效制造业 PMI")
    return period, float(found[1])


def shibor_3m(today: date) -> tuple[str, float]:
    # 逐条校验三个月期 Shibor 日期与数值，再选择可用的观察记录。
    response = get(SHIBOR_URL, params={"lang": "CN", "pageNo": 1, "pageSize": 20}, timeout=(3, 5))
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("records") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise TypeError("中国货币网缺少利率记录")
    observations: dict[date, float] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("showDateCN"), str):
            continue
        try:
            period = date.fromisoformat(row["showDateCN"])
        except ValueError:
            continue
        number = parse_cn_number(row.get("3M"))
        if period > today or period.weekday() >= 5 or number is None or not is_finite_number(number):
            continue
        if observations.setdefault(period, number) != number:
            raise ValueError("中国货币网同日报价值冲突")
    if not observations:
        raise ValueError("中国货币网缺少有效三个月期利率")
    observed = max(observations)
    return observed.isoformat(), float(observations[observed])
