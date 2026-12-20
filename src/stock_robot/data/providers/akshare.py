"""AkShare 数据源适配器 — A 股数据采集"""
import csv
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import UTC, date, datetime, timedelta, timezone
from itertools import pairwise
from threading import local
from typing import Any, cast

import akshare as ak
from pandas import NaT

from stock_robot.core.paths import dataset_dir

# akshare 无完整类型标注，接口返回值形态随版本变化，统一按 Any 处理
ak = cast(Any, ak)

from stock_robot.core.numbers import parse_cn_number
from stock_robot.core.retry import retry_on_network_error, start_network_request
from stock_robot.data.base import CollectionResult, DataSource
from stock_robot.data.collection_state import ValueResult, make_record
from stock_robot.data.freshness import price_issue
from stock_robot.data.processing.hk_financial_metrics import (
    GROSS_MARGIN_BASIS,
    gross_margins,
)
from stock_robot.data.processing.source_selection import select_history
from stock_robot.data.providers.hk_alternatives import baidu_metric, tencent_history
from stock_robot.data.providers.hk_eastmoney import (
    daily_history,
    financial_report_directory,
    financial_statement,
    finite_number,
    stock_snapshot,
    valuation_comparison_snapshot,
)
from stock_robot.data.schemas import (
    CapitalFlowData,
    DataCollectionRecord,
    FinancialData,
    IndexClosePriceData,
    IndexPriceData,
    IndexValuationData,
    IndustryData,
    MacroContext,
    NewsData,
    PriceData,
    ValuationData,
)

logger = logging.getLogger(__name__)
_THS_GROSS_MARGIN_BASIS = "同花顺财务摘要-销售毛利率（摘要口径，未重算）"


def _hk_capex(cash: dict[str, Any]) -> float | None:
    """两项购建支出均存在才计算完整资本开支；零值有效。"""
    fixed, other = (finite_number(cash.get(code)) for code in ("005005", "005007"))
    return abs(fixed) + abs(other) if fixed is not None and other is not None else None


def _hk_trading_days(code: str, start: date, end: date) -> tuple[set[date], str]:
    """日线只提供长窗校验日期；不提供或派生任何估值数值。"""
    def dates(lines, *, eastmoney=False) -> set[date]:
        result = set()
        for line in lines:
            try:
                fields = line.split(",") if eastmoney else line
                day = _parse_date(fields[0])
                if start <= day <= end and day.weekday() < 5:
                    result.add(day)
            except (ValueError, TypeError, IndexError, AttributeError) as error:
                logger.debug("跳过交易日历异常日期：%s", error)
        return result

    try:
        lines = []
        for year in range(start.year, end.year + 1):
            rows = tencent_history(code, str(max(start, date(year, 1, 1))),
                                   str(min(end, date(year, 12, 31))), 400)
            if not rows:
                raise ValueError(f"{year} 年腾讯日线为空")
            lines.extend(rows)
        days = dates(lines)
        if not days:
            raise ValueError("腾讯日线无有效交易日期")
        return days, f"长窗交易日历：腾讯港股日线，{start} 至 {end}，{len(days)} 个日期；估值数值仍来自百度"
    except Exception as error:  # 第三方日历边界；失败才使用独立备用源
        reason = f"腾讯日历失败（{type(error).__name__}：{str(error)[:180]}）"
        logger.warning("%s", reason)
    try:
        days = dates(daily_history(code, start.strftime("%Y%m%d"), end.strftime("%Y%m%d"),
                                   (end - start).days + 1), eastmoney=True)
        if not days:
            raise ValueError("东财日线无有效交易日期")
        return days, (f"长窗交易日历回退成功：东方财富港股日线，{start} 至 {end}，{len(days)} 个日期；"
                      f"{reason}；仅用于日历校验，估值数值仍来自百度")
    except Exception as error:  # 第三方日历边界；双源失败不接受百度周末采样
        message = f"长窗交易日历不可用：{reason}；东财日历失败（{type(error).__name__}：{str(error)[:180]}）"
        logger.warning("%s", message)
        return set(), message


def _hk_history_window(fetch, code: str, metric: str) -> tuple[dict[date, float], int, str]:
    """百度长窗优先五年，失败或空值回退三年，均失败保留短窗。"""
    from stock_robot.core.numbers import is_positive_finite

    for label, days in (("近五年", 1827), ("近三年", 1096)):
        try:
            points = fetch(code, metric, chart_select=label)
            if points and any(is_positive_finite(value) for value in points.values()):
                return points, days, label
        except Exception as error:
            logger.warning("百度港股%s %s不可用: %s", label, metric, error)
    return {}, 365, "近一年"


def _resolve_eastmoney_to_sw(industry: str) -> tuple[str, str] | None:
    """仅解析本地人工核验的高置信东财→申万唯一映射。"""

    path = dataset_dir() / "eastmoney_sw_mapping.csv"
    try:
        with open(path, encoding="utf-8") as file:
            for row in csv.DictReader(file):
                if row.get("eastmoney_industry") == industry and row.get("confidence") == "high":
                    return row.get("sw_level1", ""), row.get("sw_level2", "")
    except OSError:
        logger.warning("无法读取东财申万映射表")
    return None

# 海外指数代码 → 全球指数接口所需的中文名称
_OVERSEAS_NAME_MAP = {
    "HSI": "恒生指数",
    "HSTECH": "恒生科技指数",
    "HSCEI": "恒生中国企业指数",
    "SPX": "标普500",
    "NDX": "纳斯达克100",
    "IXIC": "纳斯达克综合",
    "DJI": "道琼斯工业平均",
}

# 海外指数新浪源代码：港股直传代码，美股带 "." 前缀
_OVERSEAS_SINA_SYMBOLS = {
    "HSI": "HSI",
    "HSTECH": "HSTECH",
    "HSCEI": "HSCEI",
    "SPX": ".INX",
    "NDX": ".NDX",
    "IXIC": ".IXIC",
    "DJI": ".DJI",
}


def _row_get_any(row: Any, *keys: str, default: Any = None) -> Any:
    """按候选列名读取一行数据，兼容不同 AkShare 接口的中英文列名。"""
    for key in keys:
        value = row.get(key)
        if value is not None:
            return value
    return default


def get_total_shares_result(symbol: str, financials: list | None = None) -> ValueResult[float]:
    """总股本三级链：东财轻量接口 → 新浪流通股本 → 财报反推（离线兜底）

    财报反推口径：累计净利润 ÷ 累计基本每股收益，禁止单季/累计混用。
    """
    # 1. 东财轻量接口（在线优先）
    try:
        df: Any = _ak_individual_info_em(symbol)
        if df is not None and "item" in df.columns and "value" in df.columns:
            info = dict(zip(df["item"], df["value"]))
            shares = parse_cn_number(str(info.get("总股本", "")))
            if shares is not None and shares > 0:
                return ValueResult(shares, make_record("东财总股本", "complete", collected_at=datetime.now().astimezone()))
    except Exception:
        logger.debug("东财总股本获取失败，切换新浪源")
    # 2. 新浪流通股本（在线）
    try:
        end = datetime.now().astimezone().date().strftime("%Y%m%d")
        start = (datetime.now().astimezone().date() - timedelta(days=10)).strftime("%Y%m%d")
        df: Any = _ak_daily(symbol=symbol, start_date=start, end_date=end, adjust="")
        if df is not None and "outstanding_share" in df.columns and len(df) > 0:
            last = df["outstanding_share"].iloc[-1]
            if last is not None and str(last) not in ("nan", "None") and float(last) > 0:
                return ValueResult(float(last), make_record("新浪流通股本", "complete", collected_at=datetime.now().astimezone()))
    except Exception:
        logger.debug("新浪流通股本获取失败，切换财报反推")
    # 3. 财报反推（离线兜底）
    if financials:
        fin = sorted(financials, key=lambda x: x.fiscal_quarter)
        latest = fin[-1]
        # >0 判断统一口径，避免 NaN 真值通过
        if latest.net_profit is not None and latest.basic_eps is not None and latest.net_profit > 0 and latest.basic_eps > 0:
            return ValueResult(latest.net_profit / latest.basic_eps, make_record(
                "财报反推", "complete", collected_at=datetime.now().astimezone()))
    return ValueResult(None, make_record("总股本", "failed", error_kind="empty",
                                         error_message="总股本来源均不可用"))


def get_total_shares(symbol: str, financials: list | None = None) -> float | None:
    """兼容旧调用方，仅返回股本数值。"""
    return get_total_shares_result(symbol, financials).value


def _get_industry_name(symbol: str) -> str:
    """行业名两级链：东财轻量接口 → 本地映射表（离线兜底）"""
    try:
        df: Any = _ak_individual_info_em(symbol)
        if df is not None and "item" in df.columns and "value" in df.columns:
            info = dict(zip(df["item"], df["value"]))
            ind = str(info.get("行业", "") or "").strip()
            if ind and ind != "未知":
                return ind
    except Exception:
        logger.debug("东财行业信息获取失败，切换本地映射表")
    try:
        from stock_robot.data.processing.industry_classifier import IndustryClassifier
        cls = IndustryClassifier().lookup(symbol)
        if cls.sw_level1 and cls.sw_level1 not in ("综合", "未知"):
            return cls.sw_level1
    except Exception:
        logger.debug("本地行业映射表不可用")
    return ""


def _normalize_percentage(value: float | None) -> float | None:
    """同花顺百分比字段始终按百分数返回，转小数时不按数值大小猜单位。"""
    return value / 100.0 if value is not None else None


@retry_on_network_error()
def _ak_hist(**kwargs):
    return ak.stock_zh_a_hist(**kwargs)


@retry_on_network_error()
def _ak_daily(symbol, start_date, end_date, adjust):
    """新浪源日线数据，symbol 格式: sz000001 / sh600000。"""
    if symbol.startswith("6"):
        sina_symbol = f"sh{symbol}"
    else:
        sina_symbol = f"sz{symbol}"
    return ak.stock_zh_a_daily(symbol=sina_symbol, start_date=start_date, end_date=end_date, adjust=adjust)


@retry_on_network_error()
def _ak_csindex(symbol, start_date, end_date):
    """中证指数公司日线接口（H11025/H11001/000300 等基准指数，返回日期与收盘）"""
    return ak.stock_zh_index_hist_csindex(symbol=symbol, start_date=start_date, end_date=end_date)


def _index_error_kind(error: Exception) -> str:
    if isinstance(error, TimeoutError) or "Timeout" in type(error).__name__ or "超时" in str(error):
        return "timeout"
    return "fetch_failed"


def fetch_index_history_result(symbol: str, start_date: str, end_date: str) -> ValueResult[Any]:
    """中证指数日线的统一结果入口；失败只暴露安全诊断。"""
    try:
        frame = _ak_csindex(symbol=symbol, start_date=start_date, end_date=end_date)
    except Exception as error:  # 第三方网络与响应边界
        kind = _index_error_kind(error)
        logger.warning("中证指数行情请求失败，类型：%s", kind)
        message = "中证指数行情请求超时" if kind == "timeout" else "中证指数行情请求失败"
        return ValueResult(None, make_record("中证指数官网", "failed", error_kind=kind, error_message=message))
    if frame is None or len(frame) == 0:
        return ValueResult(None, make_record("中证指数官网", "empty", error_message="中证指数在请求区间没有数据"))
    return ValueResult(frame, make_record("中证指数官网", "complete", collected_at=datetime.now().astimezone()))

@retry_on_network_error()
def _fetch_overseas_index_sina(symbol: str):
    """海外指数新浪源回退：东财全球指数接口失效时的替代日线源。

    港股走 stock_hk_index_daily_sina（代码直传），美股走 index_us_stock_sina
    （带 "." 前缀）。无映射的符号返回 None，由调用方降级为空数据。
    """
    sina_symbol = _OVERSEAS_SINA_SYMBOLS.get(symbol)
    if sina_symbol is None:
        return None
    if sina_symbol.startswith("."):
        return ak.index_us_stock_sina(symbol=sina_symbol)
    return ak.stock_hk_index_daily_sina(symbol=sina_symbol)


@retry_on_network_error()
def _ak_individual_info_em(symbol):
    """单只股票基本信息接口（轻量，含行业字段）"""
    return ak.stock_individual_info_em(symbol=symbol)


@retry_on_network_error()
def _ak_news(symbol):
    return ak.stock_news_em(symbol=symbol)


@retry_on_network_error()
def _ak_board_industry_cons_em(symbol):
    """行业板块成分股接口（带重试）"""
    return ak.stock_board_industry_cons_em(symbol=symbol)


def _parse_date(value) -> date:
    """解析 AkShare 日期值为 date（支持 date/datetime/字符串，格式 YYYY-MM-DD / YYYYMMDD）"""
    if value is NaT:
        raise ValueError("日期为空 NaT")
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()[:10]
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt).astimezone().date()
        except ValueError:
            continue
    raise ValueError(f"无法解析日期: {value}")


def _fetch_sw_peers(sw_level2: str, sw_level1: str) -> tuple[list[dict[str, Any]], str]:
    """按申万二级优先、一级回退获取完整同行池。

    行业树的一级、二级节点都能直接返回完整成分表。一次分析最多请求二级和
    一级各一次，避免旧实现按模糊名称遍历多个三级行业导致的慢、错配和限流。
    """
    from stock_robot.data.storage.industry_mapping_builder import (
        fetch_constituents,
        fetch_taxonomy_codes,
    )

    try:
        level1_codes, level2_codes = fetch_taxonomy_codes()
    except Exception as e:
        logger.warning("无法获取申万行业代码: %s", e)
        return [], ""

    candidates = [
        (level2_codes.get(sw_level2), "申万二级"),
        (level1_codes.get(sw_level1), "申万一级"),
    ]
    for industry_code, scope in candidates:
        if not industry_code:
            continue
        try:
            stocks = fetch_constituents(industry_code)
        except Exception as e:
            logger.warning("获取%s成分股失败 %s: %s", scope, industry_code, e)
            continue
        peers = [
            {
                "symbol": stock["symbol"],
                "name": stock["name"],
                "market_cap": stock["market_cap"] * 1e8,
                "pe_ttm": stock["pe_ttm"],
                "pb": stock["pb"],
            }
            for stock in stocks
            if stock["market_cap"] is not None and stock["market_cap"] > 0
        ]
        if peers:
            return peers, scope
    return [], ""


def _parse_debt_new(bs_df: Any) -> dict[str, tuple[float | None, float | None, float | None]]:
    """解析 THS 新长表资产负债表 → {报告期: (equity, assets, common_equity)}

    common_equity 为普通股东权益（所有者权益 − 其他权益工具 − 优先股），
    PB 口径与市场惯例（腾讯/东财）一致；相关指标缺失时等于 equity。
    """
    balance_map: dict[str, tuple[float | None, float | None, float | None]] = {}
    per_date: dict[str, dict[str, float | None]] = {}
    for _, row in bs_df.iterrows():
        period = str(row.get("report_date", ""))
        try:
            period_date = datetime.strptime(period, "%Y-%m-%d").astimezone().date().isoformat()
        except ValueError:
            continue
        name = str(row.get("metric_name", ""))
        if name in ("assets_total", "holder_equity_total", "debt_and_equity_total",
                    "other_equity_tools", "preferred_stock"):
            per_date.setdefault(period_date, {})[name] = parse_cn_number(row.get("value"))
    for period_date, vals in per_date.items():
        assets = vals.get("assets_total")
        if assets is None:
            assets = vals.get("debt_and_equity_total")
        equity = vals.get("holder_equity_total")
        common = equity
        if equity is not None:
            common = equity - (vals.get("other_equity_tools") or 0.0) - (vals.get("preferred_stock") or 0.0)
        balance_map[period_date] = (equity, assets, common)
    return balance_map


