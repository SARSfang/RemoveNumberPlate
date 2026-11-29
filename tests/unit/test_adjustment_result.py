from pathlib import Path
from sys import platform

import pytest
from PIL import Image

from app.core import adjustment_result
from app.core.adjustment_result import (
    recover_adjustment_result,
    save_reviewed_result,
    snapshot_output,
)
from app.core.image_io import allocate_output_path
from app.core.job_store import JobStore
from app.domain.job import JobStatus
from app.domain.result import ProcessingResult


@pytest.fixture
def photos(tmp_path: Path) -> tuple[Path, Path, Path]:
    source = tmp_path / "原片.jpg"
    output = allocate_output_path(source)
    output.parent.mkdir()
    staged = tmp_path / "预览.jpg"
    for path, color in [(source, "white"), (output, "black"), (staged, "red")]:
        Image.new("RGB", (48, 32), color).save(path)
    return source, output, staged


@pytest.mark.parametrize("interrupted", [False, True])
def test_replacement_recovers_file_and_history_after_failure(
    tmp_path: Path,
    photos: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    interrupted: bool,
) -> None:
    source, output, staged = photos
    original_bytes, old_result = source.read_bytes(), output.read_bytes()
    database = tmp_path / "jobs.sqlite3"
    journal = tmp_path / "jobs.adjustment.json"
    error_type = KeyboardInterrupt if interrupted else RuntimeError

    def fail_record(*_args, **_kwargs):
        assert output.read_bytes() == staged.read_bytes()
        raise error_type("simulated commit failure")

    with JobStore(database) as store:
        job = store.create_job(source)
        store.record_result(job, ProcessingResult(output, 0.1, status=JobStatus.COMPLETED))
        monkeypatch.setattr(store, "record_adjustment_result", fail_record)
        with pytest.raises(error_type, match="simulated commit failure"):
            save_reviewed_result(
                store,
                journal,
                job,
                "base",
                staged,
                [],
                0.2,
                expected=snapshot_output(output),
            )
    assert journal.exists() == interrupted
    with JobStore(database) as store:
        recover_adjustment_result(store, journal)
        assert store.get_job(job).output == output
        assert store.latest_mask_revision_entry(job) is None
    assert source.read_bytes() == original_bytes
    assert output.read_bytes() == old_result
    assert list(output.parent.iterdir()) == [output]
    assert not journal.exists()


def test_external_edit_rejects_replacement_but_allows_new_result(
    tmp_path: Path,
    photos: tuple[Path, Path, Path],
) -> None:
    source, output, staged = photos
    journal = tmp_path / "jobs.adjustment.json"
    expected = snapshot_output(output)
    Image.new("RGB", (48, 32), "yellow").save(output)
    updated = output.read_bytes()
    with JobStore(tmp_path / "jobs.sqlite3") as store:
        job = store.create_job(source)
        store.record_result(job, ProcessingResult(output, 0.1, status=JobStatus.COMPLETED))
        with pytest.raises(ValueError, match="已变更"):
            save_reviewed_result(store, journal, job, "base", staged, [], 0.2, expected=expected)
        assert output.read_bytes() == updated
        new = save_reviewed_result(store, journal, job, "base", staged, [], 0.2, expected=None)
        assert new.name == "原片_clean_2.jpg"
        assert new.read_bytes() == staged.read_bytes()
        assert store.get_job(job).output == new
        assert output.read_bytes() == updated


@pytest.mark.skipif(platform != "win32", reason="Windows denies replacing an open file")
def test_occupied_result_can_be_retried(
    tmp_path: Path,
    photos: tuple[Path, Path, Path],
) -> None:
    source, output, staged = photos
    journal = tmp_path / "jobs.adjustment.json"
    old = output.read_bytes()
    expected = snapshot_output(output)
    with JobStore(tmp_path / "jobs.sqlite3") as store:
        job = store.create_job(source)
        store.record_result(job, ProcessingResult(output, 0.1, status=JobStatus.COMPLETED))
        with output.open("rb") as opened:
            with pytest.raises(PermissionError):
                save_reviewed_result(
                    store, journal, job, "base", staged, [], 0.2, expected=expected
                )
            assert opened.read() == old
            assert store.latest_mask_revision_entry(job) is None
            assert not journal.exists()
        save_reviewed_result(store, journal, job, "base", staged, [], 0.2, expected=expected)
    assert output.read_bytes() == staged.read_bytes()


def test_source_or_result_shared_with_another_job_cannot_be_replaced(
    tmp_path: Path,
    photos: tuple[Path, Path, Path],
) -> None:
    source, output, staged = photos
    journal = tmp_path / "jobs.adjustment.json"
    old = output.read_bytes()
    with JobStore(tmp_path / "jobs.sqlite3") as store:
        job = store.create_job(source)
        store.record_result(job, ProcessingResult(output, 0.1, status=JobStatus.COMPLETED))
        store.create_job(output)
        with pytest.raises(ValueError, match="其他任务"):
            save_reviewed_result(
                store,
                journal,
                job,
                "base",
                staged,
                [],
                0.2,
                expected=snapshot_output(output),
            )
        assert output.read_bytes() == old


def test_restart_cleans_up_after_committed_replacement(
    tmp_path: Path,
    photos: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, output, staged = photos
    database = tmp_path / "jobs.sqlite3"
    journal = tmp_path / "jobs.adjustment.json"

    def interrupt_cleanup(*_args) -> None:
        raise KeyboardInterrupt

    with JobStore(database) as store:
        job = store.create_job(source)
        store.record_result(job, ProcessingResult(output, 0.1, status=JobStatus.COMPLETED))
        with monkeypatch.context() as patch:
            patch.setattr(adjustment_result, "recover_adjustment_result", interrupt_cleanup)
            with pytest.raises(KeyboardInterrupt):
                save_reviewed_result(
                    store,
                    journal,
                    job,
                    "base",
                    staged,
                    [],
                    0.2,
                    expected=snapshot_output(output),
                )
    assert journal.is_file()
    with JobStore(database) as store:
        recover_adjustment_result(store, journal)
        assert store.latest_mask_revision_entry(job) is not None
    assert output.read_bytes() == staged.read_bytes()
    assert list(output.parent.iterdir()) == [output]
    assert not journal.exists()
