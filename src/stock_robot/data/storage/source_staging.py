"""大文件暂存。独占目录内串行写入，恢复以业务库的已提交凭据为准。"""

import logging
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TypeVar
from uuid import uuid4

from filelock import FileLock

from stock_robot.data.storage import source_files
from stock_robot.data.storage.source_files import (
    SourceFilePublisher,
    SourceFileReceipt,
    cleanup_source_file,
    file_identity,
    keep_failure,
    prune_failures,
    stream_source,
)

T = TypeVar("T")
logger = logging.getLogger(__name__)
_PART = re.compile(r"([0-9a-f]{32})-(\d+)-(\d+)\.part")
_COMPLETE = re.compile(r"[0-9a-f]{32}\.source")


@dataclass(frozen=True)
class AuditEntry:
    path: Path
    status: str
    size: int
    digest: str | None = None
    references: tuple[str, ...] = ()


class SourceStaging:
    """只接管本组件创建的临时文件。外部文件、共享归档只读。"""

    def __init__(self, folder: Path):
        self.folder = folder.resolve()
        self.root = self.folder / "source-staging"
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = FileLock(str(self.folder / "source-staging.lock"), timeout=30)
        self._check_root()

    def _check_root(self):
        if self.root.resolve() != self.root:
            raise ValueError("暂存目录不能指向其他位置")

    def ingest(
        self,
        chunks: Iterable[bytes],
        *,
        source: str,
        limit: int,
        parse: Callable[[Path, SourceFileReceipt], T],
        publish: SourceFilePublisher[T],
        magic: bytes = b"",
        expected_size: int | None = None,
        expected_sha: str | None = None,
        references: Callable[[Path], tuple[str, ...]] | None = None,
    ) -> T:
        # 在写锁内完成采集产物与索引的登记，避免并发导入交叉覆盖同一批次。
        with self.lock:
            self._check_root()
            prune_failures(self.folder)
            token = uuid4().hex
            target = self.root / (token + ".source")
            # 先创建可识别的空残片。写入任何业务字节之前绑定设备与文件编号。
            empty = self.root / (token + ".empty.part")
            with empty.open("xb") as handle:
                stat = os.fstat(handle.fileno())
            part = self.root / f"{token}-{stat.st_dev}-{stat.st_ino}.part"
            empty.rename(part)
            try:
                with part.open("r+b") as handle:
                    if not self._is_partial(part) or not os.path.samestat(
                        os.fstat(handle.fileno()), stat
                    ):
                        raise ValueError("临时文件不再独占")
                    receipt = stream_source(
                        chunks,
                        handle,
                        magic=magic,
                        limit=limit,
                        expected_size=expected_size,
                    )
                if expected_sha is not None and receipt.sha256 != expected_sha:
                    raise ValueError("文件摘要不符")
                if not self._is_partial(part) or target.exists() or target.is_symlink():
                    raise ValueError("临时文件归属冲突")
                part.rename(target)
            finally:
                if self._is_partial(part):
                    part.unlink(missing_ok=True)
            receipt = replace(
                receipt, owned_path=target, identity=file_identity(target.stat())
            )
            try:
                parsed = parse(target, receipt)
            except (ValueError, TimeoutError) as exc:
                # 完整但不可解析的文件只按诊断预算保留，未进入提交阶段。
                if (
                    target.is_symlink()
                    or target.resolve() != target
                    or SourceFileReceipt.inspect(target, owned=True) != receipt
                ):
                    raise ValueError("诊断前原件被替换") from exc
                sample = keep_failure(
                    self.folder,
                    source,
                    type(exc).__name__ + ":" + str(exc)[:80],
                    target,
                )
                if sample is None and receipt.size <= source_files.MAX_SAMPLE_BYTES:
                    logger.warning("诊断写入失败，保留待核原件 %s", target)
                elif references is None or not references(target):
                    # 单件已超过整个诊断预算时只记录原因，不另留超限副本。
                    cleanup_source_file(receipt)
                raise
            if SourceFileReceipt.inspect(target, owned=True) != receipt:
                raise ValueError("解析期间原件被替换")
            committed = publish(parsed, receipt)
            if committed != receipt:
                raise ValueError("入库凭据与本次采集原件不一致")
            if references is None or not references(target):
                cleanup_source_file(committed)
            return parsed

    def _is_partial(self, path: Path) -> bool:
        match = _PART.fullmatch(path.name)
        if (
            not match
            or path.is_symlink()
            or not path.is_file()
            or path.resolve() != path
        ):
            return False
        info = path.stat()
        return info.st_nlink == 1 and (info.st_dev, info.st_ino) == tuple(
            map(int, match.groups()[1:])
        )

    def audit(
        self,
        lookup: Callable[[Path], SourceFileReceipt | None],
        references: Callable[[Path], tuple[str, ...]],
        *,
        recover: bool = False,
    ) -> list[AuditEntry]:
        """默认只审计。恢复调用方从原提交库读取凭据和业务引用，不接受文件名清单。"""
        results = []
        with self.lock:
            self._check_root()
            for path in sorted(self.root.iterdir()):
                if path.is_symlink() or not path.is_file() or path.resolve() != path:
                    results.append(AuditEntry(path, "非独占路径", 0))
                    continue
                info = path.stat()
                refs = references(path)
                digest = None
                if refs or info.st_nlink != 1:
                    status = "仍有引用"
                elif self._is_partial(path):
                    status = "中断残片"
                    if (
                        recover
                        and path.resolve() == path
                        and not path.is_symlink()
                        and file_identity(path.stat()) == file_identity(info)
                    ):
                        path.unlink()
                        status = "已回收残片"
                elif _COMPLETE.fullmatch(path.name):
                    receipt = lookup(path)
                    actual = SourceFileReceipt.inspect(path, owned=True)
                    digest = actual.sha256
                    if not receipt:
                        status = "无提交凭据"
                    elif receipt != actual:
                        status = "凭据不符"
                    elif recover:
                        cleanup_source_file(receipt)
                        status = "清理待重试" if path.exists() else "已清理"
                    else:
                        status = "可清理"
                else:
                    status = "归属不明"
                results.append(AuditEntry(path, status, info.st_size, digest, refs))
        return results
