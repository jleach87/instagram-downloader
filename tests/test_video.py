"""Inline video playback in the carousel picker."""
from __future__ import annotations

import queue
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


def _make_clip(path: Path, frames: int = 6) -> None:
    av = pytest.importorskip("av")
    Image = pytest.importorskip("PIL.Image")
    with av.open(str(path), "w") as out:
        stream = out.add_stream("mpeg4", rate=10)
        stream.width, stream.height, stream.pix_fmt = 64, 48, "yuv420p"
        for i in range(frames):
            img = Image.new("RGB", (64, 48), (i * 40, i * 40, i * 40))
            for packet in stream.encode(av.VideoFrame.from_image(img)):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)


class FakeWidget:
    def after(self, _ms, _fn):
        return "id"

    def after_cancel(self, _id):
        pass


def test_decoder_yields_shrunk_frames_then_end(app_module, tmp_path):
    if not app_module.AV_AVAILABLE:
        pytest.skip("PyAV not installed")
    clip = tmp_path / "c.mp4"
    _make_clip(clip)
    p = app_module.InlineVideoPlayer(FakeWidget(), clip, size_fn=lambda: (32, 32),
                                     on_frame=lambda img: None, on_end=lambda: None)
    p.frames = queue.Queue()  # unbounded so the decoder never waits in this test
    p._decode()
    items = []
    while not p.frames.empty():
        items.append(p.frames.get_nowait())
    assert items[-1] is p._END
    frames = items[:-1]
    assert len(frames) == 6
    assert all(img.width <= 32 and img.height <= 32 for _t, img in frames)
    assert [t for t, _ in frames] == sorted(t for t, _ in frames)


def test_tick_shows_due_frames_and_finishes(app_module):
    shown, ended = [], []
    p = app_module.InlineVideoPlayer(FakeWidget(), Path("x"), size_fn=lambda: (8, 8),
                                     on_frame=shown.append, on_end=lambda: ended.append(1))
    p._t0 = time.monotonic() - 0.15  # 150 ms into the clip
    for item in [(0.0, "f0"), (0.1, "f1"), (0.5, "f5")]:
        p.frames.put(item)
    p.tick()
    assert shown == ["f1"]  # f0 was late and dropped, f5 not due yet
    p._t0 -= 1.0
    p.frames.put(p._END)
    p.tick()
    assert shown == ["f1", "f5"] and ended == [1]


def test_pause_holds_frames(app_module):
    shown = []
    p = app_module.InlineVideoPlayer(FakeWidget(), Path("x"), size_fn=lambda: (8, 8),
                                     on_frame=shown.append, on_end=lambda: None)
    p._t0 = time.monotonic()
    p.toggle_pause()
    p.frames.put((0.0, "f0"))
    p.tick()
    assert shown == []
    p.toggle_pause()
    p.tick()
    assert shown == ["f0"]


def test_stop_calls_on_end_once(app_module):
    ended = []
    p = app_module.InlineVideoPlayer(FakeWidget(), Path("x"), size_fn=lambda: (8, 8),
                                     on_frame=lambda img: None, on_end=lambda: ended.append(1))
    p.stop()
    p.stop()
    assert ended == [1]


def test_no_decoder_falls_back_to_default_player(app_module, monkeypatch):
    opened = []
    monkeypatch.setattr(app_module, "AV_AVAILABLE", False)
    monkeypatch.setattr(app_module, "open_with_default_app", opened.append)
    dlg = app_module.CarouselPickerDialog.__new__(app_module.CarouselPickerDialog)
    dlg._video_jobs = {2: {"path": Path("clip.mp4"), "error": None, "done": True}}
    dlg.play_buttons = {}
    dlg.thumbs = [None, None, None]
    dlg.win = SimpleNamespace(winfo_exists=lambda: True)
    dlg.hint_var = SimpleNamespace(set=lambda *_: None)
    dlg._poll_video(2)
    assert opened == [Path("clip.mp4")]


def test_clean_preview_dir_removes_only_old_files(app_module, tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(app_module, "PREVIEW_DIR", tmp_path)
    old, new = tmp_path / "old.mp4", tmp_path / "new.mp4"
    old.write_bytes(b"x"); new.write_bytes(b"x")
    t = time.time() - app_module.PREVIEW_MAX_AGE_SECS - 10
    os.utime(old, (t, t))
    app_module.clean_preview_dir()
    assert not old.exists() and new.exists()
