"""按目标收盘日为单只沪深 300 股票准备研究资料。"""

from __future__ import annotations

import json
import logging
import os
from calendar import monthrange
from datetime import date, datetime, timedelta
from functools import cached_property
from pathlib import Path
from time import monotonic

from stock_robot.data.processing.financial_snapshot import snapshot_from_reports
from stock_robot.data.providers.deep_research import (
    Company,
    EvidenceScope,
    ResearchData,
    liquidity,
    positive,
)
from stock_robot.data.providers.research_sources import (
    CHINA,
    FILES,
    INDEX,
    SW,
    Sources,
    bao,
    industries,
    prices,
    receipt,
    ticker,
    trade_day,
)
from stock_robot.data.storage.financial_history import Release, normalize
from stock_robot.data.storage.research_store import Store
from stock_robot.data.storage.source_files import json_digest
from stock_robot.domains.radar.provider_request import ProviderRequestError

logger = logging.getLogger(__name__)
START = "2012-01-01"


def _company(code: str, day: str, raw: list[str], quote: list, digest: str) -> Company:
    # 从原始公告重建公司财务快照，再关联观察日的收盘价和估值。
    reports = []
    for text in raw:
        row = json.loads(text)
        reports.append(
            normalize(
                code,
                row["REPORT_DATE"][:10],
                row["NOTICE_DATE"][:10],
                (row.get("UPDATE_DATE") or "")[:10] or None,
                text,
            )
        )
    snap = snapshot_from_reports(
        tuple(reports), code, date.fromisoformat(day), dataset=digest, periods=21
    )
    if not snap.quarters:
        raise ValueError(f"{code} 没有可用的已公告财报")
    close, pe, pb = (positive(v) for v in quote)
    return Company(snap, close, pe, pb)


def _fallback(day: str, members: dict, release: Release) -> tuple[dict, dict]:
    raw = [release.read("sw-industry-source/" + name) for name in FILES]
    groups = industries(raw[0], raw[1], day, members)
    return groups, {
        "release": release.version,
        "files": [receipt(SW + name, value) for name, value in zip(FILES, raw)],
    }


class OutsideIndex(ValueError):
    """只有核实当日成分表后，才可将沪深非成分股转入事实研究。"""


