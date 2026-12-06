"""Re-process: scan the download folder, read tags from names, rename in place."""
from __future__ import annotations

from pathlib import Path


def _touch(d: Path, name: str) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_bytes(name.encode())
    return p


def test_parse_reads_tags_date_and_suffix(app_module, tmp_path):
    p = _touch(tmp_path / "nick", "nick - shirtless legs - 2026-12-01-2.jpg")
    it = app_module.parse_library_name(p, "nick")
    assert (it.creator, it.date, it.tags) == ("nick", "2026-12-01", ["shirtless", "legs"])
    plain = app_module.parse_library_name(_touch(tmp_path / "nick", "nick - 2026-11-30.mp4"), "nick")
    assert plain.tags == [] and plain.is_video


def test_parse_handles_old_comma_tags_and_rejects_foreign_files(app_module, tmp_path):
    d = tmp_path / "nick"
    assert app_module.parse_library_name(_touch(d, "nick - legs, bulge - 2026-12-01.jpg"), "nick").tags == ["legs", "bulge"]
    assert app_module.parse_library_name(_touch(d, "2026-12-01.jpg"), "nick") is None
    assert app_module.parse_library_name(_touch(d, "nick - notes.txt"), "nick") is None
    assert app_module.parse_library_name(_touch(d, "nick - holiday.jpg"), "nick") is None


def test_scan_interleaves_creators_and_skips_root_and_tagged(app_module, tmp_path):
    _touch(tmp_path, "2025-01-01.jpg")  # loose file from before creator folders
    for day in ("01", "02", "03"):
        _touch(tmp_path / "amy", f"amy - 2026-12-{day}.jpg")
    _touch(tmp_path / "Bob", "Bob - 2026-11-01.jpg")
    _touch(tmp_path / "Bob", "Bob - legs - 2026-11-02.jpg")
    items = app_module.scan_library(tmp_path)
    assert [i.path.name for i in items] == [
        "amy - 2026-12-03.jpg", "Bob - 2026-11-01.jpg", "amy - 2026-12-02.jpg", "amy - 2026-12-01.jpg"]
    every = app_module.scan_library(tmp_path, only_untagged=False)
    assert len(every) == 5 and any(i.tags == ["legs"] for i in every)


def test_scan_missing_folder_is_empty(app_module, tmp_path):
    assert app_module.scan_library(tmp_path / "nope") == []


def test_retag_adds_then_removes_tags(app_module, tmp_path):
    p = _touch(tmp_path / "nick", "nick - 2026-12-01.jpg")
    it = app_module.parse_library_name(p, "nick")
    app_module.retag_file(it, ["shirtless", "legs"])
    assert it.path.name == "nick - shirtless legs - 2026-12-01.jpg" and it.path.read_bytes() == p.name.encode()
    app_module.retag_file(it, [])
    assert it.path.name == "nick - 2026-12-01.jpg"
    assert [f.name for f in (tmp_path / "nick").iterdir()] == ["nick - 2026-12-01.jpg"]


def test_retag_never_overwrites_and_keeps_existing_suffix(app_module, tmp_path):
    d = tmp_path / "nick"
    other = _touch(d, "nick - legs - 2026-12-01.jpg")
    mine = app_module.parse_library_name(_touch(d, "nick - 2026-12-01.jpg"), "nick")
    app_module.retag_file(mine, ["legs"])
    assert mine.path.name == "nick - legs - 2026-12-01-2.jpg"
    assert other.read_bytes() == b"nick - legs - 2026-12-01.jpg"  # untouched
    before = mine.path
    app_module.retag_file(mine, ["legs"])  # same tags again: no rename to -3
    assert mine.path == before
    assert len(list(d.iterdir())) == 2
