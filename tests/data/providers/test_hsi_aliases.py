"""恒生官方短名侧车及旧快照兼容契约。"""
import json

from stock_robot.data.providers.index_catalog_sources import (
    parse_hsi_catalog,
    save_catalog_snapshot,
)


def test_short_name_is_data_and_main_snapshot_keeps_old_schema(tmp_path):
    rows = [
        {'indexCode': code, 'indexName': '测试指数', 'indexType': version,
         'regionId': 'hongkong', 'indexShortName': short}
        for code, version, short in (
            ('02083.00', 'PI', 'HSTECH'),
            ('12083.00', 'TRI_Grs', 'HSTECH TRI'),
            ('22083.00', 'TRI_Net', 'HSTECH NTRI'),
        )
    ]
    items = parse_hsi_catalog({'code': '0', 'data': rows})
    assert [item.aliases for item in items] == [('HSTECH',), ('HSTECH TRI',), ('HSTECH NTRI',)]
    path = tmp_path / 'index-catalog-hsi.json'
    save_catalog_snapshot(path, items)
    assert all('aliases' not in row for row in json.loads(path.read_text(encoding='utf-8')))


def test_sidecar_roundtrip_and_identity_validation(tmp_path):
    from stock_robot.data.providers.index_catalog_sources import (
        load_catalog_aliases,
        save_catalog_aliases,
    )

    items = parse_hsi_catalog({'code': '0', 'data': [{
        'indexCode': '02083.00', 'indexName': '测试指数', 'indexType': 'PI',
        'regionId': 'hongkong', 'indexShortName': 'HSTECH',
    }]})
    path = tmp_path / 'index-catalog-hsi.json'
    assert load_catalog_aliases(path, items) is None
    save_catalog_aliases(path, items)
    assert load_catalog_aliases(path, items) == {'hsi:02083.00': ('HSTECH',)}
    sidecar = path.with_suffix('.aliases.json')
    sidecar.write_text('{"other": []}', encoding='utf-8')
    assert load_catalog_aliases(path, items) is None
    sidecar.write_text('broken', encoding='utf-8')
    assert load_catalog_aliases(path, items) is None


def test_sidecar_write_failure_is_stale_and_not_loaded(tmp_path, monkeypatch):
    import stock_robot.data.providers.index_catalog_sources as sources
    from stock_robot.data.storage.index_mapping import IndexMapping

    items = parse_hsi_catalog({'code': '0', 'data': [{
        'indexCode': '02083.00', 'indexName': '测试指数', 'indexType': 'PI',
        'regionId': 'hongkong', 'indexShortName': 'HSTECH',
    }]})
    path = tmp_path / 'index-catalog-hsi.json'
    sources.sync_catalog(path, lambda: items, refresh=True)
    old_main = path.read_bytes()
    old_sidecar = path.with_suffix('.aliases.json').read_bytes()
    original_writer = sources.save_catalog_aliases
    def fail(*args):
        raise OSError('侧车写入失败')
    monkeypatch.setattr(sources, 'save_catalog_aliases', fail)
    from dataclasses import replace
    changed = [replace(items[0], name='更新后的指数名称', aliases=('NEWNAME',))]
    assert sources.sync_catalog(path, lambda: changed, refresh=True)[1] == 'stale'
    assert path.read_bytes() == old_main
    assert path.with_suffix('.aliases.json').read_bytes() == old_sidecar
    assert IndexMapping(snapshot_path=path).catalog_status['hsi_aliases_loaded'] is False
    monkeypatch.setattr(sources, 'save_catalog_aliases', original_writer)
    assert sources.sync_catalog(path, lambda: changed, refresh=True)[1] == 'live'
    assert IndexMapping(snapshot_path=path).catalog_status['hsi_aliases_loaded'] is True
