"""Pure helpers in instagram_downloader: JSON I/O, config migration,
collision-safe naming, rename/cleanup and the shortcode regex."""
from __future__ import annotations

from datetime import date

import pytest


# ---------- load_json / save_json ----------

def test_save_then_load_roundtrip(app_module, tmp_path):
    p = tmp_path / "x.json"
    data = {"shortcodes": ["a", "b"], "history": [{"outcome": "downloaded"}]}
    app_module.save_json(p, data)
    assert app_module.load_json(p, None) == data


def test_load_json_missing_returns_default(app_module, tmp_path):
    assert app_module.load_json(tmp_path / "nope.json", {"d": 1}) == {"d": 1}


def test_load_json_corrupt_returns_default(app_module, tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    assert app_module.load_json(p, []) == []


def test_save_json_utf8(app_module, tmp_path):
    p = tmp_path / "u.json"
    app_module.save_json(p, {"name": "café ✨"})
    assert app_module.load_json(p, None) == {"name": "café ✨"}


# ---------- migrate_cfg ----------

def test_migrate_legacy_config(app_module):
    legacy = {"username": " jordan ", "download_folder": "C:/dl",
              "archived_collection_id": "123"}
    new, migrated = app_module.migrate_cfg(legacy)
    assert migrated is True
    assert new == {
        "download_folder": "C:/dl",
        "last_used_account": "jordan",
        "accounts": {"jordan": {"archived_collection_id": "123"}},
    }


def test_migrate_legacy_without_cid(app_module):
    new, _ = app_module.migrate_cfg({"username": "jordan"})
    assert new["accounts"] == {"jordan": {"archived_collection_id": ""}}
    assert new["download_folder"] == ""


def test_migrate_empty_config(app_module):
    new, migrated = app_module.migrate_cfg({})
    assert migrated is True
    assert new == {"download_folder": "", "last_used_account": "", "accounts": {}}


def test_migrate_already_multi_account_is_noop(app_module):
    cfg = {"download_folder": "x", "last_used_account": "a",
           "accounts": {"a": {"archived_collection_id": "1"}}}
    new, migrated = app_module.migrate_cfg(cfg)
    assert migrated is False
    assert new is cfg


# ---------- next_available_name ----------

def test_next_name_free(app_module, tmp_path):
    assert app_module.next_available_name(tmp_path, "2024-05-01", ".jpg") == tmp_path / "2024-05-01.jpg"


def test_next_name_collisions(app_module, tmp_path):
    (tmp_path / "2024-05-01.jpg").touch()
    assert app_module.next_available_name(tmp_path, "2024-05-01", ".jpg").name == "2024-05-01-2.jpg"
    (tmp_path / "2024-05-01-2.jpg").touch()
    assert app_module.next_available_name(tmp_path, "2024-05-01", ".jpg").name == "2024-05-01-3.jpg"


def test_next_name_extension_independent(app_module, tmp_path):
    (tmp_path / "2024-05-01.jpg").touch()
    assert app_module.next_available_name(tmp_path, "2024-05-01", ".mp4").name == "2024-05-01.mp4"


def test_next_name_fills_from_2_not_gaps(app_module, tmp_path):
    # Documented behaviour: counts up from -2 until a free slot; a gap at -2 is reused.
    (tmp_path / "2024-05-01.jpg").touch()
    (tmp_path / "2024-05-01-3.jpg").touch()
    assert app_module.next_available_name(tmp_path, "2024-05-01", ".jpg").name == "2024-05-01-2.jpg"


# ---------- rename_and_cleanup ----------

def _make_temp(tmp_path, names):
    temp = tmp_path / "out" / "ABC123"
    temp.mkdir(parents=True)
    for n in names:
        (temp / n).write_bytes(n.encode())
    return temp


def test_rename_carousel(app_module, tmp_path):
    out = tmp_path / "out"
    temp = _make_temp(tmp_path, [
        "2024-05-01_10-00-00_UTC_2.jpg",
        "2024-05-01_10-00-00_UTC_1.jpg",
        "2024-05-01_10-00-00_UTC_3.MP4",
        "2024-05-01_10-00-00_UTC.json.xz",
        "2024-05-01_10-00-00_UTC.txt",
    ])
    logs = []
    moved = app_module.rename_and_cleanup(temp, date(2024, 5, 1), out, logs.append)
    assert moved == 3
    assert not temp.exists()
    assert sorted(p.name for p in out.iterdir()) == [
        "2024-05-01-2.jpg", "2024-05-01.jpg", "2024-05-01.mp4",
    ]
    # Sorted by source name, so _1 becomes the un-suffixed file.
    assert (out / "2024-05-01.jpg").read_bytes() == b"2024-05-01_10-00-00_UTC_1.jpg"
    assert (out / "2024-05-01-2.jpg").read_bytes() == b"2024-05-01_10-00-00_UTC_2.jpg"
    assert "  -> 2024-05-01.jpg" in logs


def test_rename_avoids_existing_files(app_module, tmp_path):
    out = tmp_path / "out"
    temp = _make_temp(tmp_path, ["a.jpg"])
    (out / "2024-05-01.jpg").write_bytes(b"earlier post")
    app_module.rename_and_cleanup(temp, date(2024, 5, 1), out, lambda m: None)
    assert (out / "2024-05-01.jpg").read_bytes() == b"earlier post"
    assert (out / "2024-05-01-2.jpg").read_bytes() == b"a.jpg"


@pytest.mark.parametrize("ext", [".jpg", ".jpeg", ".png", ".mp4", ".JPG", ".Png"])
def test_rename_accepts_media_exts(app_module, tmp_path, ext):
    out = tmp_path / "out"
    temp = _make_temp(tmp_path, [f"file{ext}"])
    assert app_module.rename_and_cleanup(temp, date(2024, 1, 2), out, lambda m: None) == 1
    assert (out / f"2024-01-02{ext.lower()}").exists()


def test_rename_missing_dir(app_module, tmp_path):
    logs = []
    assert app_module.rename_and_cleanup(tmp_path / "gone", date(2024, 1, 1), tmp_path, logs.append) == 0
    assert logs == ["  (no folder gone to process)"]


def test_rename_rmtree_failure_is_logged(app_module, tmp_path, monkeypatch):
    out = tmp_path / "out"
    temp = _make_temp(tmp_path, ["a.jpg"])

    def boom(path):
        raise OSError("locked")
    monkeypatch.setattr(app_module.shutil, "rmtree", boom)
    logs = []
    assert app_module.rename_and_cleanup(temp, date(2024, 1, 1), out, logs.append) == 1
    assert any("left ABC123 in place" in m for m in logs)


# ---------- SHORTCODE_RE ----------

@pytest.mark.parametrize("url,code", [
    ("https://www.instagram.com/p/CxYz_12-3/", "CxYz_12-3"),
    ("https://instagram.com/reel/AbC123/?igsh=xyz", "AbC123"),
    ("instagram.com/tv/Q-q_9", "Q-q_9"),
    ("https://www.instagram.com/p/ABC/?img_index=2", "ABC"),
])
def test_shortcode_regex_matches(app_module, url, code):
    m = app_module.SHORTCODE_RE.search(url)
    assert m and m.group(1) == code


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/someuser/",
    "https://example.com/p/ABC/",
    "not a url",
])
def test_shortcode_regex_rejects(app_module, url):
    assert app_module.SHORTCODE_RE.search(url) is None