class Batch:
    def __init__(self, store: Store, sources: Sources):
        self.store = store
        self.web = sources
        self.notes: list[str] = []
        self.groups: dict[str, str] = {}
        self.issues: list[str] = []

    @cached_property
    def release(self) -> Release | None:
        catalog = Path(
            os.environ.get(
                "STOCK_ROBOT_CATALOG",
                "../stock-robot-datasets/local/datasets/catalog.json",
            )
        )
        try:
            return Release.open(catalog)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            logger.debug("没有可用的本地批次 %s", exc)
            return None

    def seed(self, symbol: str, day: str) -> dict | None:
        # 从已有发布批次读取可用的行情种子，为之后的增量采集提供起点。
        key = f"daily/{symbol}.json"
        if not self.release or key not in self.release.inputs:
            return None
        try:
            source = json.loads(self.release.read(key))
            fields = ["date", "open", "high", "low", "close", "volume"]
            if symbol != INDEX:
                fields += ["tradestatus", "peTTM", "pbMRQ"]
            if source["fields"] != fields:
                return None
            rows = [
                [r[0], symbol, *r[4:]] for r in source["rows"] if START <= r[0] < day
            ]
            if not rows:
                return None
            end = rows[-1][0]
            return {
                "day": end,
                "data": prices(symbol, rows, START, end),
                "source": {
                    "release": self.release.version,
                    "sha256": self.release.inputs[key],
                },
            }
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            logger.debug("本地行情不可用，将联网获取 %s", exc)
            return None

    def calendar(self, now: datetime) -> str:
        # 按中国市场日期查找已确认交易日，缓存缺失时读取近期日历以确定观测截点。
        today = now.astimezone(CHINA).date()
        day = str(today)
        calendar = self.store.get("calendar", day)
        if calendar is not None:
            return trade_day(calendar, now)
        start = str(today - timedelta(days=32))
        try:
            rows = bao(start, day, [])
            target = trade_day(rows, now)
            if rows.get(day) not in ("0", "1"):
                raise ValueError("当日交易日历未发布")
        except (ValueError, ProviderRequestError, TimeoutError) as exc:
            self.store.fail("calendar", day, str(exc))
            raise
        self.store.save(
            "calendar",
            day,
            rows,
            {"start": start, "end": day, "sha256": json_digest(rows)},
        )
        return target

    def month_end(self, day: str, now: datetime) -> str | None:
        """补查仅证明月末，不可据未来排期选择行情或财报。"""
        d = date.fromisoformat(day)
        end = d.replace(day=monthrange(d.year, d.month)[1])
        if d == end:
            return day
        calendar = self.store.used["calendar"].value or {}
        if now.astimezone(CHINA).date() < end:
            extra = self.store.get("month", day)
            # 必需取数已经完成。仅在可容纳两次 15 秒请求、退避和收尾时补查。
            if extra is None and self.web.deadline - monotonic() > 33:
                try:
                    extra = bao(day, str(end), [])
                    if extra.get(day) != "1" or any(
                        extra.get(str(d + timedelta(days=i))) not in ("0", "1")
                        for i in range(1, (end - d).days + 1)
                    ):
                        raise ValueError("未覆盖完整月末排期")
                    self.store.save(
                        "month",
                        day,
                        extra,
                        {"start": day, "end": str(end), "sha256": json_digest(extra)},
                    )
                except (ValueError, ProviderRequestError, TimeoutError) as exc:
                    logger.info("月末排期未确认 %s", exc)
                    extra = None
            calendar = extra or calendar
        future = [
            calendar.get(str(d + timedelta(days=i)))
            for i in range(1, (end - d).days + 1)
        ]
        if all(status == "0" for status in future):
            return day
        if "1" not in future:
            self.notes.append("月末排期未确认，本月不纳入满期统计。")
        return None

    def invalid_months(self, day: str, benchmark: dict) -> tuple[str, ...]:
        """取数窗口内有更晚的交易日时，不能用指数和个股同时漏报的次末日。"""
        calendar = self.store.used["calendar"].value or {}
        ends = {d[:7]: d for d in sorted(benchmark) if d <= day}
        return tuple(
            sorted(
                {
                    d[:7]
                    for d, status in calendar.items()
                    if status == "1" and d <= day and d > ends.get(d[:7], "")
                }
            )
        )

    def daily(self, symbol: str, day: str) -> dict:
        # 以已保存日线为增量起点，合并目标日之前的新数据。遇到未来缓存时按请求日期取可用部分。
        key = "daily:" + symbol
        old = self.store.prior(key)
        if old and old["day"] == day:
            return self.store.use(old, True)
        if old and old["day"] > day:
            raise ValueError("行情缓存日期晚于目标日，请核对系统时间")
        old = old or self.seed(symbol, day)
        start = old["day"] if old else START
        try:
            rows = []
            cursor = date.fromisoformat(start)
            while cursor <= date.fromisoformat(day):
                end = min(date.fromisoformat(day), cursor + timedelta(days=547))
                # 首次补历史时按完整区间续传。分段不作为当日有效行情发布。
                piece = f"segment:{symbol}:{cursor}"
                part = self.store.get(piece, str(end))
                if part is None:
                    part = bao(str(cursor), str(end), [symbol])[symbol]
                    if part:
                        prices(symbol, part, str(cursor), max(r[0] for r in part))
                        if any(r[0] > str(end) for r in part):
                            raise ValueError("行情超过请求日")
                    if end < date.fromisoformat(day):
                        self.store.save(
                            piece,
                            str(end),
                            part,
                            {"start": str(cursor), "sha256": json_digest(part)},
                        )
                rows.extend(part)
                cursor = end + timedelta(days=1)
            fresh = prices(symbol, rows, start, day)
            if old and start not in fresh:
                raise ValueError("日线增量缺少上一次收盘日")
        except (
            ValueError,
            ProviderRequestError,
            TimeoutError,
            KeyError,
            TypeError,
            IndexError,
        ) as exc:
            self.store.fail(key, day, str(exc))
            if isinstance(exc, TimeoutError):
                raise
            raise ValueError(f"{symbol} 行情未更新（{exc}）") from exc
        data = {**(old["data"] if old else {}), **fresh}
        saved = self.store.save(
            key,
            day,
            data,
            {
                "start": start,
                "end": day,
                "sha256": json_digest(rows),
                "adjustflag": "3",
                "base": old["source"].get("base", old["source"]) if old else None,
            },
        )

        self.store.finish_segments(symbol)
        return saved

    def _fetch(self, job: tuple[str, str, str]):
        # 执行单个资料请求任务，将资料类型、代码与目标日期带回结果，便于并发汇总。
        kind, code, day = job
        try:
            return job, self.web.download(kind, code, day), ""
        except (
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            OSError,
            OverflowError,
        ) as exc:
            logger.debug("获取失败 %s %s", kind, code, exc_info=True)
            return (
                job,
                None,
                str(exc)
                if isinstance(exc, (ValueError, ConnectionError))
                else type(exc).__name__,
            )

    def http(self, day: str, kind: str, codes: list[str]) -> dict:
        result = {}
        jobs = []
        for code in codes:
            cached = self.store.get(kind + ":" + code, day)
            if cached is None:
                jobs.append((kind, code, day))
            else:
                result[code] = cached
        for (_, code, _), pair, reason in self.web.runtime.map_completed(
            self._fetch, jobs, deadline=self.web.deadline
        ):
            key = kind + ":" + code
            if pair is None:
                self.store.fail(key, day, f"{code} {reason}".strip())
            else:
                data, source = pair
                result[code] = self.store.save(key, day, data, source)
        return result

    def error(self, kind: str, code: str) -> str:
        return self.store.used[kind + ":" + code].errors[0]

    def industry(self, day: str, members: dict) -> str:
        # 以当日成员范围读取行业分类，注明备源与更新时间，并保存同业分组供本轮研究使用。
        self.web.members = members
        value = self.http(day, "industry", [""]).get("")
        if not value:
            reason = self.error("industry", "")
            old = self.store.prior("industry:")
            if (
                old
                and old["day"] <= day
                and 0
                <= (
                    date.fromisoformat(day) - date.fromisoformat(old["data"]["updated"])
                ).days
                <= 30
                and members.keys() == old["data"]["groups"].keys()
            ):
                value = self.store.use(old, True)
                self.notes.append(f"{reason}，沿用已核验的申万行业表。")
                value = {**value, "fallback": ""}
            else:
                try:
                    if not self.release:
                        raise ValueError("没有通过校验的本地批次")
                    value, source = _fallback(day, members, self.release)
                except (OSError, KeyError, TypeError, ValueError, IndexError) as exc:
                    self.issues.append(
                        f"{reason}，本地申万原表也不可用（{exc}）。同行判断暂停。"
                    )
                    return ""
                value["fallback"] = reason
                self.store.save("industry:", day, value, source)
                self.store.fail("industry-online:", day, reason)
        if value.get("fallback"):
            why = (
                "证书校验失败"
                if "证书校验失败" in value["fallback"]
                else value["fallback"]
            )
            self.notes.append(f"申万在线更新失败（{why}），使用本地已核验的申万原表。")
        self.notes.append(f"申万一级行业表更新至 {value['updated']}。")
        self.groups = value["groups"]
        return value["updated"]

    def peer_prices(self, day: str, codes: list[str]) -> dict:
        # 优先复用已取得的同行价格，再将仍缺行情的标的分批查询。
        values = {}
        missing = []
        for code in codes:
            entry = self.store.get("peer:" + code, day)
            if entry is None:
                missing.append(code)
            else:
                values[code] = entry[day]
        for i in range(0, len(missing), 10):
            batch = missing[i : i + 10]
            try:
                rows = bao(day, day, [ticker(c) for c in batch])
            except ProviderRequestError as exc:
                for c in batch:
                    self.store.fail("peer:" + c, day, str(exc))
                continue
            for code in batch:
                symbol = ticker(code)
                try:
                    entry = prices(symbol, rows[symbol], day, day)
                except (ValueError, TypeError, KeyError) as exc:
                    self.store.fail("peer:" + code, day, str(exc))
                    continue
                values[code] = self.store.save(
                    "peer:" + code,
                    day,
                    entry,
                    {
                        "symbol": symbol,
                        "sha256": json_digest(rows[symbol]),
                        "adjustflag": "3",
                    },
                )[day]
        return values

    def read(self, code: str, now: datetime) -> ResearchData:
        # 先对齐交易日和成分名单，再采集标的、基准和行业证据。基准日期用于检查标的行情是否有缺口。
        day = self.calendar(now)
        members = self.http(day, "members", [""]).get("")
        if not members:
            raise ValueError(self.error("members", ""))
        if code not in members:
            raise OutsideIndex(f"{code} 不在 {day} 沪深 300 成分表中")
        quotes = self.daily(ticker(code), day)
        if not quotes[day]:
            raise ValueError(f"{code} 在 {day} 停牌或无成交，未生成最新买入判断")
        benchmark = self.daily(INDEX, day)
        missing = {d for d in benchmark if d >= min(quotes) and d not in quotes}
        if missing:
            self.issues.append(
                f"个股日线缺少 {len(missing)} 个基准交易日，历史回报仅使用完整窗口。"
            )
        if quotes.keys() - benchmark.keys():
            raise ValueError("指数未覆盖个股交易日期，无法对齐")
        target = self.http(day, "finance", [code]).get(code)
        if not target:
            raise ValueError(self.error("finance", code))
        actions = self.http(day, "dividend", [code]).get(code)
        if actions is None:
            self.issues.append(
                "分红送转获取失败（"
                + self.error("dividend", code)
                + "），分红及含息测算暂停。"
            )
        group = "未分类"
        candidates = []
        if self.industry(day, members):
            group = self.groups[code]
            candidates = sorted(
                c for c in members if c != code and self.groups[c] == group
            )
        prices_by_code = self.peer_prices(day, candidates)
        active = [c for c in candidates if prices_by_code.get(c)]
        financials = self.http(day, "finance", active)
        confirmed = self.month_end(day, now)
        digest = json_digest(self.store.hashes)
        stock = _company(code, day, target, quotes[day], digest)
        peers = []
        exclusions = []
        different = 0
        failed = []
        for c in candidates:
            if c not in prices_by_code:
                failed.append(c + "（行情）")
            elif prices_by_code[c] is None:
                exclusions.append(c + "（停牌或无成交）")
            elif c not in financials:
                failed.append(c + "（财报）")
            else:
                company = _company(c, day, financials[c], prices_by_code[c], digest)
                if (
                    stock.snapshot.quarters[0].period
                    != company.snapshot.quarters[0].period
                ):
                    different += 1
                    exclusions.append(c + "（报告期不同）")
                else:
                    peers.append(company)
        if group != "未分类":
            self.notes.insert(
                0,
                f"同行共 {len(candidates)} 家，同报告期且有成交 {len(peers)} 家，停牌或无成交 {len(prices_by_code) - len(active)} 家，报告期不同 {different} 家，取数失败 {len(failed)} 家。",
            )
        if failed:
            self.issues.append(
                "同行资料未取全，暂停同行排名与估价。未取到" + "、".join(failed) + "。"
            )
            exclusions.extend(p.snapshot.symbol + "（同行组不完整）" for p in peers)
            peers = []
        return ResearchData(
            stock,
            members[code],
            group,
            True,
            peers,
            {d: float(v[0]) for d, v in benchmark.items()},
            {
                d: (positive(v[0]), positive(v[1]), positive(v[2]))
                for d, v in quotes.items()
                if v
            },
            {d: (v[0], v[1]) for d, v in actions.items()}
            if actions is not None
            else None,
            "latest-v1",
            tuple(self.notes),
            tuple(self.issues),
            self.store.provenance(),
            scope=EvidenceScope(
                stock.identity,
                stock.snapshot.as_of,
                group,
                self.store.hashes["members:"],
            ),
            confirmed_end=confirmed,
            invalid_months=self.invalid_months(day, benchmark),
            suspended=tuple(sorted(d for d, v in quotes.items() if not v)),
            exclusions=tuple(sorted(exclusions + failed)),
            liquidity=liquidity(stock.snapshot, target),
        )
