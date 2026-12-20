"""单次研究的取数记录与按证券更新的本地缓存，失败记录不替换可用结果。"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime
from typing import Any

from stock_robot.data.collection_state import ValueResult, make_record
from stock_robot.data.providers.research_sources import CHINA
from stock_robot.data.storage.source_files import json_digest

logger = logging.getLogger(__name__)
VERSION = 1
LABELS = {
    "segment": "BaoStock 历史分段",
    "industry-online": "申万在线行业表",
    "month": "BaoStock 月末日历",
    "calendar": "BaoStock 交易日历",
    "members": "中证成分股",
    "industry": "申万一级行业",
    "daily": "BaoStock 日线",
    "peer": "BaoStock 同行行情",
    "finance": "东方财富财报",
    "dividend": "东方财富分红送转",
}


class Store:
    def __init__(self, con: sqlite3.Connection):
        self.con = con
        self.used: dict[str, ValueResult[Any]] = {}
        self.hashes: dict[str, str] = {}
        con.executescript("""
        CREATE TABLE IF NOT EXISTS inputs (key TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS attempts (key TEXT PRIMARY KEY, attempted TEXT, day TEXT, error TEXT);
        CREATE TABLE IF NOT EXISTS reports (code TEXT PRIMARY KEY, day TEXT, markdown TEXT, digest TEXT);
        """)

    def prior(self, key: str) -> dict | None:
        row = self.con.execute(
            "SELECT payload,digest FROM inputs WHERE key=?", (key,)
        ).fetchone()
        if row:
            try:
                entry = json.loads(row[0])
                if (
                    json_digest(entry) == row[1]
                    and entry["key"] == key
                    and entry["parser"] == VERSION
                ):
                    return entry
            except (TypeError, ValueError, KeyError):
                logger.warning("缓存内容不可读 %s", key)
            logger.warning("缓存校验未通过，将重新采集 %s", key)
        return None

    def use(self, entry: dict, cached: bool):
        key = entry["key"]
        self.hashes[key] = json_digest([key, entry["day"], entry["data"]])
        self.used[key] = ValueResult(
            entry["data"],
            make_record(
                LABELS[key.split(":")[0]],
                "complete",
                collected_at=datetime.fromisoformat(entry["fetched"]),
                cache_status="cache" if cached else "live",
            ),
        )
        return entry["data"]

    def get(self, key: str, day: str):
        old = self.prior(key)
        if old and old["day"] == day:
            return self.use(old, True)
        return None

    def save(self, key: str, day: str, data: Any, source: dict):
        # 将采集日期、数据与来源信息组成同一条记录并事务化保存，返回本轮可用的版本。
        stamp = datetime.now(CHINA).isoformat()
        entry = {
            "key": key,
            "day": day,
            "data": data,
            "parser": VERSION,
            "fetched": stamp,
            "source": source,
            "count": len(data),
        }
        with self.con:
            self.con.execute(
                "INSERT OR REPLACE INTO inputs VALUES(?,?,?)",
                (
                    key,
                    json.dumps(entry, ensure_ascii=False, allow_nan=False),
                    json_digest(entry),
                ),
            )
            self.con.execute(
                "INSERT OR REPLACE INTO attempts VALUES(?,?,?,?)", (key, stamp, day, "")
            )
        return self.use(entry, False)

    def fail(self, key: str, day: str, error: str):
        stamp = datetime.now(CHINA)
        with self.con:
            self.con.execute(
                "INSERT OR REPLACE INTO attempts VALUES(?,?,?,?)",
                (key, stamp.isoformat(), day, error),
            )
        self.used[key] = ValueResult(
            None,
            make_record(
                LABELS[key.split(":")[0]],
                "failed",
                collected_at=stamp,
                error_message=error,
            ),
            [error],
        )

    def finish_segments(self, symbol: str):
        # 完整日线已提交，回收本次证券不再需要的临时分段。
        with self.con:
            for table in ("inputs", "attempts"):
                self.con.execute(
                    f"DELETE FROM {table} WHERE key LIKE ?", (f"segment:{symbol}:%",)
                )
        for key in list(self.used):
            if key.startswith(f"segment:{symbol}:"):
                self.used.pop(key)
                self.hashes.pop(key, None)

    def previous(self, code: str) -> str:
        row = self.con.execute(
            "SELECT day,markdown,digest FROM reports WHERE code=?", (code,)
        ).fetchone()
        return row[0] if row and json_digest([code, *row[:2]]) == row[2] else ""

    def publish(self, code: str, day: str, markdown: str):
        with self.con:
            self.con.execute(
                "INSERT OR REPLACE INTO reports VALUES(?,?,?,?)",
                (code, day, markdown, json_digest([code, day, markdown])),
            )

    def provenance(self) -> tuple[str, ...]:
        groups: dict[str, list] = {}
        for result in self.used.values():
            rec = result.record
            if result.value is not None:
                groups.setdefault(rec.source, []).append(rec)
        lines = []
        for label, records in sorted(groups.items()):
            times = sorted(
                r.collected_at.astimezone(CHINA).strftime("%Y-%m-%d %H:%M")
                for r in records
            )
            when = times[0] if times[0] == times[-1] else f"{times[0]} 至 {times[-1]}"
            n = sum(r.cache_status == "cache" for r in records)
            lines.append(f"- {label}　{when}，共 {len(records)} 份，复用 {n} 份。")
        return tuple(lines)
