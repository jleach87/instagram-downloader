"""Find duplicates: detection, grouping order, and recycle-only removal."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

Image = pytest.importorskip("PIL.Image")


def _photo(path: Path, size=(300, 400), shade=0, fmt="JPEG", quality=90, stripe=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size)
    px = img.load()
    for y in range(size[1]):
        for x in range(size[0]):
            px[x, y] = ((x * 255 // size[0] + shade) % 256, (y * 255 // size[1]) % 256, 120)
    if stripe is not None:  # make a visibly different picture
        for y in range(size[1]):
            for x in range(stripe, min(size[0], stripe + size[0] // 3)):
                px[x, y] = (255, 255, 255)
    img.save(path, fmt, quality=quality)
    return path


def test_exact_and_near_duplicates_are_grouped_largest_first(app_module, tmp_path):
    a = _photo(tmp_path / "amy" / "2026-12-01 - amy.jpg", size=(600, 800))
    small = _photo(tmp_path / "amy" / "2026-12-01 - amy-2.jpg", size=(300, 400), quality=60)  # resized re-save
    copy = tmp_path / "bob" / "2026-11-01 - bob.jpg"
    copy.parent.mkdir()
    copy.write_bytes(a.read_bytes())  # byte-identical, other folder
    _photo(tmp_path / "amy" / "2026-12-02 - amy.jpg", size=(600, 800), stripe=0)  # different picture
    _photo(tmp_path / "2025-01-01.jpg", size=(400, 300))  # loose, landscape, unrelated
    seen = []
    groups = app_module.find_duplicate_groups(tmp_path, progress=lambda d, t: seen.append((d, t)))
    assert len(groups) == 1
    names = [g.path.name for g in groups[0]]
    assert set(names) == {a.name, small.name, copy.name}
    assert groups[0][-1].path == small  # fewest pixels last; the 600x800 copies come first
    assert seen[-1] == (5, 5)


def test_crop_with_other_shape_is_not_a_duplicate(app_module, tmp_path):
    _photo(tmp_path / "c" / "x.jpg", size=(400, 400))
    _photo(tmp_path / "c" / "y.jpg", size=(400, 600))
    assert app_module.find_duplicate_groups(tmp_path) == []


def test_cancel_stops_the_scan(app_module, tmp_path):
    _photo(tmp_path / "c" / "x.jpg")
    stop = threading.Event()
    stop.set()
    assert app_module.find_duplicate_groups(tmp_path, cancel=stop) == []


def test_recycle_uses_the_bin_and_reports_failures(app_module, tmp_path):
    ok, bad = tmp_path / "ok.jpg", tmp_path / "locked.jpg"
    ok.write_bytes(b"x")
    bad.write_bytes(b"x")
    sent = []

    def fake_send(p):
        if p.endswith("locked.jpg"):
            raise OSError("in use")
        sent.append(p)

    done, failed = app_module.recycle_files([ok, bad], send=fake_send)
    assert done == [ok] and failed[0][0] == bad and "in use" in failed[0][1]
    assert sent == [str(ok)]
    assert ok.exists() and bad.exists()  # the fake bin didn't delete anything itself


def test_human_size(app_module):
    assert app_module.human_size(512) == "512 bytes"
    assert app_module.human_size(2048) == "2.0 KB"
    assert app_module.human_size(5 * 1024 * 1024) == "5.0 MB"


def test_same_layout_in_different_colours_is_not_a_duplicate(app_module, tmp_path):
    from PIL import ImageDraw

    def scene(path, top, bottom):
        img = Image.new("RGB", (400, 500))
        d = ImageDraw.Draw(img)
        for y in range(500):
            t = y / 500
            d.line([(0, y), (400, y)], fill=tuple(int(top[k] * (1 - t) + bottom[k] * t) for k in range(3)))
        d.ellipse((120, 120, 280, 280), fill=(240, 240, 240))
        path.parent.mkdir(parents=True, exist_ok=True)
        img.save(path, quality=90)

    scene(tmp_path / "a" / "1.jpg", (74, 120, 201), (228, 163, 122))
    scene(tmp_path / "b" / "2.jpg", (159, 211, 192), (58, 122, 108))
    assert app_module.find_duplicate_groups(tmp_path) == []
