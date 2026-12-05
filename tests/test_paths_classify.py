from pathlib import Path

import pytest

from app.paths import is_sample_entry, library_final, library_source, sources


H = "a" * 40


def test_is_sample_entry_matches_segment_or_stem():
    assert is_sample_entry("Sample/clip.mkv")
    assert is_sample_entry("Samples/clip.mkv")
    assert is_sample_entry("show/sample.mkv")
    assert is_sample_entry("show/SAMPLES.mp4")
    assert not is_sample_entry("show/sample-video.mkv")
    assert not is_sample_entry("show/episode.mkv")


def test_movie_with_clutter_is_single_video(tmp_path):
    root = tmp_path / "downloads"
    folder = root / "Movie"
    folder.mkdir(parents=True)
    (folder / "Movie.mkv").write_bytes(b"video")
    (folder / "Movie.nfo").write_bytes(b"nfo")
    (folder / "cover.jpg").write_bytes(b"jpg")
    (folder / "theme.mp3").write_bytes(b"audio")
    sample = folder / "Sample"
    sample.mkdir()
    (sample / "sample.mkv").write_bytes(b"sample")
    (folder / "._Movie.mkv").write_bytes(b"appledouble")
    torrent = {"hash": H, "save_path": str(root)}
    entries = [
        {"name": "Movie/Movie.mkv", "priority": 1},
        {"name": "Movie/Movie.nfo", "priority": 1},
        {"name": "Movie/cover.jpg", "priority": 1},
        {"name": "Movie/theme.mp3", "priority": 1},
        {"name": "Movie/Sample/sample.mkv", "priority": 1},
        {"name": "Movie/._Movie.mkv", "priority": 1},
        {"name": "Movie/ignored.mkv", "priority": 0},
    ]
    selected = sources(torrent, entries, root, root / "deleted")
    assert selected == [folder / "Movie.mkv"]


def test_music_album_is_skipped(tmp_path):
    root = tmp_path / "downloads"
    album = root / "Album"
    album.mkdir(parents=True)
    (album / "track01.flac").write_bytes(b"audio")
    (album / "track02.mp3").write_bytes(b"audio")
    (album / "cover.jpg").write_bytes(b"jpg")
    torrent = {"hash": H, "save_path": str(root)}
    entries = [
        {"name": "Album/track01.flac", "priority": 1},
        {"name": "Album/track02.mp3", "priority": 1},
        {"name": "Album/cover.jpg", "priority": 1},
    ]
    assert sources(torrent, entries, root, root / "deleted") == []


def test_save_path_under_quarantine_is_allowed(tmp_path):
    root = tmp_path / "downloads"
    archive = root / "deleted"
    qdir = archive / H / "Show"
    qdir.mkdir(parents=True)
    video = qdir / "E01.mkv"
    video.write_bytes(b"video")
    torrent = {"hash": H, "save_path": str(archive / H)}
    entries = [{"name": "Show/E01.mkv", "priority": 1}]
    selected = sources(torrent, entries, root, archive)
    assert selected == [video]


def test_library_source_maps_quarantine_back(tmp_path):
    root = tmp_path / "downloads"
    archive = root / "deleted"
    relocated = archive / H / "Show" / "E01.mkv"
    relocated.parent.mkdir(parents=True)
    relocated.write_bytes(b"video")
    mapped = library_source(relocated, root, archive)
    assert mapped == root / "Show" / "E01.mkv"
    assert library_final(relocated, root, archive) == root / "Show" / "E01.mp4"
    assert library_source(root / "Show" / "E01.mkv", root, archive) == root / "Show" / "E01.mkv"


def test_internal_media_agent_path_still_rejected(tmp_path):
    root = tmp_path / "downloads"
    work = root / ".media-agent" / H
    work.mkdir(parents=True)
    (work / "clip.mkv").write_bytes(b"video")
    torrent = {"hash": H, "save_path": str(root)}
    entries = [{"name": f".media-agent/{H}/clip.mkv", "priority": 1}]
    with pytest.raises(ValueError, match="Internal path"):
        sources(torrent, entries, root, root / "deleted")
