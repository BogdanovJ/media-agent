import hashlib
from pathlib import Path

from .compat import VIDEO_EXTS
from .qbit import Qbit


def checked(path, root):
    path = Path(path)
    if root not in path.parents or path.resolve() != path:
        raise ValueError(f"Unsafe path: {path}")
    return path


def is_sample_entry(name):
    """True when a path segment or filename stem is sample/samples."""
    path = Path(name)
    for part in path.parts[:-1]:
        if part.casefold() in ("sample", "samples"):
            return True
    return path.stem.casefold() in ("sample", "samples")


def sources(torrent, entries, root, archive):
    root = Path(root).resolve()
    archive = Path(archive).resolve()
    base = Path(torrent["save_path"])
    if base != root:
        checked(base, root)
    base_under_archive = base == archive or archive in base.parents
    result = []
    for entry in entries:
        name = Path(entry["name"])
        if entry.get("priority") == 0 or name.name.startswith("._") or is_sample_entry(name):
            continue
        if name.suffix.lower() not in VIDEO_EXTS:
            continue
        if name.is_absolute() or ".." in name.parts:
            raise ValueError(f"Unsafe torrent entry: {name}")
        path = checked(base / name, root)
        if root / ".media-agent" in path.parents:
            raise ValueError(f"Internal path in torrent: {path}")
        if not base_under_archive and (archive == path or archive in path.parents):
            raise ValueError(f"Internal path in torrent: {path}")
        result.append(path)
    return sorted(result)


def library_source(source, download_root, quarantine_root):
    """Map quarantine/<hash>/rel back to download_root/rel; otherwise return source."""
    source = Path(source)
    download_root = Path(download_root).resolve()
    quarantine_root = Path(quarantine_root).resolve()
    resolved = source if source.is_absolute() else download_root / source
    resolved = resolved.resolve()
    if resolved == quarantine_root or quarantine_root in resolved.parents:
        relative = resolved.relative_to(quarantine_root)
        if len(relative.parts) < 2:
            raise ValueError(f"Quarantine path missing torrent hash: {source}")
        mapped = download_root.joinpath(*relative.parts[1:])
        return checked(mapped, download_root)
    return checked(resolved, download_root)


def library_final(source, download_root, quarantine_root):
    return final_path(library_source(source, download_root, quarantine_root))


def final_path(source):
    return source if source.suffix.lower() == ".mp4" else source.with_suffix(".mp4")


def legacy_path(source):
    if source.suffix.lower() == ".mp4":
        return source.with_name(source.stem + ".media-agent.mp4")
    return final_path(source)


def work_dir(root, torrent_hash, source):
    Qbit._check_hash(torrent_hash)
    key = hashlib.sha256(str(source).encode()).hexdigest()
    return checked(root / ".media-agent" / torrent_hash / key, root)
