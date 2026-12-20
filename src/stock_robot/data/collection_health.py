"""按来源统计每个采集任务的结果。独立于报告缓存，监控故障不阻断出报告。"""
import logging
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from stock_robot.core.paths import runtime_path
from stock_robot.data.schemas import DataCollectionRecord

logger = logging.getLogger(__name__)
_ZONE = ZoneInfo("Asia/Shanghai")
_DB = "collection_health.db"


def observe(config_dir: Path, market: str, kind: str, record: DataCollectionRecord, elapsed: float) -> None:
    """一次维度采集计一次。缓存命中单列，不能冲掉上游连续失败。"""
    if record.result_state == "not_applicable":
        return
    day = datetime.now(_ZONE).date().isoformat()
    cached = record.cache_status == "cache"
    missing = record.result_state == "failed" or record.cache_status == "stale" or record.error_kind == "stale_price"
    ok = not missing and record.result_state in {"complete", "empty"}
    # 来源有时为带参数的资料链接，只保留无查询参数的标签。
    source = (record.source or "未记录").split("?", 1)[0][:160]
    try:
        path = runtime_path(config_dir, _DB, writable=True)
        with closing(sqlite3.connect(path, timeout=0.5)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS daily (
                day TEXT, market TEXT, kind TEXT, source TEXT, attempts INTEGER, successes INTEGER,
                missing INTEGER, hits INTEGER, seconds REAL, streak INTEGER,
                PRIMARY KEY(market,kind,source,day))""")
            conn.execute("BEGIN IMMEDIATE")
            prior = conn.execute("""SELECT streak FROM daily WHERE market=? AND kind=? AND source=?
                ORDER BY day DESC LIMIT 1""", (market, kind, source)).fetchone()
            streak = prior[0] if prior else 0
            if not cached:
                streak = streak + 1 if missing else 0
            conn.execute("""INSERT INTO daily VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(market,kind,source,day) DO UPDATE SET
                attempts=attempts+excluded.attempts, successes=successes+excluded.successes,
                missing=missing+excluded.missing, hits=hits+excluded.hits,
                seconds=seconds+excluded.seconds, streak=excluded.streak""",
                (day, market, kind, source, int(not cached), int(ok and not cached),
                 int(missing and not cached), int(cached), 0 if cached else max(0, elapsed), streak))
    except (OSError, RuntimeError, sqlite3.Error) as error:
        logger.warning("采集统计写入失败 %s/%s：%s", market, kind, error)


def daily_health(config_dir: Path, day: str | None = None) -> list[dict[str, Any]]:
    """按北京时间查询日汇总，无现场请求时比率和耗时为空。"""
    path = runtime_path(config_dir, _DB)
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute("""
            SELECT day, market, kind, source, attempts, successes, missing, hits, streak,
                round(100.0*successes/attempts,2) AS success_pct,
                round(100.0*missing/attempts,2) AS missing_pct,
                round(seconds/attempts,3) AS avg_seconds
            FROM daily WHERE day=? ORDER BY market,kind,source""",
            (day or datetime.now(_ZONE).date().isoformat(),))]
