import json
import shutil
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.cleanup import reconcile_deleted_torrents
from app.journal import Journal
from app.publisher import publish_keep_seeding
from app.quarantine import fingerprint


H = "b" * 40


@pytest.fixture
def journal(tmp_path):
    j = Journal(tmp_path / "state.sqlite3")
    yield j
    j.close()


def ready_torrent(save_path):
    return {
        "hash": H,
        "save_path": str(save_path),
        "state": "uploading",
        "progress": 1,
        "amount_left": 0,
    }


def validated_pair(root, journal, names):
    entries = []
    sources = []
    for name in names:
        source = root / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(f"original-{source.name}".encode())
        output = source.with_suffix(".mp4")
        output.write_bytes(f"playable-{source.stem}".encode())
        journal.put(
            H,
            str(source),
            "validated",
            action="remux",
            reason="ok",
            output=str(output),
            metadata={
                "original": list(fingerprint(source)),
                "verified": list(fingerprint(output)),
            },
        )
        entries.append({"name": name, "priority": 1})
        sources.append(source)
    return entries, sources


def stub_qbit(torrent, entries):
    qbit = Mock()
    qbit.files.return_value = entries
    live = dict(torrent)

    def lookup(h):
        assert h == H
        return dict(live) if live.get("present", True) else None

    def set_location(h, location, *, confirmed=False, settle_seconds=90):
        assert confirmed is True
        current = Path(live["save_path"])
        destination = Path(location)
        for entry in qbit.files(h):
            source = current / entry["name"]
            target = destination / entry["name"]
            if source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(source), str(target))
        live["save_path"] = str(location)
        return dict(live)

    def stop(h, *, confirmed=False):
        assert confirmed is True
        live["state"] = "stoppedUP"

    def start(h, *, confirmed=False):
        assert confirmed is True
        live["state"] = "uploading"

    def remove_record_only(*args, **kwargs):
        raise AssertionError("keep-seeding must never remove the torrent record")

    qbit.lookup.side_effect = lookup
    qbit.set_location.side_effect = set_location
    qbit.stop.side_effect = stop
    qbit.start.side_effect = start
    qbit.remove_record_only.side_effect = remove_record_only
    qbit._live = live
    return qbit


def test_multi_video_keep_seeding_publishes_without_retirement(journal, tmp_path):
    root = tmp_path / "downloads"
    root.mkdir()
    archive = root / "deleted"
    entries, sources = validated_pair(
        root, journal, ["Show/E01.mkv", "Show/E02.mkv"]
    )
    torrent = ready_torrent(root)
    qbit = stub_qbit(torrent, entries)
    publish_keep_seeding(
        qbit, torrent, journal, root, archive,
        finalize_enabled=True, allow_torrent_retirement=True,
    )
    qbit.remove_record_only.assert_not_called()
    qbit.set_location.assert_called_once()
    assert Path(qbit.set_location.call_args.args[1]) == archive / H
    for source in sources:
        relocated = archive / H / source.relative_to(root)
        playable = source.with_suffix(".mp4")
        assert relocated.is_file()
        assert not source.exists()
        assert playable.is_file()
        assert playable.read_bytes() == f"playable-{source.stem}".encode()
        job = journal.get(H, str(source))
        assert job["status"] == "done"
        assert Path(job["metadata"]["relocated"]) == relocated
        assert Path(job["metadata"]["library"]) == playable
    state = journal.db.execute(
        "SELECT state FROM retirements WHERE torrent_hash=?", (H,)
    ).fetchone()[0]
    assert state == "completed"
    detail = journal.db.execute(
        "SELECT detail FROM events WHERE torrent_hash=? AND event='done'", (H,)
    ).fetchone()[0]
    assert "Kept seeding" in detail and "under quarantine" in detail
    assert not journal.db.execute(
        "SELECT 1 FROM events WHERE event='torrent_retired'"
    ).fetchone()


