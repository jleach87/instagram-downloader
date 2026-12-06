"""Re-process: scan the download folder, read tags from names, rename in place."""
from __future__ import annotations

from pathlib import Path


def _touch(d: Path, name: str) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_bytes(name.encode())
    return p


def test_parse_reads_tags_date_and_suffix(app_module, tmp_path):
    p = _touch(tmp_path / "nick", "2026-12-01 - shirtless legs - nick-2.jpg")
    it = app_module.parse_library_name(p, "nick")
    assert (it.creator, it.date, it.tags) == ("nick", "2026-12-01", ["shirtless", "legs"])
    plain = app_module.parse_library_name(_touch(tmp_path / "nick", "2026-11-30 - nick.mp4"), "nick")
    assert plain.tags == [] and plain.is_video


def test_parse_handles_old_comma_tags_and_rejects_foreign_files(app_module, tmp_path):
    d = tmp_path / "nick"
    assert app_module.parse_library_name(_touch(d, "nick - legs, bulge - 2026-12-01.jpg"), "nick").tags == ["legs", "bulge"]
    assert app_module.parse_library_name(_touch(d, "2026-12-01.jpg"), "nick") is None
    assert app_module.parse_library_name(_touch(d, "nick - notes.txt"), "nick") is None
    assert app_module.parse_library_name(_touch(d, "nick - holiday.jpg"), "nick") is None
    assert app_module.parse_library_name(_touch(d, "2026-12-01 - someoneelse.jpg"), "nick") is None


def test_scan_interleaves_creators_and_skips_root_and_tagged(app_module, tmp_path):
    _touch(tmp_path, "2025-01-01.jpg")  # loose file from before creator folders
    for day in ("01", "02"):
        _touch(tmp_path / "amy", f"2026-12-{day} - amy.jpg")
    _touch(tmp_path / "amy", "amy - 2026-12-03.jpg")  # old creator-first name still counts
    _touch(tmp_path / "Bob", "2026-11-01 - Bob.jpg")
    _touch(tmp_path / "Bob", "2026-11-02 - legs - Bob.jpg")
    items = app_module.scan_library(tmp_path)
    assert [i.path.name for i in items] == [
        "amy - 2026-12-03.jpg", "2026-11-01 - Bob.jpg", "2026-12-02 - amy.jpg", "2026-12-01 - amy.jpg"]
    every = app_module.scan_library(tmp_path, only_untagged=False)
    assert len(every) == 5 and any(i.tags == ["legs"] for i in every)


def test_scan_missing_folder_is_empty(app_module, tmp_path):
    assert app_module.scan_library(tmp_path / "nope") == []


def test_retag_adds_then_removes_tags(app_module, tmp_path):
    p = _touch(tmp_path / "nick", "2026-12-01 - nick.jpg")
    it = app_module.parse_library_name(p, "nick")
    app_module.retag_file(it, ["shirtless", "legs"])
    assert it.path.name == "2026-12-01 - shirtless legs - nick.jpg" and it.path.read_bytes() == p.name.encode()
    app_module.retag_file(it, [])
    assert it.path.name == "2026-12-01 - nick.jpg"
    assert [f.name for f in (tmp_path / "nick").iterdir()] == ["2026-12-01 - nick.jpg"]


def test_retag_moves_old_creator_first_name_to_new_format(app_module, tmp_path):
    it = app_module.parse_library_name(_touch(tmp_path / "nick", "nick - legs - 2026-12-01-3.jpg"), "nick")
    assert it.tags == ["legs"] and it.date == "2026-12-01"
    app_module.retag_file(it, ["legs", "bulge"])
    assert it.path.name == "2026-12-01 - legs bulge - nick.jpg"


def test_retag_never_overwrites_and_keeps_existing_suffix(app_module, tmp_path):
    d = tmp_path / "nick"
    other = _touch(d, "2026-12-01 - legs - nick.jpg")
    mine = app_module.parse_library_name(_touch(d, "2026-12-01 - nick.jpg"), "nick")
    app_module.retag_file(mine, ["legs"])
    assert mine.path.name == "2026-12-01 - legs - nick-2.jpg"
    assert other.read_bytes() == b"2026-12-01 - legs - nick.jpg"  # untouched
    before = mine.path
    app_module.retag_file(mine, ["legs"])  # same tags again: no rename to -3
    assert mine.path == before
    assert len(list(d.iterdir())) == 2


class _FakeWin:
    """Just enough of a Tk window for enable_fullscreen / capture_window_geometry."""
    def __init__(self):
        self.full = False
        self.binds = {}

    def bind(self, seq, fn):
        self.binds[seq] = fn

    def attributes(self, name, value=None):
        assert name == "-fullscreen"
        if value is None:
            return self.full
        self.full = bool(value)

    def update_idletasks(self):
        pass

    def wm_geometry(self):
        return "1920x1080+0+0"

    def state(self):
        return "normal"


def test_f11_toggles_full_screen_and_escape_leaves_it_first(app_module):
    win, closed = _FakeWin(), []
    app_module.enable_fullscreen(win, on_escape=lambda: closed.append(True))
    win.binds["<F11>"](None)
    assert win.full
    win.binds["<Escape>"](None)  # first Esc only leaves full screen
    assert not win.full and not closed
    win.binds["<Escape>"](None)
    assert closed == [True]


def test_full_screen_is_remembered_as_maximised(app_module):
    win = _FakeWin()
    win.full = True
    assert app_module.capture_window_geometry(win) == {"geometry": "1920x1080+0+0", "zoomed": True}


def test_reprocess_thumbnails_grow_with_the_window(app_module):
    cls = app_module.ReprocessDialog
    small = cls.thumb_box_for(cls, 600, 500)
    big = cls.thumb_box_for(cls, 1900, 980)
    assert small == cls.THUMB  # never below the minimum
    assert big[0] > 400 and big[1] > 300
