"""Controller-only, replayable record removal, archival and publication."""
import json
import logging
from collections import Counter
import os
import shutil
from datetime import timedelta
from pathlib import Path

from .paths import checked, final_path, legacy_path, library_final, library_source, sources, work_dir
from .qbit import READY_STATES
from .quarantine import Quarantine, fingerprint, utcnow
from .safe_move import move_no_replace


log = logging.getLogger("media-agent.publisher")

SEEDING_STATES = frozenset({"seeding_pending", "seeding_relocated"})
RETIREMENT_STATES = frozenset({"retirement_pending", "torrent_retired"})


def verify(path, identity):
    actual = list(fingerprint(path))
    expected = list(identity)
    if actual != expected:
        raise ValueError(
            f"File differs from validated contents: {path} "
            f"(expected size={expected[0]} sha256={expected[1][:12]}…, "
            f"actual size={actual[0]} sha256={actual[1][:12]}…)"
        )


def _size_matches(path, identity):
    """Cheap resume check: full SHA verify already ran when the job was quarantined."""
    path = Path(path)
    expected = list(identity)
    return path.is_file() and path.stat().st_size == expected[0]


def _set_location_stopped(qbit, torrent_hash, location, *, recheck=False):
    """Stop → setLocation → start so qBit can retarget without racing downloads."""
    qbit.stop(torrent_hash, confirmed=True)
    try:
        live = qbit.set_location(torrent_hash, location, confirmed=True)
        if recheck or (live or {}).get("state") == "missingFiles":
            qbit.recheck(torrent_hash, confirmed=True)
        return live
    finally:
        qbit.start(torrent_hash, confirmed=True)


def _originals_already_at(root, archive, torrent_hash, selected):
    return all(
        _expected_relocated(root, archive, torrent_hash, Path(name)).is_file()
        for name in selected
    )


def _record_relocated_originals(journal, db, h, selected, root, archive):
    """Record originals at the quarantine paths qBittorrent moved them to."""
    log.info("keep-seeding record hash=%s files=%d", h, len(selected))
    for index, name in enumerate(selected, start=1):
        job = journal.get(h, name)
        meta = dict(job["metadata"])
        src = Path(name)
        target = _expected_relocated(root, archive, h, src)
        log.info(
            "keep-seeding record %d/%d hash=%s file=%s",
            index, len(selected), h, src.name,
        )
        if not target.is_file():
            raise ValueError(f"Quarantined original missing after relocation: {target}")
        original = target
        verify(original, meta["original"])
        playable = _verified_playable(job, original)
        verify(playable, meta["verified"])
        final = library_final(src, root, archive)
        meta["relocated"] = str(target)
        meta["library"] = str(final)
        at = utcnow()
        with db:
            db.execute(
                """UPDATE jobs SET status='quarantined', quarantined_at=?, metadata=?,
                          source_size=?, source_sha256=?, fingerprinted_at=?, updated_at=?
                          WHERE torrent_hash=? AND source=?""",
                (
                    at.isoformat(),
                    json.dumps(meta),
                    *meta["original"],
                    at.isoformat(),
                    at.isoformat(),
                    h,
                    name,
                ),
            )
            journal._insert_event(h, name, "quarantined", str(target))


def _quarantine_holds_payload(location, entries):
    location = Path(location)
    if not location.is_dir():
        return False
    for entry in entries:
        name = Path(entry["name"])
        if name.is_absolute() or ".." in name.parts:
            continue
        if (location / name).is_file():
            return True
    return False


def _restore_leftover_files(qbit, torrent, root, location):
    """Move torrent files the previous agent left at the old path into quarantine."""
    base = Path(torrent["save_path"])
    root = Path(root).resolve()
    location = Path(location)
    for entry in qbit.files(torrent["hash"]):
        name = Path(entry["name"])
        if name.is_absolute() or ".." in name.parts:
            continue
        destination = location / name
        if destination.exists():
            continue
        for candidate in (base / name, root / name):
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if not candidate.is_file() or resolved == destination.resolve():
                continue
            if location in resolved.parents or resolved == location:
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            move_no_replace(candidate, destination)
            break