def test_resume_after_failed_setlocation_skips_rehash(journal, tmp_path, monkeypatch):
    """After relocate + setLocation 403, resume must setLocation before SHA work."""
    root = tmp_path / "downloads"
    root.mkdir()
    archive = root / "deleted"
    entries, sources = validated_pair(
        root, journal, ["Show/E01.mkv", "Show/E02.mkv"]
    )
    selected = [str(source) for source in sources]
    location = archive / H
    fingerprint_calls = []
    real_fingerprint = fingerprint

    def tracking_fingerprint(path, *args, **kwargs):
        fingerprint_calls.append(str(path))
        return real_fingerprint(path, *args, **kwargs)

    monkeypatch.setattr("app.publisher.fingerprint", tracking_fingerprint)

    for source in sources:
        target = location / source.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))
        playable = source.with_suffix(".mp4")
        job = journal.get(H, str(source))
        meta = dict(job["metadata"])
        meta["relocated"] = str(target)
        meta["library"] = str(playable)
        with journal.db:
            journal.db.execute(
                "UPDATE jobs SET status='quarantined', metadata=? WHERE torrent_hash=? AND source=?",
                (json.dumps(meta), H, str(source)),
            )
    with journal.db:
        journal.db.execute(
            "INSERT INTO retirements VALUES (?,?,?,?)",
            (H, str(root), json.dumps(selected), "seeding_pending"),
        )

    torrent = ready_torrent(root)
    qbit = stub_qbit(torrent, entries)
    # qBit still pointed at the old library root (setLocation never landed).
    assert qbit._live["save_path"] == str(root)

    fingerprints_at_set_location = []
    original_set_location = qbit.set_location.side_effect

    def set_location_and_count(h, location_arg, *, confirmed=False, settle_seconds=90):
        fingerprints_at_set_location.append(len(fingerprint_calls))
        return original_set_location(h, location_arg, confirmed=confirmed, settle_seconds=settle_seconds)

    qbit.set_location.side_effect = set_location_and_count
    publish_keep_seeding(
        qbit, dict(hash=H, save_path=str(root)), journal, root, archive,
        finalize_enabled=True, allow_torrent_retirement=True,
    )
    # Resume path size-checks only; SHA runs during promote, not before setLocation.
    assert fingerprints_at_set_location == [0]
    assert Path(qbit.set_location.call_args.args[1]) == location
    assert qbit._live["save_path"] == str(location)
    assert journal.db.execute(
        "SELECT state FROM retirements WHERE torrent_hash=?", (H,)
    ).fetchone()[0] == "completed"
    for source in sources:
        assert journal.status(H, str(source)) == "done"
        assert (root / source.relative_to(root).with_suffix(".mp4")).is_file()
    assert fingerprint_calls  # promote still verifies


def test_recovery_after_crash_during_promote(journal, tmp_path):
    root = tmp_path / "downloads"
    root.mkdir()
    archive = root / "deleted"
    entries, sources = validated_pair(
        root, journal, ["Show/E01.mkv", "Show/E02.mkv"]
    )
    torrent = ready_torrent(root)
    qbit = stub_qbit(torrent, entries)
    # Relocate manually and stop before promotion completes.
    selected = [str(source) for source in sources]
    location = archive / H
    staged = root / ".media-agent" / H / "staged"
    staged.mkdir(parents=True)
    for source in sources:
        target = location / source.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))
        playable = source.with_suffix(".mp4")
        job = journal.get(H, str(source))
        meta = dict(job["metadata"])
        meta["relocated"] = str(target)
        meta["library"] = str(playable)
        if source == sources[0]:
            # First episode already promoted to the library.
            output = playable
        else:
            # Second episode still staged; library final is absent.
            output = staged / playable.name
            output.write_bytes(playable.read_bytes())
            playable.unlink()
        with journal.db:
            journal.db.execute(
                "UPDATE jobs SET status='quarantined', output=?, metadata=? WHERE torrent_hash=? AND source=?",
                (str(output), json.dumps(meta), H, str(source)),
            )
    qbit._live["save_path"] = str(location)
    with journal.db:
        journal.db.execute(
            "INSERT INTO retirements VALUES (?,?,?,?)",
            (H, str(location), json.dumps(selected), "seeding_relocated"),
        )
    publish_keep_seeding(
        qbit, dict(hash=H, save_path=str(location)), journal, root, archive,
        finalize_enabled=True, allow_torrent_retirement=True,
    )
    for source in sources:
        assert (root / source.relative_to(root).with_suffix(".mp4")).is_file()
        assert journal.status(H, str(source)) == "done"
    qbit.remove_record_only.assert_not_called()


def test_pack_update_keeps_library_when_quarantine_remains(journal, tmp_path):
    root = tmp_path / "downloads"
    root.mkdir()
    archive = root / "deleted"
    entries, sources = validated_pair(
        root, journal, ["Show/E01.mkv", "Show/E02.mkv"]
    )
    torrent = ready_torrent(root)
    qbit = stub_qbit(torrent, entries)
    publish_keep_seeding(
        qbit, torrent, journal, root, archive,
        finalize_enabled=True, allow_torrent_retirement=True,
    )
    playables = [source.with_suffix(".mp4") for source in sources]
    for playable in playables:
        assert playable.is_file()
    qbit._live["present"] = False
    assert reconcile_deleted_torrents(qbit, dict(
        download_root=str(root), quarantine_root=str(archive),
    ), journal) == 0
    for playable in playables:
        assert playable.is_file()


