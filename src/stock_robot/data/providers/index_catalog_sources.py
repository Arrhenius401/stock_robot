"""官方指数目录的具名字段解析。"""
from dataclasses import asdict, dataclass
from datetime import datetime
from math import isfinite
from typing import Any

from stock_robot.data.collection_runtime import collection_scope
from stock_robot.data.collection_runtime import get as collection_get
from stock_robot.data.collection_runtime import post as collection_post
from stock_robot.data.collection_state import RefreshRecord, make_refresh_record
from stock_robot.data.storage.source_files import (
    SourceFileReceipt,
    json_digest,
    publish_source_json,
)


@dataclass(frozen=True)
class CatalogEntry:
    identity: str
    code: str
    name: str
    provider: str
    market: str
    return_type: str
    category: str = ''
    series_code: str = ''
    pe: float | None = None
    pb: float | None = None
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class CatalogFileSnapshot:
    entries: list[CatalogEntry]
    source_url: str
    fetched_at: datetime
    receipt: SourceFileReceipt


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (ValueError, TypeError):
        return None
    return result if isfinite(result) else None


def _unique(items: list[CatalogEntry]) -> list[CatalogEntry]:
    if len({item.identity for item in items}) != len(items):
        raise ValueError('指数目录身份重复')
    return items


def parse_hsi_catalog(payload: dict[str, Any]) -> list[CatalogEntry]:
    # 验证恒生指数目录响应，再按价格和全收益等版本生成目录记录，并折叠重复项。
    if str(payload.get('code')) != '0' or not isinstance(payload.get('data'), list):
        raise ValueError('恒生目录响应无效')
    versions = {'PI': 'price', 'TRI_Grs': 'gross_total_return', 'TRI_Net': 'net_total_return'}
    result: list[CatalogEntry] = []
    for row in payload['data']:
        if not isinstance(row, dict):
            raise TypeError('恒生目录行无效')
        if row.get('regionId') != 'hongkong':
            continue
        version = versions.get(str(row.get('indexType') or ''))
        code, name = str(row.get('indexCode') or '').strip(), str(row.get('indexName') or '').strip()
        if not code or not name or not version:
            raise ValueError('恒生目录身份或收益版本缺失')
        short = row.get('indexShortName')
        aliases = (short.strip(),) if isinstance(short, str) and short.strip() else ()
        result.append(CatalogEntry(identity=f'hsi:{code}', code=code, name=name, provider='hsi', market='hk',
            return_type=version, category=str(row.get('categoryFragment') or ''),
            series_code=str(row.get('indexSeriesCode') or ''), aliases=aliases))
    return _unique(result)


def parse_cni_catalog(payload: dict[str, Any]) -> list[CatalogEntry]:
    data = payload.get('data')
    if payload.get('code') != 200 or not isinstance(data, dict) or not isinstance(data.get('rows'), list):
        raise ValueError('国证目录响应无效')
    rows = data['rows']
    if not isinstance(data.get('total'), int) or len(rows) != data['total']:
        raise ValueError('国证目录分页不完整')
    result: list[CatalogEntry] = []
    for row in rows:
        if not isinstance(row, dict):
            raise TypeError('国证目录行无效')
        code, name = str(row.get('indexcode') or '').strip(), str(row.get('indexname') or '').strip()
        if not code or not name:
            raise ValueError('国证目录身份缺失')
        # 国证列表未提供可靠收益类型字段，保留未知，不以简称推断。
        result.append(CatalogEntry(identity=f'cni:{code}', code=code, name=name, provider='cni',
            market='unknown', return_type='unknown', category=str(row.get('indextype') or ''),
            pe=_number(row.get('peDynamic')), pb=_number(row.get('pb'))))
    return _unique(result)




def parse_csi_catalog(rows: list[dict[str, Any]], series: str) -> list[CatalogEntry]:
    """解析中证导出的具名字段；资产及市场未知时保守保留未知。"""
    if not rows or not series:
        raise ValueError('中证目录为空或缺少系列')
    result: list[CatalogEntry] = []
    for row in rows:
        if not isinstance(row, dict):
            raise TypeError('中证目录行无效')
        code = str(row.get('指数代码') or '').strip()
        if code.isdigit():
            code = code.zfill(6)
        name = str(row.get('指数简称') or '').strip()
        if not code or not name:
            raise ValueError('中证目录身份缺失')
        asset = str(row.get('资产类别') or '').strip()
        if asset != '股票':
            continue
        result.append(CatalogEntry(identity=f'csi:{code}', code=code, name=name, provider='csi',
            market='unknown', return_type='unknown', category=str(row.get('指数类别') or ''),
            series_code=series))
    return _unique(result)


def save_catalog_snapshot(path, items: list[CatalogEntry]) -> None:
    """仅完整非空快照可以原子替换旧快照。"""
    publish_source_json(path, _catalog_rows(items))


