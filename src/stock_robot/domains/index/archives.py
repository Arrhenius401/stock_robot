"""指数Markdown与结构快照的摘要绑定存档。"""
import hashlib
import json
import logging
import re
import uuid
from datetime import datetime
from pathlib import Path

from stock_robot.data.schemas import IndexReport

logger = logging.getLogger(__name__)


def index_archive_component(code: str) -> str:
    """旧代码保留原路径；带命名空间的代码使用不可与旧格式冲突的编码。"""
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", code):
        return code
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*:[A-Za-z0-9][A-Za-z0-9._-]*", code):
        return "~" + code.encode("utf-8").hex()
    raise ValueError("指数代码不适合存档")


def index_archive_symbol(component: str) -> str:
    """从目录名恢复命名空间代码；无法解码时保留原值。"""
    if not re.fullmatch(r"~(?:[0-9a-f]{2})+", component):
        return component
    try:
        code = bytes.fromhex(component[1:]).decode("utf-8")
        return code if index_archive_component(code) == component else component
    except (ValueError, UnicodeDecodeError):
        return component


def write_snapshot(report: IndexReport, path: Path, markdown: str) -> None:
    payload = report.model_dump(mode="json")
    from stock_robot.report.content import ReportText

    if isinstance(markdown, ReportText):
        payload["objective_report"] = markdown.document
    wrapper = {"schema_version": 1, "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(), "payload": payload}
    snapshot = path.with_suffix(".report.json")
    from stock_robot.report.formatter import _atomic_write
    _atomic_write(snapshot, json.dumps(wrapper, ensure_ascii=False, allow_nan=False).encode("utf-8"))


def update_index_report(report: IndexReport, path: Path, expected_token: str) -> None:
    """只更新绑定的指数存档，失败恢复原Markdown与结构快照。"""
    from stock_robot.domains.index.build_single import render_index_report_markdown
    from stock_robot.report.formatter import _atomic_write

    if path.suffix != ".md" or len(path.parents) < 4 or path.parents[2].name != "index" or path.parent.parent.name != index_archive_component(report.code):
        raise ValueError("指数报告路径无效")
    root = path.parents[3].resolve()
    snapshot = path.with_suffix(".report.json")
    if not path.resolve().is_relative_to(root) or snapshot.is_symlink():
        raise ValueError("指数报告路径越界")
    old_markdown = path.read_bytes()
    previous = load_index_snapshot(path, old_markdown.decode("utf-8"), report.code)
    # 同一冻结报告上次已写盘而会话写入失败时，允许幂等完成，不再覆盖或调用模型。
    if (report.commentary_status == "ready" and report.commentary_retry_id is None
            and previous is not None and IndexReport.model_validate(previous) == report):
        return
    if previous is None or previous.get("commentary_retry_id") != expected_token:
        raise ValueError("原存档已被其他批次替换，禁止覆盖")
    old_snapshot = snapshot.read_bytes() if snapshot.exists() else None
    markdown = render_index_report_markdown(report)
    try:
        write_snapshot(report, path, markdown)
        _atomic_write(path, markdown.encode("utf-8"))
    except (OSError, ValueError, TypeError):
        _atomic_write(path, old_markdown)
        if old_snapshot is not None:
            _atomic_write(snapshot, old_snapshot)
        elif snapshot.exists():
            snapshot.unlink()
        raise


def save_index_report(report: IndexReport, output_dir: Path | None = None) -> Path:
    # 先把指数报告渲染成 Markdown，再将对应结构化内容一起交给归档流程。
    from stock_robot.domains.index.build_single import render_index_report_markdown
    from stock_robot.domains.index.commentary import commentary_store
    from stock_robot.report.formatter import _atomic_write

    markdown = render_index_report_markdown(report)
    component = index_archive_component(report.code)
    root = output_dir or Path("reports")
    now = datetime.now().astimezone()
    directory = root / "index" / component / now.strftime("%Y-%m")
    if not directory.resolve().is_relative_to(root.resolve()):
        raise ValueError("指数报告路径越界")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{component}_{now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex}.md"
    _atomic_write(path, markdown.encode("utf-8"))
    snapshot_written = True
    try:
        write_snapshot(report, path, markdown)
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("指数结构快照保存失败，保留Markdown: %s", exc)
        snapshot_written = False
    record = commentary_store.get(report.commentary_retry_id or "")
    if record and snapshot_written:
        record.output_path = path.resolve()
    return path


def load_index_snapshot(path: Path, markdown: str, symbol: str) -> dict | None:
    # 读取指数结构化存档前校验正文与标的一致性，历史文件不可用时交由原文展示路径处理。
    try:
        snapshot = path.with_suffix(".report.json")
        if snapshot.is_symlink():
            raise ValueError("快照符号链接不允许")
        wrapper = json.loads(snapshot.read_text(encoding="utf-8"))
        if not isinstance(wrapper, dict) or type(wrapper.get("schema_version")) is not int or wrapper["schema_version"] != 1:
            raise ValueError("指数快照包装无效")
        if wrapper.get("markdown_sha256") != hashlib.sha256(markdown.encode()).hexdigest():
            raise ValueError("指数Markdown摘要不匹配")
        payload = wrapper.get("payload")
        if not isinstance(payload, dict) or payload.get("code") != symbol or payload.get("report_version") != 2:
            raise ValueError("指数代码或版本不匹配")
        if payload.get("objective_report") is not None:
            from stock_robot.report.content import validate_content
            validate_content(payload["objective_report"])
        json.dumps(payload, allow_nan=False)
        return IndexReport.model_validate(payload).model_dump(mode="json")
    except (OSError, ValueError, TypeError) as exc:
        logger.debug("指数快照不可用，保留Markdown: %s", exc)
        return None
