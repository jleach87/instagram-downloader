"""Profile-picture avatar: archive_api.fetch_profile_pic and App._refresh_avatar."""
from __future__ import annotations

import os
import threading
import time
from io import BytesIO
from types import SimpleNamespace

import pytest

import archive_api as api

USER = "someuser"
PIC_URL = "https://cdn.example.invalid/pic.jpg"


def _png_bytes() -> bytes:
    Image = pytest.importorskip("PIL.Image")
    buf = BytesIO()
    Image.new("RGB", (8, 8), (200, 40, 90)).save(buf, "PNG")
    return buf.getvalue()


def _image(fake_response, data=b"img", status=200):
    r = fake_response(status_code=status)
    r.content = data
    return r


def _session(fake_session, responses):
    return fake_session(responses=responses, cookies=[("csrftoken", "t", ".instagram.com")])


# ---------- archive_api.fetch_profile_pic ----------

def test_fetch_profile_pic_prefers_hd(fake_session, fake_response):
    body = {"status": "ok", "data": {"user": {"profile_pic_url": "low", "profile_pic_url_hd": PIC_URL}}}
    s = _session(fake_session, [fake_response(json_body=body), _image(fake_response, b"JPEG")])
    assert api.fetch_profile_pic(s, USER) == b"JPEG"
    assert s.calls[0].params == {"username": USER}
    assert s.calls[0].url == api.PROFILE_INFO_URL
    assert s.calls[1].url == PIC_URL
    assert len(s.calls) == 2  # one API request + one image download, nothing else


def test_fetch_profile_pic_falls_back_to_standard_url(fake_session, fake_response):
    body = {"status": "ok", "data": {"user": {"profile_pic_url": PIC_URL}}}
    s = _session(fake_session, [fake_response(json_body=body), _image(fake_response)])
    assert api.fetch_profile_pic(s, USER) == b"img"
    assert s.calls[1].url == PIC_URL


@pytest.mark.parametrize("resp_kwargs", [
    {"status_code": 400, "json_body": {"status": "fail", "message": "feedback_required"}},
    {"status_code": 429, "json_body": {"status": "fail"}},
    {"status_code": 302, "headers": {"Location": "https://www.instagram.com/accounts/login/?next=/"}},
])
def test_fetch_profile_pic_block_raises_blocked(fake_session, fake_response, resp_kwargs):
    s = _session(fake_session, [fake_response(**resp_kwargs)])
    with pytest.raises(api.InstagramBlockedError):
        api.fetch_profile_pic(s, USER)
    assert len(s.calls) == 1


def test_fetch_profile_pic_missing_url_raises(fake_session, fake_response):
    s = _session(fake_session, [fake_response(json_body={"status": "ok", "data": {"user": {}}})])
    with pytest.raises(RuntimeError):
        api.fetch_profile_pic(s, USER)


def test_fetch_profile_pic_bad_image_raises(fake_session, fake_response):
    body = {"status": "ok", "data": {"user": {"profile_pic_url": PIC_URL}}}
    s = _session(fake_session, [fake_response(json_body=body), _image(fake_response, b"", 404)])
    with pytest.raises(RuntimeError):
        api.fetch_profile_pic(s, USER)


# ---------- App._refresh_avatar ----------

@pytest.fixture
def app(app_module, monkeypatch):
    if not app_module.PIL_AVAILABLE:
        pytest.skip("Pillow not installed")
    a = app_module.App.__new__(app_module.App)
    a.logged_in_user = USER
    a.cfg = {"accounts": {USER: {}}}
    a.loader = SimpleNamespace(context=SimpleNamespace(_session=object()))
    a.logs = []
    a.log = a.logs.append
    a._ui = lambda fn: fn()
    a.username_var = SimpleNamespace(get=lambda: USER)
    a.avatar_canvas = None
    a.draws = []
    a._draw_avatar = lambda canvas, user: a.draws.append(user)
    a.blocks = []
    a._note_instagram_block = lambda e, **kw: a.blocks.append((e, kw))

    started = []

    class SyncThread:
        def __init__(self, target, daemon=None):
            self.target = target

        def start(self):
            started.append(True)
            self.target()

    monkeypatch.setattr(app_module.threading, "Thread", SyncThread)
    a.started = started
    return a


def test_refresh_avatar_fetches_and_caches(app, app_module, monkeypatch):
    data = _png_bytes()
    monkeypatch.setattr(app_module.archive_api, "fetch_profile_pic", lambda s, u: data)
    app._refresh_avatar(USER)
    assert app._avatar_path(USER).read_bytes() == data
    assert app.draws == [USER, USER]  # letter/stale first, then the new picture
    assert app.logs == []


def test_refresh_avatar_uses_fresh_cache_without_fetching(app, app_module, monkeypatch):
    path = app._avatar_path(USER)
    path.parent.mkdir()
    path.write_bytes(_png_bytes())
    monkeypatch.setattr(app_module.archive_api, "fetch_profile_pic",
                        lambda *a: pytest.fail("should not fetch"))
    app._refresh_avatar(USER)
    assert app.started == []


def test_refresh_avatar_refetches_stale_cache(app, app_module, monkeypatch):
    path = app._avatar_path(USER)
    path.parent.mkdir()
    path.write_bytes(b"old")
    old = time.time() - app_module.AVATAR_MAX_AGE_SECS - 60
    os.utime(path, (old, old))
    data = _png_bytes()
    monkeypatch.setattr(app_module.archive_api, "fetch_profile_pic", lambda s, u: data)
    app._refresh_avatar(USER)
    assert path.read_bytes() == data


def test_refresh_avatar_skips_while_cooling_down(app, app_module, monkeypatch):
    app.cfg["accounts"][USER]["blocked_until"] = time.time() + 600
    monkeypatch.setattr(app_module.archive_api, "fetch_profile_pic",
                        lambda *a: pytest.fail("should not fetch"))
    app._refresh_avatar(USER)
    assert app.started == []


def test_refresh_avatar_block_records_backoff(app, app_module, monkeypatch):
    def blocked(*a):
        raise api.InstagramBlockedError("profile info returned 400 feedback_required")
    monkeypatch.setattr(app_module.archive_api, "fetch_profile_pic", blocked)
    app._refresh_avatar(USER)
    assert len(app.blocks) == 1
    assert app.blocks[0][1] == {"username": USER, "quiet": True}  # no dialog for a cosmetic request
    assert not app._avatar_path(USER).exists()


def test_refresh_avatar_failure_not_retried_for_a_day(app, app_module, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module.archive_api, "fetch_profile_pic",
                        lambda s, u: calls.append(u) or b"not an image")
    app._refresh_avatar(USER)
    app._refresh_avatar(USER)
    assert calls == [USER]
    assert app.cfg["accounts"][USER]["avatar_failed_at"] > 0


def test_refresh_avatar_other_error_keeps_letter(app, app_module, monkeypatch):
    monkeypatch.setattr(app_module.archive_api, "fetch_profile_pic", lambda s, u: b"not an image")
    app._refresh_avatar(USER)
    assert not app._avatar_path(USER).exists()
    assert app.blocks == []
    assert any("profile picture" in line for line in app.logs)
    assert app.draws == [USER]
