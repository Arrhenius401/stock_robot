"""港交所原报现金流备源，按报告期保存可追溯的合并报表观测值。"""
import logging
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from datetime import date, datetime
from sqlite3 import Error as SQLiteError
from threading import Lock
from typing import Any

import requests
from pydantic import BaseModel, FiniteFloat
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from stock_robot.data.cache.manager import CacheManager
from stock_robot.data.collection_runtime import (
    check_deadline,
    refresh_requested,
    request_deadline,
)
from stock_robot.data.collection_state import ValueResult, make_record
from stock_robot.data.providers.hk_financial_filings import (
    MAX_BYTES,
    SOURCE_LABEL,
    download_pdf,
    filing_candidates,
    pdf_url,
    statement_pages,
    validated_pdf,
)
from stock_robot.data.providers.hk_news import HK_TZ
from stock_robot.data.schemas import FinancialData
from stock_robot.data.storage.source_files import (
    SourceFileReceipt,
    ingest_source_file,
    keep_failure,
)

logger = logging.getLogger(__name__)
CACHE_KIND = "hkex_cash_flow"
VERSION = "1"
TTL = 7 * 86400
MAX_DOWNLOADS = 3
# 三个财期共享此上限，request_deadline 同时服从外层更早的截止时间。
BUDGET = 30
CASH_FIELDS = ("capital_expenditure", "free_cash_flow")
_ACQUISITION = r"(?:purchase of(?: and deposits paid for)?|prepayments? and purchase of)"
_FIXED = r"(?:property(?:, plant and equipment| and equipment)(?: and landscape facilities)?)"
_INTANGIBLE = r"(?:intangible assets|computer software)"
_LABELS = {
    "operating": r"net cash (?:from|generated from|used in|generated from \(used in\)) operating activities|經營活動(?:產生|所用|產生\(所用\))的?現金淨額",
    "fixed": rf"{_ACQUISITION} {_FIXED}|購買物業(?:、廠房及設備|及設備)(?:及景觀設施)?(?:及?以?及就此已付的按金)?",
    "intangible": rf"{_ACQUISITION} {_INTANGIBLE}|(?:預付及)?購買(?:無形資產|電腦軟件)",
    "combined": rf"{_ACQUISITION} {_FIXED}(?: and|, and) {_INTANGIBLE}|購買物業(?:、廠房及設備|及設備)(?:及景觀設施)?及(?:無形資產|電腦軟件)",
}
_AMOUNT = r"(?:\(\s*[\d,]+(?:\.\d+)?\s*\)|-?[\d,]+(?:\.\d+)?|[-—–])"
_ROW = re.compile(rf"^(?P<label>.*?)\s{{2,}}(?P<first>{_AMOUNT})\s{{2,}}(?P<second>{_AMOUNT})$")
_UNITS = re.compile(
    r"(人民幣|港幣|港元|美元)\s*(千元|百萬元|元)|"
    r"(?<!\w)(RMB|HK\$|US\$)(?:\s*[’']\s*(000)|\s*(million))?(?!\w)", re.IGNORECASE,
)


class CashFlow(BaseModel):
    start: date
    end: date
    currency: str
    scale: int
    operating_cash_flow: FiniteFloat
    capital_expenditure: FiniteFloat
    pages: list[int]


class CashFlowSnapshot(BaseModel):
    symbol: str
    period: date
    source_url: str
    published_at: datetime
    fetched_at: datetime
    sha256: str
    size: int
    parser_version: str
    observations: int
    rows: list[CashFlow]


@dataclass(frozen=True)
class _Retry:
    # 下载中断时复用已校验的目录候选；目录查询失败时才重新检索。
    language: str
    candidate: dict[str, Any] | None = None
    transient: bool = True


@dataclass(frozen=True)
class _PeriodResult:
    snapshot: CashFlowSnapshot | None
    status: str
    error: str = ""
    retry: _Retry | None = None


def _period_start(end: date) -> date:
    if (end.month, end.day) not in ((6, 30), (12, 31)):
        raise ValueError("财报期间未匹配可识别的年报或中报")
    return date(end.year, 1, 1)


def _number(value: str) -> float:
    value = re.sub(r"[\s,]", "", value)
    if value in {"-", "—", "–"}:
        return 0.0
    return -float(value[1:-1]) if value.startswith("(") else float(value)


