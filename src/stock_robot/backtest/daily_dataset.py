"""已验收逐日 SQLite 的只读入口，以及调出后持股的同口径评分。"""
import bisect
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import pandas as pd

from stock_robot.analysis.config_loader import ConfigLoader
from stock_robot.analysis.financial import FinancialAnalyzer
from stock_robot.analysis.stock_model import load_stock_scoring_config
from stock_robot.analysis.technical import TechnicalAnalyzer
from stock_robot.analysis.valuation import ValuationAnalyzer
from stock_robot.data.processing.dividend_yield import (
    A_TTM_BASIS,
    a_share_dividend_yield_from_records,
)
from stock_robot.data.processing.enrichers.valuation_enricher import ValuationEnricher
from stock_robot.data.providers.a_financial_sources import _model
from stock_robot.data.schemas import (
    AnalysisContext,
    DimensionSufficiency,
    PriceData,
    SufficiencyLevel,
    ValuationData,
)
from stock_robot.report.scoring import assess_report_signal
from stock_robot.report.signal import SignalConfig


def read_json(path: Path) -> Any:
    return json.loads(path.read_bytes())


def number(value: Any) -> float | None:
    return float(value) if value not in (None, "") else None


def read_bars(root: Path, code: str) -> dict[str, dict]:
    market = "sh" if code.startswith("6") else "sz"
    data = read_json(root / "daily" / f"{market}.{code}.json")
    return {r[0]: dict(zip(data["fields"], r, strict=True)) for r in data["rows"]}


def stock_return_labels(frame: pd.DataFrame, root: Path) -> pd.DataFrame:
    """从同批不复权行情计算个股有符号价格收益，保留既有标签窗口。"""
    data = frame.drop(columns=[f"excess_{h}" for h in (20, 40, 60)], errors="ignore").copy()
    for code, group in data.groupby("code"):
        quotes = read_bars(root, str(code))
        opening = group["next_open"]
        if not (opening > 0).all():
            raise ValueError(f"{code} 入样记录缺少有效次日开盘价")
        for h in (20, 40, 60):
            closes = {d: number(quotes[d]["close"]) for d in group[f"end_{h}"].unique()
                      if d in quotes and quotes[d].get("tradestatus") == "1"}
            end_price = group[f"end_{h}"].map(closes.get)
            if not (end_price > 0).all():
                raise ValueError(f"{code} 缺少有效的 {h} 日终点收盘价")
            data.loc[group.index, f"return_{h}"] = end_price / opening - 1
    return data


def load_samples(database: Path, *, end: str) -> pd.DataFrame:
    """回放包含不入训练的行；本入口不读收益标签，避免误用未来筛选。"""
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return pd.read_sql_query("""
            SELECT s.code,s.day,s.can_open_position,s.pb_mrq,
                   v.financial,v.technical,v.valuation,v.final,v.signal,v.fingerprint,
                   t.has_unknown_update,t.latest_update
            FROM daily_samples s LEFT JOIN verified_daily_scores v USING(code,day)
            LEFT JOIN interface_financial_days f USING(code,day)
            LEFT JOIN financial_snapshot_timing t ON t.snapshot_id=f.snapshot_id
            WHERE s.day<=? ORDER BY s.code,s.day
        """, db, params=[end])


RESEARCH_HORIZONS = (20, 40, 60)


