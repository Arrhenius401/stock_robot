import hashlib
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CacheEntry:
    value: str
    created_at: float
    ttl_seconds: int
    metadata: str | None


class CacheManager:
    """SQLite 缓存管理器 — 基于 TTL 的自动驱逐"""

    def __init__(self, db_path: Path, default_ttls: dict[str, int] | None = None):
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._default_ttls = default_ttls or {
            "price": 86400,
            "valuation": 86400,
            "financial": 604800,
            "industry": 604800,
            "news": 21600,
        }
        self._init_db()

    @contextmanager
    def _get_conn(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(str(self._db_path))) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            with conn:
                yield conn

    @property
    def folder(self) -> Path:
        return self._db_path.parent

    def publish_source_snapshot(self, kind: str, symbol: str, key: str, parsed: str,
                                fetched_at: float, ttl: int, *, legacy_value: str | None = None,
                                latest_by_date: tuple[str, str, str, int] | None = None) -> None:
        """同事务保存解析批次与当前快照。旧版迁移须命中原值，延迟请求只归档。"""
        revision = hashlib.sha256(parsed.encode()).hexdigest()
        with self._get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""CREATE TABLE IF NOT EXISTS source_snapshots (
                kind TEXT, symbol TEXT, key TEXT, revision TEXT, parsed TEXT NOT NULL, fetched_at REAL NOT NULL,
                PRIMARY KEY(kind,symbol,key,revision))""")
            conn.execute("INSERT OR IGNORE INTO source_snapshots VALUES (?,?,?,?,?,?)",
                         (kind, symbol, key, revision, parsed, fetched_at))
            if legacy_value is not None:
                conn.execute("UPDATE cache SET value=? WHERE data_type=? AND symbol=? AND date_key=? AND value=?",
                             (parsed, kind, symbol, key, legacy_value))
            else:
                conn.execute("""INSERT INTO cache VALUES (?,?,?,?,?,?) ON CONFLICT(data_type,symbol,date_key)
                    DO UPDATE SET value=excluded.value, created_at=excluded.created_at, ttl_seconds=excluded.ttl_seconds
                    WHERE excluded.created_at >= cache.created_at""", (kind, symbol, key, parsed, fetched_at, ttl))
            if latest_by_date is not None:
                latest_kind, latest_symbol, latest_key, latest_ttl = latest_by_date
                conn.execute("""INSERT INTO cache VALUES (?,?,?,?,?,?) ON CONFLICT(data_type,symbol,date_key)
                    DO UPDATE SET value=excluded.value, created_at=excluded.created_at, ttl_seconds=excluded.ttl_seconds
                    WHERE CASE WHEN json_valid(cache.value) THEN
                        COALESCE(json_extract(cache.value,'$.date'), '') < json_extract(excluded.value,'$.date')
                        OR (json_extract(cache.value,'$.date') = json_extract(excluded.value,'$.date')
                            AND excluded.created_at >= cache.created_at)
                    ELSE 1 END""", (latest_kind, latest_symbol, latest_key, parsed, fetched_at, latest_ttl))

    def _init_db(self):
        with self._get_conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS cache (
                    data_type TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    date_key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    ttl_seconds INTEGER NOT NULL,
                    PRIMARY KEY (data_type, symbol, date_key)
                )
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS cache_metadata (
                    data_type TEXT NOT NULL, symbol TEXT NOT NULL, date_key TEXT NOT NULL,
                    metadata TEXT NOT NULL, PRIMARY KEY (data_type, symbol, date_key)
                )
            """)

    def get_metadata(self, data_type: str, symbol: str, date_key: str) -> str | None:
        """读取对应缓存的采集记录，不以当前读取时间冒充采集时间。"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT metadata FROM cache_metadata WHERE data_type=? AND symbol=? AND date_key=?",
                (data_type, symbol, date_key),
            ).fetchone()
            return row[0] if row else None

    def get_entry(self, data_type: str, symbol: str, date_key: str) -> CacheEntry | None:
        """原子读取值、写入时间和采集记录，不删除过期参考。"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT c.value,c.created_at,c.ttl_seconds,m.metadata FROM cache c "
                "LEFT JOIN cache_metadata m USING(data_type,symbol,date_key) "
                "WHERE c.data_type=? AND c.symbol=? AND c.date_key=?",
                (data_type, symbol, date_key),
            ).fetchone()
            return CacheEntry(*row) if row else None

    def get(self, data_type: str, symbol: str, date_key: str, *,
            preserve_expired: bool = False) -> str | None:
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT value, created_at, ttl_seconds FROM cache WHERE data_type=? AND symbol=? AND date_key=?",
                (data_type, symbol, date_key),
            ).fetchone()
            if row is None:
                return None
            value, created_at, ttl_seconds = row
            if ttl_seconds >= 0 and (time.time() - created_at) > ttl_seconds:
                if not preserve_expired:
                    self.invalidate(data_type, symbol, date_key)
                return None
            return value

    def get_stale(self, data_type: str, symbol: str, date_key: str) -> str | None:
        """读取缓存原始值，忽略 TTL；用于短时效数据源失败时的降级兜底。"""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT value FROM cache WHERE data_type=? AND symbol=? AND date_key=?",
                (data_type, symbol, date_key),
            ).fetchone()
            if row is None:
                return None
            return row[0]

    def put(self, data_type: str, symbol: str, date_key: str, value: str, ttl_seconds: int | None = None, metadata: str | None = None):
        if ttl_seconds is None:
            ttl_seconds = self._default_ttls.get(data_type, 86400)
        with self._get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO cache (data_type, symbol, date_key, value, created_at, ttl_seconds) VALUES (?,?,?,?,?,?)",
                (data_type, symbol, date_key, value, time.time(), ttl_seconds),
            )

            conn.execute(
                "DELETE FROM cache_metadata WHERE data_type=? AND symbol=? AND date_key=?",
                (data_type, symbol, date_key),
            )
            if metadata is not None:
                conn.execute(
                    "INSERT INTO cache_metadata VALUES (?,?,?,?)",
                    (data_type, symbol, date_key, metadata),
                )

    def invalidate(self, data_type: str, symbol: str, date_key: str):
        with self._get_conn() as conn:
            conn.execute(
                "DELETE FROM cache WHERE data_type=? AND symbol=? AND date_key=?",
                (data_type, symbol, date_key),
            )
            conn.execute(
                "DELETE FROM cache_metadata WHERE data_type=? AND symbol=? AND date_key=?",
                (data_type, symbol, date_key),
            )

    def put_if_current(self, data_type: str, symbol: str, date_key: str, expected: CacheEntry | None,
                       value: str, created_at: float, ttl_seconds: int) -> bool:
        """仅在读取后无人发布新值时写入，网络或模型执行期间不持有数据库锁。"""
        with self._get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT c.value,c.created_at,c.ttl_seconds,m.metadata FROM cache c "
                "LEFT JOIN cache_metadata m USING(data_type,symbol,date_key) "
                "WHERE c.data_type=? AND c.symbol=? AND c.date_key=?",
                (data_type, symbol, date_key),
            ).fetchone()
            if (CacheEntry(*row) if row else None) != expected:
                return False
            conn.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?,?,?,?)",
                         (data_type, symbol, date_key, value, created_at, ttl_seconds))
            conn.execute("DELETE FROM cache_metadata WHERE data_type=? AND symbol=? AND date_key=?",
                         (data_type, symbol, date_key))
            return True

    def invalidate_symbol(self, symbol: str):
        with self._get_conn() as conn:
            conn.execute("DELETE FROM cache WHERE symbol=?", (symbol,))
            conn.execute("DELETE FROM cache_metadata WHERE symbol=?", (symbol,))

    def invalidate_data_type(self, data_type: str) -> int:
        """删除指定数据类型的全部缓存，返回删除条数。"""
        with self._get_conn() as conn:
            cursor = conn.execute("DELETE FROM cache WHERE data_type=?", (data_type,))
            conn.execute("DELETE FROM cache_metadata WHERE data_type=?", (data_type,))
            return cursor.rowcount

    def clear(self):
        with self._get_conn() as conn:
            conn.execute("DELETE FROM cache")
            conn.execute("DELETE FROM cache_metadata")

    def copy_entry(self, data_type: str, symbol: str, source_key: str, target_key: str):
        """保留值、原写入时间及采集记录，供完整快照与当前降级值分别保存。"""
        with self._get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO cache SELECT data_type, symbol, ?, value, created_at, ttl_seconds "
                "FROM cache WHERE data_type=? AND symbol=? AND date_key=?",
                (target_key, data_type, symbol, source_key),
            )
            conn.execute("DELETE FROM cache_metadata WHERE data_type=? AND symbol=? AND date_key=?",
                         (data_type, symbol, target_key))
            conn.execute(
                "INSERT INTO cache_metadata SELECT data_type, symbol, ?, metadata "
                "FROM cache_metadata WHERE data_type=? AND symbol=? AND date_key=?",
                (target_key, data_type, symbol, source_key),
            )

    def cleanup_old_entries(self, data_type: str, symbol: str, keep_date_key: str, *,
                            preserve_date_keys: tuple[str, ...] = ()):
        """删除同一 (data_type, symbol) 下非当前 date_key 的旧条目"""
        keys = (keep_date_key, *preserve_date_keys)
        placeholders = ",".join("?" for _ in keys)
        with self._get_conn() as conn:
            conn.execute(
                f"DELETE FROM cache WHERE data_type=? AND symbol=? AND date_key NOT IN ({placeholders})",
                (data_type, symbol, *keys),
            )
            conn.execute(
                f"DELETE FROM cache_metadata WHERE data_type=? AND symbol=? AND date_key NOT IN ({placeholders})",
                (data_type, symbol, *keys),
            )

    def stats(self) -> dict:
        with self._get_conn() as conn:
            count = conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
            db_size = self._db_path.stat().st_size if self._db_path.exists() else 0
        return {"total_entries": count, "db_size_bytes": db_size}
