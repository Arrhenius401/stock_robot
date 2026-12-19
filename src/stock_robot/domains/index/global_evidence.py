"""本币主要指数的公开估值和当地宏观指标。"""
import csv
import json
import logging
import re
import sqlite3
import time
from calendar import monthrange
from collections.abc import Callable
from datetime import date, datetime, timedelta
from io import BytesIO, StringIO
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from stock_robot.core.config import Config
from stock_robot.core.numbers import is_finite_number, is_positive_finite
from stock_robot.core.paths import runtime_path
from stock_robot.core.retry import start_network_request
from stock_robot.data.base import CollectionResult
from stock_robot.data.cache.manager import CacheManager
from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.collection_state import make_record
from stock_robot.data.schemas import IndexValuationData, MacroContext
from stock_robot.data.storage.source_files import SourceFileReceipt, ingest_source_file
from stock_robot.domains.index.enricher import compute_percentile

logger = logging.getLogger(__name__)
BIS = "https://stats.bis.org/api/v2/data/dataflow/BIS"
BIS_CPI = "https://data.bis.org/topics/CPI"
BIS_RATE = "https://data.bis.org/topics/CBPOL"
JP_STATISTICS = "https://www.stat.go.jp/english/index.htm"
EU_HICP = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/prc_hicp_minr"
BOK = "https://www.bok.or.kr/portal/singl/baseRate/list.do?dataSeCd=01&menuNo=200643"
BOK_POLICY = "https://www.bok.or.kr/portal/singl/baseRate/list.do?dataSeCd=01&menuNo=200656"
NIKKEI = "https://indexes.nikkei.co.jp/nkave/archives/data"
NIKKEI_ARCHIVE = "https://indexes.nikkei.co.jp/nkave/statistics/dataload"
NIKKEI_CACHE_KIND = "nikkei_index_weight_daily"
STOXX = "https://stoxx.com/index/sx5e/factsheet/"
STOXX_MONTHLY_CACHE = "stoxx_sx5e_monthly_trailing"
KOSPI_VALUATION = "https://mao-chaedung.com/kospi-valuation/"
SPX = "https://workplace.vanguard.com/assets/corp/fund_communications/pdf_publish/us-products/fact-sheet/F0968.pdf"
SPX_FACTSHEET = "https://www.spglobal.com/spdji/en/documents/factsheets/fs-sp-500.pdf"
FTSE = "https://www.vanguard.co.uk/uk-fund-directory/product/etf/equity/9509/ftse-100-ucits-etf-gbp-distributing"
FTSE_YIELD = "https://research.ftserussell.com/Analytics/FactSheets/Home/DownloadSingleIssue?issueName=UKX"
Observation = tuple[float, date, str]


def _get(url: str, params: dict[str, str] | None = None, *, timeout: tuple[int, int] = (4, 7)) -> requests.Response:
    response = collection_get(url, params=params, timeout=timeout)
    response.raise_for_status()
    return response


def _table(html: str, label: str) -> pd.DataFrame:
    return pd.read_html(StringIO(html), match=label)[0]


def _pdf_observations(url: str, parse_text: Callable[[str], dict[str, Observation]]) -> dict[str, Observation]:
    fetched = time.time()

    def parse(raw: bytes, _: SourceFileReceipt) -> dict[str, Observation]:
        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(raw)).pages)
        return parse_text(text)

    def publish(values: dict[str, Observation], receipt: SourceFileReceipt) -> SourceFileReceipt:
        if values:
            day = max(item[1] for item in values.values())
            payload = {"source_url": url, "sha256": receipt.sha256, "parser_version": 1, "values": values}
            evidence_cache().publish_source_snapshot(
                "public_index_pdf", url, day.isoformat(), json.dumps(payload, default=str), fetched, -1,
            )
        return receipt

    return ingest_source_file(_get(url).content, parse=parse, publish=publish)


