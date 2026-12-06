"""Remembered picker / viewer window position (clamped to the screen)."""
from __future__ import annotations

import pytest

SCREEN = (0, 0, 1920, 1080)


def test_clamp_keeps_a_window_that_fits(app_module):
    assert app_module.clamp_geometry("900x700+300+120", SCREEN) == "900x700+300+120"


def test_clamp_slides_off_screen_window_back(app_module):
    # Saved on a second monitor that's now unplugged.
    assert app_module.clamp_geometry("900x700+2500+-40", SCREEN) == "900x700+1020+0"


def test_clamp_shrinks_window_bigger_than_screen(app_module):
    assert app_module.clamp_geometry("2400x1300+0+0", SCREEN) == "1920x1080+0+0"


def test_clamp_allows_monitor_left_of_main(app_module):
    bounds = (-1920, 0, 3840, 1080)
    assert app_module.clamp_geometry("800x600+-1500+100", bounds) == "800x600+-1500+100"


@pytest.mark.parametrize("bad", ["", "garbage", "800x600", None])
def test_clamp_rejects_unreadable(app_module, bad):
    assert app_module.clamp_geometry(bad, SCREEN) is None


def test_apply_ignores_missing_or_bad(app_module):
    assert app_module.apply_window_geometry(object(), None) is False
    assert app_module.apply_window_geometry(object(), {"geometry": "nope"}) is False


def test_remember_saves_to_config(app_module, monkeypatch):
    saved = {}
    monkeypatch.setattr(app_module, "save_json", lambda path, data: saved.update(data))
    app = app_module.App.__new__(app_module.App)
    app.cfg = {"picker_geometry": None}
    dlg = type("D", (), {})()
    dlg.saved_geometry = {"geometry": "900x700+300+120", "zoomed": False}
    dlg.viewer_geometry = None
    app._remember_picker_geometry(dlg)
    assert app.cfg["picker_geometry"]["geometry"] == "900x700+300+120"
    assert "viewer_geometry" not in app.cfg
    assert saved["picker_geometry"] == dlg.saved_geometry
