"""BackgroundDownloader and ThumbnailPrefetcher threading behaviour, with fake posts."""
from __future__ import annotations

import threading
import time
from io import BytesIO
from types import SimpleNamespace

import pytest


# ---------- BackgroundDownloader ----------

def test_jobs_run_in_order_and_drain(app_module):
    out = []
    bd = app_module.BackgroundDownloader(log_fn=lambda m: None)
    for i in range(5):
        bd.enqueue(lambda i=i: out.append(i))
    bd.stop_and_drain()
    assert out == [0, 1, 2, 3, 4]


def test_job_exception_is_logged_and_worker_survives(app_module):
    logs, out = [], []
    bd = app_module.BackgroundDownloader(log_fn=logs.append)

    def bad():
        raise ValueError("cdn 404")
    bd.enqueue(bad)
    bd.enqueue(lambda: out.append("after"))
    bd.stop_and_drain()
    assert out == ["after"]
    assert logs == ["  background download failed: cdn 404"]


def test_stop_is_idempotent_and_rejects_new_jobs(app_module):
    out = []
    bd = app_module.BackgroundDownloader(log_fn=lambda m: None)
    bd.stop_and_drain()
    bd.stop_and_drain()
    bd.enqueue(lambda: out.append(1))
    assert out == []


# ---------- ThumbnailPrefetcher ----------

def _png_bytes(size=(40, 20)):
    Image = pytest.importorskip("PIL.Image")
    buf = BytesIO()
    Image.new("RGB", size, "red").save(buf, format="PNG")
    return buf.getvalue()


class FakeLoader:
    def __init__(self, raw, fail_urls=()):
        self.raw = raw
        self.fail_urls = set(fail_urls)
        self.fetched = []
        self.context = SimpleNamespace(get_raw=self._get_raw)

    def _get_raw(self, url):
        self.fetched.append(url)
        if url in self.fail_urls:
            raise ConnectionError(f"failed {url}")
        return SimpleNamespace(content=self.raw)


def _post(code, n=2, videos=()):
    nodes = [SimpleNamespace(display_url=f"{code}/{i}", is_video=i in videos) for i in range(n)]
    return SimpleNamespace(shortcode=code, typename="GraphSidecar", get_sidecar_nodes=lambda: iter(nodes))


@pytest.fixture
def prefetcher_cls(app_module):
    if not app_module.PIL_AVAILABLE:
        pytest.skip("Pillow not installed")
    return app_module.ThumbnailPrefetcher


def test_prefetch_returns_thumbnails(prefetcher_cls):
    loader = FakeLoader(_png_bytes((400, 200)))
    pf = prefetcher_cls(loader, log_fn=lambda m: None, max_dim=100)
    post = _post("A", n=3, videos={1})
    pf.enqueue(post)
    images, is_videos = pf.get_or_fetch(post)
    assert len(images) == 3
    assert is_videos == [False, True, False]
    assert max(images[0].size) <= 100
    pf.cancel()


def test_prefetch_dedupes_enqueue(prefetcher_cls):
    loader = FakeLoader(_png_bytes())
    pf = prefetcher_cls(loader, log_fn=lambda m: None)
    post = _post("A", n=1)
    pf.enqueue(post)
    pf.enqueue(post)
    pf.get_or_fetch(post)
    time.sleep(0.05)
    assert loader.fetched == ["A/0"]
    pf.cancel()


def test_prefetch_error_is_raised_to_caller(prefetcher_cls):
    loader = FakeLoader(_png_bytes(), fail_urls={"B/1"})
    pf = prefetcher_cls(loader, log_fn=lambda m: None)
    post = _post("B", n=2)
    pf.enqueue(post)
    with pytest.raises(RuntimeError, match="failed B/1"):
        pf.get_or_fetch(post)
    pf.cancel()


def test_evict_allows_refetch(prefetcher_cls):
    loader = FakeLoader(_png_bytes())
    pf = prefetcher_cls(loader, log_fn=lambda m: None)
    post = _post("C", n=1)
    pf.enqueue(post)
    pf.get_or_fetch(post)
    pf.evict("C")
    assert "C" not in pf.cache
    pf.enqueue(post)
    pf.get_or_fetch(post)
    assert loader.fetched == ["C/0", "C/0"]
    pf.cancel()


def test_cancel_unblocks_waiter(prefetcher_cls):
    loader = FakeLoader(_png_bytes())
    pf = prefetcher_cls(loader, log_fn=lambda m: None)
    never_enqueued = _post("Z")
    result = {}

    t = threading.Thread(target=lambda: result.setdefault("r", pf.get_or_fetch(never_enqueued)))
    t.start()
    time.sleep(0.05)
    pf.cancel()
    t.join(timeout=2)
    assert not t.is_alive()
    assert result["r"] is None
    # Enqueue after cancel is ignored.
    pf.enqueue(_post("Y"))
    assert pf._queue == []