# ---------- per-creator layout ----------

@pytest.mark.parametrize("raw, expected", [
    ("some.creator", "some.creator"),
    ("", "_unknown creator"),
    (None, "_unknown creator"),
    ("trailing.", "trailing"),
    ("CON", "CON_"),
    ("a/b:c", "a_b_c"),
])
def test_creator_folder_name(app_module, raw, expected):
    assert app_module.creator_folder_name(raw) == expected


def test_rename_into_creator_folder(app_module, tmp_path):
    out = tmp_path / "out"
    temp = _make_temp(tmp_path, ["x_1.jpg", "x_2.jpg", "x_3.mp4"])
    logs = []
    moved = app_module.rename_and_cleanup(temp, date(2024, 5, 1), out, logs.append, owner="some.creator")
    assert moved == 3
    assert not temp.exists()
    creator = out / "some.creator"
    assert sorted(p.name for p in creator.iterdir()) == [
        "2024-05-01 - some.creator-2.jpg",
        "2024-05-01 - some.creator.jpg",
        "2024-05-01 - some.creator.mp4",
    ]
    assert (creator / "2024-05-01 - some.creator.jpg").read_bytes() == b"x_1.jpg"
    assert "  -> some.creator/2024-05-01 - some.creator.jpg" in logs
    # Nothing lands loose in the download folder any more.
    assert sorted(p.name for p in out.iterdir()) == ["some.creator"]


def test_rename_creator_folder_avoids_existing(app_module, tmp_path):
    out = tmp_path / "out"
    (out / "c").mkdir(parents=True)
    (out / "c" / "2024-05-01 - c.jpg").write_bytes(b"earlier")
    temp = _make_temp(tmp_path, ["a.jpg"])
    app_module.rename_and_cleanup(temp, date(2024, 5, 1), out, lambda m: None, owner="c")
    assert (out / "c" / "2024-05-01 - c.jpg").read_bytes() == b"earlier"
    assert (out / "c" / "2024-05-01 - c-2.jpg").read_bytes() == b"a.jpg"


def test_rename_unknown_owner(app_module, tmp_path):
    out = tmp_path / "out"
    temp = _make_temp(tmp_path, ["a.jpg"])
    app_module.rename_and_cleanup(temp, date(2024, 5, 1), out, lambda m: None, owner="")
    assert (out / "_unknown creator" / "2024-05-01 - _unknown creator.jpg").exists()


def test_app_icon_files_exist_and_ico_has_all_sizes(app_module):
    from pathlib import Path
    root = Path(app_module.__file__).resolve().parent
    assert (root / "assets" / "app.png").exists()
    PIL = __import__("pytest").importorskip("PIL.Image")
    sizes = PIL.open(root / "assets" / "app.ico").info["sizes"]
    assert {(16, 16), (32, 32), (48, 48), (256, 256)} <= set(sizes)


def test_set_app_icon_ignores_missing_files(app_module, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "ICON_ICO", tmp_path / "none.ico")
    monkeypatch.setattr(app_module, "ICON_PNG", tmp_path / "none.png")
    calls = []
    fake_root = type("R", (), {"iconbitmap": lambda *a, **k: calls.append(a),
                               "iconphoto": lambda *a, **k: calls.append(a)})()
    app_module.set_app_icon(fake_root)
    assert calls == []
