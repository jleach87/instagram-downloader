"""Picker tags: chips select the item, tags go into file names and history."""
from __future__ import annotations

import threading
from datetime import date
from types import SimpleNamespace

import pytest


def _touch(d, name):
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(b"x")


def test_rename_puts_tags_in_name_and_keeps_untagged_plain(app_module, tmp_path):
    temp = tmp_path / "ABC"
    for n in ("01", "02", "04"):
        _touch(temp, f"2026-12-01_10-00-00_{n}.jpg")
    tags = {0: ["legs"], 3: ["shirtless", "bulge"]}
    app_module.rename_and_cleanup(temp, date(2026, 12, 1), tmp_path, lambda *_: None,
                                  owner="nick", tags_for=tags)
    names = sorted(p.name for p in (tmp_path / "nick").iterdir())
    assert names == ["nick - 2026-12-01.jpg", "nick - legs - 2026-12-01.jpg",
                     "nick - shirtless, bulge - 2026-12-01.jpg"]


def test_same_tag_same_day_gets_collision_suffix(app_module, tmp_path):
    temp = tmp_path / "ABC"
    _touch(temp, "x_01.jpg")
    _touch(temp, "x_02.jpg")
    app_module.rename_and_cleanup(temp, date(2026, 12, 1), tmp_path, lambda *_: None,
                                  owner="nick", tags_for={0: ["legs"], 1: ["legs"]})
    names = sorted(p.name for p in (tmp_path / "nick").iterdir())
    assert names == ["nick - legs - 2026-12-01-2.jpg", "nick - legs - 2026-12-01.jpg"]


def test_tag_label_strips_windows_bad_characters(app_module):
    assert app_module.tag_label(["a/b", "ok?", ""]) == "a_b, ok_"


def test_single_photo_post_becomes_one_node(app_module):
    post = SimpleNamespace(typename="GraphImage", url="https://cdn/x.jpg", is_video=False)
    [node] = app_module.post_media_nodes(post)
    assert node.display_url == "https://cdn/x.jpg" and node.is_video is False


@pytest.fixture
def picker(app_module):
    if not app_module.PIL_AVAILABLE:
        pytest.skip("Pillow not installed")
    cls = app_module.CarouselPickerDialog
    dlg = cls.__new__(cls)
    dlg.tag_names = ["shirtless", "legs", "boring", "bulge"]
    dlg.item_tags, dlg.chip_labels, dlg.selected = {}, {}, set()
    dlg._viewer = None
    dlg._toggle = lambda i: dlg.selected.symmetric_difference_update({i})
    return dlg


def test_tag_click_selects_and_untag_keeps_selection(picker):
    picker._toggle_tag(2, "legs")
    assert picker.selected == {2} and picker.tags_for(2) == ["legs"]
    picker._toggle_tag(2, "legs")
    assert picker.selected == {2} and picker.tags_for(2) == []


def test_tags_result_in_list_order_and_only_selected(picker):
    picker._toggle_tag(0, "bulge")
    picker._toggle_tag(0, "shirtless")
    picker._toggle_tag(1, "legs")
    picker.selected.discard(1)  # deselected after tagging: not downloaded, no tags
    assert picker.tags_result() == {0: ["shirtless", "bulge"]}


def test_history_records_tags(app_module):
    app = app_module.App.__new__(app_module.App)
    app.logged_in_user = "me"
    app.downloaded, app.history, app._history_lock = set(), [], threading.Lock()
    app._record_history("ABC", "downloaded", True, owner="nick", tags={0: ["legs"], 3: ["bulge"]})
    assert app.history[-1]["tags"] == {"1": ["legs"], "4": ["bulge"]}


def test_tag_list_comes_from_config(app_module):
    app = app_module.App.__new__(app_module.App)
    app.cfg = {"tags": ["a", " ", "b"]}
    assert app._tag_names() == ["a", "b"]
    app.cfg = {}
    assert app._tag_names() == app_module.DEFAULT_TAGS