def _needs_missing_file_repair(qbit, torrent, root):
    state = torrent.get("state")
    if state == "missingFiles":
        return True
    if state not in ("stalledUP", "stalledDL", "stoppedUP", "pausedUP", "error"):
        return False
    base = Path(torrent.get("save_path") or "")
    for entry in qbit.files(torrent["hash"]):
        if entry.get("priority") == 0:
            continue
        name = Path(entry["name"])
        if name.is_absolute() or ".." in name.parts:
            continue
        if not (base / name).exists():
            return True
    return False


def repair_missing_payloads(qbit, download_root, quarantine_root):
    """Reattach torrents whose payload is already under quarantine/<hash>."""
    root = Path(download_root).resolve()
    archive = Path(quarantine_root).resolve()
    repaired = 0
    busy = frozenset({"moving", "checkingUP", "checkingDL", "checkingResumeData", "allocating"})
    for torrent in qbit.torrents():
        if not isinstance(torrent, dict):
            continue
        torrent_hash = torrent.get("hash")
        try:
            QbitHash = torrent_hash
            if not isinstance(QbitHash, str):
                continue
            location = archive / QbitHash.lower()
            if torrent.get("state") in busy:
                continue
            if not _needs_missing_file_repair(qbit, torrent, root):
                continue
            entries = qbit.files(torrent_hash)
            if not _quarantine_holds_payload(location, entries):
                continue
            log.info(
                "keep-seeding repair missing files hash=%s state=%s",
                torrent_hash, torrent.get("state"),
            )
            qbit.stop(torrent_hash, confirmed=True)
            try:
                _restore_leftover_files(qbit, torrent, root, location)
                if not _quarantine_holds_payload(location, entries):
                    continue
                live = qbit.lookup(torrent_hash) or torrent
                if Path(live.get("save_path") or "").resolve() != location.resolve():
                    qbit.set_location(torrent_hash, str(location), confirmed=True)
                qbit.recheck(torrent_hash, confirmed=True)
                repaired += 1
            finally:
                qbit.start(torrent_hash, confirmed=True)
        except Exception:
            log.exception("Missing-file repair failed: %s", torrent_hash)
    return repaired


def paths(job, h, root, quarantine):
    src = checked(job["source"], root)
    final = checked(final_path(src), root)
    output = checked(job["output"], root)
    archive = checked(quarantine.destination(h, src), root)
    if quarantine.quarantine_root in src.parents or root / ".media-agent" in src.parents:
        raise ValueError(f"Internal source path: {src}")
    if job["action"] == "copy":
        if output != src:
            raise ValueError("Unexpected unchanged file")
    elif output not in (work_dir(root, h, src) / "output.mp4", legacy_path(src), final):
        raise ValueError("Unexpected validated output")
    return src, output, final, archive


def _job_ready_for_publish(job, src):
    if not job:
        raise ValueError(f"Incomplete media job: {src}")
    if job["status"] == "validated":
        return
    if job["status"] == "done" and (job.get("metadata") or {}).get("relocated"):
        return
    if job["status"] == "quarantined" and (job.get("metadata") or {}).get("relocated"):
        return
    raise ValueError(f"Incomplete media job: {src}")


def plan_retirement(torrent, entries, journal, root, archive):
    root = Path(root).resolve()
    h = torrent["hash"]
    quarantine = Quarantine(root, archive, journal)
    selected = sources(torrent, entries, root, quarantine.quarantine_root)
    destinations = set()
    if not selected:
        raise ValueError("No eligible media")
    for src in selected:
        job = journal.get(h, str(src))
        if not job or job["status"] != "validated":
            raise ValueError(f"Incomplete media job: {src}")
        _, output, final, target = paths(job, h, root, quarantine)
        key = str(final).casefold()
        if key in destinations or (output != src and output in selected):
            raise ValueError(f"Torrent filename collision: {final}")
        destinations.add(key)
        if os.path.lexists(target) or (final not in (src, output) and os.path.lexists(final)):
            raise FileExistsError(final)
        verify(src, job["metadata"]["original"])
        verify(output, job["metadata"]["verified"])
    return [str(src) for src in selected]


def _physical_original(root, archive, h, library_path, meta=None):
    # Prefer the quarantined original once relocated. After a failed
    # setLocation, qBit may recreate incomplete files at the old library path.
    if meta and meta.get("relocated"):
        relocated = Path(meta["relocated"])
        if relocated.is_file():
            return relocated
    lib = Path(library_path)
    if lib.is_file():
        return lib
    expected = _expected_relocated(root, archive, h, lib)
    if expected.is_file():
        return expected
    raise ValueError(f"Original missing: {library_path}")


