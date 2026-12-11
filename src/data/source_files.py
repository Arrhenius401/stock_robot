"""文件来源的解析、提交与原件清理。"""
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TypeVar

from filelock import FileLock, Timeout

logger = logging.getLogger(__name__)
RETENTION_SECONDS = 7 * 86400
MAX_SAMPLE_BYTES = 200 * 1024 * 1024
T = TypeVar("T")
T_contra = TypeVar("T_contra", contravariant=True)


@dataclass(frozen=True)
class SourceFileReceipt:
    sha256: str
    size: int
    owned_path: Path | None = None

    @classmethod
    def from_content(cls, content: bytes, owned_path: Path | None = None) -> "SourceFileReceipt":
        return cls(hashlib.sha256(content).hexdigest(), len(content), owned_path)


def json_digest(payload: object) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()


def publish_source_json(path: Path, payload: object) -> None:
    """序列化和写入完成后原子替换，保留读取器可用的旧快照。"""
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class SourceFilePublisher(Protocol[T_contra]):
    """在同一事务保存解析值和凭据，提交成功后返回该凭据。"""

    def __call__(self, parsed: T_contra, receipt: SourceFileReceipt, /) -> SourceFileReceipt: ...


def ingest_source_file(
    content: bytes, *,
    parse: Callable[[bytes, SourceFileReceipt], T],
    publish: SourceFilePublisher[T],
    owned_path: Path | None = None,
) -> T:
    """按解析、提交、清理的顺序处理来源文件。"""
    receipt = SourceFileReceipt.from_content(content, owned_path)
    parsed = parse(content, receipt)
    committed = publish(parsed, receipt)
    if committed != receipt:
        raise ValueError("入库凭据与本次采集原件不一致")
    cleanup_source_file(committed)
    return parsed


def cleanup_source_file(receipt: SourceFileReceipt) -> None:
    """凭已提交的记录清理原件。删除失败留待下次采集重试。"""
    path = receipt.owned_path
    if path is None:
        return
    try:
        if path.is_symlink() or path.resolve() != path:
            return
        content = path.read_bytes()
        if len(content) == receipt.size and hashlib.sha256(content).hexdigest() == receipt.sha256:
            path.unlink(missing_ok=True)
    except FileNotFoundError:
        return
    except OSError as error:
        logger.warning("采集原件清理稍后重试 %s：%s", path, error)


def _owned(path: Path) -> bool:
    return bool(re.fullmatch(r"[a-f0-9]{64}\.sample", path.name)) and not path.is_symlink() and path.is_file()


def _prune(folder: Path, reserve: int, exclude: Path | None = None) -> None:
    now = time.time()
    files = []
    # 调用者持有写锁，独占目录内的未发布临时文件只能来自已中断的写入。
    for pending in folder.glob("ingest-*.part"):
        if pending.is_file() and not pending.is_symlink():
            pending.unlink()
    for path in folder.glob("*.sample"):
        if _owned(path) and path != exclude:
            stat = path.stat()
            if now - stat.st_mtime >= RETENTION_SECONDS:
                path.unlink()
            else:
                files.append((stat.st_mtime, path, stat.st_size))
    total = sum(size for _, _, size in files) + reserve
    for _, path, size in sorted(files):
        if total <= MAX_SAMPLE_BYTES:
            break
        path.unlink()
        total -= size


def keep_failure(folder: Path, source: str, error_kind: str, content: bytes) -> Path | None:
    """原子发布诊断副本，诊断写入失败不覆盖原采集错误。"""
    root = folder / "source-diagnostics"
    try:
        root.mkdir(parents=True, exist_ok=True)
        if root.resolve() != folder.resolve() / "source-diagnostics":
            raise ValueError("诊断目录指向其他位置")
        key = hashlib.sha256(json.dumps([source, error_kind]).encode()).hexdigest()
        target = root / (key + ".sample")
        with FileLock(str(root / "write.lock"), timeout=5):
            if len(content) > MAX_SAMPLE_BYTES:
                _prune(root, 0)
                return None
            _prune(root, len(content), target)
            with tempfile.NamedTemporaryFile(dir=root, prefix="ingest-", suffix=".part", delete=False) as handle:
                temp = Path(handle.name)
            try:
                temp.write_bytes(content)
                os.replace(temp, target)
            finally:
                temp.unlink(missing_ok=True)
        return target
    except (OSError, Timeout, ValueError) as error:
        logger.warning("保留采集诊断失败 %s：%s", source, error)
        return None


def prune_failures(folder: Path) -> None:
    """在正常采集入口回收上次运行的过期样本和中断写入。"""
    root = folder / "source-diagnostics"
    if not root.is_dir() or root.resolve() != folder.resolve() / "source-diagnostics":
        return
    try:
        with FileLock(str(root / "write.lock"), timeout=1):
            _prune(root, 0)
    except (OSError, Timeout) as error:
        logger.warning("诊断目录回收稍后重试：%s", error)
