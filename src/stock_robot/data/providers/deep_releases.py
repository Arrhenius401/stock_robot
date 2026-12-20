"""只为深度回放补查往年同一财季原报。失败的期间不替换为今天的修订版。"""

import hashlib
import json
import logging
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from time import monotonic

from stock_robot.data.collection_state import ValueResult, make_record
from stock_robot.data.providers.a_announcements import CONTENT_URL
from stock_robot.data.providers.deep_facts import Facts, Period, Releases
from stock_robot.data.providers.deep_hk import original
from stock_robot.data.providers.deep_holding import month
from stock_robot.data.providers.research_sources import CHINA, Sources

logger = logging.getLogger(__name__)
LIST_URL = "https://np-anotice-stock.eastmoney.com/api/security/ann"


def _amounts(text: str, year: int, basis: str) -> tuple[Decimal, Decimal]:
    """只解析已核对的三季报四列主表，第三列才是年初至报告期末金额。"""
    lines = " ".join(text.split())
    header, sep, body = lines.partition("营业收入 ")
    head = header.replace(" ", "")[-180:]
    if not sep or "调整后" in head:
        raise ValueError("主表列序未核实")
    if (
        basis.startswith("银行 · ")
        and "人民币百万元" in head
        and f"{year}年7-9月{year}年1-9月" in head
    ):
        scale = 10**6
        label = r"归属于本行股东的净利润"
        tail = r"扣除非经常性"
    elif (
        basis.startswith("通用 · ")
        and "单位：元币种：人民币" in head
        and "年初至报告期末" in head
    ):
        scale = 1
        label = r"归属于上市公司股(?:东)?"
        tail = r"(?:东)?的净利润"
    else:
        raise ValueError("不支持的三季报口径")
    number = r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
    delta = r"(?:-?\d+(?:\.\d+)?|不适用)"
    values = rf"{number} {delta} ({number}) {delta}"
    match = re.match(rf"{values} {label} {values} {tail}", body)
    if not match:
        raise ValueError("不能识别公告合并收入与归母利润")
    return Decimal(match[1].replace(",", "")) * scale, Decimal(
        match[2].replace(",", "")
    ) * scale


def mainland(web: Sources, symbol: str, p: Period) -> ValueResult[Period]:
    """目录日、正文日与财报首次公告日必须一致，摘要和后续更正不能代替原报。"""
    year = p.end.year
    if (
        not p.filed
        or p.currency != "CNY"
        or p.kind != "累计"
        or p.start != date(year, 1, 1)
        or p.end != date(year, 9, 30)
    ):
        raise ValueError("不支持的财报期间")
    params = {
        "sr": -1,
        "page_size": 100,
        "page_index": 1,
        "ann_type": "A",
        "stock_list": symbol,
        "begin_time": f"{year}-10-01",
        "end_time": f"{year}-11-05",
    }
    listing = json.loads(web.fetch("东方财富", LIST_URL, params))["data"]
    if int(listing["total_hits"]) != len(listing["list"]):
        raise ValueError("公告清单不完整")
    title = f"{year}年第三季度报告"
    entries = [
        r
        for r in listing["list"]
        if title in r["title"].replace(" ", "")
        and any(c.get("stock_code") == symbol for c in r["codes"])
    ]
    if len(entries) != 1 or not entries[0]["title"].replace(" ", "").endswith(title):
        raise ValueError("找不到唯一的三季报正文")
    entry = entries[0]
    key = entry["art_code"]
    if not re.fullmatch(r"AN\d{10,}", key) or entry["notice_date"][:10] != str(p.filed):
        raise ValueError("公告标识或日期冲突")
    raw = web.fetch(
        "东方财富",
        CONTENT_URL,
        {"art_code": key, "client_source": "web", "page_index": 1},
    )
    doc = json.loads(raw)["data"]
    text = doc["notice_content"]
    front = "".join(text.split())[:350]
    cn_title = title.translate(str.maketrans("0123456789", "○一二三四五六七八九"))
    if (
        doc["art_code"] != key
        or doc["notice_date"][:10] != str(p.filed)
        or doc["notice_title"] != entry["title"]
        or doc.get("is_ai_summary") != 0
        or (title not in front and cn_title not in front)
        or not any(s["stock"] == symbol for s in doc["security"])
        or not re.search(rf"(?:证券|A股)代码[：:]{symbol}(?!\d)", front)
    ):
        raise ValueError("正文主体、公告或报告期冲突")
    revenue, profit = _amounts(text, year, p.basis)
    # 用目录金额交叉核对主体、单位和列序。只保存原报读出的两项，不复制更新后的其他数值。
    if (revenue, profit) != (p.revenue, p.profit):
        raise ValueError("公告与目录金额不同")
    result = Period(
        start=p.start,
        end=p.end,
        kind=p.kind,
        currency=p.currency,
        basis=p.basis,
        revenue=revenue,
        profit=profit,
        filed=p.filed,
        reference=f"{key} {hashlib.sha256(raw).hexdigest()}",
    )
    return ValueResult(
        result,
        make_record(
            "东方财富三季报公告正文", "complete", collected_at=datetime.now(UTC)
        ),
    )


def collect_releases(data: Facts, web: Sources, limit: float) -> Releases:
    """只补查已有两年回放区间所需的同季报告。港股上年比较列只在本次原报中使用。"""
    security = data.security
    reports = Releases(symbol=security.symbol, issuer=data.issuer)
    current = data.periods[0]
    hk = security.market == "HK"
    if hk and not current.has_original(security.symbol):
        return reports
    if not hk and (current.end.month, current.end.day) != (9, 30):
        return reports
    last = month(data.observation) - 1
    for offset in range(2, 8):
        end = date(current.end.year - offset, current.end.month, current.end.day)
        if not last - 74 - (0 if hk else 12) <= month(end) <= last - 24:
            continue
        # 上市前或上市多年后补发的报告不具备同期公告身份。
        if not hk and not any(
            p.end == end and p.filed and end < p.filed <= date(end.year, 11, 5)
            for p in data.periods
        ):
            continue
        try:
            if monotonic() + 1 >= limit:
                raise TimeoutError("原报核对时间不足")
            if hk:
                table, filing = original(
                    security.symbol, end, end + timedelta(days=110)
                )
                p = Period(
                    start=date(end.year, 1, 1),
                    end=end,
                    kind="累计",
                    currency=table.currency,
                    basis="港交所原报 · " + table.basis,
                    revenue=table.revenue,
                    profit=table.profit,
                    cash=table.cash,
                    filed=filing.published_at.astimezone(CHINA).date(),
                    reference=filing.sha256,
                    filing=filing,
                )
                if not p.has_original(security.symbol) or not filing.comparison:
                    raise ValueError("原报或比较期未核实")
            else:
                matches = [p for p in data.periods if p.end == end]
                if len(matches) != 1 or (end.month, end.day) != (9, 30):
                    continue
                p = mainland(web, security.symbol, matches[0]).value
                if not p:
                    raise ValueError("缺少原报")
            reports.periods.append(p)
        except Exception as exc:  # noqa: BLE001 — 单期目录、网络或 PDF 失败不能影响其他报告期
            logger.warning("%s %s 历史原报未核实 %s", security.symbol, end, exc)
            reports.excluded[end] = (
                str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            )
    return reports