def _verified_playable(job, relocated):
    output = Path(job["output"])
    if output.is_file():
        return output
    if job["action"] == "copy" and relocated.is_file():
        return relocated
    library = Path((job.get("metadata") or {}).get("library") or "")
    if library.is_file():
        return library
    raise ValueError(f"Validated output missing: {output}")


def plan_keep_seeding(torrent, entries, journal, root, archive):
    root = Path(root).resolve()
    archive = Path(archive).resolve()
    h = torrent["hash"]
    physical = sources(torrent, entries, root, archive)
    selected = [library_source(src, root, archive) for src in physical]
    destinations = set()
    if len(selected) < 2:
        raise ValueError("Keep-seeding requires multiple videos")
    for src in selected:
        job = journal.get(h, str(src))
        _job_ready_for_publish(job, src)
        final = library_final(src, root, archive)
        key = str(final).casefold()
        if key in destinations:
            raise ValueError(f"Torrent filename collision: {final}")
        destinations.add(key)
        meta = job["metadata"]
        original = _physical_original(root, archive, h, src, meta)
        verify(original, meta["original"])
        playable = _verified_playable(job, original)
        verify(playable, meta["verified"])
        if (
            final not in (src, Path(job["output"]), playable)
            and os.path.lexists(final)
            and not meta.get("promoted")
            and not (meta.get("library") and Path(meta["library"]) == final)
        ):
            raise FileExistsError(final)
        if src.is_file() and original != src:
            raise ValueError(f"Archive collision: {src}")
        expected = _expected_relocated(root, archive, h, src)
        if src.is_file() and expected.exists() and expected != original:
            raise FileExistsError(expected)
    return [str(src) for src in selected]

def format_duration(seconds):
    """Human-friendly wall time: 45s / 12m 3s / 6h 14m / 1d 2h."""
    total = max(0, int(round(float(seconds))))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    if minutes:
        return f"{minutes}m {secs}s" if secs else f"{minutes}m"
    return f"{secs}s"


def format_compute(cpu_seconds):
    """Human-friendly CPU time estimate from wall seconds × threads."""
    total = max(0.0, float(cpu_seconds))
    if total < 60:
        return f"~{int(round(total))} CPU-s"
    if total < 3600:
        minutes = total / 60
        value = int(round(minutes)) if abs(minutes - round(minutes)) < 0.05 else round(minutes, 1)
        return f"~{value} CPU-min"
    hours = total / 3600
    value = int(round(hours)) if abs(hours - round(hours)) < 0.05 else round(hours, 1)
    return f"~{value} CPU-h"


def runtime_summary(files):
    """Build Runtime/Compute line from worker metadata or job timestamps."""
    durations = []
    threads = None
    for file in files:
        meta = file.get("metadata") or {}
        if meta.get("duration_seconds") is not None:
            durations.append(float(meta["duration_seconds"]))
            if meta.get("threads") is not None:
                threads = int(meta["threads"])
    if durations:
        wall = sum(durations)
        thr = threads if threads and threads > 0 else 1
    else:
        starts = []
        ends = []
        for file in files:
            if file.get("started_at"):
                starts.append(file["started_at"])
            if file.get("completed_at"):
                ends.append(file["completed_at"])
            meta = file.get("metadata") or {}
            if meta.get("threads") is not None:
                threads = int(meta["threads"])
        if not starts or not ends:
            return ""
        from datetime import datetime

        def _parse(value):
            return datetime.fromisoformat(value)

        wall = max(0.0, (_parse(max(ends)) - _parse(min(starts))).total_seconds())
        thr = threads if threads and threads > 0 else 1
    unit = "thread" if thr == 1 else "threads"
    return (
        f"Runtime: {format_duration(wall)} · "
        f"Compute: {format_compute(wall * thr)} ({thr} {unit})"
    )