def _table_header(lines: list[str], period: date) -> tuple[str, int] | None:
    # 用表头中的年份和期间措辞验证现金流表确实覆盖目标报告期。
    header = "\n".join(lines[:15])
    year = period.year
    compact = re.sub(r"\s+", "", header)
    digits = compact.translate(str.maketrans("零〇一二三四五六七八九", "00123456789"))
    years = bool(re.search(rf"\b{year}\s{{2,}}{year - 1}\b", header)
                 or f"{year}年{year - 1}年" in digits)
    if not years:
        return None
    interim = bool(re.search(r"(?:six|6)\s+months ended", header, re.IGNORECASE) or "止六個月" in compact)
    if interim != (period.month == 6):
        return None
    if interim and not (re.search(r"30\s+june|june\s+30", header, re.IGNORECASE) or "六月三十日" in compact
                        or "6月30日" in compact):
        return None
    units = set()
    for chinese, cn_unit, english, thousands, millions in _UNITS.findall(header):
        currency = {"人民幣": "CNY", "港幣": "HKD", "港元": "HKD", "美元": "USD",
                    "RMB": "CNY", "HK$": "HKD", "US$": "USD"}[chinese or english.upper()]
        scale = {"千元": 1000, "百萬元": 1_000_000}.get(cn_unit, 1000 if thousands else 1_000_000 if millions else 1)
        units.add((currency, scale))
    return next(iter(units)) if len(units) == 1 else None


_CASH_TABLE = r"consolidated\s+statement\s+of\s+cash\s+flows|綜合現金流量表"


def _cash_rows(reader: PdfReader, period: date, front_matter: str, *,
               use_contents: bool = True) -> dict[str, tuple[float, float, int, str, int]]:
    # 优先在已定位的现金流量表页提取字段，定位不足时扩大搜索范围并保留原始页码。
    found: dict[str, tuple[float, float, int, str, int]] = {}
    page_numbers = statement_pages(front_matter, _CASH_TABLE, len(reader.pages)) if use_contents else ()
    for page_no in page_numbers or range(1, len(reader.pages) + 1):
        check_deadline()
        page = reader.pages[page_no - 1]
        plain = unicodedata.normalize("NFKC", page.extract_text() or "")
        if not re.search(_CASH_TABLE, plain, re.IGNORECASE):
            if found.keys() >= {"operating", "combined"} or found.keys() >= {"operating", "fixed", "intangible"}:
                break
            continue
        if period.month == 12 and not re.search(
            rf"(?:december\s+31|31\s+december),?\s+{period.year}|十二月三十一日止(?:年度|全年)", plain,
            re.IGNORECASE,
        ):
            continue
        lines = [line.strip() for line in unicodedata.normalize(
            "NFKC", page.extract_text(extraction_mode="layout") or "",
        ).splitlines() if line.strip()]
        if not lines or not re.search(_CASH_TABLE, lines[0], re.IGNORECASE):
            continue
        header = _table_header(lines, period)
        if header is None:
            continue
        currency, scale = header
        section = ""
        previous = ""
        for line in lines[1:]:
            if re.fullmatch(r"operating activities|經營活動", line, re.IGNORECASE):
                section = "operating"
            elif re.fullmatch(r"investing activities|投資活動", line, re.IGNORECASE):
                section = "investing"
            elif re.fullmatch(r"financing activities|融資活動", line, re.IGNORECASE):
                section = ""
            match = _ROW.fullmatch(line)
            if match and section:
                label = re.sub(r"\s+", " ", match["label"])
                labels = (label, f"{previous} {label}", f"{previous}{label}")
                for kind, pattern in _LABELS.items():
                    if (kind == "operating") != (section == "operating"):
                        continue
                    if not any(re.fullmatch(pattern, candidate.strip(), re.IGNORECASE) for candidate in labels):
                        continue
                    result = (_number(match["first"]), _number(match["second"]), page_no, currency, scale)
                    if kind in found:
                        raise ValueError("合并现金流量表科目出现多个候选")
                    found[kind] = result
            previous = line if not match and not re.search(r"\d", line) else ""
    if page_numbers and not (found.keys() >= {"operating", "combined"}
                             or found.keys() >= {"operating", "fixed", "intangible"}):
        return _cash_rows(reader, period, front_matter, use_contents=False)
    return found


