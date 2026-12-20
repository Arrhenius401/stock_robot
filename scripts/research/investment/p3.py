"""研究 P3 草稿，提供三市场事实样本的离线复核函数。"""

import json
import re
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Any

import numpy as np
from effects import OUT

from stock_robot.analysis.deep_holding import segment, windows
from stock_robot.analysis.deep_replay import business_replay, valuation_replay
from stock_robot.data.providers.deep_facts import Facts
from stock_robot.data.providers.deep_holding import (
    MARKETS,
    _daily,
    _events,
    _reconcile,
    month,
    ticker,
)
from stock_robot.report.deep_facts import build_facts

PROBE = Path("tmp/deep-facts-probe")
DEST = OUT / "p3"
INPUTS_FILE = Path(__file__).with_name("p3_inputs.json")
CATALOG = Path("../stock-robot-datasets/local/datasets/catalog.json")
RELEASES = {
    "hs300": "5b68a17a1bea0e4fd76bdc2c771daa0aa7736d6607a445b7bb7a52bfc367f819",
    "h30269": "e0c0914674a0c11f720a9ead26d2c281f9e52764be1a3a6d053400b157ba2adb",
}
TERMS = (6, 12, 24, 48)


def frozen(path: Path) -> bytes:
    """快照和原始行情副本各有固定凭据，供不同机器重跑。"""
    # 只有读取原件时才需要清单，缺失时停止复核。
    inputs = json.loads(INPUTS_FILE.read_bytes())
    raw = path.read_bytes()
    assert sha256(raw).hexdigest() == inputs[path.as_posix()], path
    return raw


def raw_chart(code: str) -> tuple[Any, str]:
    raw = frozen(PROBE / "holding" / (code + ".json"))
    chart = json.loads(raw)["chart"]
    assert not chart["error"] and len(chart["result"]) == 1
    return chart["result"][0], sha256(raw).hexdigest()


def report_check(fact: Facts) -> tuple[bool, list[dict[str, Any]]]:
    """四列主表逐项核对，并保留当前报告确实回答的内容。"""
    prefix = f"{fact.security.market}-{fact.security.symbol}-"
    (saved,) = Path("reports/stock/replay").glob(prefix + "*.md")
    archived = frozen(saved).decode()
    text = build_facts(fact)
    items = []
    for line in text.splitlines():
        if re.match(r"^\| \d{2} \|", line):
            cols = [v.strip() for v in line.strip().strip("|").split("|")]
            assert len(cols) == 4 and cols[2] and cols[3], (prefix, line)
            items.append(dict(zip(("number", "item", "result", "basis"), cols, strict=True)))
    assert [int(r["number"]) for r in items] == list(range(1, 50)), prefix
    assert sum(line.startswith("## ") for line in text.splitlines()) == 8
    return archived.replace("\r\n", "\n") == text, items


def daily_path(start: date, end: date, series: Any, benchmark: Any, cash: Any, conflicts: Any) -> dict[str, Any]:
    """仅用当地交易日，剔除事件失配和缺价；日线回撤不含日内波动。"""
    days = [d for d in benchmark if start <= d <= end]
    assert days and days[0] == start and days[-1] == end
    if any(d in conflicts for d in days if start < d):
        return {"daily_status": "公司行动失配"}
    if any(d not in series or series[d][0] <= 0 for d in days):
        return {"daily_status": "缺日价"}
    if not series[start][2] or not series[end][2]:
        return {"daily_status": "端点成交需补证"}
    if benchmark[start][0] <= 0 or benchmark[end][0] <= 0:
        return {"daily_status": "缺基准价"}
    price = series[start][0]
    proceeds = 0.0
    peak = price
    drawdown = 0.0
    for d in days[1:]:
        proceeds += cash.get(d, 0)
        wealth = series[d][0] + proceeds
        peak = max(peak, wealth)
        drawdown = max(drawdown, 1 - wealth / peak)
    return {
        "daily_status": "可核",
        "daily_stock_price": 100 * (series[end][0] / price - 1),
        "daily_cash": 100 * proceeds / price,
        "daily_drawdown": 100 * drawdown,
        "zero_volume": sum(not series[d][2] for d in days[1:-1]),
    }


