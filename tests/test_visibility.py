"""Visibility: skip-once, queued heartbeats, Telegram runtime/compute line."""

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.journal import Journal
from app.publisher import (
    completion_summary,
    format_compute,
    format_duration,
    runtime_summary,
)


H = "c" * 40


@pytest.fixture
def journal(tmp_path):
    instance = Journal(tmp_path / "state.sqlite3")
    yield instance
    instance.close()


@pytest.fixture(autouse=True)
def clear_skip_cache():
    from app import main as app_main

    app_main._skip_non_video_seen.clear()
    yield
    app_main._skip_non_video_seen.clear()


def test_format_duration_and_compute_units():
    assert format_duration(45) == "45s"
    assert format_duration(723) == "12m 3s"
    assert format_duration(22440) == "6h 14m"
    assert format_duration(93600) == "1d 2h"
    assert format_compute(48) == "~48 CPU-s"
    assert format_compute(48 * 60) == "~48 CPU-min"
    assert format_compute(12.5 * 3600) == "~12.5 CPU-h"


def test_completion_summary_includes_runtime_from_metadata():
    files = [
        dict(
            source="/downloads/The Jungle Book.mkv",
            action="transcode",
            status="done",
            metadata={"duration_seconds": 22440, "threads": 2},
        )
    ]
    summary = completion_summary(files, kept_seeding=True)
    assert "Runtime: 6h 14m · Compute: ~12.5 CPU-h (2 threads)" in summary
    assert summary.endswith(
        "Runtime: 6h 14m · Compute: ~12.5 CPU-h (2 threads)"
    )


def test_completion_summary_sums_multi_file_durations():
    files = [
        dict(
            source="/downloads/Show/E01.mkv",
            action="remux",
            status="done",
            metadata={"duration_seconds": 30, "threads": 2},
        ),
        dict(
            source="/downloads/Show/E02.mkv",
            action="remux",
            status="done",
            metadata={"duration_seconds": 45, "threads": 2},
        ),
    ]
    summary = completion_summary(files, kept_seeding=True)
    assert "Runtime: 1m 15s · Compute: ~2.5 CPU-min (2 threads)" in summary


def test_completion_summary_falls_back_to_job_timestamps():
    start = datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc)
    end = start + timedelta(hours=1, minutes=30)
    files = [
        dict(
            source="/downloads/Movie.mkv",
            action="transcode",
            status="done",
            started_at=start.isoformat(),
            completed_at=end.isoformat(),
            metadata={"threads": 2},
        )
    ]
    summary = completion_summary(files, kept_seeding=True)
    assert "Runtime: 1h 30m · Compute: ~3 CPU-h (2 threads)" in summary


def test_completion_summary_omits_runtime_without_timing():
    files = [
        dict(
            source="/downloads/Movie.mkv",
            action="copy",
            status="done",
            metadata={},
        )
    ]
    summary = completion_summary(files, kept_seeding=True)
    assert "Runtime:" not in summary
    assert "Compute:" not in summary


def test_format_notice_keeps_runtime_line():
    from app.notifier import format_notice

    detail = completion_summary(
        [
            dict(
                source="/downloads/Show/E01.mkv",
                action="transcode",
                status="done",
                metadata={"duration_seconds": 90, "threads": 2},
            )
        ],
        kept_seeding=True,
    )
    message = f"Torrent: {'a' * 40}\nSource: -\n{detail}"
    rendered = format_notice(
        dict(event_id=7, event="done", attempts=1, message=message)
    )
    assert "Runtime: 1m 30s" in rendered
    assert "Compute: ~3 CPU-min (2 threads)" in rendered
    assert "Media Agent #7 · Complete" in rendered


def test_skip_non_video_logged_once_with_extension_summary(journal, tmp_path, caplog):
    from app import main as app_main

    root = tmp_path / "downloads"
    album = root / "Album"
    album.mkdir(parents=True)
    (album / "a.mp3").write_bytes(b"1")
    (album / "b.mp3").write_bytes(b"2")
    (album / "cover.jpg").write_bytes(b"img")
    qbit = Mock()
    entries = [
        {"name": "Album/a.mp3", "priority": 1},
        {"name": "Album/b.mp3", "priority": 1},
        {"name": "Album/cover.jpg", "priority": 1},
    ]
    qbit.files.return_value = entries
    torrent = {
        "hash": H,
        "name": "VA - Parisian Cafe MP3",
        "save_path": str(root),
        "state": "uploading",
        "progress": 1,
        "amount_left": 0,
    }
    cfg = dict(
        download_root=str(root),
        quarantine_root=str(root / "deleted"),
        process_enabled=True,
        finalize_enabled=True,
        retire_all_completed=True,
    )
    with caplog.at_level(logging.INFO, logger="media-agent"):
        app_main.process_torrent(qbit, torrent, cfg, journal)
        app_main.process_torrent(qbit, torrent, cfg, journal)
    matches = [
        record
        for record in caplog.records
        if "skip_non_video" in record.getMessage()
    ]
    assert len(matches) == 1
    text = matches[0].getMessage()
    assert f"hash={H}" in text
    assert "name=VA - Parisian Cafe MP3" in text
    assert "extensions={.jpg:1,.mp3:2}" in text