def parse_cash_flows(raw: bytes, symbol: str, period: date) -> list[CashFlow]:
    # 从已校验的财报 PDF 提取现金流量，区分合并表与分段内容，并核对金额单位。
    start = _period_start(period)
    reader, front_matter = validated_pdf(raw, symbol)
    found = _cash_rows(reader, period, front_matter)
    if "combined" in found and found.keys() & {"fixed", "intangible"}:
        raise ValueError("原报资本开支总项与分项可能重叠")
    components = ("combined",) if "combined" in found else ("fixed", "intangible")
    try:
        entries = [found[key] for key in ("operating", *components)]
    except KeyError as error:
        raise ValueError("原报合并现金流量表缺少可识别的经营现金流或购建支出") from error
    units = {(currency, scale) for _, _, _, currency, scale in entries}
    if len(units) != 1:
        raise ValueError("原报现金流币种或单位不一致")
    currency, scale = units.pop()
    results: list[CashFlow] = []
    for column in range(2):
        amounts = [entry[0] if column == 0 else entry[1] for entry in entries[1:]]
        operating = entries[0][0] if column == 0 else entries[0][1]
        if any(amount > 0 for amount in amounts):
            continue
        results.append(CashFlow(
            start=start.replace(year=start.year - column), end=period.replace(year=period.year - column),
            currency=currency, scale=scale, operating_cash_flow=operating * scale,
            capital_expenditure=-sum(amounts) * scale, pages=sorted({entry[2] for entry in entries}),
        ))
    if not results or results[0].end != period:
        raise ValueError("原报购建支出符号不符")
    return results


def _publish(cache: CacheManager, symbol: str, period: date, url: str,
             published: datetime, raw: bytes) -> CashFlowSnapshot:
    # 在统一原件采集流程中解析并发布现金流快照，使解析结果和来源凭据能一起追溯。
    captured = datetime.now(HK_TZ)

    def parse(content: bytes, receipt: SourceFileReceipt) -> CashFlowSnapshot:
        rows = parse_cash_flows(content, symbol, period)
        return CashFlowSnapshot(
            symbol=symbol, period=period, source_url=url, published_at=published, fetched_at=captured,
            sha256=receipt.sha256, size=receipt.size, parser_version=VERSION,
            observations=len(rows), rows=rows,
        )

    def publish(snapshot: CashFlowSnapshot, receipt: SourceFileReceipt) -> SourceFileReceipt:
        check_deadline()
        cache.publish_source_snapshot(CACHE_KIND, symbol, period.isoformat(), snapshot.model_dump_json(),
                                      captured.timestamp(), TTL)
        return receipt

    try:
        return ingest_source_file(raw, parse=parse, publish=publish)
    except (PdfReadError, ValueError, TypeError, OverflowError) as error:
        keep_failure(cache.folder / "source_failures", CACHE_KIND, type(error).__name__, raw)
        raise


def _cached_snapshot(cache: CacheManager, symbol: str, period: date) -> tuple[CashFlowSnapshot | None, bool]:
    # 反序列化并校验指定财期的现金流快照，为下载路径提供可用的缓存参考。
    entry = cache.get_entry(CACHE_KIND, symbol, period.isoformat())
    if entry is None:
        return None, False
    try:
        snapshot = CashFlowSnapshot.model_validate_json(entry.value)
        if (snapshot.symbol != symbol or snapshot.period != period or snapshot.parser_version != VERSION
                or not pdf_url(snapshot.source_url) or snapshot.observations != len(snapshot.rows)
                or re.fullmatch(r"[a-f0-9]{64}", snapshot.sha256) is None
                or not 0 < snapshot.size <= MAX_BYTES
                or not all(row.start == _period_start(row.end) and row.end in {
                    period, period.replace(year=period.year - 1)
                } and row.capital_expenditure >= 0 and row.currency in {"CNY", "HKD", "USD"}
                    and row.scale in {1, 1000, 1_000_000} and row.pages and min(row.pages) > 0
                    for row in snapshot.rows)
                or [row.end for row in snapshot.rows].count(period) != 1
                or len({row.end for row in snapshot.rows}) != len(snapshot.rows)
                or not period <= snapshot.published_at.date() <= datetime.now(HK_TZ).date()
                or snapshot.fetched_at.tzinfo is None):
            return None, False
        return snapshot, 0 <= time.time() - entry.created_at <= entry.ttl_seconds
    except (ValueError, TypeError):
        return None, False


