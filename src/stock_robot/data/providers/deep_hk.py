"""深度分析专用的港交所原报核对。仅处理已核对列序和权益归属的累计报表。"""

import logging
import re
import unicodedata
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import partial
from typing import Literal

from pydantic import BaseModel

from stock_robot.data.collection_runtime import check_deadline
from stock_robot.data.providers.hk_announcements import search_announcements
from stock_robot.data.providers.hk_financial_filings import (
    download_pdf,
    filing_candidates,
    validated_pdf,
)
from stock_robot.data.providers.research_sources import CHINA
from stock_robot.data.storage.source_files import SourceFileReceipt


class Comparison(BaseModel):
    """本期原报列示的上年同期数，不作为上年当时已知的历史版本。"""

    revenue: Decimal
    profit: Decimal
    cash: Decimal | None = None


class Filing(BaseModel):
    """同一证券、同一期原件的凭据，随本次事实快照一起提交。"""

    symbol: str
    end: date
    url: str
    published_at: datetime
    sha256: str
    size: int
    pages: list[int]
    scale: int
    currency: Literal["HKD", "USD"]
    observations: int
    comparison: Comparison | None = None
    parser: str = "hk-original-v3"


class Statement(BaseModel):
    currency: Literal["HKD", "USD"]
    scale: int
    basis: str
    pages: list[int]
    revenue: Decimal
    profit: Decimal
    cash: Decimal | None = None
    comparison: Comparison | None = None


def _row(
    lines: list[str], label: str, columns: int, scale: int, *, column: int = 0
) -> Decimal:
    """整行须唯一且列数相符。括号代表负数，空白及破折号不补零。"""
    matches = [
        m.group(1).split()
        for line in lines
        if (m := re.fullmatch(rf"(?:{label}) (.+)", line))
    ]
    if len(matches) != 1 or len(matches[0]) != columns:
        raise ValueError("原表科目缺失、重复或列数不符")
    values = matches[0]
    number = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
    if not all(re.fullmatch(rf"{number}|\({number}\)", v) for v in values):
        raise ValueError("原表金额格式未核实")
    return (
        Decimal(values[column].replace(",", "").replace("(", "-").replace(")", ""))
        * scale
    )


def _income(
    lines: list[str],
    header: str,
    front: str,
    period: date,
    page: int,
    *,
    column: int = 0,
) -> Statement | None:
    """先识别合并报表标题和完整列序，再取本期或上年同期。归母与少数股东合计须对上总额。"""
    read = partial(_row, column=column)
    year = period.year
    if period.month == 6:
        if "Consolidated Statement of Profit or Loss" not in header:
            return None
        cols = f"For the six months ended 30 June {year} 30 June {year - 1} Note HK$’000 HK$’000"
        if cols not in header:
            return None
        currency: Literal["HKD", "USD"] = "HKD"
        scale = 1000
        n = 2
        basis = "营业收入"
        revenue = read(lines, r"Revenue(?: [0-9]{1,2})?", n, scale)
        total = read(lines, "Profit for the period", n, scale)
        owner = read(lines, "Shareholders of the Company", n, scale)
        other = read(lines, "Non-controlling interests", n, scale)
    elif "簡明綜合收益表" in header:
        cols = "".join(
            f"截至{y}年9月30日止{months}個月百萬元"
            for months in ("九", "三")
            for y in (year, year - 1)
        )
        if (
            cols not in header.replace(" ", "")
            or "本公告中的財務數字均以港元為單位" not in front
        ):
            return None
        currency = "HKD"
        scale = 10**6
        n = 4
        basis = "收入（不含其他收益）"
        revenue = read(lines, "收入", n, scale)
        total = read(lines[: lines.index("應佔溢利:")], "期內溢利", n, scale)
        owner = read(lines, "- [^ ]+股東", n, scale)
        other = read(lines, "- 非控股權益", n, scale)
    elif "綜合收益表摘要" in header:
        # 这个版式的 PDF 文本先输出表体再输出表头，后面另有单季分析表。
        cols = (
            f"截至下列日期止九個月 截至下列日期止季度 {year}年9月30日 {year - 1}年9月30日 "
            f"{year}年9月30日 {year}年6月30日 {year - 1}年9月30日 "
            + " ".join(["百萬美元"] * 5)
        )
        # 有的年份把年、月日拆行。只忽略表头空白，金额列仍严格按列计数。
        if cols.replace(" ", "") not in "".join(lines).replace(" ", ""):
            return None
        currency = "USD"
        scale = 10**6
        n = 5
        basis = "扣除预期信贷损失前的营业收益净额，归母利润含其他权益持有人"
        lines = lines[: lines.index("美元 美元 美元 美元 美元")]
        revenue = read(
            lines,
            r"未扣除預期信貸損失及其他信貸減值準備變動之營業收益淨額(?: [0-9]{1,2})?",
            n,
            scale,
        )
        total = read(lines[: lines.index("應佔:")], "除稅後利潤", n, scale)
        owner = read(lines, "– 母公司普通股股東", n, scale) + read(
            lines, "– 其他權益持有人", n, scale
        )
        other = read(lines, "– 非控股股東權益", n, scale)
    else:
        return None
    if owner + other != total:
        raise ValueError("原表利润归属合计不符")
    return Statement(
        currency=currency,
        scale=scale,
        basis=basis,
        pages=[page],
        revenue=revenue,
        profit=owner,
    )