def completion_summary(files, *, kept_seeding=False):
    actions = {"copy": "already compatible", "remux": "remuxed", "transcode": "transcoded"}
    counts = Counter()
    for file in files:
        label = actions[file["action"]]
        if file["action"] != "copy" and (file.get("metadata") or {}).get("candidate"):
            label = "existing output reused"
        counts[label] += 1
    steps = ", ".join(f"{count} {label.replace('output', 'outputs') if count > 1 else label}" for label, count in counts.items())
    names = [Path(file["source"]).name for file in files]
    sources_text = ", ".join(names[:3])
    if len(names) > 3:
        sources_text += f" (+{len(names)-3} more)"
    if kept_seeding:
        archived = sum(1 for file in files if (file.get("metadata") or {}).get("relocated"))
        result = "Kept seeding"
        if archived:
            unit = "original" if archived == 1 else "originals"
            result += f" · {archived} {unit} under quarantine"
    else:
        archived = sum(1 for file in files if file["status"] == "quarantined")
        result = "Torrent retired"
        if archived:
            unit = "original" if archived == 1 else "originals"
            result += f" · {archived} {unit} archived for 7 days"
    summary = f"Source: {sources_text}\nProgress: scanned → {steps} → verified\n{result}"
    timing = runtime_summary(files)
    if timing:
        summary += f"\n{timing}"
    return summary


def finalize_torrent(qbit, torrent, journal, download_root, quarantine_root, *,
                     finalize_enabled=False, allow_torrent_retirement=False):
    if not finalize_enabled:
        raise PermissionError("Finalization is disabled")
    if not allow_torrent_retirement:
        raise PermissionError("Torrent retirement requires an explicit policy opt-in")
    root = Path(download_root).resolve()
    h = torrent["hash"]
    db = journal.db
    row = db.execute("SELECT state,sources,save_path FROM retirements WHERE torrent_hash=?", (h,)).fetchone()
    if row and row[0] == "completed":
        return
    if row and row[0] in SEEDING_STATES:
        raise ValueError("Torrent is in keep-seeding flow")
    if row:
        state, manifest, save_path = row
        selected = json.loads(manifest)
        torrent = dict(hash=h, save_path=save_path)
    else:
        selected = plan_retirement(torrent, qbit.files(h), journal, root, quarantine_root)
        state = "retirement_pending"
        with db:
            db.execute("INSERT INTO retirements VALUES (?,?,?,?)",
                       (h, torrent["save_path"], json.dumps(selected), state))
    live = qbit.lookup(h)
    if state == "retirement_pending":
        if live is not None:
            if (live["save_path"] != torrent["save_path"] or live["state"] not in READY_STATES
                    or live["progress"] != 1 or live["amount_left"] != 0):
                raise ValueError("Torrent no longer ready for retirement")
            if plan_retirement(live, qbit.files(h), journal, root, quarantine_root) != selected:
                raise ValueError("Torrent file selection changed")
            owned = {Path(name) for name in selected}
            owned.update(final_path(Path(name)) for name in selected)
            owned.update(Path(journal.get(h, name)["output"]) for name in selected)
            qbit.check_shared_paths(h, owned)
            qbit.remove_record_only(h, confirmed=True)
            if qbit.lookup(h) is not None:
                return
        with db:
            db.execute("UPDATE retirements SET state='torrent_retired' WHERE torrent_hash=?", (h,))
            journal._insert_event(h, "", "torrent_retired", "Confirmed absent; payload retained")
    elif live is not None:
        raise ValueError("Retired torrent is present again")

    quarantine = Quarantine(root, quarantine_root, journal)
    for name in selected:
        job = journal.get(h, name)
        src, output, final, target = paths(job, h, root, quarantine)
        meta = job["metadata"]
        if job["action"] == "copy":
            verify(src, meta["verified"])
            continue
        if job["status"] == "validated":
            verify(output, meta["verified"])
            if not target.exists():
                verify(src, meta["original"])
                target.parent.mkdir(parents=True, exist_ok=True)
                move_no_replace(src, target)
            elif src.exists():
                raise ValueError(f"Archive collision: {src}")
            verify(target, meta["original"])
            at = utcnow()
            with db:
                db.execute("""UPDATE jobs SET status='quarantined', quarantined_at=?, purge_after=?,
                              source_size=?, source_sha256=?, fingerprinted_at=?, updated_at=?
                              WHERE torrent_hash=? AND source=?""",
                           (at.isoformat(), (at + timedelta(days=7)).isoformat(), *meta["original"],
                            at.isoformat(), at.isoformat(), h, name))
                journal._insert_event(h, name, "quarantined", str(target))
        if job["status"] not in ("quarantined", "validated"):
            raise ValueError("Unexpected archive state")
        verify(target, meta["original"])
        if output != final and output.exists():
            verify(output, meta["verified"])
            move_no_replace(output, final)
        verify(final, meta["verified"])
        if str(final) != job["output"] or not meta.get("promoted"):
            meta["promoted"] = True
            with db:
                db.execute("UPDATE jobs SET output=?, metadata=? WHERE torrent_hash=? AND source=?",
                           (str(final), json.dumps(meta), h, name))
                journal._insert_event(h, name, "promoted", str(final))
    with db:
        db.execute("UPDATE jobs SET status='done',completed_at=? WHERE torrent_hash=? AND status='validated' AND action='copy'",
                   (utcnow().isoformat(), h))
        db.execute("UPDATE retirements SET state='completed' WHERE torrent_hash=?", (h,))
        files = [journal.get(h, name) for name in selected]
        journal._insert_event(h, "", "done", completion_summary(files))