def test_user_delete_with_files_removes_library(journal, tmp_path):
    root = tmp_path / "downloads"
    root.mkdir()
    archive = root / "deleted"
    entries, sources = validated_pair(
        root, journal, ["Show/E01.mkv", "Show/E02.mkv"]
    )
    torrent = ready_torrent(root)
    qbit = stub_qbit(torrent, entries)
    publish_keep_seeding(
        qbit, torrent, journal, root, archive,
        finalize_enabled=True, allow_torrent_retirement=True,
    )
    playables = [source.with_suffix(".mp4") for source in sources]
    shutil.rmtree(archive / H)
    qbit._live["present"] = False
    removed = reconcile_deleted_torrents(qbit, dict(
        download_root=str(root), quarantine_root=str(archive),
    ), journal)
    assert removed == 2
    for playable in playables:
        assert not playable.exists()
    for source in sources:
        assert journal.status(H, str(source)) == "purged"


def _done_notice_count(journal):
    return journal.db.execute(
        "SELECT COUNT(*) FROM events WHERE event='done'"
    ).fetchone()[0]


def test_partial_selection_repoll_does_not_renotify(journal, tmp_path):
    """Last three selected files publish once; later polls must stay quiet."""
    from app import main as app_main

    root = tmp_path / "downloads"
    root.mkdir()
    archive = root / "deleted"
    names = [
        "Pack/E01.mkv",
        "Pack/E02.mkv",
        "Pack/E03.mkv",
        "Pack/E04.mkv",
        "Pack/E05.mkv",
        "Pack/E06.mkv",
    ]
    entries, sources = validated_pair(root, journal, names[3:])
    entries = (
        [{"name": name, "priority": 0} for name in names[:3]]
        + entries
    )
    torrent = ready_torrent(root)
    qbit = stub_qbit(torrent, entries)
    cfg = dict(
        download_root=str(root),
        quarantine_root=str(archive),
        process_enabled=True,
        finalize_enabled=True,
        cleanup_enabled=True,
        retire_all_completed=True,
        review_over_bytes=10**12,
        min_free_bytes=1,
        ffmpeg_threads=1,
    )

    app_main.process_torrent(qbit, torrent, cfg, journal)
    assert _done_notice_count(journal) == 1
    for source in sources:
        assert journal.status(H, str(source)) == "done"
        assert source.with_suffix(".mp4").is_file()

    live = dict(hash=H, save_path=qbit._live["save_path"])
    app_main.process_torrent(qbit, live, cfg, journal)
    app_main.process_torrent(qbit, live, cfg, journal)

    assert _done_notice_count(journal) == 1
    for source in sources:
        assert journal.status(H, str(source)) == "done"
        assert journal.get(H, str(source))["reason"] != "Adopted published library output"
    assert journal.db.execute(
        "SELECT COUNT(*) FROM notification_outbox WHERE event='done'"
    ).fetchone()[0] == 1


