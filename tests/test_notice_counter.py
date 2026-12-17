"""Fresh Telegram notice_id and journal poll-spam guards."""

import json
import shutil
from unittest.mock import Mock

import pytest

from app.cleanup import reconcile_deleted_torrents
from app.journal import Journal
from app.notifier import format_notice
from app.quarantine import fingerprint


H = "d" * 40


@pytest.fixture
def journal(tmp_path):
    instance = Journal(tmp_path / "journal.sqlite3")
    yield instance
    instance.close()


def test_notice_ids_start_at_one_and_increment(journal):
    journal.event(H, "/a.mkv", "done", "first")
    journal.event(H, "/b.mkv", "failed", "second")
    journal.event(H, "/c.mkv", "review", "third")
    rows = journal.db.execute(
        "SELECT notice_id, event FROM notification_outbox ORDER BY notice_id"
    ).fetchall()
    assert rows == [(1, "done"), (2, "failed"), (3, "review")]
    assert journal.db.execute(
        "SELECT value FROM notification_seq WHERE id=1"
    ).fetchone() == (3,)


def test_format_notice_prefers_notice_id():
    rendered = format_notice(
        dict(
            event_id=18600,
            notice_id=1,
            event="done",
            attempts=1,
            message="Torrent: abcde\nSource: -\nKept seeding",
        )
    )
    assert "Media Agent #1 · Complete" in rendered
    assert "#18600" not in rendered


def test_format_notice_falls_back_to_event_id_without_notice_id():
    rendered = format_notice(
        dict(
            event_id=44,
            event="review",
            attempts=1,
            message="Torrent: abcde\nSource: /downloads/x.mkv\nAudio missing",
        )
    )
    assert "Media Agent #44 · Needs review" in rendered


def test_unchanged_put_does_not_insert_event(journal):
    journal.put(H, "/movie.mkv", "planned", reason="waiting")
    journal.put(H, "/movie.mkv", "planned", reason="waiting")
    assert journal.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    journal.put(H, "/movie.mkv", "planned", reason="changed")
    assert journal.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2


def test_reconcile_does_not_reinsert_soft_missing_when_purged(journal, tmp_path):
    root = tmp_path / "downloads"
    root.mkdir()
    archive = root / "deleted"
    archive.mkdir()
    source = root / "Show" / "E01.mkv"
    playable = source.with_suffix(".mp4")
    source.parent.mkdir(parents=True)
    source.write_bytes(b"original")
    playable.write_bytes(b"playable")
    relocated = archive / H / "Show" / "E01.mkv"
    relocated.parent.mkdir(parents=True)
    relocated.write_bytes(b"original")
    journal.put(
        H,
        str(source),
        "done",
        action="remux",
        output=str(playable),
        metadata={
            "original": list(fingerprint(source)),
            "verified": list(fingerprint(playable)),
            "relocated": str(relocated),
            "library": str(playable),
            "promoted": True,
        },
    )
    with journal.db:
        journal.db.execute(
            "INSERT INTO retirements VALUES (?,?,?,?)",
            (H, str(archive / H), json.dumps([str(source)]), "completed"),
        )

    qbit = Mock()
    qbit.lookup.return_value = None
    shutil.rmtree(archive / H)

    cfg = dict(download_root=str(root), quarantine_root=str(archive))
    assert reconcile_deleted_torrents(qbit, cfg, journal) == 1
    assert journal.status(H, str(source)) == "purged"
    assert (
        journal.db.execute(
            "SELECT COUNT(*) FROM events WHERE event='cleanup_soft_missing'"
        ).fetchone()[0]
        == 1
    )

    # Stray library file can still be removed, but no new soft-missing event.
    playable.write_bytes(b"playable-again")
    assert reconcile_deleted_torrents(qbit, cfg, journal) == 1
    assert not playable.exists()
    assert (
        journal.db.execute(
            "SELECT COUNT(*) FROM events WHERE event='cleanup_soft_missing'"
        ).fetchone()[0]
        == 1
    )


def test_process_file_skips_repeat_missing_put(journal, tmp_path, monkeypatch):
    from app import main as app_main

    root = tmp_path / "downloads"
    root.mkdir()
    missing = root / "Gone.mkv"
    journal.put(H, str(missing), "missing", reason="Source not found")
    before = journal.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    updated_before = journal.get(H, str(missing))["updated_at"]

    cfg = dict(
        download_root=str(root),
        quarantine_root=str(root / "deleted"),
        process_enabled=True,
        finalize_enabled=True,
        retire_all_completed=True,
        review_over_bytes=10**12,
        min_free_bytes=1,
        ffmpeg_threads=2,
    )
    app_main.process_file(H, missing, cfg, journal, root, root / "deleted")
    assert journal.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == before
    assert journal.get(H, str(missing))["updated_at"] == updated_before


def test_claim_returns_notice_id(journal):
    journal.event(H, "/movie.mkv", "done", "ok")
    item = journal.claim_notification(timestamp=0)
    assert item["notice_id"] == 1
    assert item["event_id"] >= 1
    rendered = format_notice(item)
    assert "Media Agent #1 · Complete" in rendered