def _day(value: str) -> date:
    for fmt in ("%d %b %Y", "%d %B %Y", "%B %d, %Y", "%b %d, %Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value.strip(), fmt).astimezone().date()
        except ValueError:
            continue
    raise ValueError(f"无法识别观察日期 {value}")


def _number(value: object) -> float:
    return float(str(value).strip().rstrip("x%").strip())


def benchmark_valuation(table: pd.DataFrame) -> dict[str, tuple[float, date]]:
    result = {}
    for _, row in table.iterrows():
        for key, marker in (("pe", "(P/E)"), ("pb", "(P/B)")):
            if marker in str(row["Fundamentals"]):
                result[key] = (_number(row["Benchmark"]), _day(str(row["As at"])))
    return result


def parse_nikkei_series(html: str) -> dict[date, float]:
    table = _table(html, "日付")
    weighted = next(c for c in table.columns if "指数ベース" in str(c))
    rows = {}
    for _, row in table.iterrows():
        try:
            day = date.fromisoformat(str(row["日付"]).replace(".", "-"))
            value = _number(row[weighted])
        except (ValueError, TypeError):
            continue
        if day.weekday() < 5 and is_positive_finite(value):
            rows[day] = value
    return rows


def evidence_cache() -> CacheManager:
    return CacheManager(runtime_path(Config().config_dir, "index_collection_cache.db"))


def nikkei_history_months(today: date) -> list[str]:
    months = (divmod(today.year * 12 + today.month - 1 - offset, 12) for offset in range(1, 61))
    return [f"{year:04d}-{month + 1:02d}" for year, month in months]


def fill_nikkei_month(cache: CacheManager, query: str, month: str, *, timeout: tuple[int, int] = (4, 7)) -> bool:
    if cache.get(NIKKEI_CACHE_KIND, query, month):
        return False
    year, month_number = month.split("-")
    response = _get(NIKKEI_ARCHIVE, {"list": query, "year": year, "month": str(int(month_number))}, timeout=timeout)
    rows = {str(day): value for day, value in parse_nikkei_series(response.text).items() if str(day).startswith(month)}
    if not rows:
        raise ValueError(f"日经档案未返回 {month} 的指数口径数据")
    cache.put(NIKKEI_CACHE_KIND, query, month, json.dumps(rows), ttl_seconds=-1)
    return True


def _nikkei(query: str, today: date) -> tuple[Observation, dict[str, str]]:
    # 取日经公布的最近估值观察，再结合覆盖期内的历史记录构造同口径序列。
    url = f"{NIKKEI}?list={query}"
    fresh = {day: value for day, value in parse_nikkei_series(_get(url).text).items() if day <= today}
    day = max(fresh)
    observation = fresh[day], day, url
    cache = evidence_cache()
    months = nikkei_history_months(day)
    try:
        fill_nikkei_month(cache, query, months[0], timeout=(2, 3))
    except (requests.RequestException, ValueError, StopIteration) as exc:
        logger.warning("日经上月历史估值采集失败 %s：%s", query, exc)
    if query == "dividend":
        return observation, {}
    start_year = day.year - 5
    start = date(start_year, day.month, min(day.day, monthrange(start_year, day.month)[1]))
    archived = {}
    covered_months = 0
    for month in months:
        raw = cache.get(NIKKEI_CACHE_KIND, query, month)
        if raw:
            archived.update({date.fromisoformat(d): float(v) for d, v in json.loads(raw).items()})
            covered_months += 1
    samples = {d: v for d, v in (archived | fresh).items() if start <= d <= day}
    if len(samples) < 252:
        return observation, {}
    percentile = compute_percentile(observation[0], list(samples.values()))
    return observation, {
        "percentile": str(percentile), "sample_count": str(len(samples)),
        "sample_start": str(min(samples)), "sample_end": str(max(samples)),
        "history_months": str(covered_months),
    }


def _nikkei_month_ends(value: IndexValuationData, today: date) -> None:
    cache = evidence_cache()
    for month in nikkei_history_months(today):
        for query, series in (("per", value.monthly_pe), ("pbr", value.monthly_pb),
                              ("dividend", value.monthly_dividend_yield)):
            raw = cache.get(NIKKEI_CACHE_KIND, query, month)
            if raw:
                data = json.loads(raw)
                last = max(data, default="")
                if last.startswith(month + "-") and is_positive_finite(data[last]):
                    series[date.fromisoformat(last)] = data[last]
    value.monthly_valuation_source = f"日经官网指数权重口径 · {NIKKEI}"


def _vanguard_spx() -> dict[str, Observation]:
    return _pdf_observations(SPX, _parse_vanguard_spx)


def _parse_vanguard_spx(text: str) -> dict[str, Observation]:
    dated = re.search(r"As of ([A-Za-z]+ \d{1,2}, \d{4})", text)
    if not dated or "Benchmark S&P 500 Index" not in text:
        raise ValueError("标普500基准或观察日未核实")
    day = _day(dated[1])
    values = {}
    for key, label in (("pe", "Price/earnings ratio"), ("pb", "Price/book ratio")):
        match = re.search(rf"{label}\s+[0-9.]+x\s+([0-9.]+)x", text)
        if match:
            values[key] = (float(match[1]), day, SPX)
    return values


def spx_factsheet_yield(content: bytes, source: str) -> Observation:
    """读取标普指数单张的指示股息率及该指标自己的披露日期。"""
    for page in PdfReader(BytesIO(content)).pages:
        text = page.extract_text(extraction_mode="layout")
        if "S&P 500" not in text or "INDICATED DIV YIELD" not in text:
            continue
        dated = re.search(r"Dividend Yield are as of ([A-Za-z]+ \d{1,2}, \d{4})", text)
        values = re.search(r"INDICATED DIV YIELD[^\n]*\n\s*[\d.]+\s+[\d.]+\s+[\d.]+\s+([\d.]+)%", text)
        if dated and values:
            return float(values[1]), _day(dated[1]), source
    raise ValueError("标普500单张缺少指示股息率或观察日")


def _spx_yield(today: date) -> Observation:
    # 按原始资料读取标普股息率，校验观察日期后保存可追溯的快照凭据。
    cache = evidence_cache()

    def parse(raw: bytes, _: SourceFileReceipt) -> Observation:
        result = spx_factsheet_yield(raw, SPX_FACTSHEET)
        if not 0 <= (today - result[1]).days <= 120:
            raise ValueError("标普500股息率日期无效或距当前超过120天")
        return result

    def publish(result: Observation, receipt: SourceFileReceipt) -> SourceFileReceipt:
        value, day, source = result
        payload = [value, str(day), source, {"sha256": receipt.sha256, "parser_version": 1}]
        cache.publish_source_snapshot("spx_index_dividend_yield", "SPX", "last-success", json.dumps(payload), fetched, -1)
        return receipt

    fetched = time.time()
    try:
        value, day, source = ingest_source_file(
            _get(SPX_FACTSHEET, timeout=(2, 4)).content, parse=parse, publish=publish,
        )
    except (requests.RequestException, ValueError, PdfReadError, sqlite3.Error):
        saved = cache.get("spx_index_dividend_yield", "SPX", "last-success")
        if not saved:
            raise
        value, raw_day, source = json.loads(saved)[:3]
        day = date.fromisoformat(raw_day)
    if not 0 <= (today - day).days <= 120:
        raise ValueError("标普500股息率日期无效或距当前超过120天")
    return value, day, source


def _ftse_yield() -> Observation:
    return _pdf_observations(FTSE_YIELD, _parse_ftse_yield)["dy"]


def _parse_ftse_yield(text: str) -> dict[str, Observation]:
    day = re.search(r"Data as at:\s*(\d{1,2} [A-Za-z]+ \d{4})", text)
    value = re.search(r"Dividend Yield\s*%\s+([0-9.]+)", text)
    if not day or not value or "FTSE 100 Index" not in text:
        raise ValueError("富时单张缺少可核验的基准、日期或股息")
    return {"dy": (float(value[1]), _day(day[1]), FTSE_YIELD)}


def _vanguard_ftse() -> dict[str, Observation]:
    table = _table(_get(FTSE).text, "Fundamentals")
    return {key: (value, day, FTSE) for key, (value, day) in benchmark_valuation(table).items()}


def _kospi() -> dict[str, Observation]:
    # 从页面标题识别 KRX 估值观察日，再读取对应指数的字段，避免混用页面更新时间。
    from bs4 import BeautifulSoup

    doc = BeautifulSoup(_get(KOSPI_VALUATION).text, "html.parser")
    title = next((heading.get_text(strip=True) for heading in doc.select(".kx-eyebrow")
                  if heading.get_text(strip=True).startswith("KOSPI, ")), "")
    source = doc.get_text(" ", strip=True)
    if not title or "Korea Exchange (KRX) index fundamentals for the KOSPI" not in source:
        raise ValueError("KOSPI 估值的观察日或交易所出处未核实")
    observation_day = _day(title.removeprefix("KOSPI, "))
    wanted = {"P/E, trailing": "pe", "P/B": "pb", "Dividend yield": "dy"}
    result = {}
    for cell in doc.select(".kx-stats > div"):
        number = cell.find("b")
        if number is None:
            continue
        raw_value = number.get_text(strip=True)
        number.extract()
        key = wanted.get(cell.get_text(strip=True))
        if key is None:
            continue
        value = _number(raw_value)
        if is_positive_finite(value):
            result[key] = (value, observation_day, KOSPI_VALUATION)
    return result


def parse_stoxx_factsheet(text: str, source: str) -> dict[str, Observation]:
    from bs4 import BeautifulSoup

    table = _table(text, "Price/earnings")
    idx = next(c for c in table.columns if c[0] == "Index")
    row = table[table[idx].eq("EURO STOXX 50")].iloc[0]
    visible = BeautifulSoup(text, "html.parser").get_text(" ", strip=True)
    m = re.search(r"\(EUR,\s*Price\),\s*all data as of\s*(\d{1,2}\s+[A-Z][a-z]+\s+\d{4}|[A-Z][a-z]+\s+\d{1,2},\s*\d{4}|\d{1,2}/\d{1,2}/\d{4})", visible, re.IGNORECASE)
    if not m:
        raise ValueError("STOXX 单张缺少可解析的观察日期")
    day = _day(m[1])
    names = {"pe": "Price/earnings incl. negative", "pb": "Price/book", "dy": "Dividend yield"}
    return {key: (_number(row[next(c for c in table.columns if c[0].startswith(label) and c[1] == "Trailing")]), day, source)
            for key, label in names.items()}


def store_stoxx_month(cache: CacheManager, snapshot: dict[str, Observation]) -> None:
    pe, day, source = snapshot["pe"]
    pb, pb_day, pb_source = snapshot["pb"]
    if day != pb_day or source != pb_source or not all(is_positive_finite(value) for value in (pe, pb)):
        raise ValueError("STOXX 单张的 PE 与 PB 观察口径不一致")
    cache.put(STOXX_MONTHLY_CACHE, "SX5E", day.strftime("%Y-%m"),
              json.dumps([str(day), pe, pb, source]), ttl_seconds=-1)


def _stoxx() -> dict[str, Observation]:
    return parse_stoxx_factsheet(_get(STOXX).text, STOXX)


def _stoxx_history(today: date, observations: dict[str, Observation]) -> tuple[dict[date, float], dict[date, float]]:
    cache = evidence_cache()
    if {"pe", "pb"} <= observations.keys() and observations["pe"][1].strftime("%Y-%m") < today.strftime("%Y-%m"):
        store_stoxx_month(cache, observations)
    pe, pb = {}, {}
    for month in reversed(nikkei_history_months(today)):
        raw = cache.get(STOXX_MONTHLY_CACHE, "SX5E", month)
        if raw:
            sample, pe_ratio, pb_ratio, _source = json.loads(raw)
            day = date.fromisoformat(sample)
            pe[day], pb[day] = pe_ratio, pb_ratio
    return pe, pb


def _nasdaq_dashboard(symbol: str, today: date) -> dict[str, Observation]:
    # 按最近数个发布周查找 Nasdaq 看板，只采用能识别到目标指数行的发布记录。
    from curl_cffi import requests as curl_requests

    label = {"NDX": "Nasdaq-100®", "SOX": "PHLX Semiconductor™ (SOX™)", "SPX": "S&P 500"}[symbol]
    friday = today - timedelta(days=(today.weekday() - 4) % 7)
    cache = evidence_cache()
    for weeks in range(5):
        issue = friday - timedelta(weeks=weeks)
        url = "https://www.nasdaq.com/docs/global-indexes/global-markets-dashboard-" + issue.strftime("%b-%d-%Y").lower()
        try:
            text = cache.get("nasdaq_dashboard", "us", str(issue))
            cached = text is not None
            receipt = None
            fetched = time.time()
            if text is None:
                response = collection_get(url, timeout=5, transport=curl_requests.get)
                if response.status_code != 200 or not response.content.startswith(b"%PDF"):
                    continue
                receipt = SourceFileReceipt.from_content(response.content)
                text = PdfReader(BytesIO(response.content)).pages[0].extract_text() or ""
            elif text.startswith("{"):
                text = json.loads(text)["text"]
            stamp = re.search(r"Data as of (\d{1,2}/\d{1,2}/\d{4})", text)
            if not stamp or "Dividend Yield NTM P/E" not in " ".join(text.split()):
                continue
            day = datetime.strptime(stamp[1], "%m/%d/%Y").astimezone().date()
            text = re.sub(r"(?<=\d) +(?=[.,%])", "", text)
            pattern = (re.escape(label) + r" +[\d,]+ +(?:[+-]?[\d.]+% +){4}"
                       r"([\d.]+)% +([\d.]+) +[\d.]+ +[+-]?[\d.]+% *")
            match = re.search("^" + pattern + "$", text, re.MULTILINE)
            if match and day <= issue and (issue - day).days <= 10:
                dy, ntm = (float(v.replace(" ", "")) for v in match.groups())
                if 0 <= dy <= 100 and is_positive_finite(ntm):
                    if not cached and receipt is not None:
                        payload = {"text": text, "source_url": url, "date": str(day),
                                   "sha256": receipt.sha256, "parser_version": 1}
                        cache.publish_source_snapshot("nasdaq_dashboard", "us", str(issue),
                                                      json.dumps(payload), fetched, 86400)
                    return {"dy": (dy, day, url), "ntm": (ntm, day, url)}
        except (curl_requests.exceptions.RequestException, PdfReadError, ValueError, IndexError, KeyError, sqlite3.Error) as error:
            logger.debug("Nasdaq 看板 %s 未取得：%s", issue, error)
    raise ValueError("近期 Nasdaq 看板未取得可核验的指数行")


def _dow_benchmark() -> dict[str, Observation]:
    # 从基金披露页面抽取道指基准信息，保留原始资料口径，供指数报告标明参考来源。
    from bs4 import BeautifulSoup
    from curl_cffi import requests as curl_requests

    url = "https://www.ssga.com/us/en/intermediary/etfs/spdr-dow-jones-industrial-average-etf-trust-dia"
    response = collection_get(url, timeout=7, transport=curl_requests.get)
    response.raise_for_status()
    doc = BeautifulSoup(response.content, "html.parser")
    if not any([c.get_text(" ", strip=True) for c in row.select("th, td")] ==
               ["Benchmark", "Dow Jones Industrial Average®"] for row in doc.select("tr")):
        raise ValueError("道指基准身份未核实")
    values = {}
    for section in doc.select("section"):
        heading = section.find("h2", recursive=False)
        if heading is None or heading.select_one(".date") is None:
            continue
        title = heading.get_text(" ", strip=True).split(" as of ")[0]
        if title not in {"Index Characteristics", "Yields"}:
            continue
        stamp = heading.select_one(".date")
        if stamp is None:
            continue
        day = datetime.strptime(stamp.get_text(strip=True), "as of %b %d %Y").astimezone().date()
        for row in section.select("tr"):
            cells = row.select("th, td")
            if len(cells) != 2:
                continue
            label = cells[0].get_text(" ", strip=True)
            if title == "Index Characteristics" and label == "Price/Earnings":
                values["pe"] = (_number(cells[1].get_text(strip=True)), day, url)
            elif title == "Yields" and label.startswith("Index Dividend Yield"):
                values["dy"] = (_number(cells[1].get_text(strip=True)), day, url)
    return values


def fetch_study_valuation(symbol: str, today: date) -> CollectionResult:
    # 按指数并行收集公开估值观察值和历史序列，并保留各市场自己的指标定义。
    basis = {"N225": "日经官网指数权重口径", "SX5E": "STOXX 滚动估值（PE 含亏损样本）",
             "SPX": "Vanguard 标普500基准快照，PE期限未披露", "FTSE": "Vanguard 富时100基准快照，PE期限未披露",
             "KOSPI": "Maochaedung 转引韩国交易所 KOSPI 指数估值",
             "DJI": "道富道琼斯工业平均指数基准快照，PE期限未披露",
             "NDX": "Nasdaq 全球指数看板", "SOX": "Nasdaq 全球指数看板"}[symbol]
    observations: dict[str, Observation] = {}
    histories: dict[str, dict[str, str]] = {}
    jobs: dict[str, Any] = {}
    if symbol in {"NDX", "SOX", "SPX"}:
        jobs["dashboard"] = start_network_request(lambda: _nasdaq_dashboard(symbol, today), name="nasdaq-dashboard")
    if symbol == "N225":
        for key, query in (("pe", "per"), ("pb", "pbr"), ("dy", "dividend")):
            jobs[key] = start_network_request(lambda query=query: _nikkei(query, today), name=f"nikkei-{query}")
    elif symbol == "DJI":
        jobs["snapshot"] = start_network_request(_dow_benchmark, name="dow-benchmark")
    elif symbol == "FTSE":
        jobs["snapshot"] = start_network_request(_vanguard_ftse, name="ftse-benchmark")
        jobs["dy"] = start_network_request(_ftse_yield, name="ftse-yield")
    elif symbol == "SPX":
        jobs["snapshot"] = start_network_request(_vanguard_spx, name="spx-benchmark")
        jobs["dy"] = start_network_request(lambda: _spx_yield(today), name="spx-yield")
    elif symbol in {"SX5E", "KOSPI"}:
        provider = {"SX5E": _stoxx, "KOSPI": _kospi}[symbol]
        jobs["snapshot"] = start_network_request(provider, name="global-factsheet")
    for key, future in jobs.items():
        try:
            value = future.result(timeout=17 if key in ("pe", "pb") and symbol == "N225" else 10)
            if isinstance(value, dict):
                observations.update(value)
            elif symbol == "N225":
                observations[key], histories[key] = value
            else:
                observations[key] = value
        except Exception as exc:  # noqa: BLE001 — 第三方网络、表格及 PDF 解析边界
            logger.warning("指数估值采集失败 %s %s：%s", symbol, key, exc)
    observations = {key: item for key, item in observations.items() if item[1] <= today and is_finite_number(item[0])}
    if not observations:
        return CollectionResult([], make_record(basis, "failed", error_kind="fetch_failed", error_message="估值来源本次采集失败"))
    yield_basis = {"SPX": "S&P DJI 指示股息率", "DJI": "道富披露的基准指数指示年股息率", "FTSE": "FTSE Russell 单张股息率",
                   "SX5E": "STOXX 净收益指数收益与价格指数收益之差"}
    evidence = {k: {"as_of": str(d), "source_url": url, "basis": yield_basis.get(symbol, basis) if k == "dy" else basis,
                    **histories.get(k, {})}
                for k, (_, d, url) in observations.items()}
    val = IndexValuationData(symbol=symbol, date=max(d for _, d, _ in observations.values()),
                             valuation_valid=False, external_evidence=evidence)
    if "ntm" in observations:
        val.pe_ntm = observations["ntm"][0]
        evidence["ntm"]["basis"] = "Nasdaq 看板 · 未来十二个月预期盈利"
        if "dy" in observations and observations["dy"][2] == observations["ntm"][2]:
            evidence["dy"]["basis"] = "Nasdaq 看板披露股息率"
        val.external_evidence = evidence
    if "pe" in observations:
        val.pe_snapshot, val.pe_snapshot_as_of, val.pe_snapshot_source_url = observations["pe"]
        val.pe_snapshot_basis = basis
    if "pb" in observations:
        val.pb, val.pb_as_of, val.pb_source_url = observations["pb"]
        val.pb_basis = basis
    if "dy" in observations:
        val.dividend_yield = observations["dy"][0]
    if symbol == "N225":
        _nikkei_month_ends(val, today)
    if symbol == "SX5E":
        val.monthly_pe, val.monthly_pb = _stoxx_history(today, observations)
        if val.monthly_pe:
            val.monthly_valuation_source = f"STOXX 月末单张（滚动 PE 含亏损样本） · {STOXX}"
    for key, percentile_field, count_field in (
        ("pe", "pe_percentile", "pe_sample_count"), ("pb", "pb_percentile", "pb_sample_count"),
    ):
        history = evidence.get(key, {})
        if "percentile" in history:
            setattr(val, percentile_field, float(history["percentile"]))
            setattr(val, count_field, int(history["sample_count"]))
    wanted = {"pe", "pb", "dy"}
    missing = wanted - set(observations)
    if missing:
        val.valuation_notes.append("本次未取得 " + "、".join({"pe": "PE", "pb": "PB", "dy": "股息率"}[key] for key in sorted(missing)))
    if symbol == "KOSPI":
        val.valuation_notes.append("估值随研究发布更新，交易所日频接口暂未接入")
    return CollectionResult([val], make_record(basis, "partial" if missing else "complete",
                                               error_message="；".join(val.valuation_notes)))


def latest_bis_point(text: str, area: str, today: date) -> tuple[str, float]:
    observations = []
    for row in csv.DictReader(StringIO(text)):
        period = row.get("TIME_PERIOD", "")
        try:
            day = date.fromisoformat(period + "-01" if len(period) == 7 else period)
            val = float(row.get("OBS_VALUE", ""))
        except (ValueError, TypeError):
            continue
        if day <= today and row.get("REF_AREA") == area and is_finite_number(val):
            observations.append((period, val))
    return max(observations)


def _bis(area: str, cpi: bool, today: date) -> tuple[str, float, str]:
    flow = "WS_LONG_CPI" if cpi else "WS_CBPOL"
    code = "M.CN+US+JP+KR+GB+XM.771" if cpi else "D.CN+US+JP+KR+GB+XM"
    start = today - timedelta(days=150 if cpi else 45)
    text = _get(f"{BIS}/{flow}/1.0/{code}", {"format": "csv", "startPeriod": start.isoformat()[:7 if cpi else 10]}).text
    key, value = latest_bis_point(text, area, today)
    return key, value, BIS_CPI if cpi else BIS_RATE


def _bok_table_rate(url: str, today: date) -> tuple[str, float, str]:
    table = _table(_get(url, timeout=(2, 4)).text, "기준금리")
    for _, raw in table.iterrows():
        year, md, value = raw.tolist()[:3]
        parts = re.search(r"(\d+)월\s*(\d+)일", str(md))
        if not parts:
            continue
        day = date(int(year), int(parts[1]), int(parts[2]))
        if day <= today:
            return str(day), _number(value), url
    raise ValueError("韩国央行利率未取得")


def _bok_rate(today: date) -> tuple[str, float, str]:
    try:
        return _bok_table_rate(BOK_POLICY, today)
    except (requests.RequestException, ValueError, IndexError):
        return _bok_table_rate(BOK, today)


def _market_cpi(area: str, today: date) -> tuple[str, float, str]:
    if area == "JP":
        from bs4 import BeautifulSoup

        try:
            page = BeautifulSoup(_get(JP_STATISTICS, timeout=(2, 3)).content, "html.parser")
            text = " ".join(page.stripped_strings)
            match = re.search(r"Consumer Price Index\s+([+-]?\d+(?:\.\d+)?)\s*%\s+([A-Za-z]+ \d{4})\s+change over the year", text)
            if match:
                month = datetime.strptime(match[2], "%B %Y").replace(tzinfo=ZoneInfo("Asia/Tokyo")).date()
                if 0 <= (today - month).days <= 90:
                    return month.strftime("%Y-%m"), float(match[1]), JP_STATISTICS
        except (requests.RequestException, ValueError) as error:
            logger.info("日本统计局全国 CPI 未取得：%s", error)
    return _bis(area, True, today)


def _bok_reference(today: date) -> tuple[str, float, str] | None:
    saved = evidence_cache().get("bok_base_rate", "KR", "last-success")
    if saved:
        day, value, *sources = json.loads(saved)
        if date.fromisoformat(day) <= today:
            return day, float(value), sources[0] if sources else BOK
    return None


def _macro_reference(cache: CacheManager, area: str, label: str, today: date) -> tuple[str, float, str] | None:
    saved = cache.get("global_macro_observation", area, label)
    if saved:
        period, value, source = json.loads(saved)
        sampled = date.fromisoformat(period + "-01" if len(period) == 7 else period)
        max_age = 150 if label == "当地CPI同比" else 45
        if 0 <= (today - sampled).days <= max_age:
            return period, float(value), source
    return _bok_reference(today) if area == "KR" and label == "政策利率" else None


def _euro_hicp(today: date) -> tuple[str, float, str, str] | None:
    # 核对欧元区 HICP 响应的地区、频率和指数口径，再整理可用的同比指标。
    params = {"geo": "EA", "unit": "RCH_A", "coicop18": "TOTAL", "freq": "M", "lastTimePeriod": "3"}
    response = _get(EU_HICP, params, timeout=(2, 4))
    payload = response.json()
    dimensions = payload["dimension"]
    if payload.get("source") != "ESTAT" or payload["id"] != ["freq", "unit", "coicop18", "geo", "time"]:
        raise ValueError("欧盟统计局 HICP 数据维度不符")
    for key in ("freq", "unit", "coicop18", "geo"):
        if dimensions[key]["category"]["index"] != {params[key]: 0}:
            raise ValueError("欧盟统计局 HICP 数据口径不符")
    periods = dimensions["time"]["category"]["index"]
    for period in sorted(periods, reverse=True):
        day = date.fromisoformat(period + "-01")
        position = str(periods[period])
        if not 0 <= (today - day).days <= 62 or position not in payload["value"]:
            continue
        value = payload["value"][position]
        flag = payload.get("status", {}).get(position, "")
        if flag in ("", "e", "p") and is_finite_number(value):
            return period, float(value), response.url, {"e": "（估计值）", "p": "（初步值）"}.get(flag, "")
        break
    return None


def fetch_study_macro(symbol: str, today: date) -> CollectionResult:
    # 同时读取目标地区的宏观指标及对应时点，必要时用已保存的参考数据补充并标明来源。
    area = {"000300": "CN", "SPX": "US", "N225": "JP", "KOSPI": "KR", "FTSE": "GB", "SX5E": "XM"}[symbol]
    jobs = {
        "当地CPI同比": start_network_request(lambda: _market_cpi(area, today), name="market-cpi"),
        "政策利率": start_network_request(
            lambda: _bok_rate(today) if area == "KR" else _bis(area, False, today), name="market-rate"),
    }
    macro = MacroContext(symbol=symbol, fetch_date=today)
    hicp_job = start_network_request(lambda: _euro_hicp(today), name="euro-hicp") if area == "XM" else None
    cache = evidence_cache()
    used_reference = False
    for label, job in jobs.items():
        cached = False
        try:
            period, value, source = job.result(timeout=13 if area == "KR" else 11)
        except Exception as exc:  # noqa: BLE001 — 第三方数据源可能返回异常结构
            logger.warning("宏观采集失败 %s %s：%s", symbol, label, repr(exc))
            reference = _macro_reference(cache, area, label, today)
            if reference is None:
                macro.notes.append(f"{label}本次采集失败")
                continue
            period, value, source = reference
            cached = used_reference = True
            macro.notes.append(f"{label}本次采集失败，引用 {period} 的已核验观测")
        else:
            if source in (BOK, BOK_POLICY):
                cache.put("bok_base_rate", "KR", "last-success", json.dumps([period, value, source]), ttl_seconds=-1)
            else:
                prior = _macro_reference(cache, area, label, today)
                if prior is None or period >= prior[0]:
                    cache.put("global_macro_observation", area, label, json.dumps([period, value, source]), ttl_seconds=-1)
        label_source = {BOK: "韩国央行", BOK_POLICY: "韩国央行", JP_STATISTICS: "日本统计局"}.get(source, "BIS")
        macro.local_evidence.append({"label": label, "value": value, "as_of": period, "source_url": source,
                                     "source": f"{label_source}历史缓存" if cached else label_source})
    count = len(macro.local_evidence)
    if hicp_job is not None:
        try:
            hicp = hicp_job.result(timeout=7)
            last_cpi = next((str(item["as_of"]) for item in macro.local_evidence if item["label"] == "当地CPI同比"), "")
            if hicp and hicp[0] > last_cpi:
                macro.local_evidence.append({"label": "欧元区 HICP 同比" + hicp[3], "as_of": hicp[0],
                                             "value": hicp[1], "source_url": hicp[2], "source": "欧盟统计局"})
        except (requests.RequestException, KeyError, TypeError, ValueError, TimeoutError) as error:
            logger.info("欧元区 HICP 未取得：%s", error)
    state = "complete" if count == 2 and not used_reference else "partial" if count else "failed"
    source = "／".join(dict.fromkeys(str(item["source"]).removesuffix("历史缓存") for item in macro.local_evidence)) or "BIS"
    if macro.local_evidence and not count:
        state = "partial"
    return CollectionResult([macro] if macro.local_evidence else [], make_record(source, state, error_message="；".join(macro.notes),
                                                                  error_kind="fetch_failed" if not count or used_reference else ""))


def main() -> int:
    """首次补齐日经日频估值档案。已入库月份可直接跳过。"""
    cache = evidence_cache()
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    failures = []
    filled = 0
    for month in nikkei_history_months(today):
        for query in ("per", "pbr", "dividend"):
            try:
                if fill_nikkei_month(cache, query, month):
                    filled += 1
                    time.sleep(0.5)
            except (requests.RequestException, ValueError, StopIteration) as exc:
                failures.append(f"{month} {query}")
                logger.warning("日经历史估值采集失败 %s %s：%s", month, query, exc)
                time.sleep(1)
    print(f"日经估值新增 {filled} 个指标月，待补 {len(failures)} 个指标月。")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
