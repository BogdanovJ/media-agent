import json
import logging
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import shutil
import time
import yaml
from .compat import decision
from .media import probe
from .quarantine import is_within as within
from .quarantine import fingerprint
from . import worker
from .jobs import submit
from .paths import final_path, legacy_path, library_final, library_source, sources, work_dir, checked
from .journal import Journal
from .notifier import NotificationDispatcher, TelegramNotifier, TelegramSettings
from .metrics import MetricsState, start_metrics
from .cleanup import cleanup_expired, reconcile_deleted_torrents
from .qbit import Qbit
from .publisher import (
    SEEDING_STATES,
    finalize_torrent,
    format_duration,
    publish_keep_seeding,
    repair_missing_payloads,
)


logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("media-agent")

# hash -> last logged extension summary; re-log only when the file set changes.
_skip_non_video_seen = {}


def approved(cfg, h):
    allowed = cfg.get("retirement_allow_hashes", [])
    if not isinstance(allowed, list):
        raise ValueError("retirement_allow_hashes must be a list")
    return (cfg.get("process_enabled") and cfg.get("finalize_enabled")
            and (cfg.get("retire_all_completed") is True or h.lower() in {value.lower() for value in allowed}))


def extension_summary(entries):
    counts = Counter()
    for entry in entries:
        if entry.get("priority") == 0:
            continue
        suffix = Path(entry["name"]).suffix.lower() or "(none)"
        counts[suffix] += 1
    return ",".join(f"{suffix}:{count}" for suffix, count in sorted(counts.items()))


def log_skip_non_video(torrent, entries):
    torrent_hash = torrent["hash"]
    summary = extension_summary(entries)
    if _skip_non_video_seen.get(torrent_hash) == summary:
        return
    _skip_non_video_seen[torrent_hash] = summary
    name = torrent.get("name") or ""
    log.info(
        "skip_non_video hash=%s name=%s extensions={%s}",
        torrent_hash,
        name,
        summary,
    )


def _job_age(job):
    stamp = job.get("started_at") or job.get("created_at") or job.get("updated_at")
    if not stamp:
        return "?"
    try:
        started = datetime.fromisoformat(stamp)
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        return format_duration((datetime.now(timezone.utc) - started).total_seconds())
    except ValueError:
        return "?"


def log_worker_heartbeat(h, lib, job, directory, action):
    partials = sorted(directory.glob("*.partial.mp4"))
    partial_size = partials[0].stat().st_size if partials else 0
    log.info(
        "worker heartbeat hash=%s file=%s action=%s partial=%d age=%s",
        h,
        lib.name,
        action,
        partial_size,
        _job_age(job),
    )