def test_growing_pack_adopts_library_and_publishes_new_episode(journal, tmp_path, monkeypatch):
    from app import main as app_main

    root = tmp_path / "downloads"
    root.mkdir()
    archive = root / "deleted"
    entries, sources = validated_pair(
        root, journal, ["Show/E01.mkv", "Show/E02.mkv"]
    )
    torrent = ready_torrent(root)
    qbit = stub_qbit(torrent, entries)
    publish_keep_seeding(
        qbit, torrent, journal, root, archive,
        finalize_enabled=True, allow_torrent_retirement=True,
    )

    # New episode arrives while the torrent still seeds from quarantine.
    new_name = "Show/E03.mkv"
    new_source = archive / H / new_name
    new_source.parent.mkdir(parents=True, exist_ok=True)
    new_source.write_bytes(b"original-E03")
    staged = root / ".media-agent" / H / "work"
    # process_file will stage via worker; stub probe/decision/worker.
    entries = entries + [{"name": new_name, "priority": 1}]
    qbit.files.return_value = entries
    qbit._live["save_path"] = str(archive / H)

    def fake_probe(path):
        return {"streams": [{"codec_type": "video"}, {"codec_type": "audio"}]}

    def fake_run(src, directory, action, candidate, threads):
        directory.mkdir(parents=True, exist_ok=True)
        output = directory / "output.mp4"
        output.write_bytes(b"playable-E03")
        (directory / "validated.json").write_text(json.dumps({
            "source": str(src),
            "action": action,
            "candidate": "",
            "original": list(fingerprint(src)),
            "verified": list(fingerprint(output)),
        }))

    monkeypatch.setattr(app_main, "probe", fake_probe)
    monkeypatch.setattr(app_main, "decision", lambda *args, **kwargs: ("remux", "new episode"))
    monkeypatch.setattr(app_main.worker, "run", fake_run)

    cfg = dict(
        download_root=str(root),
        quarantine_root=str(archive),
        process_enabled=True,
        finalize_enabled=True,
        cleanup_enabled=True,
        retire_all_completed=True,
        review_over_bytes=10**12,
        min_free_bytes=1,
        ffmpeg_threads=1,
    )
    app_main.process_torrent(qbit, dict(hash=H, save_path=str(archive / H)), cfg, journal)

    lib_new = root / new_name
    playable_new = lib_new.with_suffix(".mp4")
    assert (archive / H / new_name).is_file()
    assert playable_new.is_file()
    assert playable_new.read_bytes() == b"playable-E03"
    assert (root / "Show" / "E01.mp4").is_file()
    assert (root / "Show" / "E02.mp4").is_file()
    assert journal.status(H, str(lib_new)) == "done"
    qbit.remove_record_only.assert_not_called()
    assert qbit.set_location.called
    notices = _done_notice_count(journal)
    app_main.process_torrent(qbit, dict(hash=H, save_path=qbit._live["save_path"]), cfg, journal)
    assert _done_notice_count(journal) == notices
    assert journal.status(H, str(sources[0])) == "done"
    assert journal.status(H, str(lib_new)) == "done"


def test_single_video_still_uses_finalize(journal, tmp_path, monkeypatch):
    from app import main as app_main

    root = tmp_path / "downloads"
    movie = root / "Movie"
    movie.mkdir(parents=True)
    source = movie / "Movie.mkv"
    source.write_bytes(b"original")
    (movie / "Movie.nfo").write_bytes(b"nfo")
    (movie / "Sample").mkdir()
    (movie / "Sample" / "sample.mkv").write_bytes(b"sample")
    journal.put(
        H, str(source), "validated", action="remux", output=str(movie / "Movie.mp4"),
        metadata={"original": list(fingerprint(source)), "verified": [1, "a" * 64]},
    )
    (movie / "Movie.mp4").write_bytes(b"playable")
    with journal.db:
        journal.db.execute(
            "UPDATE jobs SET metadata=? WHERE torrent_hash=?",
            (json.dumps({
                "original": list(fingerprint(source)),
                "verified": list(fingerprint(movie / "Movie.mp4")),
            }), H),
        )
    qbit = Mock()
    qbit.files.return_value = [
        {"name": "Movie/Movie.mkv", "priority": 1},
        {"name": "Movie/Movie.nfo", "priority": 1},
        {"name": "Movie/Sample/sample.mkv", "priority": 1},
    ]
    finalize = Mock()
    keep = Mock(side_effect=AssertionError("single video must retire"))
    monkeypatch.setattr(app_main, "finalize_torrent", finalize)
    monkeypatch.setattr(app_main, "publish_keep_seeding", keep)
    cfg = dict(
        download_root=str(root),
        quarantine_root=str(root / "deleted"),
        process_enabled=True,
        finalize_enabled=True,
        retire_all_completed=True,
        review_over_bytes=10**12,
        min_free_bytes=1,
        ffmpeg_threads=1,
    )
    app_main.process_torrent(qbit, ready_torrent(root), cfg, journal)
    finalize.assert_called_once()
    keep.assert_not_called()


def test_keep_seeding_lets_qbittorrent_move_companions(journal, tmp_path):
    root = tmp_path / "downloads"
    root.mkdir()
    archive = root / "deleted"
    entries, sources = validated_pair(
        root, journal, ["Show/E01.mkv", "Show/E02.mkv"]
    )
    companion = root / "Show" / "cover.nfo"
    companion.write_bytes(b"companion")
    entries.append({"name": "Show/cover.nfo", "priority": 1})
    torrent = ready_torrent(root)
    qbit = stub_qbit(torrent, entries)
    seen_before_move = []
    original_set_location = qbit.set_location.side_effect

    def set_location_keeps_files_until_called(h, location, *, confirmed=False, settle_seconds=90):
        seen_before_move.append(all(source.is_file() for source in sources) and companion.is_file())
        return original_set_location(h, location, confirmed=confirmed, settle_seconds=settle_seconds)

    qbit.set_location.side_effect = set_location_keeps_files_until_called
    publish_keep_seeding(
        qbit, torrent, journal, root, archive,
        finalize_enabled=True, allow_torrent_retirement=True,
    )
    assert seen_before_move == [True]
    assert (archive / H / "Show" / "cover.nfo").read_bytes() == b"companion"
    assert not companion.exists()
    for source in sources:
        assert (archive / H / source.relative_to(root)).is_file()
        assert not source.exists()


