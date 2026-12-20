"""策略指数公开官方估值：实际交易日 PE 与独立月度快照。"""
import logging
import ssl
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.schemas import IndexClosePriceData, IndexValuationData
from stock_robot.domains.index.strategy_data import StrategyDataProvider, finite_number

logger = logging.getLogger(__name__)
HISTORY_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
CURRENT_URL = "https://www.csindex.com.cn/csindex-home/data-service/indexValuation"
CURRENT_NAMES = {
    "000001": "上证指数", "000010": "上证180", "000016": "上证50", "000300": "沪深300",
    "000009": "上证380", "000015": "红利指数", "000922": "中证红利", "000905": "中证500",
}
CURRENT_PE_BASIS = "官方当前PE（来源字段pe，口径未声明）"
CSI_MONTHLY_PE_SOURCE = "中证指数日频滚动PE（计算用股本，取每月末交易日）"
SW_DAILY_URL = "https://www.swsresearch.com/institute-sw/api/index_analysis/index_analysis_report/"


def sw_daily_closes(symbol: str, end: date) -> list[IndexClosePriceData]:
    """申万一级行业日报与历史趋势为同机构不同接口。日报仅披露收盘，不能推算高低价。"""
    start = end - timedelta(days=1835)
    params = {"page": 1, "page_size": 1500, "index_type": "一级行业", "type": "DAY",
              "start_date": start.isoformat(), "end_date": end.isoformat(), "swindexcode": symbol}
    # 申万服务端可能缺中间证书。复用系统信任链，保持主机名与证书校验。
    with tempfile.TemporaryDirectory(prefix="sw-trust-") as folder:
        bundle = Path(folder) / "ca.pem"
        authorities = ssl.create_default_context().get_ca_certs(binary_form=True)
        bundle.write_text("".join(ssl.DER_cert_to_PEM_cert(cert) for cert in authorities), encoding="ascii")
        response = collection_get(SW_DAILY_URL, params=params, headers={"User-Agent": "Mozilla/5.0"},
                                  verify=str(bundle), timeout=(3, 6))
    response.raise_for_status()
    payload = response.json()
    data = payload["data"]
    rows = data["results"]
    if str(payload.get("code")) != "200" or not isinstance(rows, list) or data.get("count") != len(rows) or data.get("next"):
        raise ValueError("申万日报响应无效或分页不完整")
    values: dict[date, float] = {}
    for row in rows:
        day = _date(str(row["bargaindate"])[:10])
        close = _positive(row["closeindex"])
        if str(row["swindexcode"]) != symbol or not day or not start <= day <= end or day.weekday() >= 5 or not close:
            raise ValueError("申万日报代码、日期或收盘点位无效")
        if day in values and values[day] != close:
            raise ValueError("申万日报同日收盘冲突")
        values[day] = close
    result = []
    previous = None
    for day, close in sorted(values.items()):
        item = IndexClosePriceData(symbol=symbol, trade_date=day, close=close,
                                   change_pct=(close / previous - 1) * 100 if previous else None)
        item._data_source = "申万指数日报（同机构收盘备源）"
        result.append(item)
        previous = close
    return result


def _date(value: Any) -> date | None:
    if isinstance(value, date):
        return value.date() if isinstance(value, datetime) else value
    try:
        raw = str(value).strip()
        if len(raw) == 8 and raw.isdigit():
            raw = f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
        return date.fromisoformat(raw)
    except (ValueError, TypeError):
        return None


def _positive(value: Any) -> float | None:
    number = finite_number(value)
    return number if number is not None and number > 0 else None


def _start(end: date) -> date:
    # 闰日使用五年前同月最后有效日，而非固定 1825 天。
    try:
        return end.replace(year=end.year - 5)
    except ValueError:
        return end.replace(year=end.year - 5, day=28)


