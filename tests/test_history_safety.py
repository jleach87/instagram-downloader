"""Download history (downloaded.json) is the only record of what's been
handled, so it must survive the files being moved and the JSON being damaged."""
from __future__ import annotations

import json
import threading
from datetime import date
from types import SimpleNamespace

import pytest

USER = "someuser"


@pytest.fixture
def app(app_module):
    a = app_module.App.__new__(app_module.App)
    a.logged_in_user = USER
    a.loader = SimpleNamespace(context=SimpleNamespace(_session=object()))
    a.downloaded = set()
    a.history = []
    a._history_lock = threading.Lock()
    a.logs = []
    a.log = a.logs.append
    return a


def test_moving_downloaded_files_does_not_make_posts_new(app, app_module, tmp_path, monkeypatch):
    # Download two posts (files land in a creator folder), then move every file away.
    out = tmp_path / "downloads" / "creator"
    out.mkdir(parents=True)
    for sc in ("AAA", "BBB"):
        (out / f"creator - 2026-12-01 {sc}.jpg").write_bytes(b"x")
        app._record_history(sc, "downloaded", True, owner="creator")
    for f in out.iterdir():
        f.rename(tmp_path / f.name)
    assert not any(out.iterdir())

    # Fresh start: history comes back from downloaded.json alone.
    data, _ = app_module.load_history(app_module.DOWNLOADED_PATH)
    app.downloaded = set(data["shortcodes"])
    assert app.downloaded == {"AAA", "BBB"}

    # Recheck: only the never-downloaded post counts as new.
    monkeypatch.setattr(app_module.archive_api, "iter_saved_media",
                        lambda *a, **k: iter([{"code": "AAA"}, {"code": "BBB"}, {"code": "CCC"}]))
    shown = []
    app._session = lambda: None
    app._progress_indeterminate = app._progress_reset = lambda *a: None
    app._ui = lambda fn: fn()
    app.count_var = SimpleNamespace(set=shown.append)
    app._check_counts_worker()
    assert shown == ["1 new of 3 total saved"]


def test_save_is_atomic_and_leaves_no_temp(app_module, tmp_path):
    p = tmp_path / "downloaded.json"
    app_module.save_json(p, {"shortcodes": ["A"], "history": []})
    app_module.save_json(p, {"shortcodes": ["A", "B"], "history": []})
    assert json.loads(p.read_text())["shortcodes"] == ["A", "B"]
    assert not (tmp_path / "downloaded.json.tmp").exists()


def test_backup_once_per_day_and_rotates(app_module, tmp_path):
    p = tmp_path / "downloaded.json"
    app_module.save_json(p, {"shortcodes": ["A"], "history": []})
    for day in range(1, 15):
        app_module.backup_history(p, today=date(2026, 12, day), keep=10)
    app_module.backup_history(p, today=date(2026, 12, 14), keep=10)  # same day again: no-op
    names = sorted(f.name for f in (tmp_path / "history-backups").iterdir())
    assert len(names) == 10
    assert names[0] == "downloaded-2026-12-05.json" and names[-1] == "downloaded-2026-12-14.json"


def test_corrupt_history_is_kept_and_restored_from_backup(app_module, tmp_path):
    p = tmp_path / "downloaded.json"
    app_module.save_json(p, {"shortcodes": ["GOOD"], "history": []})
    app_module.backup_history(p, today=date(2026, 12, 5))
    p.write_text('{"shortcodes": ["GOOD", "NEW"', encoding="utf-8")  # half-written

    data, notes = app_module.load_history(p)
    assert data["shortcodes"] == ["GOOD"]
    assert json.loads(p.read_text())["shortcodes"] == ["GOOD"]  # restored on disk
    corrupt = list(tmp_path.glob("downloaded.json.corrupt-*"))
    assert len(corrupt) == 1 and "NEW" in corrupt[0].read_text()  # never thrown away
    assert any("unreadable" in n for n in notes) and any("Restored" in n for n in notes)


def test_missing_history_is_restored_from_backup(app_module, tmp_path):
    p = tmp_path / "downloaded.json"
    app_module.save_json(p, {"shortcodes": ["X"], "history": []})
    app_module.backup_history(p, today=date(2026, 12, 5))
    p.unlink()
    data, notes = app_module.load_history(p)
    assert data["shortcodes"] == ["X"] and notes


def test_first_run_starts_empty(app_module, tmp_path):
    data, notes = app_module.load_history(tmp_path / "downloaded.json")
    assert data == {"shortcodes": [], "history": []} and notes == []
