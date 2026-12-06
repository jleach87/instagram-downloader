"""Saved-posts listing and Instagram back-off handling in the App, without a Tk window."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

USER = "someuser"


@pytest.fixture
def app(app_module, monkeypatch):
    a = app_module.App.__new__(app_module.App)
    a.logged_in_user = USER
    a.cfg = {"download_folder": "", "last_used_account": USER, "accounts": {USER: {}}}
    a.loader = SimpleNamespace(context=SimpleNamespace(_session=object()))
    a.downloaded = {"OLD"}
    a.history = []
    a._history_lock = threading.Lock()
    a.logs = []
    a.log = a.logs.append
    a.ui_calls = []
    a._ui = a.ui_calls.append
    a._progress_reset = lambda: None
    a._progress_indeterminate = lambda *_: None
    return a


def _iphone_media(code, media_type=1):
    return {
        "code": code, "pk": "12345", "media_type": media_type, "taken_at": 1765000000,
        "has_liked": False, "like_count": 0, "caption": None,
        "image_versions2": {"candidates": [{"url": "https://example.invalid/a.jpg"}]},
    }


def test_iter_saved_posts_builds_posts(app, app_module, monkeypatch):
    monkeypatch.setattr(app_module.archive_api, "iter_saved_media",
                        lambda session, user: iter([_iphone_media("AAA"), {"code": "BAD", "media_type": 99}]))
    posts = list(app._iter_saved_posts())
    assert [p.shortcode for p in posts] == ["AAA"]
    assert posts[0].typename == "GraphImage"
    assert posts[0].mediaid == 12345
    assert any("BAD" in line for line in app.logs)


def test_check_counts_uses_saved_feed(app, app_module, monkeypatch):
    monkeypatch.setattr(app_module.archive_api, "iter_saved_media",
                        lambda session, user, page_size=None: iter([{"code": "OLD"}, {"code": "NEW1"}, {"code": "NEW2"}]))
    app._check_counts_worker()
    assert "Check: 2 new of 3 total saved." in app.logs


def test_block_records_cooldown_and_warns(app, app_module):
    err = app_module.archive_api.InstagramBlockedError("saved feed returned 400 feedback_required")
    before = time.time()
    app._note_instagram_block(err)
    until = app.cfg["accounts"][USER]["blocked_until"]
    assert until >= before + app_module.BLOCK_COOLDOWN_SECS - 1
    saved = app_module.load_json(app_module.CONFIG_PATH, None)
    assert saved["accounts"][USER]["blocked_until"] == until
    assert any("feedback_required" in line for line in app.logs)
    assert len(app.ui_calls) == 1  # the warning dialog, scheduled on the Tk thread


def test_cooldown_prompts_only_while_active(app, app_module, monkeypatch):
    asked = []
    monkeypatch.setattr(app_module.messagebox, "askyesno", lambda *a, **k: asked.append(a) or False)
    app.root = None
    assert app._confirm_not_cooling_down() is True
    assert asked == []
    app.cfg["accounts"][USER]["blocked_until"] = time.time() + 600
    assert app._confirm_not_cooling_down() is False
    assert len(asked) == 1


def _download_app(app, app_module, monkeypatch, tmp_path, posts_iter):
    monkeypatch.setattr(app_module, "PIL_AVAILABLE", False)
    app.folder_var = SimpleNamespace(get=lambda: str(tmp_path / "out"))
    app._progress_set = lambda *a: None
    app._progress_done = lambda *a: None
    app._iter_saved_posts = lambda: posts_iter
    handled = []
    app._handle_post = lambda post, out_dir, **kw: handled.append(post.shortcode) or "downloaded"
    return handled


def test_block_mid_listing_stops_run_instead_of_hanging(app, app_module, monkeypatch, tmp_path):
    """A block raised by the saved-feed producer thread must end the run, not hang it."""
    blocked = app_module.archive_api.InstagramBlockedError("saved feed returned 400 feedback_required")

    def posts():
        yield SimpleNamespace(shortcode="P1", typename="GraphImage")
        yield SimpleNamespace(shortcode="P2", typename="GraphImage")
        raise blocked

    handled = _download_app(app, app_module, monkeypatch, tmp_path, posts())
    result = {}
    t = threading.Thread(target=lambda: result.setdefault("exc", _run(app)), daemon=True)
    t.start()
    t.join(timeout=10)
    assert not t.is_alive(), "download worker hung after the producer failed"
    assert result["exc"] is blocked
    assert handled == ["P1", "P2"]


def test_block_on_first_page_propagates(app, app_module, monkeypatch, tmp_path):
    blocked = app_module.archive_api.InstagramBlockedError("feedback_required")

    def posts():
        raise blocked
        yield  # pragma: no cover

    _download_app(app, app_module, monkeypatch, tmp_path, posts())
    assert _run(app) is blocked


def _run(app):
    try:
        app._download_saved_worker("only_new")
    except Exception as e:  # noqa: BLE001
        return e
    return None