def _catalog_rows(items: list[CatalogEntry]) -> list[dict[str, Any]]:
    if not items:
        raise ValueError('拒绝保存空目录')
    _unique(items)
    return [{key: value for key, value in asdict(item).items() if key != 'aliases'} for item in items]


def _save_file_snapshot(path, snapshot: CatalogFileSnapshot) -> None:
    rows = _catalog_rows(snapshot.entries)
    publish_source_json(path, {
        "version": 1, "entries": rows, "entries_sha256": json_digest(rows),
        "source": {"url": snapshot.source_url, "fetched_at": snapshot.fetched_at.isoformat(),
                   "sha256": snapshot.receipt.sha256, "bytes": snapshot.receipt.size},
    })


def load_catalog_snapshot(path) -> list[CatalogEntry]:
    import json

    data = json.loads(path.read_text(encoding='utf-8'))
    if isinstance(data, dict):
        source = data["source"]
        if (data.get("version") != 1 or data["entries_sha256"] != json_digest(data["entries"])
                or not isinstance(source["url"], str) or not source["url"]
                or datetime.fromisoformat(source["fetched_at"]).utcoffset() is None
                or not isinstance(source["sha256"], str) or len(source["sha256"]) != 64
                or type(source["bytes"]) is not int or source["bytes"] <= 0):
            raise ValueError("目录发布凭据无效")
        data = data["entries"]
    if not isinstance(data, list) or not data:
        raise ValueError('目录快照为空或无效')
    return _unique([CatalogEntry(**row) for row in data])


def save_catalog_aliases(path, items: list[CatalogEntry]) -> None:
    """官方别名单独原子落盘，保持旧版主快照结构。"""
    import json
    import os
    import tempfile

    if not items:
        raise ValueError('拒绝保存空别名目录')
    _unique(items)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as file:
            temporary = file.name
            json.dump({item.identity: list(item.aliases) for item in items}, file, ensure_ascii=False)
        os.replace(temporary, path.with_suffix('.aliases.json'))
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)


def load_catalog_aliases(path, items: list[CatalogEntry]) -> dict[str, tuple[str, ...]] | None:
    """缺失、损坏或身份集合不一致时整份别名降级为未加载。"""
    import json
    import logging

    try:
        if path.with_suffix('.aliases.pending').exists():
            raise ValueError('别名侧车尚未完整提交')
        data = json.loads(path.with_suffix('.aliases.json').read_text(encoding='utf-8'))
        if not isinstance(data, dict) or set(data) != {item.identity for item in items}:
            raise ValueError('别名侧车身份集合不一致')
        if any(not isinstance(values, list) or any(
            not isinstance(value, str) or not value.strip() for value in values
        ) for values in data.values()):
            raise ValueError('别名侧车字段无效')
        return {identity: tuple(values) for identity, values in data.items()}
    except (OSError, ValueError, TypeError) as error:
        logging.getLogger(__name__).debug('指数别名侧车不可用：%s', error)
        return None


def parse_sw_catalog(rows: list[dict[str, Any]], expected_total: int, category: str) -> list[CatalogEntry]:
    """申万分页响应统一为记录后校验总数；分类由请求确定。"""
    if expected_total < 1 or len(rows) != expected_total or not category:
        raise ValueError('申万目录分页不完整')
    result: list[CatalogEntry] = []
    for row in rows:
        if not isinstance(row, dict):
            raise TypeError('申万目录行无效')
        code = str(row.get('指数代码') or '').strip()
        name = str(row.get('指数名称') or '').strip()
        if not code or not name:
            raise ValueError('申万目录身份缺失')
        result.append(CatalogEntry(identity=f'sw:{code}', code=code, name=name, provider='sw',
            market='unknown', return_type='unknown', category=category))
    return _unique(result)



def fetch_hsi_catalog() -> list[CatalogEntry]:
    """从恒生公开元数据接口采集目录。"""
    url = ('https://www.hsi.com.hk/api/wsit-hsi-ddoc-ea-public-website-proxy/'
           'v1/product-data/pub/indexes/metadata/v2')
    response = collection_get(url, params={'data': 'allIndexes', 'language': 'zh-cn'}, timeout=10)
    response.raise_for_status()
    return parse_hsi_catalog(response.json())


def fetch_cni_catalog() -> list[CatalogEntry]:
    """采集国证目录，并用服务端总数拒绝截断。"""
    response = collection_get('https://www.cnindex.com.cn/index/indexList',
        params={'channelCode': '-1', 'rows': '2000', 'pageNum': '1'}, timeout=10)
    response.raise_for_status()
    return parse_cni_catalog(response.json())


def fetch_csi_catalog(series: str) -> list[CatalogEntry]:
    return fetch_csi_catalog_snapshot(series).entries