def load_model_samples(
    database: Path, *, start: str | None = None, stop: str | None = None,
    horizons: tuple[int, ...] = RESEARCH_HORIZONS, labels_before: str | None = None,
) -> pd.DataFrame:
    """按观察日期和所需收益期限读取样本，直接应用数据质量要求。"""
    if not horizons or any(type(horizon) is not int or horizon <= 0 for horizon in horizons):
        raise ValueError("收益期限须为正整数")
    for day in (start, stop, labels_before):
        if day is not None and date.fromisoformat(day).isoformat() != day:
            raise ValueError(f"日期须为 YYYY-MM-DD：{day}")
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(daily_model_eligibility)")}
        conditions = ["m.can_open_position", "m.signal_close IS NOT NULL", "m.next_open IS NOT NULL",
                      "NOT m.missing_scores", "m.final IS NOT NULL", "m.signal IS NOT NULL",
                      "m.dividend_yield IS NOT NULL"]
        params: list[str] = []
        for horizon in horizons:
            label = next((f"{basis}_{horizon}" for basis in ("return", "excess")
                          if f"{basis}_{horizon}" in columns), None)
            if label is None or f"end_{horizon}" not in columns:
                raise ValueError(f"数据库缺少 {horizon} 日收益期限")
            conditions.extend((f"m.{label} IS NOT NULL", f"m.end_{horizon} > m.day"))
            if labels_before is not None:
                conditions.append(f"m.end_{horizon} < ?")
                params.append(labels_before)
        if start is not None:
            conditions.append("m.day >= ?")
            params.append(start)
        if stop is not None:
            conditions.append("m.day < ?")
            params.append(stop)
        # 旧快照的状态可能已按原分界日筛选，直接按财报时间戳判断历史版本。
        data = pd.read_sql_query(f"""
            SELECT m.*, CASE WHEN t.snapshot_id IS NULL OR t.has_unknown_update
                               OR t.latest_update IS NULL OR t.latest_update >= m.day
                             THEN 'financial_version_unavailable'
                             ELSE 'eligible' END AS point_in_time_status
            FROM daily_model_eligibility m
            LEFT JOIN interface_financial_days f USING(code,day)
            LEFT JOIN financial_snapshot_timing t ON t.snapshot_id=f.snapshot_id
            WHERE {" AND ".join(conditions)}
            ORDER BY m.day,m.code
        """, db, params=params)
    return data.drop(columns=["split"], errors="ignore")


def load_training(
    database: Path, *, boundary: str, horizons: tuple[int, ...] = RESEARCH_HORIZONS,
) -> tuple[pd.DataFrame, int]:
    """训练样本的所有指定标签须在留出起点之前结束。"""
    data = load_model_samples(database, stop=boundary, horizons=horizons)
    valid = cast(pd.DataFrame, data[[f"end_{horizon}" for horizon in horizons]]).notna().all(axis=1)
    for horizon in horizons:
        valid &= data[f"end_{horizon}"] < boundary
    return data.loc[valid].reset_index(drop=True), int((~valid).sum())