def _expected_relocated(root, quarantine_root, h, library_path):
    relative = Path(library_path).resolve().relative_to(Path(root).resolve())
    return checked(Path(quarantine_root).resolve() / h.lower() / relative, Path(root).resolve())


def _link_or_copy(source, destination):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    try:
        os.link(source, destination, follow_symlinks=False)
    except OSError:
        shutil.copy2(source, destination)


def publish_keep_seeding(qbit, torrent, journal, download_root, quarantine_root, *,
                         finalize_enabled=False, allow_torrent_retirement=False):
    if not finalize_enabled:
        raise PermissionError("Finalization is disabled")
    if not allow_torrent_retirement:
        raise PermissionError("Torrent retirement requires an explicit policy opt-in")
    root = Path(download_root).resolve()
    archive = Path(quarantine_root).resolve()
    h = torrent["hash"]
    db = journal.db
    row = db.execute("SELECT state,sources,save_path FROM retirements WHERE torrent_hash=?", (h,)).fetchone()
    if row and row[0] in RETIREMENT_STATES:
        raise ValueError("Torrent is in retirement flow")
    if row and row[0] == "completed":
        selected = plan_keep_seeding(torrent, qbit.files(h), journal, root, archive)
        previous = json.loads(row[1])
        if set(selected) == set(previous) and all(
            (journal.get(h, name) or {}).get("status") == "done" for name in selected
        ):
            return
        with db:
            db.execute(
                "UPDATE retirements SET sources=?, save_path=?, state='seeding_pending' WHERE torrent_hash=?",
                (json.dumps(selected), torrent["save_path"], h),
            )
        state = "seeding_pending"
        save_path = torrent["save_path"]
    elif row:
        state, manifest, save_path = row
        selected = json.loads(manifest)
        torrent = dict(hash=h, save_path=save_path)
    else:
        selected = plan_keep_seeding(torrent, qbit.files(h), journal, root, archive)
        state = "seeding_pending"
        save_path = torrent["save_path"]
        with db:
            db.execute(
                "INSERT INTO retirements VALUES (?,?,?,?)",
                (h, save_path, json.dumps(selected), state),
            )

    live = qbit.lookup(h)
    if live is None:
        raise ValueError("Keep-seeding torrent is missing from qBittorrent")
    if live["state"] not in READY_STATES or live["progress"] != 1 or live["amount_left"] != 0:
        raise ValueError("Torrent no longer ready for keep-seeding publish")

    if state == "seeding_pending":
        already_quarantined = all(
            (journal.get(h, name) or {}).get("status") == "quarantined"
            and (journal.get(h, name).get("metadata") or {}).get("relocated")
            for name in selected
        )
        location = str(archive / h.lower())
        if already_quarantined:
            # Resume after a failed setLocation: originals are already under
            # quarantine/<hash>. Do not re-SHA every file here — that blocked
            # the poll loop for multi-GB packs on NFS. Cheap size checks only;
            # promote still verifies fingerprints before publishing.
            log.info(
                "keep-seeding resume hash=%s files=%d setLocation=%s",
                h, len(selected), location,
            )
            for name in selected:
                job = journal.get(h, name)
                meta = dict(job["metadata"])
                relocated = Path(meta["relocated"])
                if not _size_matches(relocated, meta["original"]):
                    raise ValueError(
                        f"Quarantined original missing or size mismatch: {relocated}"
                    )
            if Path(live["save_path"]).resolve() != Path(location).resolve():
                old_path_empty = all(not Path(name).exists() for name in selected)
                _set_location_stopped(qbit, h, location, recheck=old_path_empty)
                log.info("keep-seeding setLocation ok hash=%s", h)
            with db:
                db.execute(
                    "UPDATE retirements SET state='seeding_relocated', save_path=? WHERE torrent_hash=?",
                    (location, h),
                )
            state = "seeding_relocated"
            save_path = location
        else:
            if plan_keep_seeding(live, qbit.files(h), journal, root, archive) != selected:
                raise ValueError("Torrent file selection changed")
            # Let qBittorrent move the whole payload, including companions.
            # Moving selected videos first leaves the torrent looking at paths
            # whose files have already disappeared.
            log.info("keep-seeding relocate hash=%s files=%d", h, len(selected))
            for name in selected:
                job = journal.get(h, name)
                meta = dict(job["metadata"])
                src = Path(name)
                original = _physical_original(root, archive, h, src, meta)
                verify(original, meta["original"])
                playable = _verified_playable(job, original)
                verify(playable, meta["verified"])
            already_there = _originals_already_at(root, archive, h, selected)
            if Path(live["save_path"]).resolve() != Path(location).resolve():
                _set_location_stopped(qbit, h, location, recheck=already_there)
                log.info("keep-seeding setLocation ok hash=%s", h)
            _record_relocated_originals(journal, db, h, selected, root, archive)
            with db:
                db.execute(
                    "UPDATE retirements SET state='seeding_relocated', save_path=? WHERE torrent_hash=?",
                    (location, h),
                )
            state = "seeding_relocated"
            save_path = location

    if state != "seeding_relocated":
        raise ValueError(f"Unexpected keep-seeding state: {state}")

    live = qbit.lookup(h)
    if live is None:
        raise ValueError("Keep-seeding torrent is missing from qBittorrent")
    if Path(live["save_path"]).resolve() != Path(save_path).resolve():
        log.info("keep-seeding retry setLocation hash=%s path=%s", h, save_path)
        _set_location_stopped(qbit, h, save_path)
        live = qbit.lookup(h)
        if live is None or Path(live["save_path"]).resolve() != Path(save_path).resolve():
            raise ValueError("Torrent save path does not match quarantine location")

    log.info("keep-seeding promote hash=%s files=%d", h, len(selected))
    for index, name in enumerate(selected, start=1):
        job = journal.get(h, name)
        meta = dict(job["metadata"])
        src = Path(name)
        final = Path(meta.get("library") or final_path(src))
        relocated = Path(meta["relocated"])
        log.info(
            "keep-seeding promote %d/%d hash=%s file=%s",
            index, len(selected), h, src.name,
        )
        verify(relocated, meta["original"])
        if job["action"] == "copy":
            if final.exists():
                verify(final, meta["verified"])
            else:
                _link_or_copy(relocated, final)
                verify(final, meta["verified"])
        else:
            output = Path(job["output"])
            if final.exists():
                verify(final, meta["verified"])
            else:
                if not output.exists():
                    raise ValueError(f"Validated output missing: {output}")
                verify(output, meta["verified"])
                if output != final:
                    final.parent.mkdir(parents=True, exist_ok=True)
                    move_no_replace(output, final)
                verify(final, meta["verified"])
        meta["promoted"] = True
        meta["library"] = str(final)
        at = utcnow()
        with db:
            db.execute(
                """UPDATE jobs SET status='done', output=?, metadata=?, completed_at=?, updated_at=?
                          WHERE torrent_hash=? AND source=?""",
                (str(final), json.dumps(meta), at.isoformat(), at.isoformat(), h, name),
            )
            journal._insert_event(h, name, "promoted", str(final))

    with db:
        db.execute("UPDATE retirements SET state='completed' WHERE torrent_hash=?", (h,))
        files = [journal.get(h, name) for name in selected]
        journal._insert_event(h, "", "done", completion_summary(files, kept_seeding=True))
    log.info("keep-seeding completed hash=%s", h)
