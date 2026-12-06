"""App-level archive state machine and history recording, exercised without
building the Tk window (App.__new__ skips __init__)."""
from __future__ import annotations

from types import SimpleNamespace
import threading

import pytest

USER = "someuser"


@pytest.fixture
def app(app_module):
    a = app_module.App.__new__(app_module.App)
    a.logged_in_user = USER
    a.archived_collection_id = ""
    a._archive_disabled_reason = None
    a.cfg = {"download_folder": "", "last_used_account": USER, "accounts": {}}
    a.loader = SimpleNamespace(context=SimpleNamespace(_session=object()))
    a.downloaded = set()
    a.history = []
    a._history_lock = threading.Lock()
    a.logs = []
    a.log = a.logs.append
    return a


def _post(mediaid=111, shortcode="ABC"):
    return SimpleNamespace(mediaid=mediaid, shortcode=shortcode)


def test_first_archive_creates_collection_and_saves_cid(app, app_module, monkeypatch):
    calls = []

    def ensure(session, user, name, seed):
        calls.append((user, name, seed))
        return "CID1", None
    monkeypatch.setattr(app_module.archive_api, "ensure_archived_collection", ensure)
    monkeypatch.setattr(app_module.archive_api, "move_to_archived",
                        lambda *a: pytest.fail("seeded create should not also call move"))

    assert app._try_archive(_post(mediaid=111)) is True
    assert calls == [(USER, "Archived", 111)]
    assert app.archived_collection_id == "CID1"
    saved = app_module.load_json(app_module.CONFIG_PATH, None)
    assert saved["accounts"][USER]["archived_collection_id"] == "CID1"


def test_known_cid_uses_move(app, app_module, monkeypatch):
    app.archived_collection_id = "CID1"
    seen = []
    monkeypatch.setattr(app_module.archive_api, "move_to_archived",
                        lambda s, u, mid, cid: seen.append((u, mid, cid)) or (True, None))
    assert app._try_archive(_post(mediaid=222)) is True
    assert seen == [(USER, 222, "CID1")]


def test_move_failure_disables_for_rest_of_run(app, app_module, monkeypatch):
    app.archived_collection_id = "CID1"
    n = {"calls": 0}

    def move(*a):
        n["calls"] += 1
        return False, "rate-limited or session stale (x)"
    monkeypatch.setattr(app_module.archive_api, "move_to_archived", move)

    assert app._try_archive(_post()) is False
    assert app._archive_disabled_reason.startswith("rate-limited")
    # Sticky: later posts don't hit the API at all.
    assert app._try_archive(_post(mediaid=2)) is False
    assert n["calls"] == 1


def test_ensure_failure_disables(app, app_module, monkeypatch):
    monkeypatch.setattr(app_module.archive_api, "ensure_archived_collection",
                        lambda *a: (None, "could not list collections: boom"))
    assert app._try_archive(_post()) is False
    assert app._archive_disabled_reason == "could not list collections: boom"


def test_unexpected_exception_disables(app, app_module, monkeypatch):
    app.archived_collection_id = "CID1"

    def move(*a):
        raise RuntimeError("kaboom")
    monkeypatch.setattr(app_module.archive_api, "move_to_archived", move)
    assert app._try_archive(_post()) is False
    assert app._archive_disabled_reason == "unexpected error: kaboom"


def test_record_history_persists(app, app_module):
    app._record_history("ABC", "downloaded", True)
    app._record_history("XYZ", "unsaved", False)
    data = app_module.load_json(app_module.DOWNLOADED_PATH, None)
    assert data["shortcodes"] == ["ABC", "XYZ"]
    assert [h["outcome"] for h in data["history"]] == ["downloaded", "unsaved"]
    assert data["history"][0]["archived"] is True
    assert data["history"][0]["account"] == USER
    assert "downloaded_at" in data["history"][0]


def test_unsave_records_even_on_failure(app, app_module, monkeypatch):
    monkeypatch.setattr(app_module.archive_api, "remove_from_saved",
                        lambda *a: (False, "web unsave failed: x"))
    app._unsave_post(SimpleNamespace(mediaid=5, shortcode="UNS"))
    assert "UNS" in app.downloaded
    assert app.history[-1]["outcome"] == "unsaved"
    assert any("Unsave FAILED" in m for m in app.logs)


def test_account_cid_helpers(app, app_module):
    assert app._get_account_cid("nobody") == ""
    app._set_account_cid("other", "C9")
    assert app._get_account_cid("other") == "C9"
    assert app_module.load_json(app_module.CONFIG_PATH, None)["accounts"]["other"] == {
        "archived_collection_id": "C9"}


def test_known_accounts_merges_cfg_and_session_files(app, app_module, tmp_path):
    app.cfg["accounts"] = {"bravo": {}, "alpha": {}}
    (tmp_path / "charlie.session").touch()
    (tmp_path / "alpha.session").touch()
    assert app._known_accounts() == ["alpha", "bravo", "charlie"]


def test_record_history_stores_owner_for_downloads(app, app_module):
    app._record_history("ABC", "downloaded", True, owner="some.creator")
    app._record_history("XYZ", "skipped", False)
    saved = app_module.load_json(app_module.DOWNLOADED_PATH, None)
    assert saved["history"][0]["owner"] == "some.creator"
    assert "owner" not in saved["history"][1]


def test_download_one_uses_creator_layout(app, app_module, tmp_path, monkeypatch):
    from datetime import datetime as dt
    out = tmp_path / "dl"
    post = SimpleNamespace(shortcode="SC1", owner_username="some.creator",
                           date_utc=dt(2024, 5, 1, 10, 0, 0), mediaid=1)

    def fake_download_post(p, target):
        d = out / target
        d.mkdir(parents=True)
        (d / "2024-05-01_10-00-00_UTC.jpg").write_bytes(b"img")
    app.loader = SimpleNamespace(dirname_pattern="{target}", download_post=fake_download_post,
                                 context=SimpleNamespace(_session=object()))
    monkeypatch.setattr(app, "_try_archive", lambda p: False, raising=False)
    app._download_one(post, out)
    assert (out / "some.creator" / "some.creator - 2024-05-01.jpg").read_bytes() == b"img"
    assert app.history[-1]["owner"] == "some.creator"