def fetch_csi_catalog_snapshot(series: str) -> CatalogFileSnapshot:
    """分别导出中证系列（1）和上证系列（2）。"""
    from io import BytesIO

    import pandas as pd

    if series not in ('1', '2'):
        raise ValueError('中证目录系列无效')
    payload = {
        'sorter': {'sortField': 'null', 'sortOrder': None},
        'pager': {'pageNum': 1, 'pageSize': 10},
        'indexFilter': {'indexSeries': [series]},
    }
    url = 'https://www.csindex.com.cn/csindex-home/exportExcel/indexAll/CH'
    response = collection_post(url, json=payload, timeout=20)
    response.raise_for_status()
    fetched_at = datetime.now().astimezone()
    if not response.content.startswith(b'PK'):
        raise ValueError('中证目录响应不是 XLSX')
    frame = pd.read_excel(BytesIO(response.content), dtype={'指数代码': str})
    expected = '中证系列指数' if series == '1' else '上证系列指数'
    if '指数系列' not in frame or not (frame['指数系列'] == expected).all():
        raise ValueError('中证目录系列不匹配')
    return CatalogFileSnapshot(parse_csi_catalog(frame.fillna('').to_dict('records'), series),
                               url, fetched_at, SourceFileReceipt.from_content(response.content))


def _restore_catalog_file(path, content: bytes | None, timestamp_ns: int | None) -> None:
    """双文件提交失败时原子恢复原文件与更新时间。"""
    import os
    import tempfile

    if content is None:
        path.unlink(missing_ok=True)
        return
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='wb', dir=path.parent, delete=False) as file:
            temporary = file.name
            file.write(content)
        os.replace(temporary, path)
        if timestamp_ns is not None:
            os.utime(path, ns=(timestamp_ns, timestamp_ns))
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)


def sync_catalog(path, fetch, *, refresh: bool = False, ttl_seconds: int = 7 * 86400):
    """目录失败时保留旧快照，返回来源状态供调用方解释。"""
    import logging
    import time

    import requests

    old = None
    try:
        old = load_catalog_snapshot(path)
        # 浮点秒可能让刚写入的时间戳出现亚微秒负差，使用整数纳秒保留原边界。
        age_ns = time.time_ns() - path.stat().st_mtime_ns
        if not refresh and 0 <= age_ns < ttl_seconds * 1_000_000_000:
            return old, 'cache'
    except (OSError, ValueError, TypeError, KeyError) as error:
        logging.getLogger(__name__).debug('指数目录快照不可用：%s', error)
    previous_files = []
    writing = False
    try:
        with collection_scope(refresh=refresh):
            result = fetch()
        if isinstance(result, CatalogFileSnapshot):
            _save_file_snapshot(path, result)
            return result.entries, 'live'
        hsi = bool(result) and all(item.provider == 'hsi' for item in result)
        pending = path.with_suffix('.aliases.pending')
        if hsi:
            for candidate in (path, path.with_suffix('.aliases.json')):
                exists = candidate.exists()
                previous_files.append((candidate, candidate.read_bytes() if exists else None,
                                       candidate.stat().st_mtime_ns if exists else None))
            writing = True
            path.parent.mkdir(parents=True, exist_ok=True)
            pending.touch()
        save_catalog_snapshot(path, result)
        if hsi:
            save_catalog_aliases(path, result)
            pending.unlink(missing_ok=True)
        return result, 'live'
    except (requests.RequestException, OSError, ValueError, TypeError, KeyError) as error:
        logging.getLogger(__name__).warning('指数目录同步失败：%s', error)
        if writing:
            for candidate, content, timestamp_ns in previous_files:
                try:
                    _restore_catalog_file(candidate, content, timestamp_ns)
                except OSError as restore_error:
                    logging.getLogger(__name__).error('指数目录回滚失败 %s：%s', candidate, restore_error)
        if old is not None:
            return old, 'stale'
        raise


def refresh_catalog_result(path, fetch, source: str) -> tuple[list[CatalogEntry], str, RefreshRecord]:
    """显式刷新目录并区分新发布、保留旧快照和无可用快照。"""
    attempted_at = datetime.now().astimezone()
    try:
        entries, status = sync_catalog(path, fetch, refresh=True)
    except Exception as exc:  # noqa: BLE001 — 官方目录采集及发布隔离
        import logging

        logging.getLogger(__name__).warning("指数目录无可用快照 %s：%s", source, type(exc).__name__)
        return [], "failed", make_refresh_record(source, "failed", attempted_at=attempted_at,
                                                 error_kind="refresh_failed", error_message="目录更新失败")
    if status == "stale":
        return entries, status, make_refresh_record(source, "failed", attempted_at=attempted_at,
                                                     error_kind="refresh_failed", error_message="目录更新失败，保留旧快照")
    return entries, status, make_refresh_record(source, "complete", attempted_at=attempted_at,
                                                 published=True)