def test_resume_rechecks_when_originals_already_quarantined(journal, tmp_path):
    root = tmp_path / "downloads"
    root.mkdir()
    archive = root / "deleted"
    entries, sources = validated_pair(
        root, journal, ["Show/E01.mkv", "Show/E02.mkv"]
    )
    selected = [str(source) for source in sources]
    location = archive / H
    for source in sources:
        target = location / source.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))
        playable = source.with_suffix(".mp4")
        job = journal.get(H, str(source))
        meta = dict(job["metadata"])
        meta["relocated"] = str(target)
        meta["library"] = str(playable)
        with journal.db:
            journal.db.execute(
                "UPDATE jobs SET status='quarantined', metadata=? WHERE torrent_hash=? AND source=?",
                (json.dumps(meta), H, str(source)),
            )
    with journal.db:
        journal.db.execute(
            "INSERT INTO retirements VALUES (?,?,?,?)",
            (H, str(root), json.dumps(selected), "seeding_pending"),
        )
    torrent = ready_torrent(root)
    qbit = stub_qbit(torrent, entries)
    publish_keep_seeding(
        qbit, dict(hash=H, save_path=str(root)), journal, root, archive,
        finalize_enabled=True, allow_torrent_retirement=True,
    )
    qbit.recheck.assert_called()
    assert qbit._live["save_path"] == str(location)
    assert journal.db.execute(
        "SELECT state FROM retirements WHERE torrent_hash=?", (H,)
    ).fetchone()[0] == "completed"


def test_repair_missing_files_points_torrent_at_quarantine(journal, tmp_path):
    from app.publisher import repair_missing_payloads

    root = tmp_path / "downloads"
    root.mkdir()
    archive = root / "deleted"
    location = archive / H
    entries = []
    for name in ("Show/E01.mkv", "Show/E02.mkv"):
        target = location / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"original")
        entries.append({"name": name, "priority": 1})
    companion = root / "Show" / "cover.nfo"
    companion.parent.mkdir(parents=True, exist_ok=True)
    companion.write_bytes(b"companion")
    entries.append({"name": "Show/cover.nfo", "priority": 1})
    torrent = ready_torrent(root)
    torrent["state"] = "missingFiles"
    qbit = stub_qbit(torrent, entries)
    qbit.torrents.return_value = [dict(qbit._live)]
    repaired = repair_missing_payloads(qbit, root, archive)
    assert repaired == 1
    qbit.set_location.assert_called()
    assert Path(qbit.set_location.call_args.args[1]) == location
    qbit.recheck.assert_called()
    qbit.start.assert_called()
    assert (location / "Show" / "cover.nfo").read_bytes() == b"companion"
    assert not companion.exists()
    assert qbit._live["save_path"] == str(location)


def test_repair_skips_missing_files_without_quarantine(tmp_path):
    from app.publisher import repair_missing_payloads

    root = tmp_path / "downloads"
    root.mkdir()
    archive = root / "deleted"
    torrent = ready_torrent(root)
    torrent["state"] = "missingFiles"
    qbit = stub_qbit(torrent, [{"name": "Show/E01.mkv", "priority": 1}])
    qbit.torrents.return_value = [dict(torrent)]
    assert repair_missing_payloads(qbit, root, archive) == 0
    qbit.set_location.assert_not_called()
    qbit.recheck.assert_not_called()


def test_music_album_is_skipped_in_process_torrent(journal, tmp_path, caplog):
    import logging
    from app import main as app_main

    root = tmp_path / "downloads"
    album = root / "Album"
    album.mkdir(parents=True)
    (album / "track.mp3").write_bytes(b"audio")
    qbit = Mock()
    qbit.files.return_value = [{"name": "Album/track.mp3", "priority": 1}]
    cfg = dict(
        download_root=str(root),
        quarantine_root=str(root / "deleted"),
        process_enabled=True,
        finalize_enabled=True,
        retire_all_completed=True,
    )
    with caplog.at_level(logging.INFO, logger="media-agent"):
        app_main.process_torrent(qbit, ready_torrent(root), cfg, journal)
    assert "skip_non_video" in caplog.text
    assert journal.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