def test_skip_non_video_relogs_when_extensions_change(journal, tmp_path, caplog):
    from app import main as app_main

    root = tmp_path / "downloads"
    album = root / "Album"
    album.mkdir(parents=True)
    (album / "a.mp3").write_bytes(b"1")
    qbit = Mock()
    torrent = {
        "hash": H,
        "name": "Album",
        "save_path": str(root),
        "state": "uploading",
        "progress": 1,
        "amount_left": 0,
    }
    cfg = dict(
        download_root=str(root),
        quarantine_root=str(root / "deleted"),
        process_enabled=True,
        finalize_enabled=True,
        retire_all_completed=True,
    )
    qbit.files.return_value = [{"name": "Album/a.mp3", "priority": 1}]
    with caplog.at_level(logging.INFO, logger="media-agent"):
        app_main.process_torrent(qbit, torrent, cfg, journal)
        (album / "b.flac").write_bytes(b"2")
        qbit.files.return_value = [
            {"name": "Album/a.mp3", "priority": 1},
            {"name": "Album/b.flac", "priority": 1},
        ]
        app_main.process_torrent(qbit, torrent, cfg, journal)
    matches = [
        record
        for record in caplog.records
        if "skip_non_video" in record.getMessage()
    ]
    assert len(matches) == 2
    assert "extensions={.mp3:1}" in matches[0].getMessage()
    assert "extensions={.flac:1,.mp3:1}" in matches[1].getMessage()


def test_queued_worker_heartbeat_logs_partial_size(journal, tmp_path, monkeypatch, caplog):
    from app import main as app_main

    root = tmp_path / "downloads"
    movie = root / "Movie"
    movie.mkdir(parents=True)
    source = movie / "Movie.mkv"
    source.write_bytes(b"original-video")
    submitted = []

    def fake_probe(_path):
        return {"streams": [{"codec_type": "video"}, {"codec_type": "audio"}]}

    def fake_submit(_root, directory, src, action, candidate):
        submitted.append((directory, src, action, candidate))
        partial = directory / "output.partial.mp4"
        if not partial.exists():
            partial.write_bytes(b"x" * 4096)

    monkeypatch.setattr(app_main, "probe", fake_probe)
    monkeypatch.setattr(
        app_main, "decision", lambda *args, **kwargs: ("transcode", "needs h264")
    )
    monkeypatch.setattr(app_main, "submit", fake_submit)

    cfg = dict(
        download_root=str(root),
        quarantine_root=str(root / "deleted"),
        process_enabled=True,
        finalize_enabled=True,
        retire_all_completed=True,
        review_over_bytes=10**12,
        min_free_bytes=1,
        ffmpeg_threads=2,
        worker_jobs=True,
    )
    with caplog.at_level(logging.INFO, logger="media-agent"):
        app_main.process_file(H, source, cfg, journal, root, root / "deleted")
        assert journal.status(H, str(source)) == "queued"
        assert journal.get(H, str(source))["started_at"]
        app_main.process_file(H, source, cfg, journal, root, root / "deleted")

    heartbeats = [
        record.getMessage()
        for record in caplog.records
        if "worker heartbeat" in record.getMessage()
    ]
    assert len(heartbeats) == 1
    assert f"hash={H}" in heartbeats[0]
    assert "file=Movie.mkv" in heartbeats[0]
    assert "action=transcode" in heartbeats[0]
    assert "partial=4096" in heartbeats[0]
    assert len(submitted) == 2


def test_queued_sets_started_at_once(journal):
    journal.put(H, "/downloads/a.mkv", "queued", action="transcode", reason="start")
    first = journal.get(H, "/downloads/a.mkv")["started_at"]
    assert first
    journal.put(H, "/downloads/a.mkv", "queued", action="transcode", reason="again")
    second = journal.get(H, "/downloads/a.mkv")["started_at"]
    assert second == first
    journal.put(
        H,
        "/downloads/a.mkv",
        "validated",
        action="transcode",
        reason="ok",
        metadata={"duration_seconds": 12, "threads": 2},
    )
    assert journal.get(H, "/downloads/a.mkv")["started_at"] == first


def test_worker_receipt_includes_duration_and_threads(tmp_path, monkeypatch):
    from app import worker

    source = tmp_path / "clip.mkv"
    source.write_bytes(b"src")
    directory = tmp_path / "work"
    directory.mkdir()
    output = directory / "output.mp4"

    monkeypatch.setattr(
        worker,
        "probe",
        lambda _path: {"streams": [{"codec_type": "video"}, {"codec_type": "audio"}]},
    )
    monkeypatch.setattr(worker, "fingerprint", lambda _path: [len(_path.read_bytes()), "a" * 64])

    def fake_convert(src, dest, action, threads):
        assert threads == 2
        dest.write_bytes(b"out")

    monkeypatch.setattr(worker, "convert", fake_convert)
    monkeypatch.setattr(worker, "validate", lambda *_args: None)

    worker.run(source, directory, "transcode", None, 2)
    receipt = json.loads((directory / "validated.json").read_text())
    assert receipt["threads"] == 2
    assert receipt["duration_seconds"] >= 0
    assert receipt["action"] == "transcode"