class HistoricalScorer:
    """仅在需要评估调出后的持股时重算，继续调用原报告分析器。"""

    def __init__(self, root: Path, code: str):
        # 从同一研究数据根目录加载标的行情、财报和行业版本，供后续按观察日截取可见证据。
        self.root, self.code = root, code
        self.quotes = read_bars(root, code)
        self.observed = sorted(self.quotes)
        self.dates = [d for d in self.observed if self.quotes[d].get("tradestatus") == "1"
                      and number(self.quotes[d].get("open")) and number(self.quotes[d].get("close"))]
        self.prices = [PriceData(symbol=code, trade_date=date.fromisoformat(d), **{
            k: self.quotes[d][k] for k in ("open", "high", "low", "close")},
            volume=int(float(self.quotes[d]["volume"]))) for d in self.dates]
        self.reports = {r["REPORT_DATE"][:10]: r for r in read_json(
            root / "eastmoney-financial-snapshots" / f"{code}.json") if r.get("REPORT_DATE")}
        self.versions = sorted(read_json(root / "sw-industry-coverage.json")["history"].get(code, []))
        self.mapping = read_json(root / "template-evidence.json")
        self.supplements = read_json(root / "eastmoney-announced-annual-roe.json").get(code, {})
        self.dividends = read_json(root / "dividends-by-issuer" / f"{code}.json")
        # 与 v4 构建一致：排除已核实的上市前现金分配。
        for proof in read_json(root / "verified-prelisting-dividends.json"):
            if proof["code"] == code:
                self.dividends = [r for r in self.dividends if not (
                    str(r.get("报告期", ""))[:10] == proof["period"]
                    and str(r.get("最新公告日期", ""))[:10] == proof["announced"]
                    and r.get("现金分红-现金分红比例") == proof["cash_per_ten_shares"]
                    and r.get("现金分红-现金分红比例描述") == proof["description"]
                    and not r.get("除权除息日"))]
        market_code = f"{'sh' if code.startswith('6') else 'sz'}.{code}"
        listing = next((r for r in read_json(root / "baostock-listing.json") if r["code"] == market_code), {})
        self.listed = listing.get("ipoDate") or None
        self.delisted = listing.get("outDate") or None
        self.loader = ConfigLoader()
        self.financial_cache: dict[tuple, tuple[dict, Any]] = {}

    def financial(self, day: str) -> tuple[dict, Any] | None:
        # 只使用回测当天之前可获得的财报和行业版本，避免把事后公告追溯到历史交易日。
        periods = sorted((p for p, r in self.reports.items()
                          if p < str(r.get("NOTICE_DATE") or "")[:10] < day), reverse=True)
        annual = next((p for p in periods if p.endswith("12-31")), None)
        if not periods or not annual:
            return None
        period = periods[0]
        prior = f"{int(period[:4])-1}{period[4:]}"
        relevant = [period, prior] if prior in self.reports else [period]
        required = set(relevant) | {annual}
        if any(not str(self.reports[p].get("NOTICE_DATE") or "")[:10] < day
               or self.reports[p].get("CURRENCY") != "CNY" for p in required):
            return None
        index = bisect.bisect_right([v[0] for v in self.versions], day) - 1
        industry_code, industry = self.versions[index][2:] if index >= 0 else (None, None)
        if industry is None:
            industry = {"210101": "石油石化", "210201": "煤炭", "210202": "煤炭", "210401": "石油石化"}.get(industry_code or "")
            if self.code == self.mapping.get("code") and industry_code == self.mapping.get("historic_industry_code"):
                industry = self.mapping["scoring_template"]
        if industry is None:
            return None
        key = (period, annual, tuple(relevant), industry)
        if key in self.financial_cache:
            return self.financial_cache[key]
        financial_rows = []
        for p in relevant:
            r = self.reports[p]
            financial_rows.append(_model(
                self.code, date.fromisoformat(p), "东方财富财报",
                **{name: number(r.get(field)) for name, field in {
                    "revenue": "TOTALOPERATEREVE", "net_profit": "PARENTNETPROFIT", "deducted": "KCFJCXSYJLR",
                    "assets": "TOTAL_ASSETS_PK", "equity": "TOTAL_EQUITY_PK", "ocf": "NETCASH_OPERATE_PK",
                    "ocfps": "MGJYXJJE", "eps": "EPSJB", "roe": "ROEJQ", "gross": "XSMLL",
                }.items()}).model_copy(update={"financial_source": "东方财富财报"}))
        roe = number(self.reports[annual].get("ROEJQ"))
        supplement = self.supplements.get(annual)
        if roe is None and supplement and supplement["notice"] == self.reports[annual]["NOTICE_DATE"][:10]:
            roe = supplement["roe_percent"]
        fact = {"value": roe / 100 if roe is not None else None,
                "period_start": annual[:4] + "-01-01", "period_end": annual,
                "source": supplement["source"] if supplement and roe is not None else "东方财富财报",
                "basis": "接口披露的完整年度加权 ROE"}
        if self.code == "600074" and annual == "2017-12-31" and roe is None:
            fact.update(status="not_applicable", source="https://money.finance.sina.com.cn/corp/view/vCB_AllBulletinDetail.php?id=4398407&stockid=600074",
                        basis="年报明确披露年度加权 ROE 不适用")
        ctx = AnalysisContext(symbol=self.code, name=self.code, sw_industry=industry,
                              financial_data=financial_rows, financial_scoring_facts={"annual_roe": fact})
        ctx.sufficiency.financial = DimensionSufficiency(level=SufficiencyLevel.PARTIAL)
        result = FinancialAnalyzer().analyze(ctx, load_stock_scoring_config(ctx, self.loader))
        evidence = {"industry": industry, "financial_data": financial_rows, "annual_roe": fact,
                    "period": period, "strict": all(
                        bool(self.reports[p].get("UPDATE_DATE")) and self.reports[p]["UPDATE_DATE"][:10] < day
                        for p in required), "required": required}
        self.financial_cache[key] = (evidence, result)
        return evidence, result

    def score(self, day: str) -> dict:
        # 在指定交易日拼接当时可见的财务、行情和股息证据，再构造当日评分输入。
        pack = self.financial(day)
        if pack is None:
            return {"signal": None, "reason": "调出后财务或历史行业不可用", "strict": False}
        item, financial_result = pack
        cutoff = date.fromisoformat(day)
        begin = (cutoff - timedelta(days=365)).isoformat()
        left, right = bisect.bisect_left(self.dates, begin), bisect.bisect_right(self.dates, day)
        current = self.quotes[day] if right > left and self.dates[right-1] == day else {}
        history = self.prices[left:right]
        selected = {d: self.quotes[d] for d in self.dates[left:right]}
        close = number(current.get("close"))
        dy = a_share_dividend_yield_from_records(self.dividends, as_of=cutoff, close=close).value if close else None
        observed = []
        if (self.listed and current and number(current.get("peTTM")) and number(current.get("pbMRQ"))
                and any(sum((number(r.get(k)) or 0) > 0 for r in selected.values()) < 120 for k in ("peTTM", "pbMRQ"))):
            observed = self.observed[bisect.bisect_left(self.observed, max(self.listed, begin)):
                                     bisect.bisect_right(self.observed, day)]
        valuation = ValuationData(
            symbol=self.code, date=cutoff, listing_date=date.fromisoformat(self.listed) if self.listed else None, observed_valuation_dates=[date.fromisoformat(d) for d in observed],
            pe_ttm=number(current.get("peTTM")), pb=number(current.get("pbMRQ")),
            pe_as_of=cutoff, pb_as_of=cutoff, history_source="BaoStock 日频估值",
            pe_history={date.fromisoformat(d): float(r["peTTM"]) for d, r in selected.items() if number(r.get("peTTM"))},
            pb_history={date.fromisoformat(d): float(r["pbMRQ"]) for d, r in selected.items() if number(r.get("pbMRQ"))},
            dividend_yield=dy, dividend_yield_as_of=cutoff if dy is not None else None,
            dividend_yield_basis=A_TTM_BASIS, dividend_yield_source="东财分红送配／BaoStock 不复权日线")
        ctx = AnalysisContext(symbol=self.code, name=self.code, sw_industry=item["industry"],
                              collected_at=datetime.combine(cutoff, datetime.min.time(), tzinfo=ZoneInfo("Asia/Shanghai")),
                              price_data=history, valuation_data=valuation, financial_data=item["financial_data"],
                              financial_scoring_facts={"annual_roe": item["annual_roe"]})
        facts = {}
        for metric, field, value in (("pe_ttm", "PARENTNETPROFIT", valuation.pe_ttm),
                                      ("pb", "TOTAL_EQUITY_PK", valuation.pb)):
            if value is None or value >= 0:
                continue
            period = item["period"]
            periods = [period]
            if metric == "pe_ttm" and not period.endswith("12-31"):
                year = str(int(period[:4]) - 1)
                periods += [year + "-12-31", year + period[4:]]
            records = [self.reports.get(p, {}) for p in periods]
            if all(r.get("CURRENCY") == "CNY" and p < str(r.get("NOTICE_DATE") or "")[:10] < day
                   and r.get(field) is not None for p, r in zip(periods, records, strict=True)):
                values = [float(r[field]) for r in records]
                amount = values[0] if len(values) == 1 else values[0] + values[1] - values[2]
                if amount < 0:
                    facts[metric] = {"value": amount, "as_of": day,
                                     "available_on": max(r["NOTICE_DATE"][:10] for r in records),
                                     "source": "东财结构化记录"}
        if facts:
            ctx.financial_scoring_facts["negative_valuation"] = facts
        ctx.sufficiency.financial = DimensionSufficiency(level=SufficiencyLevel.PARTIAL)
        ctx.sufficiency.price = DimensionSufficiency(
            level=SufficiencyLevel.SUFFICIENT if len(history) >= 60 and current else SufficiencyLevel.PARTIAL, sample_count=len(history))
        ValuationEnricher._enrich_measured(ctx, "a-shares")
        config = load_stock_scoring_config(ctx, self.loader)
        results = [financial_result, TechnicalAnalyzer().analyze(ctx, config), ValuationAnalyzer().analyze(ctx, config)]
        summary, quality, signal = assess_report_signal(ctx, results, SignalConfig())
        strict = all(bool(self.reports[p].get("UPDATE_DATE")) and self.reports[p]["UPDATE_DATE"][:10] < day
                     for p in item["required"])
        return {"financial": results[0].score, "technical": results[1].score, "valuation": results[2].score,
                "final": summary.final_score, "signal": signal["level"] if signal else None,
                "reason": quality.get("signal_unavailable_reason"), "pb_mrq": valuation.pb, "strict": strict}
