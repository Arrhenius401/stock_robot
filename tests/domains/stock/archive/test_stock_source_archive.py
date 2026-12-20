from pathlib import Path

import pytest

from stock_robot.domains.stock.archive.source_archive import (
    collect_documents,
    read_archived_pdf,
)


class Response:
    def __init__(self, status=200, body=b'%PDF-1.7\nbody', headers=None):
        self.status_code = status
        self.body = body
        self.headers = headers or {}

    def iter_content(self, chunk_size):
        yield self.body

    def close(self):
        pass


def test_cache_and_duplicates(tmp_path):
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return Response()

    docs = [{'symbol': '../escape', 'source_url': 'https://example.com/a'},
            {'symbol': 'second', 'source_url': 'https://example.com/a'}]
    result = collect_documents(docs, tmp_path, allowed_hosts={'example.com'}, http_get=get)
    assert len(calls) == 1
    assert len(result['items']) == 2
    assert result['items'][0]['status'] == 'downloaded'
    file = result['items'][0]['file']
    assert Path(file).name == file
    assert (tmp_path / file).read_bytes().startswith(b'%PDF-')
    result = collect_documents(docs, tmp_path, allowed_hosts={'example.com'}, http_get=get)
    assert len(calls) == 1
    assert result['items'][0]['status'] == 'cached'
    (tmp_path / file).write_bytes(b'corrupt')
    collect_documents(docs, tmp_path, allowed_hosts={'example.com'}, http_get=get)
    assert len(calls) == 2


def test_same_pdf_from_distinct_urls_is_stored_once_and_replays_offline(tmp_path):
    docs = [{'source_url': f'https://example.com/{name}'} for name in ('a.pdf', 'b.pdf')]
    body = b'%PDF-1.7\nsame source document'
    first = collect_documents(docs, tmp_path, allowed_hosts={'example.com'},
                              http_get=lambda *_args, **_kwargs: Response(body=body))
    assert [row['status'] for row in first['items']] == ['downloaded', 'downloaded']
    assert len(list(tmp_path.glob('*.pdf'))) == 1

    def offline(*_args, **_kwargs):
        pytest.fail('已归档原文应可离线重放')

    second = collect_documents(docs, tmp_path, allowed_hosts={'example.com'}, http_get=offline)
    assert [row['status'] for row in second['items']] == ['cached', 'cached']
    assert [read_archived_pdf(tmp_path, row, max_bytes=100) for row in second['items']] == [body, body]


@pytest.mark.parametrize('url', ['http://example.com/a', 'https://user@example.com/a',
                                'https://127.0.0.1/a', 'https://localhost/a',
                                'https://bad.com/a'])
def test_unsafe_urls(tmp_path, url):
    def get(*args, **kwargs):
        pytest.fail('unsafe request')

    result = collect_documents([{'source_url': url}], tmp_path,
                               allowed_hosts={'example.com', '127.0.0.1', 'localhost'}, http_get=get)
    assert result['items'][0]['status'] == 'failed'


def test_redirect_rejected(tmp_path):
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        assert kwargs['allow_redirects'] is False
        return Response(302, headers={'Location': 'https://bad.com/x'})

    result = collect_documents([{'source_url': 'https://example.com/a'}], tmp_path,
                               allowed_hosts={'example.com'}, http_get=get)
    assert result['items'][0]['status'] == 'failed'
    assert len(calls) == 1


def test_429_stops_host(tmp_path):
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return Response(429)

    result = collect_documents([{'source_url': f'https://example.com/{i}'} for i in range(6)],
                               tmp_path, allowed_hosts={'example.com'}, http_get=get)
    assert len(calls) == 1
    assert all(item['status'] == 'failed' for item in result['items'])


def test_refresh_failure_preserves_old_file(tmp_path):
    docs = [{'source_url': 'https://example.com/a'}]
    first = collect_documents(docs, tmp_path, allowed_hosts={'example.com'},
                              http_get=lambda *a, **k: Response())
    artifact = tmp_path / first['items'][0]['file']
    old = artifact.read_bytes()
    result = collect_documents(docs, tmp_path, allowed_hosts={'example.com'}, refresh=True,
                               http_get=lambda *a, **k: Response(404))
    assert result['items'][0]['status'] == 'failed'
    assert artifact.read_bytes() == old
    assert result['items'][0]['previous_artifact']['sha256']


def test_failed_refresh_cannot_fall_back_to_cached(tmp_path):
    docs = [{'source_url': 'https://example.com/a'}]
    collect_documents(docs, tmp_path, allowed_hosts={'example.com'}, http_get=lambda *a, **k: Response())
    collect_documents(docs, tmp_path, allowed_hosts={'example.com'}, refresh=True,
                      http_get=lambda *a, **k: Response(404))
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return Response(404)

    result = collect_documents(docs, tmp_path, allowed_hosts={'example.com'}, http_get=get)
    assert result['items'][0]['status'] == 'failed'
    assert len(calls) == 1


def test_manifest_cannot_supply_outside_path(tmp_path):
    import hashlib
    import json

    outside = tmp_path.parent / 'outside.pdf'
    outside.write_bytes(b'%PDF-1.7\nbody')
    (tmp_path / 'manifest.json').write_text(json.dumps({'documents': {
        'https://example.com/a': {'file': '../outside.pdf',
                                'sha256': hashlib.sha256(outside.read_bytes()).hexdigest(),
                                'bytes': outside.stat().st_size}}}))
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return Response()

    collect_documents([{'source_url': 'https://example.com/a'}], tmp_path,
                      allowed_hosts={'example.com'}, http_get=get)
    assert len(calls) == 1


def test_soft_limit_warns_without_deleting_existing_files(tmp_path, monkeypatch):
    import stock_robot.domains.stock.archive.source_archive as module

    monkeypatch.setattr(module, '_SOFT_LIMIT', 1)
    existing = tmp_path / 'keep.txt'
    existing.write_text('保留缓存', encoding='utf-8')
    result = collect_documents([{'source_url': 'https://example.com/a'}], tmp_path,
                               allowed_hosts={'example.com'}, http_get=lambda *_args, **_kwargs: Response())
    assert result['warnings']
    assert existing.read_text(encoding='utf-8') == '保留缓存'
    assert (tmp_path / result['items'][0]['file']).exists()
