"""Save a reviewed image with a recoverable, verified file replacement."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from shutil import copy2
from uuid import UUID, uuid4

from app.core.image_io import (
    OUTPUT_DIRECTORY_NAME,
    allocate_output_path,
    copy_verified_image_atomic,
)
from app.core.job_store import JobStore, StoredJob

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OutputSnapshot:
    path: Path
    inode: int
    device: int
    modified_ns: int
    digest: str


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot_output(path: Path | None) -> OutputSnapshot | None:
    if path is None:
        return None
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("结果路径是链接或非常规文件，请另存为新结果。")
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("结果路径是重解析点，请另存为新结果。")
    return OutputSnapshot(path, info.st_ino, info.st_dev, info.st_mtime_ns, _digest(path))


def _validate_target(store: JobStore, job: StoredJob, output: Path) -> None:
    source = job.source.absolute()
    expected_directory = source.parent.resolve() / OUTPUT_DIRECTORY_NAME
    pattern = re.escape(source.stem) + r"_clean(?:_[0-9]+)?" + re.escape(source.suffix)
    if (
        output.parent.resolve() != expected_directory
        or not re.fullmatch(pattern, output.name, re.IGNORECASE)
        or output.resolve() == source.resolve()
    ):
        raise ValueError("结果路径无法安全覆盖，请另存为新结果。")
    resolved = output.resolve()
    if any(path.resolve() == resolved for path in store.related_file_paths(job.id)):
        raise ValueError("该文件也被其他任务使用，请另存为新结果。")
    if job.post_processed_output:
        post_output = Path(job.post_processed_output)
        if post_output != output and post_output.resolve() == resolved:
            raise ValueError("交付副本与消除结果共用文件，请另存为新结果。")


@dataclass(frozen=True, slots=True)
class _Replacement:
    job_id: str
    revision: str
    output_path: str
    old_digest: str
    new_digest: str

    @property
    def output(self) -> Path:
        return Path(self.output_path)

    def sibling(self, kind: str) -> Path:
        name = f".adjustment-{self.revision}-{kind}{self.output.suffix}"
        return self.output.with_name(name)


def _sync(path: Path) -> None:
    with path.open("r+b") as stream:
        os.fsync(stream.fileno())


def _recover(store: JobStore, journal: Path) -> None:
    if not journal.is_file():
        return
    change = _Replacement(**json.loads(journal.read_text(encoding="utf-8")))
    if str(UUID(change.revision)) != change.revision:
        raise ValueError("保存恢复记录无效。")
    job = store.get_job(change.job_id)
    if job.output is None or job.output.absolute() != change.output:
        raise ValueError("待恢复的结果与任务记录不一致。")
    _validate_target(store, job, change.output)
    latest = store.latest_mask_revision_entry(job.id)
    committed = latest is not None and latest[0] == change.revision
    current = snapshot_output(change.output)
    backup = change.sibling("backup")
    if current is None:
        raise ValueError("待恢复的结果文件已丢失。")
    expected = change.new_digest if committed else change.old_digest
    if current.digest != expected:
        previous = snapshot_output(backup)
        if (
            committed
            or current.digest != change.new_digest
            or (previous is None or previous.digest != change.old_digest)
        ):
            raise ValueError("结果文件在保存中断后发生变化，已保留恢复文件。")
        os.replace(backup, change.output)
    backup.unlink(missing_ok=True)
    change.sibling("new").unlink(missing_ok=True)
    journal.unlink()


def recover_adjustment_result(store: JobStore, journal: Path) -> None:
    if journal.exists():
        with store.adjustment_write():
            _recover(store, journal)


def _replace_output(
    store: JobStore,
    journal: Path,
    job: StoredJob,
    expected: OutputSnapshot,
    rendered: Path,
) -> _Replacement:
    output = expected.path.absolute()
    _validate_target(store, job, output)
    if snapshot_output(expected.path) != expected:
        raise ValueError("消除结果已变更，请重新打开任务或另存为新结果。")
    change = _Replacement(job.id, str(uuid4()), str(output), expected.digest, _digest(rendered))
    staged = change.sibling("new")
    backup = change.sibling("backup")
    pending = journal.with_suffix(".tmp")
    try:
        pending.write_text(json.dumps(asdict(change)), encoding="utf-8")
        _sync(pending)
        os.replace(pending, journal)
        copy_verified_image_atomic(rendered, staged)
        copy2(output, backup)
        _sync(staged)
        _sync(backup)
        if _digest(backup) != expected.digest or snapshot_output(expected.path) != expected:
            raise ValueError("消除结果已变更，请重新打开任务或另存为新结果。")
        os.replace(staged, output)
        return change
    finally:
        if not journal.exists():
            staged.unlink(missing_ok=True)
            backup.unlink(missing_ok=True)
            pending.unlink(missing_ok=True)


def save_reviewed_result(
    store: JobStore,
    journal: Path,
    identifier: str,
    revision: str,
    rendered: Path,
    commands: Sequence[Mapping[str, object]],
    elapsed_seconds: float,
    *,
    expected: OutputSnapshot | None,
) -> Path:
    created: Path | None = None
    try:
        with store.adjustment_write():
            _recover(store, journal)
            job = store.get_job(identifier)
            latest = store.latest_mask_revision_entry(identifier)
            if (latest[0] if latest else "base") != revision:
                raise ValueError("这张照片已更新，请重新打开后再调整。")
            if expected is not None:
                if job.output != expected.path:
                    raise ValueError("任务的消除结果已变更，请重新打开后再调整。")
                change = _replace_output(store, journal, job, expected, rendered)
                output = change.output
                revision_id = change.revision
            else:
                folder = job.source.absolute().parent / OUTPUT_DIRECTORY_NAME
                if folder.resolve() != folder.parent.resolve() / OUTPUT_DIRECTORY_NAME:
                    raise ValueError("结果文件夹指向其他位置，无法安全保存。")
                while True:
                    output = allocate_output_path(job.source)
                    try:
                        created = copy_verified_image_atomic(rendered, output)
                        break
                    except FileExistsError:
                        continue
                revision_id = None
            store.record_adjustment_result(
                identifier,
                output,
                commands,
                elapsed_seconds=elapsed_seconds,
                revision_id=revision_id,
                clear_post_processed=True,
            )
    except Exception:
        if created is not None:
            created.unlink(missing_ok=True)
        recover_adjustment_result(store, journal)
        raise
    try:
        recover_adjustment_result(store, journal)
    except Exception:
        LOGGER.exception("Saved result, but could not clean up replacement recovery files")
    return output