class AkShareAdapter(DataSource):
    """AkShare 数据源适配器 — 支持 A 股全部数据类型"""

    def __init__(self):
        # 同一适配器供多个采集线程复用；失败诊断不能共享实例字段。
        self._collection_diagnostics = local()

    def get_collection_error(self) -> DataCollectionRecord | None:
        """返回当前线程最后一次采集的安全诊断。"""
        return getattr(self._collection_diagnostics, "record", None)

    def _record_collection_error(self, source: str, error: Exception):
        from stock_robot.data.processing.source_selection import HistoricalOnlyError

        previous = self.get_collection_error()
        kind = "timeout" if isinstance(error, TimeoutError) or "Timeout" in type(error).__name__ else "fetch_failed"
        if isinstance(error, HistoricalOnlyError):
            kind = "source_delayed"
        self._collection_diagnostics.record = DataCollectionRecord(
            sources=previous.sources if previous is not None else [],
            source=source, error_kind=kind,
            error_message={"timeout": "数据请求超时", "source_delayed": "仅返回旧日线"}.get(kind, "数据请求失败"),
        )

    def _append_collection_error(self, source: str, error: Exception):
        """来源切换保留所有安全诊断；成功来源仍由返回模型提供。"""
        previous = self.get_collection_error()
        self._record_collection_error(source, error)
        current = self.get_collection_error()
        if current is not None:
            message = f"{source}：{current.error_message}"
            if previous is not None:
                message = f"{previous.error_message}；{message}"
            self._collection_diagnostics.record = current.model_copy(update={"error_message": message})

    def supports(self, market: str, data_type: str) -> bool:
        from stock_robot.data.processing.global_index import GLOBAL_INDEX_MARKETS

        if market in GLOBAL_INDEX_MARKETS:
            return data_type in {"index_price", "index_sentiment"}
        if market == "a-shares" and data_type in (
            "price", "financial", "valuation", "industry", "news"
        ):
            return True
        if market == "hk" and data_type in ("price", "financial", "valuation", "news"):
            return True
        if market == "us" and data_type in ("price", "financial", "valuation", "industry", "news"):
            return True
        elif data_type in ("index_price", "index_valuation", "index_capital_flow",
                           "index_macro", "index_sentiment"):
            return market in ("a-shares", "hk", "us")
        return False

    def fetch(self, symbol: str, **kwargs) -> list:
        """遗留路径兼容包装；新路径使用 fetch_result。"""
        return self._fetch_impl(symbol, **kwargs)[0]

    def fetch_result(self, symbol: str, **kwargs) -> CollectionResult:
        """统一取数入口：数据与诊断在同一次调用中返回。"""
        rows, record = self._fetch_impl(symbol, **kwargs)
        return CollectionResult(rows=rows, record=record)

    def _fetch_impl(self, symbol: str, **kwargs) -> tuple[list, DataCollectionRecord | None]:
        # 按市场和数据类型把请求分派到具体适配器，并清理上一请求的采集诊断。
        data_type = kwargs.get("data_type", "price")
        self._collection_diagnostics.record = None
        labels = {
            "financial": "同花顺财报", "valuation": "腾讯估值快照",
            "industry": "AkShare 行业与同行池", "news": "东方财富新闻与公告",
        }
        if kwargs.get("market") == "hk":
            labels.update(
                price="东方财富港股行情（不复权）",
                financial="东方财富港股财报",
                valuation="东方财富港股估值快照",
                news="东方财富关键词新闻检索",
            )
        if kwargs.get("market") == "us":
            labels.update(
                price="新浪美股行情（前复权）",
                financial="东方财富美股F10",
                valuation="百度美股估值",
                news="东方财富关键词新闻检索",
            )
        if data_type == "index_price":
            from stock_robot.data.processing.global_index import GLOBAL_INDEX_MARKETS

            market = kwargs.get("market")
            if market == "us" and kwargs.get("nasdaq_symbol") == symbol:
                from stock_robot.data.providers.nasdaq_index import fetch_history

                result = fetch_history(symbol, include_dividends=kwargs.get("nasdaq_dividends") == "price")
                return result.rows, result.record
            if market in GLOBAL_INDEX_MARKETS:
                return self._fetch_global_index_price(symbol, market), self.get_collection_error()
            return self._fetch_index_price(symbol, kwargs.get("index_style", "broad")), self.get_collection_error()
        if data_type == "index_valuation":
            if kwargs.get("study_evidence"):
                from stock_robot.domains.index.global_evidence import (
                    fetch_study_valuation,
                )

                result = fetch_study_valuation(symbol, datetime.now().astimezone().date())
                return result.rows, result.record
            scope = {"current_only": True} if kwargs.get("current_only") else {}
            return self._fetch_index_valuation(symbol, refresh=bool(kwargs.get("refresh")), **scope), self.get_collection_error()
        if data_type == "index_capital_flow":
            style = kwargs.get("index_style", "broad") if kwargs.get("market", "a-shares") == "a-shares" else "overseas"
            return self._fetch_capital_flow(symbol, style, kwargs.get("as_of")), self.get_collection_error()
        if data_type == "index_macro":
            if kwargs.get("study_evidence"):
                from stock_robot.domains.index.global_evidence import fetch_study_macro

                legacy = None
                if symbol in {"000300", "SPX"}:
                    scope = {**kwargs, "data_type": "index_macro"}
                    if symbol == "SPX":
                        legacy = start_network_request(lambda: AkShareAdapter()._fetch_us_index_macro(symbol), name="legacy-us-macro")
                    else:
                        legacy = start_network_request(lambda: AkShareAdapter()._fetch_index_macro(
                            symbol, scope.get("index_style", "broad"), "a-shares"), name="legacy-cn-macro")
                result = fetch_study_macro(symbol, datetime.now().astimezone().date())
                if legacy is not None:
                    try:
                        background = legacy.result(timeout=3)
                    except Exception as exc:
                        logger.debug("既有指数宏观补充未取得 %s：%s", symbol, exc)
                        background = []
                    if background:
                        if result.rows:
                            source = "／".join(dict.fromkeys(filter(None, (
                                result.record.source if result.record else "", background[0]._data_source,
                            ))))
                            result.rows[0] = background[0].model_copy(update={
                                "local_evidence": result.rows[0].local_evidence,
                                "notes": [*background[0].notes, *result.rows[0].notes],
                            })
                            result.rows[0]._data_source = source
                        else:
                            error = result.record
                            background[0].notes.append("当地 CPI 与政策利率采集失败，展示既有宏观背景")
                            return background, make_record(
                                background[0]._data_source, "partial", diagnostic=error,
                                error_kind="partial_source", error_message=background[0].notes[-1],
                            )
                return result.rows, result.record
            return self._fetch_index_macro(
                symbol, kwargs.get("index_style", "broad"), kwargs.get("market", "a-shares"),
            ), self.get_collection_error()
        if data_type == "index_sentiment":
            return self._fetch_index_sentiment(symbol, kwargs.get("market", "a-shares"), kwargs.get("name", "")), self.get_collection_error()
        try:
            method = getattr(self, f"_fetch_{data_type}", None)
            if method is None:
                logger.warning(f"AkShare 不支持数据类型: {data_type}")
                return [], self.get_collection_error()
            results = method(symbol, **kwargs)
            for item in results:
                if not getattr(item, "_data_source", ""):
                    item._data_source = labels.get(data_type, "AkShare")
            return results, self.get_collection_error()
        except Exception as e:
            logger.error(f"AkShare 数据获取失败 {symbol}/{data_type}: {e}")
            self._record_collection_error(labels.get(data_type, "AkShare"), e)
            return [], self.get_collection_error()


    def _fetch_price(self, symbol: str, **kwargs) -> list[PriceData]:
        # 限定请求区间与最低覆盖要求，再按候选数据源选择可用的历史行情。
        if kwargs.get("market") == "hk":
            return self._fetch_hk_price(symbol, **kwargs)
        if kwargs.get("market") == "us":
            from stock_robot.data.providers.us_stock import us_history

            diagnostic = DataCollectionRecord(source="新浪/东方财富美股行情", cache_status="live")
            self._collection_diagnostics.record = diagnostic
            start = kwargs.get("start_date")
            end = kwargs.get("end_date")
            minimum_end = kwargs.get("minimum_end_date")
            rows = us_history(
                symbol, start=_parse_date(start) if start is not None else None,
                end=_parse_date(end) if end is not None else None,
                minimum_points=int(kwargs.get("minimum_points", 60)),
                minimum_end_date=_parse_date(minimum_end) if minimum_end is not None else None,
                diagnostics=diagnostic.sources,
            )
            failures = [f"{item['source']}：{item['error']}" for item in diagnostic.sources
                        if item["status"] == "failed"]
            if failures:
                diagnostic.error_kind = "source_failed"
                diagnostic.error_message = "；".join(failures)
            return rows
        # 回测等场景可显式指定起止日期（YYYYMMDD）；未完整指定时保持默认近一年（days=365）行为
        start_date = kwargs.get("start_date")
        end_date = kwargs.get("end_date")
        today = datetime.now().astimezone().date()
        if start_date is None or end_date is None:
            days = kwargs.get("days", 365)  # 近一年交易日，覆盖完整行情周期
            start_date = start_date or (today - timedelta(days=days)).strftime("%Y%m%d")
            end_date = end_date or today.strftime("%Y%m%d")
        start, end = _parse_date(start_date), min(_parse_date(end_date), today)
        minimum_end = _parse_date(kwargs["minimum_end_date"]) if kwargs.get("minimum_end_date") is not None else None
        minimum_points = max(60, int(kwargs.get("minimum_points", 60)))

        def _parse(df, source_label: str) -> list[PriceData]:
            # 按交易日归一化行情表。日期冲突和不一致数据要单独处理，避免污染后续收益计算。
            rows: dict[date, PriceData] = {}
            conflicts: set[date] = set()
            for _, row in df.iterrows():
                try:
                    date_val = row.get("date", row.get("日期"))
                    open_val = row.get("open", row.get("开盘"))
                    high_val = row.get("high", row.get("最高"))
                    low_val = row.get("low", row.get("最低"))
                    close_val = row.get("close", row.get("收盘"))
                    vol_val = row.get("volume", row.get("成交量"))
                    period = _parse_date(date_val)
                    values = [finite_number(value) for value in (open_val, high_val, low_val, close_val, vol_val)]
                    if any(value is None for value in values) or not start <= period <= end:
                        continue
                    opening, high, low, close_f, volume = cast(list[float], values)
                    if (min(opening, high, low, close_f) <= 0 or volume <= 0
                            or not low <= min(opening, close_f) <= max(opening, close_f) <= high):
                        continue
                    # 涨跌幅：优先取源数据列（东方财富），缺失/坏值则按前收盘计算（新浪源）。
                    # 解析隔离在独立 try 中，坏 pct 值不连累整行 OHLCV 数据。
                    pct_raw = row.get("涨跌幅", row.get("pct_chg"))
                    change_pct = finite_number(pct_raw)
                    item = PriceData(
                        symbol=symbol,
                        trade_date=period,
                        open=opening,
                        high=high,
                        low=low,
                        close=close_f,
                        volume=int(volume),
                        change_pct=round(change_pct, 2) if change_pct is not None else None,
                    )
                    item._data_source = source_label
                    previous = rows.get(period)
                    if previous is not None:
                        if (previous.open, previous.high, previous.low, previous.close, previous.volume) != (
                                item.open, item.high, item.low, item.close, item.volume):
                            conflicts.add(period)
                        continue
                    rows[period] = item
                except (ValueError, KeyError, TypeError, OverflowError) as e:
                    logger.warning(f"跳过异常行情数据行: {e}")
            if conflicts:
                raise ValueError("同一日期存在冲突行情，拒收该来源整段历史")
            results = list(rows.values())
            # 保留来源原有顺序；异常行和重复行不再影响前收盘参照。
            for previous, current in pairwise(results):
                if current.change_pct is None:
                    current.change_pct = round((current.close / previous.close - 1) * 100, 2)
            return results

        return select_history([
            ("新浪行情（前复权）", lambda: _parse(_ak_daily(
                symbol=symbol, start_date=start_date, end_date=end_date, adjust="qfq"), "新浪行情（前复权）")),
            ("东方财富行情（前复权）", lambda: _parse(_ak_hist(
                symbol=symbol, period="daily", start_date=start_date, end_date=end_date, adjust="qfq"),
                "东方财富行情（前复权）")),
        ], self._append_collection_error, minimum=minimum_points,
            current=None if kwargs.get("end_date") else lambda rows: not price_issue(
                max(row.trade_date for row in rows), "a-shares", datetime.now().astimezone()),
            validate=(lambda rows: max(row.trade_date for row in rows) >= minimum_end)
            if minimum_end is not None else None)

    def _fetch_financial(self, symbol: str, **kwargs) -> list[FinancialData]:
        # 按市场分派财报采集，A 股在候选财报包之间按完整性选择，并保留已观测到的期间。
        if kwargs.get("market") == "hk":
            return self._fetch_hk_financial(symbol)
        if kwargs.get("market") == "us":
            from stock_robot.data.cache.analysis_cache import (
                capture_cache_observations,
                observe_statement_failure,
            )
            from stock_robot.data.processing.financial_selection import (
                FinancialPackage,
                select_financial,
            )
            from stock_robot.data.providers.us_sec import SOURCE, load_financials
            from stock_robot.data.providers.us_stock import us_financials

            refresh = bool(kwargs.get("refresh_cache", False))
            primary_source = "东方财富美股F10"
            required = frozenset({"net_profit", "total_assets", "operating_cash_flow"})
            with capture_cache_observations() as observations:
                selection = select_financial(
                    [(primary_source, lambda: FinancialPackage(
                        primary_source, us_financials(symbol, refresh_cache=refresh), {})),
                     (SOURCE, lambda: FinancialPackage(SOURCE, load_financials(symbol, refresh=refresh), {}))],
                    symbol=symbol, required=required,
                    completeness=lambda package: package.rows[-1].financial_selection_status == "complete",
                    on_error=lambda source, error: observe_statement_failure(
                        symbol, "三表", type(error).__name__, source=source),
                )
            if selection.package is None:
                record = make_record(primary_source, "failed", error_kind="source_failed", error_message="未取得美股财报")
                record.sources = observations
                self._collection_diagnostics.record = record
                return []
            rows = selection.package.rows
            source = selection.package.source
            selected_observations = [item for item in observations if item.get("source") == source]
            successful = [item for item in selected_observations if "collected_at" in item]
            collected_at = (
                datetime.fromtimestamp(min(item["collected_at"] for item in successful), UTC)
                if successful else None
            )
            for item in successful:
                item["collected_at"] = datetime.fromtimestamp(item["collected_at"], UTC).isoformat()
            for row in rows:
                row._data_source = source
            partial = rows[-1].financial_selection_status == "partial"
            self._collection_diagnostics.record = make_record(
                source, "partial" if partial else "complete",
                collected_at=collected_at,
                cache_status="cache" if any(item["cache_status"] == "cache" for item in successful) else "live",
                error_kind="incomplete" if partial else "",
                error_message=rows[-1].financial_selection_note if partial else "",
            )
            self._collection_diagnostics.record.sources = selected_observations
            return rows
        from stock_robot.data.processing.a_financial_policy import (
            DEPENDENCIES,
            SNAPSHOT_FIELDS,
            annotate_selection,
            package_complete,
        )
        from stock_robot.data.processing.financial_selection import (
            FinancialPackage,
            select_financial,
        )
        from stock_robot.data.providers.a_financial_sources import (
            fetch_eastmoney_financial,
            fetch_sina_financial,
        )

        observed_periods: set[date] = set()

        def complete(package: FinancialPackage) -> bool:
            # 已观察到的历史不能因备用响应截短而被静默丢弃；范围仍为原最多十二期。
            observed_periods.update(row.fiscal_quarter for row in package.rows)
            window = set(sorted(observed_periods)[-12:])
            return window <= {row.fiscal_quarter for row in package.rows} and package_complete(package)

        def primary() -> FinancialPackage:
            return FinancialPackage("同花顺财报", self._fetch_ths_financial(symbol, **kwargs), {})

        selection = select_financial(
            [("同花顺财报", primary), ("新浪财报", lambda: fetch_sina_financial(symbol)),
             ("东方财富财报", lambda: fetch_eastmoney_financial(symbol))],
            symbol=symbol, required=SNAPSHOT_FIELDS, completeness=complete,
            dependencies=DEPENDENCIES, on_error=self._append_collection_error,
        )
        if (selection.package is not None and selection.package.source != "同花顺财报"
                and self.get_collection_error() is None):
            self._collection_diagnostics.record = DataCollectionRecord(
                source="同花顺财报", error_kind="incomplete",
                error_message="同花顺财报：字段或历史不足，采用备用财务来源",
            )
        return annotate_selection(selection)

    def _fetch_ths_capex(self, symbol: str) -> dict[date, float]:
        """同花顺现金支出按正数记录；缺项不填零。"""
        try:
            frame: Any = ak.stock_financial_cash_ths(symbol=symbol, indicator="按报告期")
            output = {}
            for _, row in frame.iterrows():
                period = _parse_date(str(row.get("报告期"))[:10])
                value = parse_cn_number(row.get("购建固定资产、无形资产和其他长期资产支付的现金"))
                if value is not None:
                    output[period] = abs(value)
            return output
        except Exception as error:  # 第三方采集边界，失败保留缺失
            logger.warning("同花顺资本开支获取失败 %s: %s", symbol, error)
            return {}

    def _fetch_ths_cashflow(self, symbol: str) -> dict[date, float]:
        """同源按报告期取直接披露经营现金流；失败返回空映射，不伪造期间证据。"""
        try:
            cash_df: Any = ak.stock_financial_cash_ths(symbol=symbol, indicator="按报告期")
        except AttributeError:
            logger.warning("同花顺现金流量表接口不可用")
            return {}
        except Exception as error:  # 第三方接口隔离；akshare.py 已豁免 BLE001
            logger.warning("同花顺现金流量表获取失败，保留原推算现金流: %s", error)
            return {}
        if not hasattr(cash_df, "get"):
            logger.warning("同花顺现金流量表响应形态异常")
            return {}
        dates = cash_df.get("报告期")
        values = cash_df.get("*经营活动产生的现金流量净额")
        if dates is None or values is None:
            logger.warning("同花顺现金流量表缺少报告期或经营活动现金流列")
            return {}
        output: dict[date, float] = {}
        conflicts: set[date] = set()
        for period, value in zip(dates, values, strict=False):
            try:
                day = datetime.strptime(str(period)[:10], "%Y-%m-%d").astimezone().date()
            except (TypeError, ValueError):
                continue
            amount = parse_cn_number(value)
            if amount is None or day in conflicts:
                continue
            if day in output and output[day] != amount:
                logger.warning("同花顺现金流量表重复报告期冲突: %s", day)
                output.pop(day, None)
                conflicts.add(day)
                continue
            output[day] = amount
        return output

    def _fetch_ths_financial(self, symbol: str, **kwargs) -> list[FinancialData]:
        """原同花顺主源采集与算法原样保留，外层仅负责主备选择。"""
        from stock_robot.data.providers.ths_financial import fetch_ths_native

        native = fetch_ths_native(symbol)
        if native:
            return native
        logger.warning("同花顺新版财务摘要不可用，回退旧摘要；缩写金额不参与精确计算")
        return self._fetch_ths_legacy_financial(symbol, **kwargs)

    def _fetch_ths_legacy_financial(self, symbol: str, **kwargs) -> list[FinancialData]:
        """旧接口降级保留原始展示值，精度证据不足不升级。"""
        df: Any = ak.stock_financial_abstract_ths(symbol=symbol)

        # 从资产负债表端点补充 total_equity / total_assets（同花顺源，非东方财富）
        # 新版长表优先（含其他权益工具 → 普通股东权益 common_equity，PB 口径对齐市场惯例）
        balance_map: dict[str, tuple[float | None, float | None, float | None]] = {}
        try:
            balance_map = _parse_debt_new(ak.stock_financial_debt_new_ths(symbol=symbol))
        except Exception:
            logger.debug("新版长表资产负债表接口失败，尝试旧版接口")
            try:
                bs_df: Any = ak.stock_financial_debt_ths(symbol=symbol)
                for _, row in bs_df.iterrows():
                    period_str = str(row.get("报告期", ""))
                    try:
                        period_date = datetime.strptime(period_str, "%Y-%m-%d").astimezone().date().isoformat()
                    except ValueError:
                        continue
                    equity = parse_cn_number(row.get("*所有者权益（或股东权益）合计"))
                    assets = parse_cn_number(row.get("*资产合计"))
                    # 若简化版字段为空，尝试 "所有者权益（或股东权益）合计"（无星号版本）
                    if equity is None:
                        equity = parse_cn_number(row.get("所有者权益（或股东权益）合计"))
                    if assets is None:
                        assets = parse_cn_number(row.get("资产合计"))
                    # 旧表无法解析其他权益工具，common_equity 留空（PB 回退 total_equity）
                    balance_map[period_date] = (equity, assets, None)
            except Exception:
                logger.debug("资产负债表数据获取失败，将使用利润表数据")

        results = []
        periods = df.get("报告期", [])
        revenues = df.get("营业总收入", [])
        profits = df.get("净利润", [])
        deducted_profits = df.get("扣非净利润", [])
        roe_list = df.get("净资产收益率", [])  # ROE（%）
        gross_margins = df.get("销售毛利率", [])  # 销售毛利率（%）
        cash_flow_per_share = df.get("每股经营现金流", [])
        basic_eps_list = df.get("基本每股收益", [])  # 用于反推总股本

        # 取最近 12 期数据（数据按时间升序排列，最新在末尾）
        total = len(periods)
        cash_flow_map = (self._fetch_ths_cashflow(symbol)
                         if total and kwargs.get("market", "a-shares") == "a-shares" else {})
        capex_map = self._fetch_ths_capex(symbol) if total else {}
        start = max(0, total - 12)
        for idx in range(start, total):
            try:
                period_str = str(periods.iloc[idx] if hasattr(periods, 'iloc') else periods[idx])
                try:
                    fiscal_date = datetime.strptime(period_str, "%Y-%m-%d").astimezone().date()
                except ValueError:
                    fiscal_date = datetime.strptime(period_str, "%Y%m%d").astimezone().date()

                revenue = parse_cn_number(revenues.iloc[idx] if hasattr(revenues, 'iloc') else revenues[idx]) if idx < len(revenues) else None
                net_profit = parse_cn_number(profits.iloc[idx] if hasattr(profits, 'iloc') else profits[idx]) if idx < len(profits) else None
                deducted = parse_cn_number(deducted_profits.iloc[idx] if hasattr(deducted_profits, 'iloc') else deducted_profits[idx]) if idx < len(deducted_profits) else None

                # 净资产收益率 — 源数据为百分比（如 -7.48 / 12.5），转为小数
                roe_raw = parse_cn_number(roe_list.iloc[idx] if hasattr(roe_list, 'iloc') else roe_list[idx]) if idx < len(roe_list) else None
                roe = _normalize_percentage(roe_raw)

                # 销售毛利率 — 源数据为百分比，不能误用销售净利率。
                gm_raw = parse_cn_number(gross_margins.iloc[idx] if hasattr(gross_margins, 'iloc') else gross_margins[idx]) if idx < len(gross_margins) else None
                gross_margin = _normalize_percentage(gm_raw)

                # 每股经营现金流 × 总股本 → 经营现金流总额
                ocf_per_share = parse_cn_number(cash_flow_per_share.iloc[idx] if hasattr(cash_flow_per_share, 'iloc') else cash_flow_per_share[idx]) if idx < len(cash_flow_per_share) else None
                basic_eps = parse_cn_number(basic_eps_list.iloc[idx] if hasattr(basic_eps_list, 'iloc') else basic_eps_list[idx]) if idx < len(basic_eps_list) else None
                ocf = None
                if ocf_per_share is not None and net_profit is not None and basic_eps is not None and basic_eps > 0:
                    total_shares = net_profit / basic_eps
                    ocf = ocf_per_share * total_shares

                # 从资产负债表映射中获取净资产、普通股东权益和总资产
                date_key = fiscal_date.isoformat()
                total_equity, total_assets, common_equity = balance_map.get(
                    date_key, (None, None, None))

                # 境内定期财报以人民币列报；契约只绑定此 A 股来源，不推广到港股或模型默认值。
                source_row = df.iloc[idx]
                currency_hints = [hint for key in ("币种", "currency", "CURRENCY", "CURRENCY_CODE")
                                  for hint in (source_row.get(key), df.attrs.get(key))
                                  if hint is not None and not (isinstance(hint, str) and not hint.strip())]
                currencies = {FinancialData.normalize_report_currency(hint) for hint in currency_hints}
                if kwargs.get("market", "a-shares") == "a-shares":
                    currency = "CNY" if currencies <= {"CNY", "RMB"} else ""
                    if not currency:
                        logger.warning("A 股财报币种不符合人民币列报口径 %s/%s，保留数值但不作金额趋势比较",
                                       symbol, fiscal_date)
                else:
                    currency = next(iter(currencies)) if len(currencies) == 1 else ""

                period_start = date(fiscal_date.year, 1, 1) if (fiscal_date.month, fiscal_date.day) in {
                    (3, 31), (6, 30), (9, 30), (12, 31)} else None
                direct_ocf = cash_flow_map.get(fiscal_date)
                if direct_ocf is not None:
                    ocf = direct_ocf
                    reported = period_start is not None and currency == "CNY"
                    cash_flow_basis = "reported" if reported else "unknown"
                    cash_flow_period_start = period_start if reported else None
                else:
                    cash_flow_basis = "estimated" if ocf is not None else "unknown"
                    cash_flow_period_start = None

                results.append(FinancialData(
                    symbol=symbol,
                    fiscal_quarter=fiscal_date,
                    revenue=revenue,
                    net_profit=net_profit,
                    deducted_net_profit=deducted,
                    total_assets=total_assets,
                    total_equity=total_equity,
                    common_equity=common_equity,
                    operating_cash_flow=ocf,
                    capital_expenditure=capex_map.get(fiscal_date),
                    free_cash_flow=(ocf - capex_map[fiscal_date] if ocf is not None and fiscal_date in capex_map else None),
                    operating_cash_flow_per_share=ocf_per_share,
                    roe=roe,
                    gross_margin=gross_margin,
                    gross_margin_basis=_THS_GROSS_MARGIN_BASIS if gross_margin is not None else "",
                    basic_eps=basic_eps,
                    period_start=period_start,
                    period_basis="cumulative",
                    reporting_basis="同花顺财务摘要-按报告期",
                    report_currency=currency,
                    cash_flow_basis=cash_flow_basis,
                    cash_flow_period_start=cash_flow_period_start,
                ))
            except (ValueError, IndexError, TypeError) as e:
                logger.warning(f"跳过异常财务数据行 {idx}: {e}")
        from stock_robot.data.providers.ths_financial import (
            attach_positions,
            source_precision,
        )

        for row in results:
            idx = next((i for i in range(total)
                        if str(periods.iloc[i] if hasattr(periods, "iloc") else periods[i]).replace("-", "")
                        == row.fiscal_quarter.strftime("%Y%m%d")), None)
            row.precision_version = 1
            row.net_margin_basis = "旧摘要未取得已验证净利率"
            for field, column in (("revenue", revenues), ("net_profit", profits), ("deducted_net_profit", deducted_profits)):
                if idx is not None and idx < len(column):
                    row.field_precision[field] = source_precision(column.iloc[idx] if hasattr(column, "iloc") else column[idx])
            row.field_precision.update({field: "rounded" for field in
                ("operating_cash_flow", "capital_expenditure", "free_cash_flow")
                if getattr(row, field) is not None})
            if row.cash_flow_basis == "estimated" and row.operating_cash_flow is not None:
                row.field_precision["operating_cash_flow"] = "estimated"
            row.field_precision.update({field: "source_native" for field in
                ("roe", "gross_margin", "basic_eps", "operating_cash_flow_per_share")
                if getattr(row, field) is not None})
            attach_positions(row)
        return results

    def _fetch_valuation(self, symbol: str, **kwargs) -> list[ValuationData]:
        """估值：腾讯快照，东财和 BaoStock 日频历史，百度曲线。"""
        if kwargs.get("market") == "hk":
            return self._fetch_hk_valuation(symbol)
        if kwargs.get("market") == "us":
            from stock_robot.data.providers.us_stock import us_valuation
            return us_valuation(symbol)
        from stock_robot.core.numbers import is_positive_finite
        from stock_robot.data.collection_runtime import get as collection_get
        from stock_robot.data.providers.a_valuation_history import (
            BAOSTOCK_SOURCE,
            load_baostock_history,
            load_history,
        )

        tx_symbol = f"sh{symbol}" if symbol.startswith("6") else f"sz{symbol}"
        pe = pb = None
        pe_as_of = pb_as_of = None
        tencent_failed = False
        try:
            response = collection_get(f"https://qt.gtimg.cn/q={tx_symbol}", timeout=10)
            fields = response.text.split("~")
            if len(fields) < 47:
                raise ValueError(f"腾讯快照字段数异常: {len(fields)}")
            pe = float(fields[39]) if fields[39] else None
            pb = float(fields[46]) if fields[46] else None
            stamp = fields[30]
            if len(stamp) == 14 and stamp.isdigit():
                candidate = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(
                    tzinfo=timezone(timedelta(hours=8))).date()
                if candidate <= datetime.now(timezone(timedelta(hours=8))).date():
                    pe_as_of = candidate if pe is not None else None
                    pb_as_of = candidate if pb is not None else None
        except Exception as error:  # 腾讯快照边界，继续尝试东财
            tencent_failed = True
            self._record_collection_error("腾讯估值快照", error)

        pe_source = "腾讯估值快照" if pe is not None else ""
        pb_source = "腾讯估值快照" if pb is not None else ""
        cutoff = datetime.now(timezone(timedelta(hours=8))).date()
        refresh = bool(kwargs.get("refresh_cache", False))
        history_result = load_history(symbol, refresh=refresh)
        history = history_result.value or []
        primary_latest = history[-1] if history else None
        daily_source = "东财日频估值历史"
        notes: list[str] = []
        if tencent_failed:
            notes.append("腾讯估值快照失败，继续尝试日频历史及百度曲线")
        if history_result.record.cache_status == "stale":
            notes.append(history_result.record.error_message)
        if history_result.value is None:
            notes.append(f"东财日频估值历史不可用：{history_result.record.error_message or '未取得数据'}")
        if (primary_latest is None or history_result.record.cache_status == "stale"
                or (cutoff - primary_latest.trade_date).days > 14):
            try:
                backup = load_baostock_history(symbol, cutoff, refresh=refresh)
                if backup and (primary_latest is None or backup[-1].trade_date >= primary_latest.trade_date):
                    history, daily_source = backup, BAOSTOCK_SOURCE
            except Exception as error:  # BaoStock 的子进程、网络或解析失败降级到既有历史
                logger.warning("BaoStock 估值历史不可用 %s: %s", symbol, type(error).__name__)
        latest = history[-1] if history else None
        if latest is not None:
            if pe is None and latest.pe_ttm is not None:
                pe, pe_as_of = latest.pe_ttm, latest.trade_date
                pe_source = f"{daily_source}最新行"
            if pb is None and latest.pb is not None:
                pb, pb_as_of = latest.pb, latest.trade_date
                pb_source = f"{daily_source}最新行"

        # 东财历史不可用时，保留百度近一年曲线作为历史与快照末值兜底。
        baidu_curves: dict[str, dict[date, float]] = {}
        for metric, field in (("市盈率(TTM)", "pe"), ("市净率", "pb")):
            recent_start = datetime.now().astimezone().date() - timedelta(days=365)
            if (pe if field == "pe" else pb) is not None and any(row.trade_date >= recent_start and is_positive_finite(getattr(row, "pe_ttm" if field == "pe" else "pb")) for row in history):
                continue
            try:
                points = {day: value for day, value in
                          baidu_metric(symbol, metric, market="ab").items()
                          if day <= datetime.now().astimezone().date() and is_positive_finite(value)}
                if not points:
                    continue
                baidu_curves[field] = points
                day = max(points)
                if field == "pe" and pe is None:
                    pe, pe_as_of = points[day], day
                    pe_source = "百度曲线末值（非实时快照）"
                if field == "pb" and pb is None:
                    pb, pb_as_of = points[day], day
                    pb_source = "百度曲线末值（非实时快照）"
            except Exception as error:  # 百度网络边界
                self._record_collection_error(f"百度A股{metric}", error)
                notes.append(f"{metric} 百度曲线不可用")
        if pe is None and pb is None:
            return []

        extended_pe: dict[date, float] = {}
        extended_pb: dict[date, float] = {}
        pe_history: dict[date, float] = {}
        pb_history: dict[date, float] = {}
        if history:
            start_long = cutoff - timedelta(days=1827)
            extended_pe = {row.trade_date: float(row.pe_ttm) for row in history
                           if start_long <= row.trade_date <= cutoff
                           and row.pe_ttm is not None and is_positive_finite(row.pe_ttm)}
            extended_pb = {row.trade_date: float(row.pb) for row in history
                           if start_long <= row.trade_date <= cutoff
                           and row.pb is not None and is_positive_finite(row.pb)}
            short_start = cutoff - timedelta(days=365)
            pe_history = {day: value for day, value in extended_pe.items() if day >= short_start}
            pb_history = {day: value for day, value in extended_pb.items() if day >= short_start}
            notes.append(f"{daily_source}：PE/PB/PS 分别标注日期，PS 仅展示")
            if primary_latest is not None and primary_latest.total_shares:
                notes.append(f"东财总股本：{primary_latest.total_shares:.0f}")
        else:
            pe_history = baidu_curves.get("pe", {})
            pb_history = baidu_curves.get("pb", {})
            if pe_history or pb_history:
                notes.append("百度近一年历史：各指标按自身有效日期计算")

        metric_sources = {key: daily_source if history else "百度实测估值（近一年）"
                          for key, curve in (("pe", pe_history), ("pb", pb_history)) if curve}
        if not pe_history:
            pe_history = baidu_curves.get("pe", {})
            if pe_history:
                metric_sources["pe"] = "百度实测估值（近一年）"
        if not pb_history:
            pb_history = baidu_curves.get("pb", {})
            if pb_history:
                metric_sources["pb"] = "百度实测估值（近一年）"
        has_extended = bool(extended_pe or extended_pb)
        known_dates = [day for day in (pe_as_of, pb_as_of, latest.trade_date if latest else None)
                       if day is not None]
        from stock_robot.data.processing.dividend_yield import a_share_dividend_yield

        closed_at = datetime.now(timezone(timedelta(hours=8)))
        cutoff = closed_at.date() - timedelta(days=closed_at.hour < 15)
        expected = latest.trade_date if latest is not None and latest.trade_date <= cutoff else None
        close_day, close, close_source = self._a_dividend_close(symbol, cutoff, expected)
        dividend = a_share_dividend_yield(symbol, as_of=close_day, close=close, close_source=close_source)
        if dividend.value is None:
            notes.append(f"股息率：{dividend.reason}")
        listing_date = None
        observed_dates = []
        if (history and (daily_source == BAOSTOCK_SOURCE or history_result.record.result_state == "complete")
                and is_positive_finite(pe) and is_positive_finite(pb)
                and min(len(pe_history), len(pb_history)) < 120):
            try:
                profile = _ak_individual_info_em(symbol)
                info = dict(zip(profile["item"], profile["value"]))
                listing_date = _parse_date(info.get("上市时间"))
                observed_dates = [row.trade_date for row in history if row.trade_date >= cutoff - timedelta(days=372)]
            except Exception as error:  # 个股资料失败时仅跳过上市历史计分
                logger.debug("A 股上市时间不可核实 %s: %s", symbol, type(error).__name__)
        item = ValuationData(
            symbol=symbol,
            listing_date=listing_date, observed_valuation_dates=observed_dates,
            date=max(known_dates) if known_dates else datetime.now().astimezone().date(),
            pe_ttm=pe, pb=pb,
            pe_as_of=pe_as_of, pb_as_of=pb_as_of,
            pe_source=pe_source, pb_source=pb_source, history_metric_sources=metric_sources,
            ps_ttm=(latest.ps_ttm if latest and is_positive_finite(latest.ps_ttm) else None),
            ps_as_of=(latest.trade_date if latest and is_positive_finite(latest.ps_ttm) else None),
            ps_source=(("BaoStock 市销率（TTM）" if daily_source == BAOSTOCK_SOURCE
                        else "东财日频估值历史-市销率（口径未声明）")
                       if latest and is_positive_finite(latest.ps_ttm) else ""),
            dividend_yield=dividend.value, dividend_yield_as_of=dividend.as_of,
            dividend_yield_source=dividend.source, dividend_yield_basis=dividend.basis,
            total_shares=primary_latest.total_shares if primary_latest else None,
            total_shares_as_of=primary_latest.trade_date if primary_latest and primary_latest.total_shares is not None else None,
            total_shares_source="东财日频估值历史" if primary_latest and primary_latest.total_shares is not None else "",
            market_cap=primary_latest.market_cap if primary_latest else None,
            market_cap_as_of=primary_latest.trade_date if primary_latest else None,
            pe_history=pe_history, pb_history=pb_history,
            history_source=(daily_source if has_extended else
                            "百度实测估值（近一年）" if (pe_history or pb_history) else ""),
            history_window_days=1827 if has_extended else 365,
            history_window_label="近五年" if has_extended else "近一年",
            extended_pe_history=extended_pe, extended_pb_history=extended_pb,
            valuation_notes=notes,
            cache_degraded=history_result.record.cache_status == "stale" and daily_source != BAOSTOCK_SOURCE,
        )
        item._data_source = "；".join(dict.fromkeys(filter(None, [
            "腾讯估值快照" if not tencent_failed else "",
            daily_source if latest else "",
            "百度实测估值" if baidu_curves else "",
        ])))
        if item.cache_degraded:
            self._collection_diagnostics.record = make_record(
                item._data_source, "partial", diagnostic=history_result.record,
                collected_at=history_result.record.collected_at, cache_status="stale",
            )
        return [item]

    @staticmethod
    def _a_dividend_close(symbol: str, cutoff: date, expected: date | None) -> tuple[date, float | None, str]:
        # 寻找派息计算截点之前可用的收盘价，保留最终采用的行情来源。
        start = (cutoff - timedelta(days=10)).strftime("%Y%m%d")
        end = cutoff.strftime("%Y%m%d")
        best: tuple[date, float | None, str] = (cutoff, None, "")
        for source, fetch in (
            ("新浪不复权收盘", lambda: _ak_daily(symbol, start, end, "")),
            ("东方财富不复权收盘", lambda: _ak_hist(
                symbol=symbol, period="daily", start_date=start, end_date=end, adjust="",
            )),
        ):
            try:
                raw = fetch()
                if raw is None or raw.empty:
                    continue
                usable = raw.rename(columns={"日期": "date", "收盘": "close"}).to_dict("records")
                closes = {}
                for row in usable:
                    try:
                        day = _parse_date(row["date"])
                    except (ValueError, TypeError):
                        continue
                    value = finite_number(row["close"])
                    if day <= cutoff and value is not None and value > 0:
                        closes[day] = value
                if closes:
                    newest = max(closes)
                    if best[1] is None or newest > best[0]:
                        best = (newest, closes[newest], source)
                    if expected is None or newest >= expected:
                        return best
            except Exception as error:  # 隔离不复权日线来源，请求失败只影响股息率
                logger.warning("A 股股息率缺少%s %s: %s", source, symbol, type(error).__name__)
        return best

    def _fetch_hk_price(self, symbol: str, **kwargs) -> list[PriceData]:
        # 用统一日期范围和覆盖条件比较港股历史行情来源，限制结果为请求标的和已到达的日期。
        from stock_robot.data.collection_policies import PricePolicy
        from stock_robot.data.freshness import close_day

        code = symbol.removesuffix(".HK")
        now = datetime.now().astimezone()
        today = now.date()
        start = _parse_date(kwargs.get("start_date") or (today - timedelta(days=365)))
        end = min(_parse_date(kwargs.get("end_date") or today), today)
        minimum_end = _parse_date(kwargs["minimum_end_date"]) if kwargs.get("minimum_end_date") is not None else None
        minimum_points = max(60, int(kwargs.get("minimum_points", 60)))
        if start > end:
            raise ValueError("港股行情起始日期晚于结束日期")
        if len(code) != 5 or not code.isdigit():
            raise ValueError("港股代码必须为五位数字")

        def parse(lines, source: str, eastmoney: bool = False) -> list[PriceData]:
            # 将港股行情原始行转换为按交易日排序的记录，同日数据冲突时排除该日。
            rows: dict[date, PriceData] = {}
            conflicts: set[date] = set()
            for line in lines:
                try:
                    fields = line.split(",") if eastmoney else line
                    period = _parse_date(fields[0])
                    values = [finite_number(value) for value in fields[1:6]]
                    if len(values) != 5 or any(value is None for value in values) or not start <= period <= end:
                        continue
                    opening, close, high, low, volume = cast(list[float], values)
                    if (min(opening, close, high, low) <= 0 or volume <= 0
                            or not low <= min(opening, close) <= max(opening, close) <= high):
                        continue
                    item = PriceData(symbol=symbol, trade_date=period, open=opening, high=high,
                        low=low, close=close, volume=int(volume),
                        change_pct=finite_number(fields[8]) if eastmoney and len(fields) > 8 else None)
                    item._data_source = source
                    previous = rows.get(period)
                    if previous is not None and (
                            previous.open, previous.high, previous.low, previous.close, previous.volume) != (
                            item.open, item.high, item.low, item.close, item.volume):
                        conflicts.add(period)
                        continue
                    rows[period] = item
                except (ValueError, TypeError, IndexError, AttributeError) as error:
                    logger.debug("跳过港股异常行情行: %s", error)
            if conflicts:
                raise ValueError("同一日期存在冲突港股行情，拒收该来源整段历史")
            ordered = [rows[key] for key in sorted(rows)]
            if not eastmoney:
                for previous, current in pairwise(ordered):
                    current.change_pct = round((current.close / previous.close - 1) * 100, 2)
            return ordered

        tencent, eastmoney = "腾讯港股行情（不复权）", "东方财富港股行情（不复权）"
        sources = [tencent, eastmoney]
        base_source, history = kwargs.get("history_base") or ("", [])
        base: list[PriceData] = []
        # 只复用同股、同源的不复权日线。缓存反序列化后私有来源可能为空，仍须核对快照来源。
        if (base_source in sources and len(history) >= 60 and PricePolicy("hk").validate(symbol, history, now)
                and all(row._data_source in ("", base_source) and row.volume > 0 for row in history)):
            base = sorted((row for row in history if start <= row.trade_date <= end), key=lambda row: row.trade_date)
            if (len(base) < 10 or (end - base[-1].trade_date).days > 14
                    or (kwargs.get("start_date") and (base[0].trade_date - start).days > 7)
                    or any((b.trade_date - a.trade_date).days > 7 for a, b in pairwise(base))):
                base = []
            if base:
                sources.sort(key=lambda source: source != base_source)

        def facts(row: PriceData) -> tuple:
            return row.trade_date, row.open, row.high, row.low, row.close, row.volume

        def load(source: str) -> list[PriceData]:
            fetch = daily_history if source == eastmoney else tencent_history

            def request(first: date) -> list[PriceData]:
                lines = fetch(code, first.strftime("%Y%m%d"), end.strftime("%Y%m%d"), (end - first).days + 1)
                return parse(lines, source, source == eastmoney)

            if base and source == base_source:
                # 用十个实际交易日复核重叠。漏日、修订或异常断档均重取整段，网络异常直接换源。
                overlap = base[-10:]
                try:
                    recent = request(overlap[0].trade_date)
                except ValueError as exc:
                    logger.warning("%s 增量校验失败，重新获取完整历史：%s", source, exc)
                    recent = []
                expected = min(end, close_day("hk", now))
                expected -= timedelta(days=max(expected.weekday() - 4, 0))
                if (list(map(facts, recent[:10])) == list(map(facts, overlap))
                        and recent[-1].trade_date >= max(expected, minimum_end or expected)
                        and len(base) + len(recent) - 10 >= minimum_points
                        and all((b.trade_date - a.trade_date).days <= 7 for a, b in pairwise(recent))):
                    # 后续流程会补写来源，不能把共享缓存对象交给调用者。
                    rows = [row.model_copy() for row in base]
                    for row in rows:
                        row._data_source = source
                    return rows + recent[10:]
            return request(start)

        return select_history([
            (source, lambda source=source: load(source)) for source in sources
        ], self._append_collection_error, minimum=minimum_points,
            current=None if kwargs.get("end_date") else lambda rows: not price_issue(
                max(row.trade_date for row in rows), "hk", datetime.now().astimezone()),
            validate=(lambda rows: max(row.trade_date for row in rows) >= minimum_end)
            if minimum_end is not None else None)

    def _fetch_hk_financial(self, symbol: str) -> list[FinancialData]:
        # 按港股财报包的选择规则取得结果并标注来源，供缓存及下游评分识别所用口径。
        from stock_robot.data.collection_runtime import current_cache
        from stock_robot.data.processing.financial_selection import (
            FinancialPackage,
            select_financial,
        )
        from stock_robot.data.processing.hk_financial_policy import (
            HK_DEPENDENCIES,
            HK_REQUIRED_FIELDS,
            annotate_selection,
            package_complete,
        )
        from stock_robot.data.providers import hk_ths_financial

        primary_source = "东方财富港股财报"
        directory: dict[date, str] = {}

        def primary() -> FinancialPackage:
            rows = self._fetch_hk_eastmoney_financial(symbol, directory)
            if not rows:
                raise ValueError("东方财富港股财报为空")
            return FinancialPackage(primary_source, rows, {})

        def complete(package: FinancialPackage) -> bool:
            # 只要求目录已经披露的近期财报，停牌或延期披露时不能按日历推断新财报。
            return package_complete(package) and directory.keys() <= {row.fiscal_quarter for row in package.rows}

        def alternate() -> FinancialPackage:
            rows = hk_ths_financial.fetch_financials(symbol)
            if any(directory.get(row.fiscal_quarter) and directory[row.fiscal_quarter] != row.report_currency
                   for row in rows):
                raise ValueError("同花顺财报原币与同期东财列报币种不符")
            # 两源不能证明所有科目等效，故不开放字段拼接，只允许选择独立报表包。
            return FinancialPackage(hk_ths_financial.SOURCE, rows, {})

        def record_error(source: str, error: Exception) -> None:
            # 双源都失败时，保留最初失败的报表及类型，同时记录备源失败。
            previous = self.get_collection_error()
            self._append_collection_error(source, error)
            current = self.get_collection_error()
            if source == hk_ths_financial.SOURCE and previous and current:
                self._collection_diagnostics.record = previous.model_copy(update={
                    "error_message": current.error_message,
                })

        selection = select_financial(
            [(primary_source, primary), (hk_ths_financial.SOURCE, alternate)],
            symbol=symbol,
            required=HK_REQUIRED_FIELDS,
            completeness=complete,
            dependencies=HK_DEPENDENCIES,
            on_error=record_error,
        )
        rows = annotate_selection(selection)
        if rows and rows[0].financial_source == hk_ths_financial.SOURCE:
            previous = self.get_collection_error()
            self._collection_diagnostics.record = make_record(
                hk_ths_financial.SOURCE, "complete" if selection.complete else "partial",
                collected_at=datetime.now(UTC), diagnostic=previous,
                error_message=(previous.error_message if previous and previous.error_message
                               else "东财财务包不完整，采用同花顺港股财报"),
            )
        cache = current_cache()
        # 港交所现金流解析器要求一月起算，不能把非自然财年的同日金额拼在一起。
        if cache is not None and rows and (rows[0].financial_source != hk_ths_financial.SOURCE
                                          or all(row.period_start and row.period_start.month == 1 for row in rows)):
            from stock_robot.data.providers.hk_cashflow_filings import (
                supplement_cash_flows,
            )

            backup = supplement_cash_flows(cache, symbol, rows)
            if backup is not None:
                previous = self.get_collection_error()
                messages = [previous.error_message] if previous and previous.error_message else []
                messages.extend(backup.errors)
                self._collection_diagnostics.record = backup.record.model_copy(update={
                    "error_kind": previous.error_kind if previous and previous.error_kind else backup.record.error_kind,
                    "error_message": "；".join(messages),
                })
        return rows

    def _fetch_hk_eastmoney_financial(
        self, symbol: str, recent_directory: dict[date, str] | None = None,
    ) -> list[FinancialData]:
        # 以利润表财期为主线合并资产负债表和现金流量表，再为同一期补齐披露日期与字段口径。
        code = symbol.removesuffix(".HK")
        income = financial_statement(code, "利润表")
        def aggregate(records: list[dict[str, Any]]) -> dict[date, dict[str, float]]:
            """同一日期多科目长表聚合；不求和重复科目，不让空值覆盖有效值。"""
            periods: dict[date, dict[str, float]] = {}
            for row in records:
                try:
                    if (str(row.get("SECUCODE", symbol)) != symbol
                            or str(row.get("SECURITY_CODE", code)) != code):
                        continue
                    period = _parse_date(row.get("REPORT_DATE"))
                    item = str(row.get("STD_ITEM_CODE", ""))
                    amount = finite_number(row.get("AMOUNT"))
                    if item and amount is not None:
                        periods.setdefault(period, {}).setdefault(item, amount)
                except (ValueError, TypeError) as error:
                    logger.debug("跳过港股异常财报行: %s", error)
            return periods

        income_periods = aggregate(income)
        margins = gross_margins(income, symbol)
        statement_rows: dict[str, list[dict[str, Any]]] = {"利润表": income}

        def period_metadata(records: list[dict[str, Any]]) -> dict[date, tuple[date | None, str]]:
            """只采用来源明确给出的期间起点与币种；冲突时不生成趋势口径。"""
            grouped: dict[date, set[tuple[date | None, str]]] = {}
            for row in records:
                if str(row.get("SECUCODE", symbol)) != symbol or str(row.get("SECURITY_CODE", code)) != code:
                    continue
                try:
                    end = _parse_date(row.get("REPORT_DATE"))
                    start = _parse_date(row["START_DATE"]) if row.get("START_DATE") else None
                    if start is not None and start > end:
                        start = None
                    currency = FinancialData.normalize_report_currency(row.get("CURRENCY_CODE") or row.get("CURRENCY"))
                    grouped.setdefault(end, set()).add((start, currency))
                except (TypeError, ValueError):
                    logger.debug("港股财报期间元信息无效，不生成比较口径")
            return {end: next(iter(values)) if len(values) == 1 else (None, "")
                    for end, values in grouped.items()}

        def supplement(statement: str) -> dict[date, dict[str, float]]:
            try:
                records = financial_statement(code, statement)
                statement_rows[statement] = records
                return aggregate(records)
            except Exception as error:  # 第三方补充报表隔离；本文件已豁免 BLE001
                logger.warning("港股%s获取失败，仅保留其他已获取财务字段: %s", statement, error)
                previous = self.get_collection_error()
                self._record_collection_error(f"东方财富港股财报（{statement}）", error)
                diagnostic = self.get_collection_error()
                if diagnostic is not None:
                    messages = [previous.error_message] if previous is not None else []
                    messages.append(f"{statement}：{diagnostic.error_message}")
                    self._collection_diagnostics.record = diagnostic.model_copy(update={
                        "error_message": "；".join(messages),
                    })
                return {}

        assets, cash_flows = supplement("资产负债表"), supplement("现金流量表")
        income_meta = period_metadata(income)
        from stock_robot.data.providers.hk_currency_evidence import (
            _close,
            load_indicator_periods,
            source_currency,
            verify_balance,
            verify_cash_flow,
            verify_period,
        )

        try:
            indicators = load_indicator_periods(code)
        except Exception as error:  # 第三方指标边界，失败不阻断三表
            indicators = {}
            logger.warning("港股分析指标获取失败 %s: %s", code, type(error).__name__)
            previous = self.get_collection_error()
            self._append_collection_error("东方财富港股分析指标", error)
            current = self.get_collection_error()
            if previous is not None and current is not None:
                self._collection_diagnostics.record = previous.model_copy(update={
                    "error_message": current.error_message,
                })

        cash_meta = period_metadata(statement_rows.get("现金流量表", []))
        directory_meta: dict[date, tuple[date | None, str, str]] = {}
        try:
            grouped: dict[date, set[tuple[date | None, str, str]]] = {}
            for entry in financial_report_directory(code):
                if entry.get("SECUCODE") != symbol or entry.get("SECURITY_CODE") != code:
                    continue
                try:
                    end = _parse_date(entry.get("REPORT_DATE"))
                except (TypeError, ValueError):
                    logger.debug("港股财报目录报告日期无效，不补元信息")
                    continue
                try:
                    beginning = _parse_date(entry.get("START_DATE"))
                    if beginning > end:
                        beginning = None
                except (TypeError, ValueError):
                    logger.debug("港股财报目录期间起点无效，不补元信息")
                    beginning = None
                currency = FinancialData.normalize_report_currency(entry.get("CURRENCY"))
                standard = entry.get("ACCOUNT_STANDARD")
                standard = standard.strip() if isinstance(standard, str) else ""
                if standard.casefold() in {"--", "-", "n/a", "na", "nan", "null", "none", "unknown",
                                          "未知", "未记录", "暂无数据"}:
                    standard = ""
                grouped.setdefault(end, set()).add((beginning, currency, standard))
            directory_meta = {end: next(iter(values)) if len(values) == 1 else (None, "", "")
                              for end, values in grouped.items()}
            if recent_directory is not None:
                today = datetime.now(timezone(timedelta(hours=8))).date()
                for day in sorted(end for end in directory_meta if end <= today)[-6:]:
                    recent_directory[day] = directory_meta[day][1]
        except Exception as error:  # 第三方目录隔离；失败不丢弃已获取的三张报表
            logger.warning("港股财报目录获取失败，保留原始报表与未知元信息: %s", error)
            self._append_collection_error("东方财富港股财报（报告目录）", error)
        result = []
        for period, row in sorted(income_periods.items()):
            bs = assets.get(period, {})
            cf = cash_flows.get(period, {})
            start, currency = income_meta.get(period, (None, ""))
            cf_start, cf_currency = cash_meta.get(period, (None, ""))
            reporting_basis = "东方财富港股财报-报告期"
            disclosure_currency = ""
            if period in directory_meta:
                directory_start, directory_currency, standard = directory_meta[period]
                disclosure_currency = directory_currency
                if start is None:
                    start = directory_start
                if standard:
                    reporting_basis += f"-{standard}"
            # 银行与普通企业的科目位置不同，按整期模板选择，不逐字段跨模板补值。
            standard_template = any(key.startswith("004") for key in row)
            bank_template = any(key.startswith("001") for key in row)
            if standard_template and bank_template:
                logger.warning("港股利润表科目模板冲突 %s/%s，跳过该期", symbol, period)
                continue
            other_financial_template = any(key.startswith("003") for key in row)
            if other_financial_template and not standard_template and not bank_template:
                revenue, profit, eps = "003001999", "003015002", "003027002"
                total_assets, total_equity, common_equity = "003005999", "003029999", "ordinary_equity_not_disclosed"
            elif bank_template:
                revenue, profit, eps = "001003999", "001025002", "001027002"
                total_assets, total_equity, common_equity = "001001999", "001011999", "001009999"
            else:
                revenue, profit, eps = "004001001", "004025002", "004027002"
                total_assets, total_equity, common_equity = "004009999", "004036999", "004030999"
            # 营业额不是营运收入；归母权益不是包含少数股东的总权益，分别保留。
            margin = margins.get(period) if start is not None and not bank_template else None
            capex = _hk_capex(cf) if not bank_template else None
            ocf = cf.get("003999")
            indicator = indicators.get(period)
            bs_verified, bs_currency, _bs_reason = verify_balance(
                period, statement_rows.get("资产负债表", []), indicator)
            bs_currency = bs_currency if bs_verified else ""
            balance_assets, balance_equity = bs.get(total_assets), bs.get(total_equity)
            equity_verified = bool(bs_verified and indicator and _close(
                balance_assets - balance_equity
                if balance_assets is not None and balance_equity is not None else None,
                indicator.get("TOTAL_LIABILITIES")))
            evidence = verify_period(period, start, income, indicator, bank=bank_template)
            statement_currency = currency
            currency, currency_reason = source_currency(disclosure_currency, indicator)
            if statement_currency and currency and statement_currency != currency:
                currency_reason += f"；利润表源币种 {statement_currency} 与目录/指标 {currency} 冲突，目录优先"
            verified = bool(currency)
            # 外币目录不能把已匹配的另一外币金额直接改标签；缺原币金额时拒绝换汇。
            foreign_conflict = bool(disclosure_currency in {"USD", "HKD"}
                                    and evidence.verified and evidence.currency
                                    and evidence.currency != disclosure_currency)
            if foreign_conflict or (statement_currency and currency and statement_currency != currency):
                verified = False
                currency_reason += "；金额币种冲突，未取得目录币种的原始金额/单位，禁止折算及 TTM"
            if not evidence.verified:
                currency_reason += f"；金额交叉核验限制：{evidence.reason}"
            if disclosure_currency:
                bs_currency = currency
                equity_verified = True
            cf_verified = (verify_cash_flow(start, ocf, indicator, currency)[0]
                           and (not cf_currency or cf_currency == currency))
            if disclosure_currency and start is not None:
                cf_verified = cf_start == start or cf_start is None
                if cf_currency and cf_currency != currency:
                    currency_reason += f"；现金流源币种 {cf_currency} 与目录 {currency} 冲突，目录优先"

            annual_indicator = indicator if start is not None and start.month == 1 and period.month == 12 else None
            annual_roe = finite_number(annual_indicator.get("ROE_AVG")) if annual_indicator else None
            reported_annual_roe = annual_roe / 100 if annual_roe is not None else None

            result.append(FinancialData(symbol=symbol, fiscal_quarter=period,
                revenue=row.get(revenue), net_profit=row.get(profit), basic_eps=row.get(eps),
                total_assets=bs.get(total_assets), total_equity=bs.get(total_equity),
                common_equity=bs.get(common_equity), operating_cash_flow=ocf,
                capital_expenditure=capex, free_cash_flow=ocf - capex if ocf is not None and capex is not None else None,
                gross_margin=margin, gross_margin_basis="银行/保险不适用" if bank_template else GROSS_MARGIN_BASIS if margin is not None else "",
                period_start=start, period_basis="cumulative" if start is not None else "unknown",
                reporting_basis=reporting_basis, report_currency=currency,
                amount_currency_verified=verified, amount_unit="currency",
                amount_currency_reason=currency_reason,
                reported_annual_roe=reported_annual_roe,
                reported_annual_roe_period=period if reported_annual_roe is not None else None,
                reported_annual_roe_source="东方财富港股分析指标" if reported_annual_roe is not None else "",
                disclosure_currency=disclosure_currency,
                revenue_basis=("其他金融：经营收入（不含其他收入）" if other_financial_template
                               else "银行：经营收入总额" if bank_template else "营业额（不含其他营业收入）"),
                cash_flow_basis="reported" if cf_verified else "unknown",
                cash_flow_period_start=start if cf_verified else cf_start))
            row_data = result[-1]
            if verified and start is not None:
                accounting = ""
                if period in directory_meta and directory_meta[period][0] == start:
                    accounting = directory_meta[period][2]
                if row_data.revenue is not None and row_data.revenue > 0 and row_data.net_profit is not None:
                    row_data.net_margin = row_data.net_profit / row_data.revenue
                    row_data.net_margin_basis = "计算值：净利润÷营业收入（报告期口径）；仅展示"
                for name, definition in (("revenue", "revenue"), ("net_profit", "parent_net_profit"),
                                         ("operating_cash_flow", "operating_cash_flow"),
                                         ("total_assets", "total_assets"), ("total_equity", "total_equity"),
                                         ("common_equity", "parent_equity")):
                    if getattr(row_data, name) is None:
                        continue
                    instant = name in {"total_assets", "total_equity", "common_equity"}
                    cash_field = name == "operating_cash_flow"
                    cash_verified = cash_field and cf_verified
                    row_data.field_positions[name] = {
                        "definition": definition, "unit": "currency",
                        "currency": (currency if cash_verified else "") if cash_field
                        else (bs_currency if name != "total_equity" or equity_verified else "") if instant else currency,
                        "start": (start.isoformat() if cash_verified and start else
                                  (cf_start.isoformat() if cf_start else "")) if cash_field
                        else (period if instant else start).isoformat(),
                        "end": period.isoformat(), "basis": "instant" if instant else "cumulative",
                        "scope": "consolidated", "accounting": accounting, "revision": "当前源快照",
                        "calculation": ("reported" if cash_verified else "unknown") if cash_field else "reported",
                    }
            # 此接口 AMOUNT 为未缩写数值；币种/单位与跨期修订仍由独立口径证据校验。
            result[-1].field_precision = {field: "source_native" for field in (
                "revenue", "net_profit", "basic_eps", "total_assets", "total_equity", "common_equity",
                "operating_cash_flow", "capital_expenditure", "free_cash_flow", "gross_margin")
                if getattr(result[-1], field) is not None}
        return result

    def _fetch_hk_valuation(self, symbol: str) -> list[ValuationData]:
        # 先取估值快照，再用对比数据补缺。分别保留 PE、PB 与行情的来源日期，防止把不同观测时点当成同一批。
        code = symbol.removesuffix(".HK")
        if len(code) != 5 or not code.isdigit():
            raise ValueError("港股代码必须为五位数字")
        today = datetime.now(timezone(timedelta(hours=8))).date()
        notes: list[str] = []

        pe: float | None = None
        pb: float | None = None
        pe_as_of: date | None = None
        pb_as_of: date | None = None
        market_cap = total_shares = None
        quote_date: date | None = None
        primary_failed = False
        try:
            snapshot = stock_snapshot(code)
            if snapshot.get("f57") != code:
                raise ValueError("东方财富港股估值代码不匹配")
            snapshot_pe = finite_number(snapshot.get("f164"))
            snapshot_pb = finite_number(snapshot.get("f167"))
            timestamp = finite_number(snapshot.get("f86"))
            if timestamp is None or timestamp <= 0 or (snapshot_pe is None and snapshot_pb is None):
                raise ValueError("东方财富港股估值没有合法指标或日期")
            snapshot_date = datetime.fromtimestamp(timestamp, tz=UTC).astimezone(
                timezone(timedelta(hours=8))).date()
            if snapshot_date > today:
                raise ValueError("东方财富港股估值日期晚于采集日期")
            # 全部校验通过后才接受快照，否则保持 None 以允许估值对比或曲线兜底。
            quote_date = snapshot_date
            market_cap = finite_number(snapshot.get("f116"))
            total_shares = finite_number(snapshot.get("f84"))
            market_cap = market_cap if market_cap is not None and market_cap > 0 else None
            total_shares = total_shares if total_shares is not None and total_shares > 0 else None
            pe, pb = snapshot_pe, snapshot_pb
            pe_as_of = snapshot_date if pe is not None else None
            pb_as_of = snapshot_date if pb is not None else None
        except Exception as error:  # 第三方快照隔离；本文件已豁免 BLE001
            logger.warning("东方财富港股估值快照失败: %s", error)
            self._append_collection_error("东方财富港股估值快照", error)
            notes.append("东方财富港股估值快照：采集失败")
            primary_failed = True

        comparison: dict[str, float | None] = {}
        comparison_date: date | None = None
        comparison_failed = False
        try:
            row = valuation_comparison_snapshot(code)
            comparison_date = date.fromisoformat(str(row["REPORT_DATE"])[:10])
            if comparison_date > today:
                raise ValueError("东方财富港股估值对比日期晚于采集日期")
            comparison = {
                "pe": finite_number(row.get("PE_TTM")),
                "pb": finite_number(row.get("PB_MQR")),
                "ps": finite_number(row.get("PS_TTM")),
            }
        except Exception as error:  # 第三方估值对比请求隔离
            logger.warning("东方财富港股估值对比失败: %s", error)
            self._append_collection_error("东方财富港股估值对比", error)
            comparison_failed = True
            notes.append("东财估值对比采集失败，PE(TTM)/PB/PS(TTM) 补位不可用")

        snapshot_source = "东方财富港股估值快照"
        comparison_source = "东方财富港股估值对比"
        pe_source = snapshot_source if pe is not None else ""
        pb_source = snapshot_source if pb is not None else ""
        filled: list[str] = []
        if pe is None and comparison.get("pe") is not None:
            pe, pe_as_of = comparison["pe"], comparison_date
            pe_source = comparison_source
            filled.append("PE(TTM)")
        if pb is None and comparison.get("pb") is not None:
            pb, pb_as_of = comparison["pb"], comparison_date
            pb_source = comparison_source
            filled.append("PB")
        if filled:
            notes.append(f"东财估值对比补位：{'、'.join(filled)}（截至 {comparison_date}）")
        ps = comparison.get("ps")
        ps_date = comparison_date if ps is not None else None
        if not comparison_failed and ps is None:
            notes.append("PS(TTM)：东财估值对比未提供有效数值")

        # 两项请求独立，最多两个并发；诊断在调用线程写回，避免 thread-local 丢失。
        curves: dict[str, dict[date, float]] = {}
        history_failed = False
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = {metric: executor.submit(copy_context().run, baidu_metric, code, metric)
                       for metric in ("市盈率(TTM)", "市净率")}
            for metric, future in futures.items():
                try:
                    points = future.result()
                    if not points:
                        raise ValueError("百度估值没有合法指标")
                    curves[metric] = points
                except Exception as error:  # 第三方指标请求隔离
                    logger.warning("百度港股%s获取失败: %s", metric, error)
                    self._append_collection_error(f"百度港股{metric}", error)
                    notes.append(f"{metric}历史：百度近一年曲线采集失败")
                    history_failed = True
        pe_curve, pb_curve = curves.get("市盈率(TTM)", {}), curves.get("市净率", {})
        curve_source = "百度港股估值曲线末值（非实时快照）"
        fallback_fields = []
        if pe is None and pe_curve:
            pe_as_of = max(pe_curve)
            pe, pe_source = pe_curve[pe_as_of], curve_source
            fallback_fields.append(f"PE(TTM) 截至 {pe_as_of}")
        if pb is None and pb_curve:
            pb_as_of = max(pb_curve)
            pb, pb_source = pb_curve[pb_as_of], curve_source
            fallback_fields.append(f"PB 截至 {pb_as_of}")
        if fallback_fields:
            notes.append("东财估值缺项，使用百度曲线末值：" + "、".join(fallback_fields))

        snapshot_dates = [value for value in (pe_as_of, pb_as_of) if value is not None]
        item_date = max(snapshot_dates) if snapshot_dates else ps_date
        if item_date is None:
            return []

        item = ValuationData(symbol=symbol, date=item_date, pe_ttm=pe, pb=pb,
                             pe_as_of=pe_as_of, pb_as_of=pb_as_of, pe_source=pe_source, pb_source=pb_source,
                             market_cap=market_cap, market_cap_as_of=quote_date if market_cap else None,
                             total_shares=total_shares, total_shares_as_of=quote_date if total_shares else None,
                             total_shares_source="东方财富港股快照" if total_shares else "")
        if item.market_cap is not None:
            item.market_cap_source = "东方财富港股快照"
            item.market_cap_currency = "HKD"
        if item.market_cap is None or item.total_shares is None:
            from stock_robot.data.providers.hk_eastmoney import capital_fallback

            capital = capital_fallback(code)
            for field in ("market_cap", "total_shares"):
                if getattr(item, field) is None and capital.get(field) is not None:
                    setattr(item, field, capital[field])
                    setattr(item, field + "_as_of", date.fromisoformat(capital[field + "_as_of"]))
                    setattr(item, field + "_source", capital[field + "_source"])
            if item.market_cap is not None and not item.market_cap_currency:
                item.market_cap_currency = capital.get("market_cap_currency", "")
        for field, label in (("market_cap", "总市值"), ("total_shares", "总股本")):
            value = getattr(item, field)
            if value is None:
                notes.append(f"{label}：源采集失败，未取得可核验数值")
            else:
                unit = item.market_cap_currency if field == "market_cap" else "股"
                notes.append(f"{label}：{value:,.2f} {unit}；{getattr(item, field + '_source')}；截至 {getattr(item, field + '_as_of')}")
        if fallback_fields:
            item._data_source = "+".join(dict.fromkeys(filter(None, (pe_source, pb_source))))
        elif primary_failed and not comparison_failed:
            item._data_source = "仅 PS" if pe is None and pb is None and ps is not None else comparison_source
        elif filled:
            item._data_source = "东方财富港股估值快照+估值对比"
        else:
            item._data_source = snapshot_source
        item.ps_ttm, item.ps_as_of = ps, ps_date
        item.ps_source = "东方财富港股估值对比" if ps is not None else ""
        from stock_robot.data.processing.dividend_yield import hk_dividend_yield

        dividend = hk_dividend_yield(code)
        item.dividend_yield = dividend.value
        item.dividend_yield_as_of = dividend.as_of
        item.dividend_yield_source = dividend.source
        item.dividend_yield_basis = dividend.basis
        if dividend.value is None:
            item.dividend_yield_missing_reason = dividend.reason
            notes.append(f"股息率：{dividend.reason}")
        item.pe_history, item.pb_history = pe_curve, pb_curve
        item.history_source = "百度港股估值（近一年）" if curves else ""
        if not fallback_fields and pe is not None and pb is not None and len(curves) == 2:
            trading_days: set[date] = set()
            try:
                start = today - timedelta(days=1827)
                last_closed = today if datetime.now(timezone(timedelta(hours=8))).hour >= 17 else today - timedelta(days=1)
                trading_days, calendar_note = _hk_trading_days(code, start, last_closed)
                notes.append(calendar_note)
                if not trading_days:
                    raise ValueError("双源交易日历均不可用，未使用百度日期充当交易日")
                windows = []
                for metric, attribute in (("市盈率(TTM)", "extended_pe_history"), ("市净率", "extended_pb_history")):
                    baseline = curves.get(metric, {})

                    def verified_curve(code, metric, *, chart_select, baseline=baseline):
                        points = baidu_metric(code, metric, chart_select=chart_select)
                        if any(points[day] != baseline[day] for day in points.keys() & baseline.keys()
                               if day < today and day in trading_days):
                            raise ValueError("百度长窗与短窗共同历史日估值不同")
                        return {day: value for day, value in points.items()
                                if start <= day <= last_closed and day in trading_days}

                    points, days, label = _hk_history_window(verified_curve, code, metric)
                    setattr(item, attribute, points)
                    if getattr(item, attribute):
                        windows.append((days, label))
                    else:
                        notes.append(f"百度{metric}五年/三年估值源未取得通过校验的采样点；日历可用，详见取数/校验日志")
                if item.extended_pe_history or item.extended_pb_history:
                    item.history_window_days, item.history_window_label = min(windows)
                    start = today - timedelta(days=item.history_window_days)
                    item.extended_pe_history = {d: v for d, v in item.extended_pe_history.items() if d >= start}
                    item.extended_pb_history = {d: v for d, v in item.extended_pb_history.items() if d >= start}
            except Exception as error:
                logger.warning("港股长窗未验证，保留近一年数据: %s", error)
                notes.append(("长窗交易日历不可用" if not trading_days else "百度长窗估值源或校验失败")
                             + f"：{error}；保留原近一年数据")
                item.extended_pe_history = {}
                item.extended_pb_history = {}
        item.valuation_notes = notes
        item.cache_degraded = (
            primary_failed or comparison_failed or history_failed or bool(fallback_fields)
        )
        if primary_failed:
            item.failed_components.append("snapshot")
        if comparison_failed:
            item.failed_components.append("comparison")
        if "市盈率(TTM)" not in curves:
            item.failed_components.append("pe_history")
        if "市净率" not in curves:
            item.failed_components.append("pb_history")
        return [item]

    def _fetch_industry(self, symbol: str, **kwargs) -> list[IndustryData]:
        if kwargs.get("market") == "us":
            from stock_robot.data.providers.us_industry import us_industry_result

            result = us_industry_result(symbol, cache=kwargs.get("comparison_cache"),
                                        refresh=bool(kwargs.get("refresh_cache", False)))
            self._collection_diagnostics.record = result.record
            return [result.value] if result.value is not None else []
        from stock_robot.data.providers.peer_comparison import fetch_a_industry

        return fetch_a_industry(
            symbol, cache=kwargs.get("comparison_cache"),
            refresh=bool(kwargs.get("refresh_cache", False)),
            comparison_cache_only=bool(kwargs.get("comparison_cache_only", False)),
        )

    def _fetch_news(self, symbol: str, **kwargs) -> list[NewsData]:
        """拉取近 30 天新闻和公告，附带 RawSentimentData"""
        from pandas import isna
        from pandas.api.types import is_scalar

        if kwargs.get("market") == "us":
            from stock_robot.data.providers.us_stock import us_news

            observations: list[DataCollectionRecord] = []
            try:
                rows = us_news(symbol, str(kwargs.get("name") or ""), observations=observations)
            except RuntimeError:
                rows = []
            populated = any(row.headlines or row.announcement_items for row in rows)
            issues = [r.error_message for r in observations if r.error_kind]
            state = ("partial" if issues else "complete") if populated else ("failed" if issues else "empty")
            diagnostic = make_record(
                "东方财富新闻／SEC 公告", state, collected_at=datetime.now(UTC) if rows else None,
                error_kind="partial_source" if issues else "", error_message="；".join(dict.fromkeys(issues)),
            )
            diagnostic.sources = [record.model_dump(mode="json", exclude={"sources"}) for record in observations]
            self._collection_diagnostics.record = diagnostic
            return rows
        if kwargs.get("market") == "hk":
            from stock_robot.data.providers.hk_announcements import (
                fetch_announcements_result,
            )
            from stock_robot.data.providers.hk_news import fetch_news
            from stock_robot.data.schemas import HKNewsItem, HKNewsLink, HKNewsSnapshot

            try:
                snapshot = fetch_news(symbol, kwargs.get("name", ""))
            except Exception as exc:
                logger.warning("港股新闻获取失败：%s", exc)
                from stock_robot.data.providers.hk_news import HK_TZ
                snapshot = HKNewsSnapshot(fetched_at=datetime.now(HK_TZ), query_errors=["新闻查询失败"])
            try:
                result = fetch_announcements_result(symbol)
                announcements = result.value or []
                snapshot.items.extend(HKNewsItem(
                    title=item["title"], type=item["type"], source="announcement",
                    published_at=item["published_at"], content=item.get("content", ""),
                    links=[HKNewsLink(media="HKEXnews", url=item["url"])]) for item in announcements)
                snapshot.items.sort(key=lambda item: item.published_at, reverse=True)
                record = result.record
                if record.result_state in {"partial", "failed"}:
                    snapshot.query_errors.append(record.error_message)
                if not snapshot.items and "新闻查询失败" in snapshot.query_errors and record.result_state == "failed":
                    raise RuntimeError("港股新闻与公告均获取失败")
                diagnostic = make_record(
                    "东方财富新闻／港交所公告",
                    "partial" if snapshot.query_errors else "complete" if snapshot.items else "empty",
                    collected_at=snapshot.fetched_at, error_kind="partial_source" if snapshot.query_errors else "",
                    error_message="；".join(snapshot.query_errors),
                )
                diagnostic.sources = [record.model_dump(mode="json", exclude={"sources"})]
                self._collection_diagnostics.record = diagnostic
            except Exception as exc:
                logger.warning("HKEXnews 公告查询失败：%s", exc)
                snapshot.query_errors.append("HKEXnews公告查询失败")
                if not snapshot.items and "新闻查询失败" in snapshot.query_errors:
                    raise RuntimeError("港股新闻与公告均获取失败") from exc
            return [NewsData(symbol=symbol, date=snapshot.fetched_at.date(), hk_news=snapshot,
                             headlines=[item.title for item in snapshot.items])]
        from stock_robot.data.providers.hk_news import HK_TZ
        from stock_robot.data.schemas import RawSentimentData, RawSentimentItem

        now = datetime.now(HK_TZ)
        today = now.date()
        start_date = today - timedelta(days=29)
        items = []
        seen_titles: set[tuple] = set()
        seen_urls: set[str] = set()
        body_records: list[dict] = []

        def text_value(row: Any, *keys: str) -> str:
            # NaN/NA/NaT 先判缺失，不能转成文本或挡住真实后备字段。
            for key in keys:
                value = row.get(key)
                if not is_scalar(value) or isna(value):
                    continue
                text = str(value).strip()
                if text:
                    return text
            return ""

        def add_item(row: Any, source: str) -> None:
            # 从新闻或公告记录提取标题、日期和链接，按时间窗口及重复规则决定是否纳入。
            title = text_value(row, "公告标题", "标题", "title", "新闻标题")
            raw_date = (text_value(row, "公告日期", "日期") if source == "announcement"
                        else text_value(row, "发布时间", "时间"))
            try:
                stamp = datetime.fromisoformat(str(raw_date))
                stamp = stamp.replace(tzinfo=HK_TZ) if stamp.tzinfo is None else stamp.astimezone(HK_TZ)
            except (ValueError, TypeError):
                logger.debug("跳过未知或无效日期的舆情条目：%s", title)
                return
            if not title or not start_date <= stamp.date() <= today or stamp > now:
                return
            url = text_value(row, "新闻链接", "公告链接", "网址", "链接", "url")
            key = (stamp.date(), title)
            if key in seen_titles or (url and url in seen_urls):
                return
            seen_titles.add(key)
            if url:
                seen_urls.add(url)
            # 公告接口仅有标题时保持空正文，禁止按标题补造内容。
            content = (text_value(row, "新闻内容", "内容", "content")[:500]
                       if source == "news" else "")
            media = text_value(row, "文章来源", "新闻来源", "来源")
            items.append(RawSentimentItem(title=title, source=source, publish_date=stamp.date(),
                                          content=content, url=url, media=media))

        try:
            df: Any = _ak_news(symbol)
            if df is not None and not df.empty:
                for _, row in df.head(20).iterrows():
                    add_item(row, "news")
        except Exception as error:
            logger.warning("新闻数据获取失败：%s", error)
            self._record_collection_error("东方财富新闻", error)

        try:
            notice_df: Any = ak.stock_individual_notice_report(security=symbol)
            if notice_df is not None and not notice_df.empty:
                for _, row in notice_df.head(20).iterrows():
                    add_item(row, "announcement")
                from stock_robot.data.providers.a_announcements import (
                    extract_art_code,
                    fetch_notice_content_result,
                )

                # 串行请求满足并发不超过三条；失败保留已有标题和链接。
                for item in [entry for entry in items if entry.source == "announcement"][:10]:
                    art_code = extract_art_code(item.url)
                    if art_code:
                        result = fetch_notice_content_result(art_code)
                        item.content = (result.value or "")[:1000]
                        body_records.append({"report": art_code, **result.record.model_dump(mode="json", exclude={"sources"})})
        except Exception as error:
            logger.warning("公告数据获取失败：%s", error)
            self._record_collection_error("东方财富公告", error)

        # 去重并按日期排序，最多保留 30 条
        items.sort(key=lambda x: x.publish_date, reverse=True)
        items = items[:30]

        headlines = [item.title for item in items]
        result = NewsData(symbol=symbol, date=today, headlines=headlines)

        # 把 raw_sentiment 存到 result 的额外属性
        result._raw_sentiment = RawSentimentData(symbol=symbol, fetch_date=today, items=items)
        if body_records:
            diagnostic = self.get_collection_error() or make_record(
                "东方财富公告", "partial" if any(row["error_kind"] for row in body_records) else "complete",
                collected_at=now, error_kind="partial_source" if any(row["error_kind"] for row in body_records) else "",
                error_message="部分公告正文未取得" if any(row["error_kind"] for row in body_records) else "",
            )
            diagnostic.sources.extend(body_records)
            self._collection_diagnostics.record = diagnostic
        return [result]

    # ============================================================
    # 指数数据采集
    # ============================================================

    def _fetch_global_index_price(self, symbol: str, market: str) -> list[IndexPriceData | IndexClosePriceData]:
        # 先核对指数目录中的市场和标的，再从对应数据源取行情，按当地最近可能收盘日判断时效。
        from stock_robot.data.processing.global_index import (
            GLOBAL_EM_IDENTITIES,
            GLOBAL_INDEX_MARKETS,
            GLOBAL_LONG_PRICE_SOURCE,
            GLOBAL_PRICE_SOURCE,
            KOSPI_NAVER_SOURCE,
            STOXX_PRICE_SOURCE,
            attach_matching_ohlc,
            fetch_naver_kospi_frame,
            fetch_stoxx_daily_frame,
            market_now,
            normalize_global_prices,
        )
        from stock_robot.data.storage.index_mapping import IndexMapping

        entry = IndexMapping().lookup(symbol)
        if entry is None or entry.market != market or not entry.supported:
            return []
        cutoff = GLOBAL_INDEX_MARKETS[market].latest_possible_close(market_now())
        stoxx_job = start_network_request(fetch_stoxx_daily_frame, name="stoxx_sx5e_daily") if symbol == "SX5E" else None

        def result_with_official_close(
            rows: list[IndexPriceData | IndexClosePriceData], source: str,
        ) -> list[IndexPriceData | IndexClosePriceData]:
            if stoxx_job is not None:
                try:
                    official = normalize_global_prices(stoxx_job.result(timeout=8), symbol, cutoff, source=STOXX_PRICE_SOURCE)
                    if len(official) >= 2 and (not rows or official[-1].trade_date >= rows[-1].trade_date):
                        merged = attach_matching_ohlc(official, rows)
                        supplement = f"／{source}（仅补收盘吻合交易日的开高低）" if any(isinstance(row, IndexPriceData) for row in merged) else ""
                        name = STOXX_PRICE_SOURCE + supplement
                        for row in merged:
                            row._data_source = name
                        self._collection_diagnostics.record = make_record(name, "complete")
                        return merged
                except Exception as exc:
                    logger.debug("STOXX 官网日线不可用：%s", type(exc).__name__)
            if rows:
                self._collection_diagnostics.record = make_record(source, "complete")
            return rows

        identity = GLOBAL_EM_IDENTITIES.get(symbol)
        if identity:
            name, code = identity
            try:
                primary = start_network_request(lambda: ak.index_global_hist_em(symbol=name), name="em_global_index_daily")
                frame: Any = primary.result(timeout=5)
                if not frame.empty and set(frame["代码"].astype(str)) == {code}:
                    frame = frame.rename(columns={"日期": "date", "今开": "open", "最高": "high",
                                                  "最低": "low", "最新价": "close"})
                    rows = normalize_global_prices(frame, symbol, cutoff, source=GLOBAL_LONG_PRICE_SOURCE)
                    if len(rows) >= 2:
                        return result_with_official_close(rows, GLOBAL_LONG_PRICE_SOURCE)
            except Exception as exc:
                logger.debug("东财长日线 %s 不可用，改取新浪日线：%s", symbol, type(exc).__name__)
        if symbol == "KOSPI":
            try:
                request = start_network_request(fetch_naver_kospi_frame, name="naver_kospi_daily")
                frame = request.result(timeout=8)
                rows = normalize_global_prices(frame, symbol, cutoff, source=KOSPI_NAVER_SOURCE)
                if len(rows) >= 2:
                    self._collection_diagnostics.record = make_record(KOSPI_NAVER_SOURCE, "complete")
                    return rows
            except Exception as exc:
                logger.debug("Naver 日线不可用，改取新浪 KOSPI 日线：%s", type(exc).__name__)
        try:
            request = start_network_request(
                lambda: ak.index_global_hist_sina(symbol=entry.price_symbol), name="sina_global_index_daily",
            )
            frame: Any = request.result(timeout=10)
            rows = normalize_global_prices(frame, symbol, cutoff)
        except Exception as exc:
            logger.warning("新浪全球指数历史 %s 不可用：%s", symbol, type(exc).__name__)
            self._record_collection_error(GLOBAL_PRICE_SOURCE, exc)
            return result_with_official_close([], GLOBAL_PRICE_SOURCE)
        if not rows:
            self._record_collection_error(GLOBAL_PRICE_SOURCE, ValueError("未取得有效的已收盘日线"))
        return result_with_official_close(rows, GLOBAL_PRICE_SOURCE)

    @retry_on_network_error()
    def _fetch_broad_prices(self, symbol: str) -> list[IndexPriceData]:
        """逐源校验宽基日线，避免非空的停更或截断响应阻止换源。"""
        from stock_robot.data.freshness import price_issue

        code = f"sz{symbol}" if symbol.startswith("399") else f"sh{symbol}"
        now = datetime.now().astimezone()
        start = (now.date() - timedelta(days=1835)).strftime("%Y%m%d")
        sources = (
            ("东方财富指数日线", lambda: ak.stock_zh_index_daily_em(symbol=code)),
            ("新浪指数日线（东方财富回退）", lambda: ak.stock_zh_index_daily(symbol=code)),
            ("腾讯指数日线（东方财富源无数据后回退）", lambda: ak.stock_zh_index_daily_tx(symbol=code, start_date=start)),
        )
        best: list[IndexPriceData] = []
        errors: list[str] = []
        for label, fetch in sources:
            try:
                frame = start_network_request(fetch, name=label).result(timeout=5)
                rows = self._parse_index_prices(symbol, frame, label)
            except Exception as exc:
                logger.warning("%s %s 获取失败：%s", symbol, label, type(exc).__name__)
                errors.append(f"{label}请求失败（{type(exc).__name__}）")
                continue
            if not rows:
                errors.append(f"{label}无有效日线")
                continue
            issue = price_issue(rows[-1].trade_date, "a-shares", now)
            if not issue and len(rows) >= 60:
                return rows
            errors.append(f"{label}：{issue or '日线不足60个交易日'}")
            # 各源不拼接。全部不完整时保留最近一段，供上层按原日期展示。
            if not best or (rows[-1].trade_date, len(rows)) > (best[-1].trade_date, len(best)):
                best = rows
        self._collection_diagnostics.record = make_record(
            best[0]._data_source if best else "宽基指数日线", "partial" if best else "failed",
            error_kind="incomplete" if best else "fetch_failed", error_message="；".join(errors),
        )
        return best

    def _fetch_sector_prices(self, symbol: str) -> list[IndexPriceData] | list[IndexClosePriceData]:
        from stock_robot.data.freshness import price_issue
        from stock_robot.domains.index.valuation_data import sw_daily_closes

        now = datetime.now().astimezone()
        rows: list[IndexPriceData] = []
        try:
            frame = start_network_request(lambda: ak.index_hist_sw(symbol=symbol), name="sw_history").result(timeout=6)
            if "代码" in frame and set(frame["代码"].astype(str)) != {symbol}:
                raise ValueError("申万历史代码不匹配")
            rows = self._parse_index_prices(symbol, frame, "申万指数历史")
            if len(rows) >= 60 and not price_issue(rows[-1].trade_date, "a-shares", now):
                return rows
        except Exception as exc:
            logger.warning("申万指数历史 %s 失败：%s", symbol, exc)
        try:
            backup = sw_daily_closes(symbol, now.date())
            if backup and len(backup) >= 60 and not price_issue(backup[-1].trade_date, "a-shares", now):
                return backup
            if backup and (not rows or (backup[-1].trade_date, len(backup)) > (rows[-1].trade_date, len(rows))):
                return backup
        except Exception as exc:
            logger.warning("申万指数日报 %s 不可用：%s", symbol, exc)
        return rows

    def _fetch_index_price(self, symbol: str, index_style: str) -> list[IndexPriceData] | list[IndexClosePriceData]:
        # 根据指数风格选择行情路径，保留实际取得的来源供诊断和报告使用。
        if index_style == "strategy":
            from stock_robot.data.storage.index_mapping import IndexMapping
            from stock_robot.domains.index.strategy_data import StrategyDataProvider

            entry = IndexMapping().lookup(symbol)
            provider = entry.provider if entry and entry.provider else "csi"
            return StrategyDataProvider().fetch_prices(symbol, provider=provider)

        results: list[IndexPriceData] = []
        try:
            if index_style == "broad":
                return self._fetch_broad_prices(symbol)
            elif index_style == "sector":
                return self._fetch_sector_prices(symbol)
            elif index_style == "overseas":
                market = "hk" if symbol in {"HSI", "HSTECH", "HSCEI"} else "us"
                now = datetime.now().astimezone()
                try:
                    df = start_network_request(
                        lambda: ak.index_global_hist_em(symbol=_OVERSEAS_NAME_MAP.get(symbol, symbol)),
                        name="em_overseas_daily",
                    ).result(timeout=5)
                    results = self._parse_index_prices(
                        symbol, df, "东方财富全球指数历史", eastmoney_global=True,
                    )
                except Exception as exc:
                    logger.debug("东财全球指数接口失败 %s：%s", symbol, exc)
                    results = []
                # 非空也可能已停更。优先选完整且及时的一整段，不按交易日混用不同来源。
                if len(results) >= 60 and not price_issue(results[-1].trade_date, market, now):
                    return results
                actual_source = "新浪全球指数历史（东方财富回退）"
                df = start_network_request(
                    lambda: _fetch_overseas_index_sina(symbol), name="sina_overseas_daily",
                ).result(timeout=8)
            else:
                return []

            backup = self._parse_index_prices(symbol, df, actual_source)
            if len(backup) >= 60 and not price_issue(backup[-1].trade_date, market, now):
                return backup
            if backup and (not results or (backup[-1].trade_date, len(backup)) > (results[-1].trade_date, len(results))):
                return backup
            return results
        except Exception as e:
            logger.warning(f"获取指数 {symbol} 行情失败: {e}")
            return results

    @staticmethod
    def _parse_index_prices(
        symbol: str, df: Any, source: str, *, eastmoney_global: bool = False,
    ) -> list[IndexPriceData]:
        # 把不同模式的指数行情表统一成逐日记录，再按相邻收盘价补充涨跌数据。
        from stock_robot.data.schemas import IndexPriceData

        if df is None or df.empty:
            return []
        open_columns = ("open", "开盘", "开盘价")
        close_columns = ("close", "收盘", "收盘价")
        if eastmoney_global:
            # SPX 2026-11-17 与新浪同日核验：今开一致，最新价与历史收盘仅差两位小数舍入。
            open_columns += ("今开",)
            close_columns += ("最新价",)
        by_day: dict[date, IndexPriceData] = {}
        for _, row in df.iterrows():
            try:
                date_val = _row_get_any(row, "date", "日期", "trade_date", "交易日期")
                open_val = _row_get_any(row, *open_columns)
                high_val = _row_get_any(row, "high", "最高", "最高价")
                low_val = _row_get_any(row, "low", "最低", "最低价")
                close_val = _row_get_any(row, *close_columns)
                volume_val = _row_get_any(row, "volume", "成交量", default=0)
                amount_val = _row_get_any(row, "amount", "成交额")

                if date_val is None or close_val is None:
                    raise KeyError("date/close")

                close_f = float(close_val)
                values = [finite_number(v) for v in (open_val, close_val, low_val, high_val)]
                if any(v is None or v <= 0 for v in values):
                    continue
                if not float(low_val) <= min(float(open_val), close_f) <= max(float(open_val), close_f) <= float(high_val):
                    continue
                # 涨跌幅：优先取源数据列（部分源/旧版 akshare 提供），缺失/坏值按前收盘计算。
                # 注：安装版 akshare 的 stock_zh_index_daily_em 在返回前丢弃承载涨跌幅
                # 的 "_" 列，腾讯源亦无涨跌幅列，故实际生效的是按前收盘计算；
                # "_" 回退仅为防御未来版本保留该列的情况。
                # 解析隔离在独立 try 中，坏 pct 值不连累整行 OHLCV 数据。
                pct_raw = _row_get_any(row, "涨跌幅", "pct_chg", "_")
                change_pct = None
                if pct_raw is not None and str(pct_raw) not in ("", "nan"):
                    try:
                        change_pct = round(float(pct_raw), 2)
                    except (ValueError, TypeError) as e:
                        logger.debug(f"指数涨跌幅解析失败，回退按前收盘计算: {e}")
                item = IndexPriceData(
                    symbol=symbol,
                    trade_date=_parse_date(date_val),
                    open=float(open_val),
                    high=float(high_val),
                    low=float(low_val),
                    close=close_f,
                    volume=int(float(volume_val or 0)),
                    turnover=float(amount_val) / 1e8 if amount_val else None,
                    change_pct=change_pct,
                )
                # 同日重复不能增加样本数，若两条记录有冲突，整源退回以免误用任意一条。
                previous = by_day.get(item.trade_date)
                if previous is not None and item != previous:
                    logger.warning("%s %s 同日行情冲突：%s", source, symbol, item.trade_date)
                    return []
                by_day[item.trade_date] = item
            except (ValueError, KeyError, TypeError) as e:
                logger.warning(f"跳过异常指数行情数据行: {e}")
        # 接口可能倒序返回，只有升序去重后才能确定上一交易日。
        results = sorted(by_day.values(), key=lambda row: row.trade_date)
        for previous, current in pairwise(results):
            if current.change_pct is None:
                current.change_pct = round((current.close - previous.close) / previous.close * 100, 2)
        for item in results:
            item._data_source = source
        return results

    @retry_on_network_error()
    def _fetch_index_valuation(self, symbol: str, *, refresh: bool = False,
                               current_only: bool = False) -> list[IndexValuationData]:
        # 按指数风格与数据源分派估值采集，并区分只查当前值和需要历史序列的调用。
        from stock_robot.data.storage.index_mapping import IndexMapping
        from stock_robot.domains.index.valuation_data import (
            CSI_MONTHLY_PE_SOURCE,
            StrategyValuationProvider,
        )

        entry = IndexMapping().lookup(symbol)
        if entry is not None and entry.index_style == "overseas":
            self._collection_diagnostics.record = make_record(
                "指数估值", "failed", error_kind="not_supported", error_message="指数官方估值来源尚未核实",
            )
            return []
        if entry is not None and entry.index_style == "sector" and entry.provider in {"", "sw"}:
            provider = StrategyValuationProvider()
            provider.refresh_cache = refresh
            value = provider.fetch_sw(symbol, datetime.now().astimezone().date())
            if provider.refresh_notes:
                self._collection_diagnostics.record = make_record(
                    "申万指数日报", "partial", cache_status="stale",
                    error_kind="refresh_failed", error_message=provider.refresh_notes[-1],
                )
            elif value is not None:
                self._collection_diagnostics.record = make_record("申万指数日报", "partial")
            return [value] if value is not None else []
        if entry is None or not entry.provider:
            self._record_collection_error("指数估值", ValueError("指数官方估值来源尚未核实"))
            return []
        provider = StrategyValuationProvider(timeout=10, request_timeout=(5, 10))
        provider.refresh_cache = refresh
        value = (provider.fetch_current(symbol) if current_only else
                 provider.fetch(symbol, provider=entry.provider, include_daily_pe=entry.provider in {"csi", "sse"}))
        if symbol == "000300" and not current_only:
            end = datetime.now().astimezone().date()
            monthly = provider.fetch_csi300_monthly(end)
            monthly_pe_source = ""
            if "monthly_pe" not in monthly:
                official_monthly = provider.fetch_csi300_official_monthly_pe(end)
                if official_monthly:
                    monthly["monthly_pe"] = official_monthly
                    monthly_pe_source = CSI_MONTHLY_PE_SOURCE
            if monthly:
                value = value or IndexValuationData(symbol=symbol, date=max(max(series) for series in monthly.values()),
                                                    valuation_valid=False)
                value = value.model_copy(update={
                    **monthly, "monthly_valuation_source": "乐咕乐股（AkShare）", "monthly_pe_source": monthly_pe_source,
                })
        if value is not None and provider.refresh_notes:
            value.valuation_notes.extend(provider.refresh_notes)
            self._collection_diagnostics.record = make_record(
                "指数估值", "partial", cache_status="stale",
                error_kind="refresh_failed", error_message="；".join(provider.refresh_notes),
            )
        return [value] if value is not None else []

    @retry_on_network_error()
    def _fetch_capital_flow(self, symbol: str, index_style: str, as_of: date | None = None) -> list[CapitalFlowData]:
        # 分别读取沪深融资余额，只有共同交易日才可合计，避免不同日期的余额被拼成同一项。
        if index_style not in {"broad", "sector"}:
            return []
        from stock_robot.data.providers.cn_margin import SOURCE as EASTMONEY_MARGIN
        from stock_robot.data.providers.cn_margin import balance_history

        source = "上交所、深交所融资融券汇总（AkShare）"
        anchor = as_of or datetime.now().astimezone().date()
        start = anchor - timedelta(days=7)
        sh_balances: dict[date, float] = {}
        common: list[tuple[date, float]] = []
        try:
            sh_frame: Any = ak.stock_margin_sse(start_date=start.strftime("%Y%m%d"), end_date=anchor.strftime("%Y%m%d"))
            for row in sh_frame.to_dict("records"):
                try:
                    day = _parse_date(row.get("信用交易日期"))
                except ValueError:
                    continue
                balance = finite_number(row.get("融资余额"))
                if start <= day <= anchor and balance is not None and balance > 0:
                    sh_balances[day] = balance / 1e8
        except Exception as exc:
            self._record_collection_error(source, exc)
        for day in sorted(sh_balances, reverse=True):
            try:
                sz_frame: Any = ak.stock_margin_szse(date=day.strftime("%Y%m%d"))
                rows = sz_frame.to_dict("records")
                if len(rows) != 1:
                    continue
                row = rows[0]
                if any(_parse_date(row[key]) != day for key in ("日期", "交易日期", "信用交易日期") if key in row):
                    continue
                balance = finite_number(row.get("融资余额"))
                if balance is not None and balance > 0:
                    common.append((day, sh_balances[day] + balance))
                    if len(common) == 2:
                        break
            except ValueError as exc:
                logger.debug("深交所融资余额 %s 无可用报表: %s", day, exc)
            except Exception as exc:
                logger.warning("深交所融资余额 %s 采集失败: %s", day, exc)
                self._record_collection_error(source, exc)
                break
        if len(common) < 2:
            try:
                backup = balance_history(start, anchor)
                if backup and (not common or (len(backup) == 2 and backup[0][0] >= common[0][0])):
                    source, common = EASTMONEY_MARGIN, backup
            except Exception as exc:
                logger.warning("东方财富沪深融资余额备源失败：%s", type(exc).__name__)
        if not common:
            if self.get_collection_error() is None:
                self._collection_diagnostics.record = make_record(source, "failed", error_kind="empty",
                    error_message="七日内未取得沪深同日融资余额")
            return []
        day, balance = common[0]
        change = balance - common[1][1] if len(common) == 2 else None
        self._collection_diagnostics.record = make_record(source, "complete" if change is not None else "partial")
        return [CapitalFlowData(symbol=symbol, date=day, margin_date=day.isoformat(),
                                margin_balance=balance, margin_change=change)]

    @retry_on_network_error()
    def _fetch_index_macro(self, symbol: str, index_style: str, market: str = "a-shares") -> list[MacroContext]:
        # 按市场和指数风格选择宏观指标。A 股宽基逐项采集并记录实际来源，便于区分部分可用与全部缺失。
        if market == "us":
            return self._fetch_us_index_macro(symbol)
        if market != "a-shares":
            return []
        if index_style == "sector":
            # sector 保留 MacroContext 实例但字段全 None
            return [MacroContext(symbol=symbol, fetch_date=datetime.now().astimezone().date())]

        from stock_robot.data.providers import cn_macro

        day = datetime.now(timezone(timedelta(hours=8))).date()
        result = MacroContext(symbol=symbol, fetch_date=day)
        sources: list[dict[str, str]] = []

        def pmi_primary() -> tuple[str, float]:
            frame: Any = ak.macro_china_pmi()
            rows = frame.to_dict("records") if frame is not None else []
            candidates = []
            for row in rows:
                period = cn_macro.pmi_period(str(row.get("月份") or row.get("日期") or ""), day)
                value = finite_number(row.get("制造业-指数", row.get("制造业")))
                if period and value is not None and 0 < value < 100:
                    candidates.append((period, value))
            if not candidates:
                raise ValueError("东财缺少有效制造业 PMI")
            return max(candidates)

        def shibor_primary() -> tuple[str, float]:
            frame: Any = ak.rate_interbank(market="上海银行同业拆借市场", symbol="Shibor人民币", indicator="3月")
            rows = frame.to_dict("records") if frame is not None else []
            candidates = []
            for row in rows:
                try:
                    period = _parse_date(row.get("报告日") or row.get("日期"))
                except (ValueError, TypeError):
                    continue
                value = finite_number(row.get("利率"))
                if period <= day and period.weekday() < 5 and value is not None:
                    candidates.append((period, value))
            if not candidates:
                raise ValueError("东财缺少有效三个月期 Shibor")
            observed, value = max(candidates)
            return observed.isoformat(), value

        def collect_indicator(key, primary, backup, backup_source):
            attempts = []
            for label, fetch in (("东方财富（AkShare）", primary), (backup_source, backup)):
                try:
                    period, value = start_network_request(fetch, name=key).result(timeout=6)
                except Exception as error:  # 第三方指标独立降级，继续尝试备源
                    logger.warning("宏观%s来源%s不可用：%s", key, label, type(error).__name__)
                    attempts.append({"indicator": key, "source": label, "status": "failed",
                                     "error": type(error).__name__})
                    continue
                attempts.append({"indicator": key, "source": label, "status": "ok", "as_of": period})
                return (period, value, label), attempts
            return None, attempts

        observations = {
            "pmi": start_network_request(
                lambda: collect_indicator("pmi", pmi_primary, lambda: cn_macro.pmi(day), cn_macro.PMI_SOURCE),
                name="cn-pmi"),
            "shibor_3m": start_network_request(
                lambda: collect_indicator("shibor_3m", shibor_primary, lambda: cn_macro.shibor_3m(day),
                                          cn_macro.SHIBOR_SOURCE),
                name="cn-shibor"),
        }
        selected: dict[str, str] = {}
        for key, future in observations.items():
            item, attempts = future.result()
            sources.extend(attempts)
            if item is not None:
                period, value, source = item
                setattr(result, key, value)
                result.indicator_dates[key] = period
                selected[key] = source
                if key == "pmi":
                    result.notes.append(f"制造业 PMI（{period}）来自{source}")
                else:
                    result.notes.append(f"三个月期 Shibor（{period}）来自{source}")

        # USD/CNY（仅海外指数需要）
        if index_style == "overseas":
            usd_cny = None
            try:
                df_fx: Any = ak.fx_spot_quote()
                if df_fx is not None and not df_fx.empty:
                    usd_row = df_fx[df_fx["货币对"] == "美元/人民币"]
                    if not usd_row.empty:
                        usd_cny = float(usd_row.iloc[-1]["最新价"])
            except Exception:
                logger.debug("外汇即期接口失败，回退中行牌价")
            if usd_cny is None:
                # 回退：中国银行外汇牌价（央行中间价，单位分 → 元）
                try:
                    start = (datetime.now().astimezone().date() - timedelta(days=7)).strftime("%Y%m%d")
                    end = datetime.now().astimezone().date().strftime("%Y%m%d")
                    df_boc: Any = ak.currency_boc_sina(symbol="美元", start_date=start, end_date=end)
                    if df_boc is not None and not df_boc.empty:
                        usd_cny = float(df_boc.iloc[-1]["央行中间价"]) / 100.0
                except Exception:
                    logger.debug("中行外汇牌价接口失败")
            result.usd_cny = usd_cny


        source = "／".join(dict.fromkeys(selected.values())) or "A股宽基宏观"
        result._data_source = source
        missing = [label for key, label in (("pmi", "制造业 PMI"), ("shibor_3m", "三个月期 Shibor"))
                   if key not in selected]
        record = make_record(
            source, "complete" if not missing else "partial" if selected or result.usd_cny else "failed",
            error_kind="partial_source" if missing else "",
            error_message="、".join(missing) + "未取得" if missing else "",
        )
        record.sources = sources
        self._collection_diagnostics.record = record
        return [result] if selected or result.usd_cny else []

    def _fetch_us_index_macro(self, symbol: str) -> list[MacroContext]:
        # 在共享时限内并行收集美股宏观指标，保留各自的观察日期、发布日期和失败信息。
        import requests

        from stock_robot.data.providers.us_cpi import (
            CPI_MAX_AGE_DAYS,
            cpi_freshness_day,
            fetch_cpi_yoy,
        )

        sources = []
        macro = MacroContext(symbol=symbol, fetch_date=datetime.now().astimezone().date())
        specs = (
            ("us_cpi_yoy", "美国 CPI", "时间", "现值", "发布日期"),
            ("us_10y_yield", "美国 10 年期国债收益率", "日期", "美国国债收益率10年", ""),
        )
        failures = {}
        cpi_releases: dict[date, date] = {}
        deadline = time.monotonic() + 6
        yield_start = (macro.fetch_date - timedelta(days=30)).strftime("%Y%m%d")
        macro_requests = {
            "us_cpi_yoy": start_network_request(ak.macro_usa_cpi_yoy, name="akshare_us_cpi"),
            "us_10y_yield": start_network_request(lambda: ak.bond_zh_us_rate(start_date=yield_start), name="akshare_us_10y"),
        }
        for key, label, day_column, value_column, release_column in specs:
            try:
                frame: Any = macro_requests[key].result(timeout=max(0, deadline - time.monotonic()))
            except Exception as exc:
                logger.warning("%s 采集失败：%s", label, type(exc).__name__)
                failures[key] = f"{label} 请求失败"
                continue
            columns = [day_column, value_column, *([release_column] if release_column else [])]
            if frame is None or any(column not in frame for column in columns):
                failures[key] = f"{label} 返回缺少字段"
                continue
            latest = None
            for values in frame[columns].itertuples(index=False, name=None):
                try:
                    day = _parse_date(values[0])
                    value = finite_number(values[1])
                    release = _parse_date(values[2]) if release_column else day
                except (TypeError, ValueError):
                    continue
                if not day <= release <= macro.fetch_date:
                    continue
                if release_column:
                    cpi_releases[day.replace(day=1)] = release
                    if (macro.fetch_date - cpi_freshness_day(day, release)).days > CPI_MAX_AGE_DAYS:
                        continue
                if value is not None and (latest is None or day > latest[0]):
                    latest = day, value, release
            if latest is None:
                failures[key] = f"{label} 未取得已发布且时效有效的数值"
                continue
            day, value, release = latest
            setattr(macro, key, value)
            macro.indicator_dates[key] = day.isoformat()
            if release_column:
                macro.indicator_dates[f"{key}_release"] = release.isoformat()
            sources.append("AkShare 美国 CPI" if release_column else "东方财富国债收益率")
        if macro.us_cpi_yoy is None:
            try:
                fallback = start_network_request(lambda: fetch_cpi_yoy(macro.fetch_date), name="bls_cpi")
                observation = fallback.result(timeout=8)
            except (requests.RequestException, KeyError, TypeError, ValueError, TimeoutError) as exc:
                logger.warning("美国劳工统计局 CPI 请求失败：%s", type(exc).__name__)
                observation = None
            if observation is not None:
                day, value = observation
                release = cpi_releases.get(day)
                if 0 <= (macro.fetch_date - cpi_freshness_day(day, release)).days <= CPI_MAX_AGE_DAYS:
                    macro.us_cpi_yoy = value
                    macro.indicator_dates["us_cpi_yoy"] = day.isoformat()
                    if release is not None:
                        macro.indicator_dates["us_cpi_yoy_release"] = release.isoformat()
                    failures.pop("us_cpi_yoy", None)
                    sources.append("美国劳工统计局 CPI")
        source = "／".join(sources) or "美国宏观数据"
        macro._data_source = source
        macro.notes.extend(failures.values())
        if failures:
            self._collection_diagnostics.record = make_record(
                source, "partial" if macro.indicator_dates else "failed",
                error_kind="partial_source" if macro.indicator_dates else "fetch_failed",
                error_message="；".join(failures.values()),
            )
        return [macro] if macro.indicator_dates else []

    @retry_on_network_error()
    def _fetch_index_sentiment(self, symbol: str, market: str = "a-shares", name: str = "") -> list[NewsData]:
        # 按市场判断是否有适用的指数舆情来源，再采集国内市场要闻并标记来源。
        from stock_robot.data.processing.global_index import GLOBAL_INDEX_MARKETS

        if market in {"hk", "us"} or market in GLOBAL_INDEX_MARKETS:
            from stock_robot.data.providers.hk_news import SOURCE
            from stock_robot.domains.index.index_news import search_index_news

            try:
                items = search_index_news(symbol, name, market)
            except Exception as exc:
                logger.warning("指数 %s 关键词新闻采集失败：%s", symbol, type(exc).__name__)
                self._record_collection_error(SOURCE, exc)
                return []
            news = NewsData(symbol=symbol, date=datetime.now().astimezone().date(),
                            headlines=[item["title"] for item in items], index_items=items)
            news._data_source = SOURCE
            return [news]
        if market != "a-shares":
            return []

        actual_source = "东方财富市场要闻接口"
        try:
            # 全市场要闻（主源，东方财富），不用个股新闻接口
            try:
                df = ak.stock_news_main_em()  # pyright: ignore[reportAttributeAccessIssue]
            except AttributeError:
                df = None
            if df is None or df.empty:
                # 主源缺失 → 回退财新要闻接口（列为 summary）
                actual_source = "财新要闻接口"
                df: Any = ak.stock_news_main_cx()
            if df is None or df.empty:
                return [NewsData(symbol=symbol, date=datetime.now().astimezone().date(), headlines=[])]

            if "title" in df.columns:
                headlines = df["title"].head(30).tolist()
            elif "summary" in df.columns:
                headlines = df["summary"].head(30).tolist()
            else:
                headlines = []
            from stock_robot.domains.index.news import normalize_news_item
            items = []
            for row in df.head(10).to_dict("records"):
                item = normalize_news_item(row)
                if item["title"]:
                    items.append(item)
            headlines = [item["title"] for item in items]
            result = NewsData(symbol=symbol, date=datetime.now().astimezone().date(), headlines=headlines, index_items=items)
            result._data_source = actual_source
            return [result]
        except Exception as e:
            logger.warning(f"获取指数舆情失败: {e}")
            self._record_collection_error("指数舆情", e)
            return [NewsData(symbol=symbol, date=datetime.now().astimezone().date(), headlines=[])]
