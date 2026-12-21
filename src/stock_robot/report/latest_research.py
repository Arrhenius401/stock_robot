"""生成最近收盘的个股深度研究 Markdown，原离线入口不变。"""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
import zlib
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
from stock_robot.data.providers.deep_facts import Facts, identify
from stock_robot.data.providers.deep_research import Security
from stock_robot.data.providers.latest_research import Batch, OutsideIndex
from stock_robot.data.providers.research_sources import CHINA, Sources
from stock_robot.data.storage.deep_archive import archive
from stock_robot.data.storage.research_store import Store
from stock_robot.data.storage.source_files import json_digest, prune_failures
from stock_robot.domains.radar.provider_request import ProviderRequestError
from stock_robot.report.deep_facts import build_facts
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


def _collect_facts(security: Security, state: Path, deadline: float) -> Facts:
    """隔离按当前目录写缓存的采集器，沿用整批时间预算。"""
    with tempfile.TemporaryDirectory(dir=state) as directory:
        try:
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "stock_robot.data.providers.deep_facts",
                    security.symbol,
                ],
                cwd=directory,
                env={
                    **os.environ,
                    "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
                },
                timeout=max(0, deadline - monotonic()),
                check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("三市场事实采集超时，保留已有报告") from exc
        except subprocess.CalledProcessError as exc:
            raise ValueError("未取得可核实的证券资料，保留已有报告") from exc
        data = Facts.model_validate_json((Path(directory) / "facts.json").read_bytes())
        if data.security != security:
            raise ValueError("返回证券与请求不一致")
        return data


def _facts_report(
    security: Security, state: Path, output: Path, store: Store, deadline: float
) -> Path:
    # 从同一批资料生成事实报告，并按观察日期和报告身份保存对应结果。
    data = _collect_facts(security, state, deadline)
    markdown = build_facts(data)
    # 事实快照与已验证的五类判断分表，永远不占用前瞻样本名额。
    day = data.day or data.cutoff or data.fetched.date()
    # 采集时间保留在原快照中，单独刷新时间不构成新的事实版本。
    snapshot = data.model_dump(mode="json", exclude={"fetched"})
    if data.holding:
        snapshot["holding"]["record"].pop("collected_at", None)
    key = json_digest(["deep-facts-v10", snapshot])
    try:
        with store.con as con:
            con.execute("""CREATE TABLE IF NOT EXISTS deep_facts (
                id TEXT PRIMARY KEY, created TEXT NOT NULL, snapshot BLOB NOT NULL, markdown BLOB NOT NULL)""")
            con.execute(
                "INSERT OR IGNORE INTO deep_facts VALUES(?,?,?,?)",
                (
                    key,
                    data.fetched.isoformat(),
                    zlib.compress(data.model_dump_json().encode()),
                    zlib.compress(markdown.encode()),
                ),
            )
    except sqlite3.Error as exc:
        logging.getLogger(__name__).warning("事实快照未保存 %s", exc)
        markdown += "\n**本次未存档。**\n"
    # 局部来源故障不能覆盖先前同日完整的事实报告。
    # 历史原报整批未核实的原因已在第 40 项说明，不能覆盖同日有原报的报告。
    missing_releases = (
        data.releases and data.releases.excluded and not data.releases.periods
    )
    suffix = "facts-partial" if data.gaps or missing_releases else "facts"
    path = output / f"{security.market}-{security.symbol}-{day}-{suffix}.md"
    _write(path, markdown)
    return path


def generate(code: str, output: Path, state: Path, *, facts_only: bool = False) -> Path:
    # 在同一研究时限内识别标的、准备证据并生成最新研报，异常由入口转换为对应的失败结果。
    security = identify(code)
    code = security.symbol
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
            if facts_only or security.market != "CN" or security.venue == "XBSE":
                return _facts_report(security, state, output, store, deadline)
            prune_failures(state)
            try:
                data = Batch(store, Sources(runtime, deadline, state)).read(
                    code, datetime.now(CHINA)
                )
                report = Report(data).build()
                markdown = report["markdown"]
                check_deadline()
            except OutsideIndex:
                return _facts_report(security, state, output, store, deadline)
            except (TimeoutError, ValueError, ProviderRequestError) as exc:
                previous = store.previous(code)
                note = f" 上次完整报告日期为 {previous}。" if previous else ""
                raise ValueError(f"{exc}。未生成最新报告。{note}") from exc
            day = str(data.stock.snapshot.as_of)
            tag = "partial" if data.issues else "latest"
            path = output / f"{code}-{day}-{tag}.md"
            archived = False
            try:
                archive(store, data, report, datetime.now(CHINA))
                archived = True
            except (ValueError, TypeError, sqlite3.Error, OSError) as exc:
                logging.getLogger(__name__).warning("深度分析写入存档失败 %s", exc)
                markdown += "\n**本次未存档，不能用于前瞻验证。**\n"
            _write(path, markdown)
            if archived and not data.issues:
                store.publish(code, day, markdown)
            return path
    except Timeout as exc:
        raise ValueError("正在更新其他研究报告，请稍后重试") from exc


def main() -> int:
    # 解析研究报告命令行参数，再进入对应标的的报告生成流程。
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("code", help="六位 A 股、五位港股或美股代码")
    parser.add_argument(
        "--facts", action="store_true", help="只核对三市场事实，跳过指数成分和五类判断"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("reports/stock"),
        help="Markdown 输出目录，默认 reports/stock",
    )
    args = parser.parse_args()
    try:
        path = generate(
            args.code,
            args.output,
            runtime_path(Path(".stock_robot"), "latest-research"),
            facts_only=args.facts,
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"生成失败　{exc}", file=sys.stderr)
        return 1
    if path.name.endswith("-partial.md"):
        print("部分资料未取得，已在报告中注明限制。", file=sys.stderr)
    print(path.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