def _collect(cache: CacheManager, symbol: str, periods: list[date],
             as_of: datetime) -> ValueResult[dict[date, tuple[CashFlow, CashFlowSnapshot]]]:
    # 按财报期采集现金流证据，下载计数在并发任务间共享，单期错误与已取得结果分别保留。
    results: dict[date, tuple[CashFlow, CashFlowSnapshot]] = {}
    errors: list[str] = []
    states: set[str] = set()
    downloads = 0
    download_lock = Lock()

    def collect_period(period: date, retry: _Retry | None = None) -> _PeriodResult:
        # 每轮单期最多占用一个下载名额，避免某一语言的坏件耗尽其他期间的额度。
        nonlocal downloads
        try:
            _period_start(period)
            old, fresh = _cached_snapshot(cache, symbol, period)
        except ValueError as error:
            return _PeriodResult(None, "unknown", str(error))
        if old is not None and fresh and not refresh_requested():
            return _PeriodResult(old, "cache")
        if downloads >= MAX_DOWNLOADS:
            return _PeriodResult(old, "stale" if old else "unknown", "达到单次 PDF 下载上限")
        preferred = ("ZH", "EN") if period.month == 6 else ("EN", "ZH")
        languages = (retry.language,) if retry else preferred
        reason = "未找到与报告期匹配的完整年报或中报"
        pending = None
        for language in languages:
            doc = retry.candidate if retry else None
            downloading = False
            try:
                check_deadline()
                if doc is None:
                    docs = filing_candidates(symbol, period, as_of, language=language)
                    if not docs:
                        continue
                    if len(docs) != 1:
                        reason = "同一期存在多个原报版本"
                        continue
                    doc = docs[0]
                check_deadline()
                with download_lock:
                    if downloads >= MAX_DOWNLOADS:
                        reason = "达到单次 PDF 下载上限"
                        break
                    downloads += 1
                downloading = True
                raw = download_pdf(doc["url"])
                downloading = False
                snapshot = _publish(cache, symbol, period, doc["url"], doc["published_at"], raw)
                return _PeriodResult(snapshot, "live")
            except (TimeoutError, ConnectionError, requests.Timeout, requests.ConnectionError,
                    requests.exceptions.ChunkedEncodingError) as error:
                timeout = isinstance(error, (TimeoutError, requests.Timeout))
                reason = "港交所财报补取超时" if timeout else "港交所财报连接失败"
                # 流式读取被截断时，原报身份仍可信，重取同一份 PDF，不应切换语言。
                if downloading and isinstance(error, requests.exceptions.ChunkedEncodingError):
                    reason = "港交所财报下载中断"
                # 证书问题、解析及缓存发布失败不重下同一文件。总预算已耗尽时调度端也不会重试。
                if not retry and (doc is None or downloading) and not isinstance(error, requests.exceptions.SSLError):
                    pending = _Retry(language, doc)
                break
            except (requests.RequestException, OSError, SQLiteError, ValueError, TypeError,
                    OverflowError, PdfReadError) as error:
                reason = str(error) if isinstance(error, ValueError) else type(error).__name__
                if doc is not None:
                    if not retry and language == preferred[0]:
                        pending = _Retry(preferred[1], transient=False)
                    break
        return _PeriodResult(old, "stale" if old else "unknown", reason, pending)

    def add(period: date, outcome: _PeriodResult) -> None:
        snapshot = outcome.snapshot
        if outcome.error:
            errors.append(f"{period} {outcome.error}")
        if snapshot is None:
            return
        states.add(outcome.status)
        for row in snapshot.rows:
            if row.end in periods:
                results.setdefault(row.end, (row, snapshot))

    # 年报和中报可同时取；中报成功时其比较栏覆盖上一年同期。
    ordered = sorted(set(periods), reverse=True)
    primary = list({period.month: period for period in reversed(ordered)}.values())
    primary.sort(reverse=True)
    outcomes: dict[date, _PeriodResult] = {}
    if len(primary) > 1:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(copy_context().run, collect_period, period) for period in primary]
            for period, future in zip(primary, futures, strict=True):
                outcomes[period] = future.result()
    else:
        for period in primary:
            outcomes[period] = collect_period(period)

    def retry_period(period: date) -> None:
        previous = outcomes[period]
        if previous.retry is None or downloads >= MAX_DOWNLOADS:
            return
        try:
            check_deadline()
        except TimeoutError:
            return
        updated = collect_period(period, previous.retry)
        if updated.error:
            # 刷新失败不能清除已有原件或改变原采集日期。
            detail = "；".join(dict.fromkeys((previous.error, updated.error)))
            updated = _PeriodResult(updated.snapshot or previous.snapshot,
                                    "stale" if updated.snapshot or previous.snapshot else "unknown", detail)
        outcomes[period] = updated

    # 中报比较栏可能同时填补上年同期，优先重取这一份。其余旧财期独立取件后，
    # 剩余名额优先留给网络故障，再尝试替换解析失败的语言版本。
    for period in primary:
        if period.month == 6 and period.replace(year=period.year - 1) in ordered:
            retry_period(period)
    covered = {row.end for outcome in outcomes.values() if outcome.snapshot for row in outcome.snapshot.rows}
    for period in ordered:
        if period not in outcomes and period not in covered:
            outcomes[period] = collect_period(period)
    for period, outcome in outcomes.items():
        if outcome.retry and outcome.retry.transient:
            retry_period(period)
    for period in outcomes:
        retry_period(period)
    for period, outcome in outcomes.items():
        add(period, outcome)
    stamp = min((snapshot.fetched_at for _, snapshot in results.values()), default=None)
    cache_status = "stale" if "stale" in states else "live" if "live" in states else "cache" if results else "unknown"
    state = "complete" if len(results) == len(set(periods)) and not errors else "partial" if results else "failed"
    return ValueResult(results, make_record(
        SOURCE_LABEL, state, collected_at=stamp, cache_status=cache_status,
        error_kind="partial_source" if errors else "", error_message="；".join(errors),
    ), errors)