def read_tables(
    pages: Iterable[tuple[int, str]], front: str, period: date
) -> Statement:
    """仅核实自然年半年和九个月累计。现金流只采同一原报同期间的经营活动净额。"""
    if (period.month, period.day) not in ((6, 30), (9, 30)):
        raise ValueError("未核实该累计报告期")
    statement = None
    cash = None
    for page, text in pages:
        lines = [
            " ".join(line.split())
            for line in unicodedata.normalize("NFKC", text).splitlines()
            if line.strip()
        ]
        header = " ".join(lines[:20])
        item = _income(lines, header, front, period, page)
        if item:
            if statement:
                raise ValueError("原报存在多张匹配的合并收益表")
            statement = item
            # 比较列独立核对利润归属。上年金额冲突时保留已通过核对的本期。
            try:
                prior = _income(lines, header, front, period, page, column=1)
            except ValueError as exc:
                logging.getLogger(__name__).warning("港股原报比较列未通过核对 %s", exc)
            else:
                if prior:
                    statement.comparison = Comparison(
                        revenue=prior.revenue, profit=prior.profit
                    )
        if (
            period.month == 6
            and "Condensed Consolidated Cash Flow Statement" in header
            and f"For the six months ended 30 June {period.year} 30 June {period.year - 1} HK$’000 HK$’000"
            in header
        ):
            if cash is not None:
                raise ValueError("原报存在多张匹配的现金流量表")
            label = r"Net cash (?:generated from|used in) operating activities"
            cash = (
                page,
                _row(lines, label, 2, 1000),
                _row(lines, label, 2, 1000, column=1),
            )
    if statement is None:
        raise ValueError("未识别原报期间、币种与合并收益表")
    if cash:
        statement.pages.append(cash[0])
        statement.cash = cash[1]
        if statement.comparison:
            statement.comparison.cash = cash[2]
    return statement


def original(symbol: str, end: date, observation: date) -> tuple[Statement, Filing]:
    """原报只在内存处理。公告晚于观察日、证券冲突或同一期多份原报均不采用。"""
    last = observation - timedelta(days=1)
    if last <= end:
        raise ValueError("报告期结束后尚无可采用的公告日")
    if end.month == 6:
        docs = filing_candidates(
            symbol, end, datetime.combine(last, time.max, CHINA), language="en"
        )
    else:
        # 高频公告可能截去季报。满页时往前补查一次，不能证明完整时放弃。
        items = search_announcements(symbol, end, last, language="ZH", limit=100)
        if len(items) == 100:
            earlier = search_announcements(
                symbol, end, items[-1]["published_at"].date(), language="ZH", limit=100
            )
            if len(earlier) == 100:
                raise ValueError("季度公告列表不完整")
            items.extend(earlier)
        docs = [
            d for d in items if "[季度業績" in d["type"] and str(end.year) in d["title"]
        ]
    candidates = {
        d["url"]: d["published_at"]
        for d in docs
        if end < d["published_at"].astimezone(CHINA).date() <= last
    }
    if len(candidates) != 1:
        raise ValueError("无法确定唯一的当期原报")
    url, published = next(iter(candidates.items()))
    raw = download_pdf(url)
    receipt = SourceFileReceipt.from_content(raw)
    reader, front = validated_pdf(raw, symbol)

    def pages():
        for i, page in enumerate(reader.pages, 1):
            check_deadline()
            yield i, page.extract_text() or ""

    table = read_tables(pages(), front.replace(" ", ""), end)
    return table, Filing(
        symbol=symbol,
        end=end,
        url=url,
        published_at=published,
        sha256=receipt.sha256,
        size=receipt.size,
        pages=table.pages,
        scale=table.scale,
        currency=table.currency,
        comparison=table.comparison,
        observations=2
        + int(table.cash is not None)
        + 2 * int(table.comparison is not None)
        + int(table.comparison is not None and table.comparison.cash is not None),
    )