class StrategyValuationProvider(StrategyDataProvider):
    """复用有超时的网络与 SQLite 缓存，保留每个指标的来源和日期。"""

    def __init__(self, cache_path: Path | None = None, timeout: float = 12, max_workers: int = 4,
                 *, request_timeout: tuple[float, float] | None = None):
        super().__init__(cache_path, timeout, max_workers)
        self.request_timeout = request_timeout

    def _get_json(self, url: str, params: dict | None = None) -> dict:
        if self.request_timeout is None:
            return super()._get_json(url, params)
        response = collection_get(url, params=params, timeout=self.request_timeout)
        response.raise_for_status()
        return response.json()

    def _factsheet(self, symbol: str, provider: str, end: date) -> dict:
        from stock_robot.domains.index.valuation_factsheet import fetch_factsheet
        return fetch_factsheet(symbol, provider, end, self.request_timeout or self.timeout, cache=self._cache)

    def _current_pb(self, symbol: str, end: date) -> dict:
        if symbol not in CURRENT_NAMES:
            return {}
        data = self._get_json(CURRENT_URL).get("data") or {}
        for row in data.get("indexValuations") or []:
            if row.get("indexName") == CURRENT_NAMES[symbol]:
                sampled = _date(row.get("tradeDate"))
                if sampled is not None and 0 <= (end - sampled).days <= 14:
                    return {"symbol": symbol, "as_of": sampled, "pb": row.get("pb"),
                            "pe": row.get("pe"), "dp": row.get("dp"),
                            "pe_snapshot": row.get("pe"), "pe_basis": CURRENT_PE_BASIS,
                            "pb_basis": "官方每日估值", "source_url": CURRENT_URL}
        return {}

    def fetch_current(self, symbol: str, end: date | None = None) -> IndexValuationData | None:
        """仅披露当前官方快照，不查询历史，也不读取 peg。"""
        if symbol not in CURRENT_NAMES:
            return None
        end = end or datetime.now().astimezone().date()
        snapshot = self._source_snapshot("valuation_current", symbol, "csi", end, lambda: self._current_pb(symbol, end))
        sampled = _date(snapshot.get("as_of"))
        pe, pb = _positive(snapshot.get("pe")), _positive(snapshot.get("pb"))
        dividend = finite_number(str(snapshot.get("dp")).removesuffix("%"))
        if dividend is not None and dividend < 0:
            dividend = None
        if sampled is None or (pe is None and pb is None and dividend is None):
            return None
        return IndexValuationData(
            symbol=symbol, date=sampled, pe_snapshot=pe, pe_snapshot_as_of=sampled if pe is not None else None,
            pe_snapshot_basis=CURRENT_PE_BASIS if pe is not None else "",
            pe_snapshot_source_url=CURRENT_URL if pe is not None else "",
            pb=pb, pb_as_of=sampled if pb is not None else None, pb_basis=snapshot["pb_basis"] if pb is not None else "",
            pb_source_url=CURRENT_URL if pb is not None else "", dividend_yield=dividend,
            valuation_valid=False, valuation_notes=["当前官方PE/PB/股息快照，不含历史分位；peg 未使用"],
        )

    def _source_snapshot(self, kind: str, symbol: str, provider: str, end: date, source: Any) -> dict:
        """每个来源单独缓存；未披露数值仍是成功响应。"""
        key = f"{provider}:{symbol}:{end}"
        cached = self._read_refresh_cached(kind, key)
        if cached is not None and not self.refresh_cache:
            if not cached["ok"]:
                raise RuntimeError(cached["error"])
            return cached["value"]
        try:
            snapshot = source()
            sampled = _date(snapshot.get("as_of")) if snapshot else None
            max_age = 14 if kind in {"valuation_daily_pb", "valuation_current"} else 62
            if not snapshot:
                if self.refresh_cache and cached and cached.get("ok") and cached.get("value"):
                    self.refresh_notes.append("估值刷新为空，使用原日期缓存")
                    return cached["value"]
                self._write_cached(kind, key, {"ok": True, "value": {}}, ttl=300)
                return {}
            if snapshot.get("symbol") != symbol or sampled is None or not 0 <= (end - sampled).days <= max_age:
                raise ValueError("官方快照代码、日期无效或已过期")
            if kind != "valuation_factsheet" or "sha256" not in snapshot:
                self._write_cached(kind, key, {"ok": True, "value": snapshot})
            return snapshot
        except Exception as exc:  # noqa: BLE001, RUF100 — 快照网络与 PDF 解析边界独立降级
            logger.warning("官方估值源 %s %s 失败: %s", kind, symbol, exc)
            if self.refresh_cache and cached and cached.get("ok") and cached.get("value"):
                self.refresh_notes.append("估值刷新失败，使用原日期缓存")
                return cached["value"]
            self._write_cached(kind, key, {"ok": False, "error": str(exc)}, ttl=300)
            raise

    def fetch_csi300_monthly(self, end: date) -> dict[str, dict[date, float]]:
        """保留沪深300月末滚动PE和市净率，按指标独立校验。"""
        import akshare as ak

        result = {}
        for key, fetch, column in (
            ("monthly_pe", ak.stock_index_pe_lg, "滚动市盈率"),
            ("monthly_pb", ak.stock_index_pb_lg, "市净率"),
        ):
            try:
                frame: Any = fetch(symbol="沪深300")
                months: dict[tuple[int, int], set[tuple[date, float]]] = {}
                for row in frame.to_dict("records"):
                    day = _date(row.get("日期"))
                    number = _positive(row.get(column))
                    if day is None or number is None or day > end or day.weekday() >= 5:
                        continue
                    if (day.year, day.month) == (end.year, end.month) and (end + timedelta(days=1)).month == end.month:
                        continue
                    months.setdefault((day.year, day.month), set()).add((day, number))
                series = dict(sorted(next(iter(values)) for values in months.values() if len(values) == 1))
                if series:
                    result[key] = series
            except Exception as exc:  # noqa: BLE001 — AkShare 请求和解析独立降级
                logger.warning("沪深300月频估值获取失败 %s: %s", key, type(exc).__name__)
        return result

    def fetch_csi300_official_monthly_pe(self, end: date) -> dict[date, float]:
        """按实际月末行情日取值，缺 PE 的月份留空。"""
        try:
            rows = self.fetch_official_history("000300", end)
        except Exception as exc:  # noqa: BLE001 — 官方行情请求和解析边界
            logger.warning("中证沪深300月末PE不可用：%s", type(exc).__name__)
            return {}
        months: dict[tuple[int, int], tuple[date, float | None]] = {}
        for row in rows:
            day = _date(row.get("tradeDate"))
            if (row.get("indexCode") != "000300" or day is None or not _start(end) <= day <= end
                    or day.weekday() >= 5 or _positive(row.get("close")) is None):
                continue
            month = (day.year, day.month)
            if month == (end.year, end.month) and (end + timedelta(days=1)).month == end.month:
                continue
            if month not in months or day > months[month][0]:
                months[month] = (day, _positive(row.get("peg")))
        return dict(sorted((day, pe) for day, pe in months.values() if pe is not None))

    def fetch_sw(self, symbol: str, end: date) -> IndexValuationData | None:
        """按截止日缓存申万一级行业整批估值。"""
        kind, key = "valuation_sw", f"一级行业:{end}"
        old = self._read_refresh_cached(kind, key)
        rows = old
        if rows is None or self.refresh_cache:
            try:
                import akshare as ak

                frame: Any = ak.index_analysis_daily_sw(
                    symbol="一级行业", start_date=(end - timedelta(days=7)).strftime("%Y%m%d"),
                    end_date=end.strftime("%Y%m%d"),
                )
                rows = [
                    [str(row["指数代码"]).split(".")[0], str(row["发布日期"]),
                     *[finite_number(row.get(name)) for name in ("市盈率", "市净率", "股息率")]]
                    for row in frame.to_dict("records")
                ]
                rows = [row for row in rows
                        if (day := _date(row[1])) is not None and day <= end and day.weekday() < 5
                        and (_positive(row[2]) is not None or _positive(row[3]) is not None
                             or (row[4] is not None and row[4] >= 0))]
                if not rows:
                    raise ValueError("申万一级行业估值为空")
                if old and not {row[0] for row in old} <= {row[0] for row in rows}:
                    raise ValueError("申万指数日报刷新覆盖退化")
                self._write_cached(kind, key, rows)
            except Exception as exc:  # noqa: BLE001 — AkShare 请求边界
                logger.warning("申万估值刷新失败：%s", type(exc).__name__)
                rows = old
                if old:
                    self.refresh_notes.append("申万估值刷新失败，使用原日期缓存")
        candidates = {}
        for code, raw_date, pe, pb, dividend in rows or []:
            day = _date(raw_date)
            if code == symbol and day is not None and day <= end and day.weekday() < 5:
                values = (_positive(pe), _positive(pb), dividend if dividend is not None and dividend >= 0 else None)
                if any(v is not None for v in values):
                    candidates.setdefault(day, set()).add(values)
        if not candidates:
            return None
        day = max(candidates)
        if len(candidates[day]) != 1:
            return None
        pe, pb, dividend = candidates[day].pop()
        url = "https://www.swsresearch.com/institute_sw/allIndex/analysisIndex"
        basis = "申万指数日报"
        result = IndexValuationData(
            symbol=symbol, date=day, pe_snapshot=pe, pb=pb, dividend_yield=dividend,
            pe_snapshot_as_of=day if pe is not None else None,
            pe_snapshot_basis=basis if pe is not None else "",
            pe_snapshot_source_url=url if pe is not None else "",
            pb_as_of=day if pb is not None else None, pb_basis=basis,
            pb_source_url=url if pb is not None else "",
        )
        return result

    def fetch(self, symbol: str, provider: str = "csi", end: date | None = None, *,
              include_daily_pe: bool = True) -> IndexValuationData | None:
        # 分开读取官方日频估值和资料快照，保留披露口径与历史分位可用性的差异。
        end = end or datetime.now().astimezone().date()
        notes = ["公开官方数据未提供可验证的 PB 日频历史，PB 历史分位不可用"]
        history: dict[date, float | None] = {}
        if provider in {"csi", "sse"} and include_daily_pe:
            try:
                for row in self.fetch_official_history(symbol, end):
                    sampled = _date(row.get("tradeDate"))
                    if (str(row.get("indexCode")) != symbol or sampled is None
                        or not _start(end) <= sampled <= end or sampled.weekday() >= 5
                        or _positive(row.get("close")) is None):
                        continue
                    history[sampled] = _positive(row.get("peg"))
                if not history:
                    notes.append("官方日频滚动 PE 数据不可用")
            except Exception as exc:  # noqa: BLE001 — 官方网络边界独立降级
                logger.warning("策略估值历史源失败 %s: %s", symbol, exc)
                notes.append(f"官方日频PE请求失败：{type(exc).__name__}: {exc}")
        elif provider == "cni":
            notes.append("国证公开单张 PE 未声明 TTM，不能计算滚动 PE 历史分位")
        elif provider not in {"csi", "sse"}:
            notes.append("申万指数估值源不可用，无公开历史分位")
        snapshots = []
        for source in (self._factsheet,):
            try:
                snapshot = self._source_snapshot("valuation_factsheet", symbol, provider, end, lambda source=source: source(symbol, provider, end))
                if snapshot:
                    snapshots.append(snapshot)
                else:
                    notes.append("官方月度估值单张暂不可用或未提供估值")
            except Exception as exc:  # noqa: BLE001 — 单张网络和 PDF 边界独立降级
                logger.warning("策略估值单张失败 %s: %s", symbol, exc)
                notes.append(f"官方月度估值单张请求失败：{type(exc).__name__}: {exc}")
        if symbol in CURRENT_NAMES and provider in {"csi", "sse"}:
            try:
                snapshot = self._source_snapshot("valuation_daily_pb", symbol, provider, end, lambda: self._current_pb(symbol, end))
                if snapshot:
                    snapshots.append(snapshot)
            except Exception as exc:  # noqa: BLE001 — 每日估值网络边界独立降级
                logger.warning("官方每日 PB 源失败 %s: %s", symbol, exc)
        latest = max(history) if history else None
        pe = history[latest] if latest else None
        samples = sorted((d, value) for d, value in history.items() if value is not None)
        dates = [latest] if latest else []
        values: dict[str, Any] = {"pe_ttm": pe, "pe_as_of": latest if pe is not None else None,
            "pe_sample_count": len(samples), "pe_basis": "官方滚动PE（计算用股本，已与官方单张核对）" if history else "",
            "pe_source_url": HISTORY_URL if history else "", "valuation_valid": False,
            "percentile_sample_start": samples[0][0] if samples else None,
            "percentile_sample_end": samples[-1][0] if samples else None}
        # 分位统一在提供器内按五年有效交易日计算；缺值或过期不作当前判断。
        if pe is not None and latest and (end - latest).days <= 14 and len(samples) >= 252:
            values.update(pe_percentile=round(sum(v <= pe for _, v in samples) / len(samples) * 100, 1),
                          valuation_valid=True)
        elif history:
            notes.append("滚动PE历史样本不足或最新值不可用，不计算当前历史分位")
        if latest and (end - latest).days > 14:
            notes.append(f"官方日频PE过期，最新日期{latest}，仅作历史参考")
        for snapshot in snapshots:
            sampled = _date(snapshot.get("as_of"))
            if snapshot.get("symbol") != symbol or sampled is None or not 0 <= (end - sampled).days <= (14 if snapshot.get("source_url") == CURRENT_URL else 62):
                notes.append("官方快照代码、日期无效或已过期，已拒绝使用")
                continue
            pb = _positive(snapshot.get("pb"))
            dividend = finite_number(str(snapshot.get("dp")).removesuffix("%"))
            if dividend is not None and dividend >= 0:
                values["dividend_yield"] = dividend
            if pb is None:
                notes.append("官方单张未披露 PB 或布局不可解析")
            if pb is not None and (values.get("pb_as_of") is None or sampled >= values["pb_as_of"]):
                values.update(pb=pb, pb_as_of=sampled, pb_basis=snapshot.get("pb_basis") or "官方月度单张",
                              pb_source_url=snapshot.get("source_url") or "")
                dates.append(sampled)
            snapshot_pe = _positive(snapshot.get("pe_snapshot"))
            if snapshot_pe is not None:
                values.update(pe_snapshot=snapshot_pe, pe_snapshot_as_of=sampled,
                              pe_snapshot_basis=snapshot.get("pe_basis") or "官方单张未声明 TTM",
                              pe_snapshot_source_url=snapshot.get("source_url") or "")
                if not history:
                    values.update(pe_basis=snapshot.get("pe_basis") or "官方单张未声明 TTM",
                                  pe_source_url=snapshot.get("source_url") or "")
                dates.append(sampled)
        if values.get("pb") is None:
            notes.append("当前官方 PB 快照不可用")
        result = IndexValuationData(symbol=symbol, date=max(dates) if dates else end, valuation_notes=notes, **values)
        return result