def collect_cash_flows(cache: CacheManager, symbol: str, periods: list[date]) -> ValueResult[
    dict[date, tuple[CashFlow, CashFlowSnapshot]]
]:
    with request_deadline(time.monotonic() + BUDGET):
        return _collect(cache, symbol, periods, datetime.now(HK_TZ))


def merge_cash_flows(rows: list[FinancialData], result: ValueResult[dict[date, tuple[CashFlow, CashFlowSnapshot]]]) -> bool:
    # 只将能对应当前财期与口径的现金流证据合并到财务记录，并报告是否补齐。
    changed = False
    for row in rows:
        entry = (result.value or {}).get(row.fiscal_quarter)
        if entry is None or row.capital_expenditure is not None:
            continue
        fact, snapshot = entry
        row.capital_expenditure = fact.capital_expenditure
        row.free_cash_flow = fact.operating_cash_flow - fact.capital_expenditure
        for field in CASH_FIELDS:
            row.field_sources[field] = SOURCE_LABEL
            row.field_precision[field] = "source_native"
            row.field_positions[field] = {
                "definition": field, "start": fact.start.isoformat(), "end": fact.end.isoformat(),
                "basis": "cumulative", "scope": "consolidated", "currency": fact.currency,
                "unit": "currency", "calculation": "derived", "source_kind": "hkex_filing",
                "source_url": snapshot.source_url,
                "pages": ",".join(str(page) for page in fact.pages), "revision": snapshot.sha256,
            }
        changed = True
    return changed


def supplement_cash_flows(cache: CacheManager, symbol: str, rows: list[FinancialData]) -> ValueResult[
    dict[date, tuple[CashFlow, CashFlowSnapshot]]
] | None:
    # 先确定哪些财期需要补现金流，再仅请求这些缺失记录对应的报告。
    latest = max(rows, key=lambda row: row.fiscal_quarter)
    if (latest.gross_margin_basis == "银行/保险不适用"
            or (latest.fiscal_quarter.month, latest.fiscal_quarter.day) not in {(6, 30), (12, 31)}):
        return None
    end = latest.fiscal_quarter
    target = {end}
    if end.month == 6:
        target.update({date(end.year - 1, 12, 31), end.replace(year=end.year - 1)})
    missing = [row.fiscal_quarter for row in rows
               if row.fiscal_quarter in target and row.capital_expenditure is None]
    if not missing:
        return None
    try:
        result = collect_cash_flows(cache, symbol, missing)
    except (OSError, SQLiteError, TimeoutError) as error:
        reason = f"港交所原报补取失败（{type(error).__name__}）"
        return ValueResult(None, make_record(SOURCE_LABEL, "failed", error_message=reason), [reason])
    if merge_cash_flows(rows, result):
        latest._data_source = f"{latest._data_source}+{SOURCE_LABEL}"
    if result.errors:
        logger.info("港交所财报现金流补取 %s：%s", symbol, "；".join(result.errors))
    return result