def study_facts(f: Facts) -> tuple[list[dict], dict[str, Any]]:
    sec = f.security
    h = f.holding
    record: dict[str, Any] = {"market":sec.market,"code":sec.symbol,"venue":sec.venue,
              "class":sec.share_class,"counter":sec.counter,"issuer":f.issuer,"date":f.observation,
              "quote":f.day is not None and f.close is not None,"peers":len(f.peers.members) if f.peers else 0,
              "peer_class":f.peers.classification if f.peers else "",
              "periods":len(f.periods),"source_gaps":" / ".join(f.gaps),
              "capex":f.distribution is not None and f.distribution.capex is not None}
    if f.periods:
        p=f.periods[0]
        record.update(currency=p.currency,period=p.end,start=p.start,kind=p.kind,basis=p.basis,
                      fiscal=p.fiscal,reference=p.reference,first_filed=p.filed,
                      cashflow=p.cash is not None,adjusted=p.adjusted is not None,
                      profit=p.profit is not None,revenue=p.revenue is not None)
    if f.releases:
        record.update(releases=len(f.releases.periods),excluded=len(f.releases.excluded))
    # 同一证券保留与产品相同的 48 个起点，每个期限保留尚未到期及其他缺口。
    last=month(f.observation)-1
    minima = range(last-71,last-23)
    rows=[]
    if h is None:
        for start in minima:
            for term in TERMS:
                rows.append({"market":sec.market,"code":sec.symbol,"month":start,"term":term,
                             "status":"未到期" if start+term>last else "缺持有期资料"})
        return rows,record
    assert (h.market,h.symbol,h.day)==(sec.market,sec.symbol,f.day)
    index_code=MARKETS[sec.market][0]
    stock_stock,stock_digest=raw_chart(ticker(sec))
    index_chart,index_digest=raw_chart(index_code)
    benchmark=_daily(index_chart,index_code,sec.market,h.day,True)
    stock=_daily(stock_stock,ticker(sec),sec.market,h.day,False)
    assert np.isclose(stock[h.day][0],h.close,rtol=.0001)
    cash,splits=_events(stock_stock,sec.market,h.day)
    conflicts=_reconcile(stock,cash,splits)
    assert splits==set(h.splits) and conflicts==set(h.conflicts)
    record.update(quote_currency=MARKETS[sec.market][2],benchmark=index_code,months=len(h.months),
                  splits=len(splits),conflicts=len(conflicts),
                  stock_receipt=stock_digest==h.receipts.get(ticker(sec)),
                  index_receipt=index_digest==h.receipts.get(index_code))
    old=windows(h)
    valuation,valuation_gap=valuation_replay(f,old[24])
    business,business_gap=business_replay(f,h,old[24])
    record.update(valuation_match=sum(v.match is True for v in valuation),
                  business_match=sum(v.match is True for v in business),
                  valuation_gap=valuation_gap,business_gap=business_gap)
    for start in minima:
        for term in TERMS:
            row={"market":sec.market,"code":sec.symbol,"month":start,"term":term}
            w=segment(h,start,term) if start+term<=last else None
            months=[h.months.get(i) for i in range(start,start+term+1)]
            if start+term>last:
                status="未到期"
            elif any(v is None for v in months):
                status="未上市或缺月"
            elif any(v.close is None for v in months if v):
                status="缺月末成交"
            elif any(v.cash is None for v in months[1:] if v):
                status="缺派息证据"
            else:
                status="可核"
            assert (w is not None)==(status=="可核")
            row["status"]=status
            if w:
                d0,d1=date.fromisoformat(w.start),date.fromisoformat(w.end)
                p0,p1=benchmark[d0][0],benchmark[d1][0]
                first, final = months[0], months[-1]
                assert first is not None and final is not None
                assert np.isclose(p0, first.index, rtol=.0001) and np.isclose(p1, final.index, rtol=.0001)
                # 持有窗口的 income 表示现金股息收益，复核结果仍用 dividend 列。
                row.update(start=d0,end=d1,price=w.price,dividend=w.income,
                           month_drawdown=w.drawdown,benchmark=100*(p1/p0-1),
                           price_vs_index=w.price-100*(p1/p0-1))
                row.update(daily_path(d0,d1,stock,benchmark,cash,conflicts))
                if row["daily_status"]=="可核":
                    assert np.isclose(row["daily_stock_price"],w.price,atol=.02)
                    assert np.isclose(row["daily_cash"],w.income,atol=.02)
                    # 同一口径下增加日线一般只会扩大回撤。若补充月末来源有差异则保留差值。
                    row["drawdown_extra"]=row["daily_drawdown"]-w.drawdown
                for basis in (0,25,50):
                    fee=basis/10000
                    row[f"net_{basis}"]=100*((1+w.price/100)*(1-fee)+w.income/100)/(1+fee)-100
            rows.append(row)
    assert sum(r["term"]==24 and r["status"]=="可核" for r in rows)==len(old[24])
    return rows,record
