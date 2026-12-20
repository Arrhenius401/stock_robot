"""财政部实际收益率年度观测与修订记录。"""
import hashlib
import json
import math
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from xml.etree import ElementTree as ET

from stock_robot.data.storage.source_files import (
    SourceFileReceipt,
    cleanup_source_file,
    ingest_source_file,
)

YearObservations = dict[str, dict[str, float]]


def read_year(folder: Path, year: int) -> tuple[float, YearObservations] | None:
    database = folder / "treasury.sqlite"
    if not database.exists():
        return None
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS versions(year INTEGER, digest TEXT, fetched REAL, url TEXT, observations TEXT, PRIMARY KEY(year,digest))")
        row = conn.execute("SELECT fetched,observations FROM versions WHERE year=? ORDER BY fetched DESC,rowid DESC LIMIT 1", (year,)).fetchone()
    return (row[0], json.loads(row[1])) if row else None


def _parse_year(content: bytes, year: int) -> YearObservations:
    root = ET.fromstring(content)
    values: YearObservations = {}
    for entry in root.findall("{*}entry"):
        fields = {node.tag.rsplit("}", 1)[-1]: node.text for node in entry.iter()}
        day = date.fromisoformat((fields.get("NEW_DATE") or "")[:10])
        if day.year != year:
            raise ValueError("财政部年度与交易日期不匹配")
        rates = {key: float(value) for key, value in fields.items() if key.startswith("TC_") and value and value.strip()}
        if not all(math.isfinite(v) for v in rates.values()) or (str(day) in values and values[str(day)] != rates):
            raise ValueError("财政部同日观测冲突或数值无效")
        values[str(day)] = rates
    if not any("TC_10YEAR" in rates for rates in values.values()):
        raise ValueError("全年缺少十年期收益率")
    return values


def store_year(
    folder: Path, year: int, content: bytes, fetched: float, url: str, *, legacy_path: Path | None = None,
) -> YearObservations:
    """提交年度观测和原件凭据，旧文件由共用入口清理。"""
    if legacy_path is not None and legacy_path != folder.resolve() / f"treasury-real-{year}.xml":
        raise ValueError("旧原件路径与年度不匹配")

    def publish(values: YearObservations, receipt: SourceFileReceipt) -> SourceFileReceipt:
        folder.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(folder / "treasury.sqlite")) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS versions(year INTEGER, digest TEXT, fetched REAL, url TEXT, observations TEXT, PRIMARY KEY(year,digest))")
            conn.execute("INSERT INTO versions VALUES(?,?,?,?,?) ON CONFLICT(year,digest) DO UPDATE SET fetched=max(fetched,excluded.fetched)",
                         (year, receipt.sha256, fetched, url, json.dumps(values, sort_keys=True)))
            if receipt.owned_path is not None:
                conn.execute("CREATE TABLE IF NOT EXISTS cleanup(path TEXT, digest TEXT, size INTEGER, year INTEGER, "
                             "identity TEXT, PRIMARY KEY(path,digest))")
                if not _has_identity(conn):
                    conn.execute("ALTER TABLE cleanup ADD COLUMN identity TEXT")
                conn.execute("INSERT OR IGNORE INTO cleanup(path,digest,size,year,identity) VALUES(?,?,?,?,?)",
                             (str(receipt.owned_path), receipt.sha256, receipt.size, year, json.dumps(receipt.identity)))
        return receipt

    return ingest_source_file(content, parse=lambda raw, _: _parse_year(raw, year),
                              publish=publish, owned_path=legacy_path)


def _has_identity(conn: sqlite3.Connection) -> bool:
    return any(row[1] == "identity" for row in conn.execute("PRAGMA table_info(cleanup)"))


def _committed_original(db: Path, path: Path, digest: str, year: int) -> SourceFileReceipt | None:
    if not db.is_file():
        return None
    with closing(sqlite3.connect(db)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cleanup'").fetchone():
            return None
        identity = "c.identity" if _has_identity(conn) else "NULL"
        row = conn.execute(
            f"SELECT c.size, {identity} FROM cleanup c JOIN versions v ON v.year=c.year AND v.digest=c.digest "
            "WHERE c.path=? AND c.digest=? AND c.year=?", (str(path), digest, year)
        ).fetchone()
    if row is None:
        return None
    # 历史凭据缺少身份时保留原件，也不重复提交已入库的观测。
    return SourceFileReceipt(digest, row[0], path, tuple(json.loads(row[1])) if row[1] else None)


def migrate_legacy_year(folder: Path, year: int, url: str) -> None:
    path = folder.resolve() / f"treasury-real-{year}.xml"
    if path.is_symlink() or not path.is_file():
        return
    fetched = path.stat().st_mtime
    content = path.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    receipt = _committed_original(path.parent / "treasury.sqlite", path, digest, year)
    if receipt is not None:
        cleanup_source_file(receipt)
        return
    store_year(path.parent, year, content, fetched, url, legacy_path=path)