def process_file(h, src, cfg, journal, root, quarantine_root=None):
    root = Path(root).resolve()
    quarantine_root = Path(quarantine_root if quarantine_root is not None else cfg["quarantine_root"]).resolve()
    src = Path(src)
    lib = library_source(src, root, quarantine_root)
    playable = library_final(src, root, quarantine_root)
    job = journal.get(h, str(lib)) or {}
    status = job.get("status")
    if status == "done":
        # Keep-seeding publishes leave jobs done with a relocated original.
        # Later polls skip while the published library file is still present.
        meta = job.get("metadata") or {}
        library = Path(meta.get("library") or job.get("output") or "")
        if meta.get("relocated") and library.is_file():
            return
    if status == "review":
        # Re-evaluate legacy MP4s once under the chapter-aware validation rule.
        if job["reason"] != "Output does not meet the Samsung MP4 profile" or not (job.get("metadata") or {}).get("work"):
            return
        status = "interrupted"
    if status in ("validated", "quarantined", "cleanup_review", "purging", "purged"):
        return

    under_quarantine = within(src.resolve(), quarantine_root)
    if under_quarantine and playable.is_file() and status in (
        None, "done", "planned", "missing", "failed", "interrupted", "blocked",
    ):
        relocated = src if src.is_file() else quarantine_root / h.lower() / lib.relative_to(root)
        if not relocated.is_file():
            if status != "missing" or job.get("reason") != "Relocated original not found":
                journal.put(h, str(lib), "missing", reason="Relocated original not found")
            return
        action = job.get("action") or ("copy" if lib.suffix.lower() == ".mp4" else "remux")
        meta = dict(job.get("metadata") or {})
        meta.update(
            original=list(fingerprint(relocated)),
            verified=list(fingerprint(playable)),
            relocated=str(relocated),
            library=str(playable),
            promoted=True,
        )
        journal.put(
            h, str(lib), "validated", action, "Adopted published library output",
            str(playable), metadata=meta,
        )
        return

    source_file = lib if lib.is_file() else src
    if not source_file.is_file():
        if status != "missing" or job.get("reason") != "Source not found":
            journal.put(h, str(lib), "missing", reason="Source not found")
        return
    candidate = None
    if status == "done" and job["output"] != str(lib):
        candidate = legacy_path(lib)
        if job["output"] != str(candidate) or not candidate.is_file():
            journal.put(h, str(lib), "review", reason="Legacy output missing or unexpected")
            return
        action = job["action"]
        reason = "Revalidating recorded legacy output"
    elif status in ("queued", "failed", "interrupted") and (job.get("metadata") or {}).get("work"):
        action = job["action"]
        candidate = Path(job["metadata"]["candidate"]) if job["metadata"]["candidate"] else None
        reason = "Resuming staged work"
    else:
        action, reason = decision(probe(source_file), source_file.stat().st_size, cfg["review_over_bytes"])
        if action == "copy":
            candidate = source_file
    if action == "review" or not cfg["process_enabled"]:
        if status != "done":
            new_status = "review" if action == "review" else "planned"
            if (
                status != new_status
                or job.get("action") != action
                or job.get("reason") != reason
            ):
                journal.put(h, str(lib), new_status, action, reason)
        return
    if candidate is not None:
        allowed = {legacy_path(lib), lib, source_file}
        if candidate not in allowed or (candidate in (lib, source_file)) != (action == "copy"):
            raise ValueError("Invalid adoption candidate")
        checked(candidate, root)
    elif any(os.path.lexists(path) for path in {playable, legacy_path(lib)} - {lib, source_file}):
        journal.put(h, str(lib), "review", action, "Unattributed output already exists")
        return
    directory = work_dir(root, h, lib)
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    receipt = checked(directory / "validated.json", root)
    failure = checked(directory / "review-v2.txt", root)
    if failure.exists():
        if job.get("status") == "review":
            return
        journal.put(h, str(lib), "review", action, failure.read_text()[:1000])
        return
    if not receipt.exists() and candidate is None and shutil.disk_usage(directory).free < cfg["min_free_bytes"]:
        if (
            status != "blocked"
            or job.get("action") != action
            or job.get("reason") != "Insufficient free space"
        ):
            journal.put(h, str(lib), "blocked", action, "Insufficient free space")
        return
    threads = int(cfg.get("ffmpeg_threads") or 2)
    descriptor = dict(work=True, candidate=str(candidate or ""), threads=threads)
    if status != "queued":
        journal.put(h, str(lib), "queued", action, reason, metadata=descriptor)
        job = journal.get(h, str(lib)) or job
    try:
        if not receipt.exists():
            if cfg.get("worker_jobs", False):
                if status == "queued":
                    log_worker_heartbeat(h, lib, job, directory, action)
                submit(root, directory, source_file, action, candidate)
                return
            worker.run(source_file, directory, action, candidate, threads)
        result = json.loads(receipt.read_text())
        if (result["source"], result["action"], result["candidate"]) != (
            str(source_file), action, descriptor["candidate"]
        ):
            raise ValueError("Staged result belongs to different work")
        if result.get("threads") is None:
            result["threads"] = threads
        journal.put(
            h, str(lib), "validated", action, "Media validated; awaiting torrent retirement",
            str(candidate or directory / "output.mp4"), metadata=result,
        )
    except Exception as exc:
        journal.put(h, str(lib), "failed", action, str(exc), metadata=descriptor)
        log.exception("Processing failed: %s", lib)


