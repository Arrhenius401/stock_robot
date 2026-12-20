"""公共执行边界：连接隔离、来源限制、截止和资源关闭。"""
import itertools
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from stock_robot.core.retry import start_network_request
from stock_robot.data.collection_runtime import (
    CollectionRuntime,
    SourceRequests,
    get,
    memoized,
    post,
    request_deadline,
)


@pytest.fixture
def server():
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path == "/slow":
                time.sleep(.12)
            payload = str(self.client_address[1]).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()
    worker.join()


def test_http_connections_are_reused_and_closed(server):
    with CollectionRuntime(max_workers=1, interval=0) as runtime:
        ports = [runtime.submit(lambda: runtime.get(server, timeout=1).text).result() for _ in range(3)]
        assert len(set(ports)) == 1
        assert runtime.summary()["requests"] == 3
    with pytest.raises(RuntimeError, match="关闭"):
        runtime.submit(lambda: None)
    with pytest.raises(RuntimeError, match="关闭"):
        runtime.get(server, timeout=1)


def test_threads_do_not_share_sessions(server):
    barrier = threading.Barrier(2)
    with CollectionRuntime(max_workers=2, interval=0) as runtime:
        def request():
            barrier.wait(timeout=2)
            return runtime.get(server, timeout=1).text
        ports = [future.result() for future in [runtime.submit(request), runtime.submit(request)]]
        assert len(set(ports)) == 2


def test_post_from_network_thread_respects_shared_scope_and_deadline(server):
    with CollectionRuntime(interval=0) as runtime, runtime.scope():
        response = start_network_request(lambda: post(server, data="query", timeout=1), name="post").result(2)
        assert response.text == "query"
        assert runtime.summary()["sources"]["127.0.0.1"]["requests"] == 1
        with request_deadline(time.monotonic() + .01):
            time.sleep(.02)
            with pytest.raises(TimeoutError):
                start_network_request(lambda: get(server, timeout=1), name="expired").result(2)
        assert runtime.summary()["sources"]["127.0.0.1"]["requests"] == 1


def test_daily_health_excludes_cache_hits_and_preserves_failure_streak(tmp_path):
    from stock_robot.data.collection_health import daily_health, observe
    from stock_robot.data.collection_state import make_record

    source = "样本?key=test"
    for record in (make_record(source, "complete"), make_record(source, "failed"),
                   make_record(source, "partial", cache_status="stale"),
                   make_record(source, "complete", cache_status="cache")):
        observe(tmp_path, "hk", "price", record, 1.5)
    row, = daily_health(tmp_path)
    assert row["source"] == "样本"
    assert (row["attempts"], row["hits"], row["avg_seconds"]) == (3, 1, 1.5)
    assert (row["success_pct"], row["missing_pct"], row["streak"]) == (33.33, 66.67, 2)
    observe(tmp_path, "hk", "price", make_record("样本", "complete"), 1)
    assert daily_health(tmp_path)[0]["streak"] == 0


def test_source_spacing_and_concurrency():
    gate = SourceRequests(.025, max_active=2)
    starts = []
    lock = threading.Lock()

    def request(_):
        with gate.request():
            with lock:
                starts.append(time.monotonic())
            time.sleep(.07)

    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(request, range(5)))
    assert gate.summary()["peak"] == 2
    assert all(b - a >= .020 for a, b in itertools.pairwise(starts))


def test_batch_deadline_does_not_adopt_late_results_or_submit_rest():
    release = threading.Event()
    started = []
    runtime = CollectionRuntime(max_workers=1, interval=0)

    def work(item):
        started.append(item)
        release.wait(2)
        return item

    try:
        with pytest.raises(TimeoutError):
            list(runtime.map_completed(work, range(20), max_inflight=1,
                                       deadline=time.monotonic() + .05))
        assert started == [0]
        assert runtime.summary()["timeout_events"] == 1
        runtime.close(wait=False)
    finally:
        release.set()
        runtime.close()
    assert runtime.summary()["active"] == 0


def test_close_does_not_close_session_during_request(server):
    runtime = CollectionRuntime(max_workers=1, interval=0)
    future = runtime.submit(lambda: runtime.get(server + "/slow", timeout=1).text)
    limit = time.monotonic() + 2
    while runtime.summary()["active"] == 0 and time.monotonic() < limit:
        time.sleep(.005)
    runtime.close(wait=False)
    assert future.result(timeout=2).isdigit()
    runtime.close()


def test_analysis_memo_is_scoped_isolated_and_does_not_cache_failure():
    calls = []

    def load():
        calls.append(1)
        time.sleep(.02)
        return {"currency": "USD", "rows": [1]}

    with CollectionRuntime(max_workers=2, interval=0) as runtime:
        with runtime.scope():
            futures = [runtime.submit(memoized, ("A", "balance", "all"), load) for _ in range(2)]
            first, second = [future.result() for future in futures]
            first["rows"].append(2)
            assert second["rows"] == [1]
            assert len(calls) == 1
            assert memoized(("B", "balance", "all"), load)["rows"] == [1]
            for _ in range(2):
                with pytest.raises(ValueError):
                    memoized(("failure",), lambda: (_ for _ in ()).throw(ValueError("无效")))
        with runtime.scope():
            memoized(("A", "balance", "all"), load)
        assert len(calls) == 3


def test_nested_submission_is_rejected_without_deadlock():
    with CollectionRuntime(max_workers=1, interval=0) as runtime, pytest.raises(RuntimeError, match="嵌套"):
        runtime.submit(lambda: runtime.submit(lambda: None)).result(timeout=2)
