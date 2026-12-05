"""财政部实际收益率年度观测与修订记录。"""
import hashlib
import json
import math
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from xml.etree import ElementTree as ET


def read_year(folder: Path, year: int):
    database = folder / "treasury.sqlite"
    if not database.exists():
        return None
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS versions(year INTEGER, digest TEXT, fetched REAL, url TEXT, observations TEXT, PRIMARY KEY(year,digest))")
        row = conn.execute("SELECT fetched,observations FROM versions WHERE year=? ORDER BY fetched DESC,rowid DESC LIMIT 1", (year,)).fetchone()
    return (row[0], json.loads(row[1])) if row else None


def store_year(folder: Path, year: int, content: bytes, fetched: float, url: str, *, legacy_path: Path | None = None):
    root = ET.fromstring(content)
    values = {}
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
    folder.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "treasury.sqlite")) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS versions(year INTEGER, digest TEXT, fetched REAL, url TEXT, observations TEXT, PRIMARY KEY(year,digest))")
        conn.execute("INSERT INTO versions VALUES(?,?,?,?,?) ON CONFLICT(year,digest) DO UPDATE SET fetched=max(fetched,excluded.fetched)",
                     (year, hashlib.sha256(content).hexdigest(), fetched, url, json.dumps(values, sort_keys=True)))
        if legacy_path is not None:
            if legacy_path.resolve() != folder.resolve() / f"treasury-real-{year}.xml":
                raise ValueError("旧原件路径与年度不匹配")
            conn.execute("CREATE TABLE IF NOT EXISTS cleanup(path TEXT, digest TEXT, size INTEGER, year INTEGER, PRIMARY KEY(path,digest))")
            conn.execute("INSERT OR IGNORE INTO cleanup VALUES(?,?,?,?)",
                         (str(legacy_path.resolve()), hashlib.sha256(content).hexdigest(), len(content), year))
    return values


def clean_legacy(folder: Path, year: int, *, apply: bool = False) -> list[dict]:
    """按事务中保存的清单预览或清理本目录中已经完整入库的年度 XML。"""
    path = folder.resolve() / f"treasury-real-{year}.xml"
    if not path.exists() or path.is_symlink() or path.resolve() != path:
        return []
    with closing(sqlite3.connect(folder / "treasury.sqlite")) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cleanup'").fetchone():
            return []
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        receipt = conn.execute(
            "SELECT c.size, v.observations FROM cleanup c JOIN versions v ON v.year=c.year AND v.digest=c.digest "
            "WHERE c.path=? AND c.digest=? AND c.year=?", (str(path), digest, year)
        ).fetchone()
    if not receipt or path.stat().st_size != receipt[0]:
        return []
    preview = [{"path": str(path), "sha256": digest, "bytes": receipt[0], "year": year,
                "source_rows": len(json.loads(receipt[1]))}]
    if apply and not path.is_symlink() and path.resolve() == path and hashlib.sha256(path.read_bytes()).hexdigest() == digest:
        path.unlink()
    return preview
