"""核对并清理当前工作树中已入库的恒生核验副本。"""
import argparse
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

from stock_robot.core.config import Config
from stock_robot.core.paths import runtime_path
from stock_robot.data.cache.manager import CacheManager
from stock_robot.domains.index.hk_ranges import (
    _connect,
    read_ranges,
    store_day,
    workbook_cells,
)


def verified(path: Path, raw: bytes, folder: Path, *, migrate: bool) -> bool:
    # 按本地清单和内容摘要验证候选诊断文件，确认其对应的记录可在持久存储中找回。
    digest = hashlib.sha256(raw).hexdigest()
    if path.suffix == ".json":
        data = json.loads(raw)
        if not isinstance(data, dict) or not data.get("values"):
            return False
        month = date.fromisoformat(data["date"]).strftime("%Y-%m")
        cache = CacheManager(runtime_path(folder, "index_collection_cache.db"))
        saved = cache.get_stale("hsi_roundup_by_month", "hk", month)
        if not saved:
            return False
        snapshot = json.loads(saved)
        return isinstance(snapshot, dict) and all(snapshot.get(field) == value for field, value in data.items())
    day = date.fromisoformat(path.stem)
    with closing(_connect(folder)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            expected = sorted(read_ranges(raw, day))
            stored = list(conn.execute("SELECT day,name,low,close,high FROM ranges WHERE day=? ORDER BY name", (str(day),)))
            if expected != stored:
                return False
            receipt = conn.execute("SELECT cells FROM daily_sources WHERE day=? AND sha256=?", (str(day), digest)).fetchone()
            if receipt is None and migrate:
                store_day(conn, day, raw)
                receipt = conn.execute("SELECT cells FROM daily_sources WHERE day=? AND sha256=?", (str(day), digest)).fetchone()
            return bool(receipt and receipt[0] == workbook_cells(raw))
        finally:
            conn.rollback()


def owned(root: Path, path: Path) -> bool:
    patterns = {"hk-range-audit": r"\d{4}-\d{2}-\d{2}\.xls", "hsi-month-audit": r"\d{8}T\d{6}\.pdf\.json"}
    pattern = patterns.get(path.parent.name)
    return bool(pattern and path.resolve() == path and path.parent.parent == root and re.fullmatch(pattern, path.name))


def run(root: Path, folder: Path, *, apply: bool = False) -> dict:
    # 先生成待清理清单。执行阶段按清单查验目标，并累计实际移除的文件与字节数。
    manifest = root / "hk-audit-cleanup.json"
    if not apply:
        entries = []
        for directory in ("hk-range-audit", "hsi-month-audit"):
            for path in sorted((root / directory).glob("*")):
                if not owned(root, path) or not path.is_file():
                    continue
                raw = path.read_bytes()
                try:
                    ready = verified(path, raw, folder, migrate=True)
                except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
                    ready = False
                entries.append({"file": str(path.relative_to(root)), "bytes": len(raw),
                                "sha256": hashlib.sha256(raw).hexdigest(), "verified": ready})
        manifest.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"verified": sum(r["verified"] for r in entries), "files": len(entries)}
    removed = freed = 0
    for row in json.loads(manifest.read_text(encoding="utf-8")):
        path = root / row["file"]
        if not row["verified"] or not owned(root, path) or not path.is_file():
            continue
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != row["sha256"] or not verified(path, raw, folder, migrate=False):
            continue
        if path.read_bytes() == raw:
            path.unlink()
            freed += len(raw)
            removed += 1
    return {"removed": removed, "bytes": freed}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="按预览清单再次核对并清理")
    args = parser.parse_args()
    print(run((Path.cwd() / "tmp").resolve(), Config().config_dir, apply=args.apply))
