"""按内容摘要保留雷达成交额及分红复核所需的原文。"""
import base64
import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path

from stock_robot.domains.stock.financial.structured_collect import _safe_path


def _database(root: Path) -> Path:
    folder = next((p for p in (root, *root.parents) if p.name == 'stock-updates'), root)
    path = folder / 'source-evidence.db'
    _safe_path(path)
    return path


def source_record(source: dict, root: Path, *, store: bool) -> dict:
    # 按存储模式转换源记录的原文或引用，避免在公开结果里意外带上内部正文。
    if store and 'raw' in source:
        raw = base64.b64decode(source['raw'], validate=True)
        digest = hashlib.sha256(raw).hexdigest()
        if digest != source.get('sha256'):
            raise ValueError('来源原文摘要不符')
        root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(_database(root), timeout=10)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS bodies(sha TEXT PRIMARY KEY, body BLOB NOT NULL)')
            db.execute('INSERT OR IGNORE INTO bodies VALUES(?,?)', (digest, raw))
            if db.execute('SELECT body FROM bodies WHERE sha=?', (digest,)).fetchone()[0] != raw:
                raise ValueError('来源原文档案内容损坏')
        return {**{k: v for k, v in source.items() if k != 'raw'}, 'body_ref': digest}
    if not store and 'body_ref' in source:
        digest = source['body_ref']
        if digest != source.get('sha256') or 'raw' in source:
            raise ValueError('来源原文引用不符')
        uri = _database(root).resolve().as_uri() + '?mode=ro'
        try:
            with closing(sqlite3.connect(uri, uri=True)) as db:
                row = db.execute('SELECT body FROM bodies WHERE sha=?', (digest,)).fetchone()
        except sqlite3.Error as exc:
            raise ValueError('来源原文档案不可用') from exc
        if row is None or hashlib.sha256(row[0]).hexdigest() != digest:
            raise ValueError('来源原文缺失或损坏')
        return {**{k: v for k, v in source.items() if k != 'body_ref'}, 'raw': base64.b64encode(row[0]).decode('ascii')}
    return source


def artifact_sources(payload, root: Path, *, store: bool):
    if not isinstance(payload, dict):
        return payload
    if payload.get('provider') in ('sina', 'eastmoney') and 'window' in payload:
        return source_record(payload, root, store=store)
    collection = payload.get('collection')
    if isinstance(collection, dict) and isinstance(collection.get('sources'), dict):
        sources = {k: source_record(v, root, store=store) if isinstance(v, dict) else v
                   for k, v in collection['sources'].items()}
        return {**payload, 'collection': {**collection, 'sources': sources}}
    return payload
