"""Shared pytest fixtures.

Every test runs without network access and without touching the real
config.json / downloaded.json / *.session files next to the app: the
`app_paths` fixture redirects the module-level paths into a temp dir.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ---------- network guard ----------

@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    """Fail loudly if anything tries a real HTTP call."""
    def _blocked(*args, **kwargs):
        raise AssertionError("real network call attempted during tests")
    monkeypatch.setattr(requests.Session, "request", _blocked)


# ---------- fake HTTP objects for archive_api ----------

class FakeResponse:
    def __init__(self, status_code=200, json_body=None, text=None, headers=None):
        self.status_code = status_code
        self._json = json_body
        self.headers = headers or {}
        if text is None:
            text = json.dumps(json_body) if json_body is not None else ""
        self.text = text

    def json(self):
        if self._json is None:
            raise ValueError("not JSON")
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error")


class FakeSession(requests.Session):
    """requests.Session with scripted responses and a call log.

    `responses` is a list consumed in order; an item may be a FakeResponse
    or an Exception instance (raised instead of returned).
    """

    def __init__(self, responses=(), cookies=()):
        super().__init__()
        self.responses = list(responses)
        self.calls: list[SimpleNamespace] = []
        for name, value, domain in cookies:
            self.cookies.set(name, value, domain=domain)

    def _next(self, method, url, **kwargs):
        self.calls.append(SimpleNamespace(method=method, url=url, **kwargs))
        if not self.responses:
            raise AssertionError(f"unexpected {method} {url}")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def get(self, url, **kwargs):
        return self._next("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._next("POST", url, **kwargs)


@pytest.fixture
def fake_response():
    return FakeResponse


@pytest.fixture
def fake_session():
    return FakeSession


# ---------- GUI module with paths redirected ----------

@pytest.fixture
def app_module(tmp_path, monkeypatch):
    """Import instagram_downloader with its on-disk state redirected to tmp_path.

    Importing the module does not create a Tk window, so this works headless.
    Skips cleanly if tkinter / instaloader / sv_ttk aren't installed.
    """
    pytest.importorskip("tkinter")
    pytest.importorskip("instaloader")
    pytest.importorskip("sv_ttk")
    import instagram_downloader as mod

    monkeypatch.setattr(mod, "SCRIPT_DIR", tmp_path)
    monkeypatch.setattr(mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(mod, "DOWNLOADED_PATH", tmp_path / "downloaded.json")
    return mod
