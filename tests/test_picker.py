"""Carousel picker selection overlay (iPhone-style check circles)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest


@pytest.fixture
def picker_cls(app_module):
    if not app_module.PIL_AVAILABLE:
        pytest.skip("Pillow not installed")
    return app_module.CarouselPickerDialog


def _thumb():
    from PIL import Image
    return Image.new("RGB", (200, 250), (120, 120, 120))


def _corner_pixel(img):
    """Centre of the check circle: top-right corner, inside the margin."""
    d = max(22, min(34, min(img.size) // 7))
    margin = max(6, d // 3)
    return img.getpixel((img.width - margin - d // 2, margin + int(d * 0.8)))


def test_selected_overlay_is_blue_and_same_size(picker_cls):
    out = picker_cls._with_check(_thumb(), True)
    assert out.size == (200, 250)
    r, g, b = _corner_pixel(out)
    assert b > 200 and r < 80  # iOS blue fill


def test_unselected_overlay_is_not_blue_and_dims(picker_cls):
    out = picker_cls._with_check(_thumb(), False)
    r, g, b = _corner_pixel(out)
    assert abs(r - b) < 30  # no blue fill
    assert out.getpixel((100, 200))[0] < 120  # rest of the thumb is dimmed


def test_toggle_updates_selection_and_button(picker_cls):
    rendered = []
    configured = {}
    dlg = picker_cls.__new__(picker_cls)
    dlg.selected = set()
    dlg.is_videos = [False] * 8
    dlg._viewer = None
    dlg._render_thumb = rendered.append
    dlg.download_btn = SimpleNamespace(configure=lambda **kw: configured.update(kw))

    dlg._toggle(2)
    assert dlg.selected == {2} and rendered == [2]
    assert configured == {"text": "Download 1/8", "state": "normal"}

    dlg._toggle(2)
    assert dlg.selected == set()
    assert configured == {"text": "Download 0/8", "state": "disabled"}


def test_shortcuts_ignore_missing_items_and_empty_download(picker_cls):
    dlg = picker_cls.__new__(picker_cls)
    dlg.originals = [None] * 3
    toggled, downloads = [], []
    dlg._toggle = toggled.append
    dlg._on_download = lambda: downloads.append(True)
    dlg.selected = set()
    dlg._shortcut_toggle(1)
    dlg._shortcut_toggle(5)  # key 6 on a 3-item post: nothing
    dlg._shortcut_download()  # nothing selected: no-op
    assert toggled == [1] and downloads == []
    dlg.selected = {1}
    dlg._shortcut_download()
    assert downloads == [True]
