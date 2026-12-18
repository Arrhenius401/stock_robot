"""生成最近收盘的个股深度研究 Markdown，原离线入口不变。"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from time import monotonic

from filelock import FileLock, Timeout

from stock_robot.core.paths import runtime_path
from stock_robot.data.collection_runtime import (
    CollectionRuntime,
    check_deadline,
    request_deadline,
)
from stock_robot.data.providers.latest_research import Batch
from stock_robot.data.providers.research_sources import CHINA, Sources
from stock_robot.data.storage.research_store import Store
from stock_robot.data.storage.source_files import prune_failures
from stock_robot.domains.radar.provider_request import ProviderRequestError
from stock_robot.report.deep_research import Report


def _write(path: Path, markdown: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, delete=False, mode="w", encoding="utf-8", newline="\n"
        ) as f:
            temp = Path(f.name)
            f.write(markdown)
        os.replace(temp, path)
    finally:
        if temp:
            temp.unlink(missing_ok=True)


def generate(code: str, output: Path, state: Path) -> Path:
    if not re.fullmatch("[036][0-9]{5}", code):
        raise ValueError("请输入六位沪深 A 股代码")
    state.mkdir(parents=True, exist_ok=True)
    deadline = monotonic() + 120
    try:
        with (
            FileLock(state / "update.lock", timeout=0),
            closing(sqlite3.connect(state / "latest.sqlite")) as con,
            CollectionRuntime(3) as runtime,
            runtime.scope(),
            request_deadline(deadline),
        ):
            store = Store(con)
            prune_failures(state)
            try:
                data = Batch(store, Sources(runtime, deadline, state)).read(
                    code, datetime.now(CHINA)
                )
                markdown = Report(data).build()["markdown"]
                check_deadline()
            except (TimeoutError, ValueError, ProviderRequestError) as exc:
                previous = store.previous(code)
                note = f" 上次完整报告日期为 {previous}。" if previous else ""
                raise ValueError(f"{exc}。未生成最新报告。{note}") from exc
            day = str(data.stock.snapshot.as_of)
            tag = "partial" if data.issues else "latest"
            path = output / f"{code}-{day}-{tag}.md"
            _write(path, markdown)
            if not data.issues:
                store.publish(code, day, markdown)
            return path
    except Timeout as exc:
        raise ValueError("正在更新其他研究报告，请稍后重试") from exc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("code", help="沪深 300 成分股六位代码")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("reports/stock"),
        help="Markdown 输出目录，默认 reports/stock",
    )
    args = parser.parse_args()
    try:
        path = generate(args.code, args.output, runtime_path(Path(".stock_robot"), "latest-research"))
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"生成失败　{exc}", file=sys.stderr)
        return 1
    if path.name.endswith("-partial.md"):
        print("部分资料未取得，已在报告中注明限制。", file=sys.stderr)
    print(path.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