def process_torrent(q, t, cfg, journal):
    h = t["hash"]
    root = Path(cfg["download_root"]).resolve()
    quarantine_root = Path(cfg["quarantine_root"]).resolve()
    row = journal.db.execute(
        "SELECT state FROM retirements WHERE torrent_hash=?", (h,)
    ).fetchone()
    if row and row[0] != "completed":
        return  # Recovery is independent of the completed-torrent listing.
    if row and row[0] == "completed":
        retired = journal.db.execute(
            "SELECT 1 FROM events WHERE torrent_hash=? AND event='torrent_retired' LIMIT 1",
            (h,),
        ).fetchone()
        if retired:
            return  # Single-video retirement is terminal.

    try:
        entries = q.files(h)
        selected = sources(t, entries, root, quarantine_root)
    except Exception:
        log.exception("Torrent selection error; leaving in qBittorrent: %s", h)
        return
    if not selected:
        log_skip_non_video(t, entries)
        return
    for src in selected:
        process_file(h, src, cfg, journal, root, quarantine_root)
    libraries = [library_source(src, root, quarantine_root) for src in selected]
    statuses = [journal.status(h, str(path)) for path in libraries]
    if approved(cfg, h) and libraries:
        if len(libraries) == 1 and statuses == ["validated"]:
            finalize_torrent(
                q, t, journal, root, quarantine_root,
                finalize_enabled=True, allow_torrent_retirement=True,
            )
        elif (
            len(libraries) > 1
            and all(status in ("validated", "done") for status in statuses)
            and any(status == "validated" for status in statuses)
        ):
            publish_keep_seeding(
                q, t, journal, root, quarantine_root,
                finalize_enabled=True, allow_torrent_retirement=True,
            )


def recover(q, cfg, journal):
    pending = journal.db.execute("SELECT torrent_hash,save_path,state FROM retirements WHERE state!='completed'")
    for h, path, state in pending.fetchall():
        if not approved(cfg, h):
            continue
        try:
            torrent = dict(hash=h, save_path=path)
            if state in SEEDING_STATES:
                publish_keep_seeding(
                    q, torrent, journal, cfg["download_root"], cfg["quarantine_root"],
                    finalize_enabled=True, allow_torrent_retirement=True,
                )
            else:
                finalize_torrent(
                    q, torrent, journal, cfg["download_root"], cfg["quarantine_root"],
                    finalize_enabled=True, allow_torrent_retirement=True,
                )
        except Exception:
            log.exception("Retirement recovery blocked: %s", h)


def main():
    with open(
        os.getenv("CONFIG_FILE", "/opt/media-agent/config/samsung-dlna.yaml"),
        encoding="utf-8",
    ) as f:
        cfg = yaml.safe_load(f)
    Path(cfg["state_db"]).parent.mkdir(parents=True, exist_ok=True)
    journal = Journal(cfg["state_db"])
    telegram_settings = TelegramSettings.from_environment()
    dispatcher = NotificationDispatcher(
        journal, TelegramNotifier(telegram_settings) if telegram_settings else None,
    )
    log.info(
        "media-agent v1.0.0 started process_enabled=%s finalize_enabled=%s",
        cfg["process_enabled"],
        cfg["finalize_enabled"],
    )
    metrics_state = MetricsState()
    metrics_server = start_metrics(cfg["state_db"], cfg, metrics_state)
    try:
        while True:
            try:
                q = Qbit(
                    os.environ["QBIT_URL"],
                    os.environ["QBIT_USERNAME"],
                    os.environ["QBIT_PASSWORD"],
                )
                if cfg.get("process_enabled") and cfg.get("finalize_enabled"):
                    try:
                        repair_missing_payloads(q, cfg["download_root"], cfg["quarantine_root"])
                    except Exception:
                        log.exception("Missing-file repair failed")
                recover(q, cfg, journal)
                for torrent in q.completed():
                    try:
                        process_torrent(q, torrent, cfg, journal)
                    except Exception:
                        log.exception("Torrent processing error: %s", torrent.get("hash"))
                try:
                    reconcile_deleted_torrents(q, cfg, journal)
                except Exception:
                    log.exception("Deleted-torrent reconciliation failed")
                metrics_state.poll_finished(True)
            except Exception:
                metrics_state.poll_finished(False)
                log.exception("Polling error")
            try:
                cleanup_expired(cfg, journal)
            except Exception:
                log.exception("Cleanup scan failed")
            # Retry notifications even when qBittorrent polling fails.
            dispatcher.dispatch()
            time.sleep(cfg["poll_seconds"])
    finally:
        if metrics_server is not None:
            metrics_server.shutdown()
            metrics_server.server_close()
        journal.close()


if __name__ == "__main__":
    main()
