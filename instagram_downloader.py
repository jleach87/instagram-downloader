"""Instagram saved-posts downloader with a Tkinter GUI.

Login (with 2FA), pick a download folder via Explorer, then either download
all saved posts, only new ones since last run, or fetch a single pasted URL.
Files are renamed to YYYY-MM-DD[.ext], with -2, -3, ... suffixes for
carousels and same-day collisions. After each successful download, the post
is moved into the Instagram saved-collection named "Archived".
"""

from __future__ import annotations

import json
from dataclasses import dataclass
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
import tkinter as tk
from collections import deque
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from tkinter import filedialog, messagebox, scrolledtext, ttk

import sv_ttk
from instaloader import Instaloader, Post

import archive_api

try:
    from PIL import Image, ImageTk
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False
try:
    import av  # PyAV: decodes carousel videos for inline playback in the picker
    AV_AVAILABLE = True
except ImportError:
    av = None
    AV_AVAILABLE = False
from instaloader.exceptions import (
    BadCredentialsException,
    ConnectionException,
    InvalidArgumentException,
    TwoFactorAuthRequiredException,
)


SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config.json"
DOWNLOADED_PATH = SCRIPT_DIR / "downloaded.json"
ICON_ICO = SCRIPT_DIR / "assets" / "app.ico"   # multi-size Windows icon (16-256 px)
ICON_PNG = SCRIPT_DIR / "assets" / "app.png"   # 256 px, for non-Windows Tk
APP_USER_MODEL_ID = "jleach87.InstagramDownloader"
# Picker tags: shown as chips under each item, added to the file name as
# "date - tag - creator". Editable as "tags" in config.json.
DEFAULT_TAGS = ["shirtless", "legs", "boring", "bulge"]
# Tag chip look, shared by the picker grid, its viewer and Re-process.
CHIP_FONT = ("Segoe UI Semibold", 11)
CHIP_PADX, CHIP_PADY = 14, 5
VIEWER_TAG_KEYS = "qwertyui"  # full-size viewer: Q W E R ... toggle tags 1, 2, 3, 4 ...
MEDIA_EXTS = {".jpg", ".jpeg", ".png", ".mp4"}
SHORTCODE_RE = re.compile(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)")
ARCHIVED_COLLECTION_NAME = "Archived"
# Carousel video previews are downloaded here and opened in the PC's own video
# player. Files older than PREVIEW_MAX_AGE_SECS are cleared at startup.
PREVIEW_DIR = Path(tempfile.gettempdir()) / "instagram-downloader-previews"
PREVIEW_MAX_AGE_SECS = 24 * 60 * 60


def open_with_default_app(path: Path) -> None:
    """Open a local file in the OS's default app (on Windows: Media Player,
    VLC, whatever is set for .mp4)."""
    if sys.platform.startswith("win"):
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def clean_preview_dir(now: float | None = None) -> None:
    """Delete video previews older than PREVIEW_MAX_AGE_SECS. Never raises."""
    now = time.time() if now is None else now
    try:
        for f in PREVIEW_DIR.iterdir():
            try:
                if f.is_file() and now - f.stat().st_mtime > PREVIEW_MAX_AGE_SECS:
                    f.unlink()
            except OSError:
                pass
    except OSError:
        pass
# After Instagram says feedback_required / checkpoint / 429, wait this long
# before the app will hit it again without asking first.
BLOCK_COOLDOWN_SECS = 60 * 60
# Profile pictures are cached in avatars/<user>.jpg and refetched at most this often.
AVATAR_MAX_AGE_SECS = 7 * 24 * 60 * 60
# After a failed profile-picture fetch, don't try again for this long.
AVATAR_RETRY_SECS = 24 * 60 * 60
# Minimum gap between archive moves in Retry archive failures.
RETRY_ARCHIVE_GAP_SECS = 3.0
# Saved posts per page for Recheck. Instagram's own default is ~21.
RECHECK_PAGE_SIZE = 100


# ---------- window geometry (remembered picker / viewer position) ----------

_GEOM_RE = re.compile(r"^(\d+)x(\d+)\+(-?\d+)\+(-?\d+)$")


def screen_bounds(win) -> tuple[int, int, int, int]:
    """(x, y, width, height) of the whole desktop. On Windows that spans every
    monitor (a second screen can sit left of / above the main one, so x/y can
    be negative); elsewhere it falls back to Tk's main-screen size."""
    if sys.platform == "win32":
        try:
            import ctypes
            gm = ctypes.windll.user32.GetSystemMetrics
            w, h = gm(78), gm(79)  # SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN
            if w > 0 and h > 0:
                return gm(76), gm(77), w, h  # SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN
        except Exception:
            pass
    return 0, 0, win.winfo_screenwidth(), win.winfo_screenheight()


def clamp_geometry(geom: str, bounds: tuple[int, int, int, int],
                   min_w: int = 320, min_h: int = 240) -> str | None:
    """Fit a saved 'WxH+X+Y' inside the desktop bounds: shrink it if the screen
    got smaller, then slide it back on screen if it hangs off an edge (e.g. a
    monitor was unplugged). Returns None for an unreadable string."""
    m = _GEOM_RE.match((geom or "").strip())
    if not m:
        return None
    w, h, x, y = (int(v) for v in m.groups())
    bx, by, bw, bh = bounds
    w = max(min(w, bw), min(min_w, bw))
    h = max(min(h, bh), min(min_h, bh))
    x = min(max(x, bx), bx + bw - w)
    y = min(max(y, by), by + bh - h)
    return f"{w}x{h}+{x}+{y}"


def capture_window_geometry(win) -> dict | None:
    """Snapshot a window's size, position and maximised state for config.json."""
    try:
        win.update_idletasks()
        geom = win.wm_geometry()
        try:
            zoomed = win.state() == "zoomed" or bool(win.attributes("-fullscreen"))
        except tk.TclError:
            zoomed = False
    except tk.TclError:
        return None
    if not _GEOM_RE.match(geom):
        return None
    return {"geometry": geom, "zoomed": zoomed}


def apply_window_geometry(win, saved) -> bool:
    """Put a window back where capture_window_geometry found it, clamped to the
    current screen. False (and nothing changed) when there's nothing usable."""
    if not isinstance(saved, dict) or not _GEOM_RE.match(str(saved.get("geometry", ""))):
        return False
    geom = clamp_geometry(saved.get("geometry", ""), screen_bounds(win))
    if not geom:
        return False
    win.geometry(geom)
    if saved.get("zoomed"):
        try:
            win.state("zoomed")
        except tk.TclError:
            pass  # not supported outside Windows
    return True


def enable_fullscreen(win, on_escape=None) -> None:
    """F11 toggles true full screen on a window; Esc leaves full screen, or
    calls on_escape when the window isn't full screen."""
    def is_full() -> bool:
        try:
            return bool(win.attributes("-fullscreen"))
        except tk.TclError:
            return False

    def toggle(_e=None):
        try:
            win.attributes("-fullscreen", not is_full())
        except tk.TclError:
            pass
        return "break"

    def escape(_e=None):
        if is_full():
            return toggle()
        if on_escape is not None:
            on_escape()
        return "break"

    win.bind("<F11>", toggle)
    win.bind("<Escape>", escape)


def summarize_run(entries: list[dict], already: int = 0) -> tuple[str, int]:
    """One-line end-of-run summary from the history entries a run added,
    e.g. "12 downloaded, 3 marked archived, 1 archive failure". Returns
    (text, archive_failures); failures are downloads / marks whose move to
    the Archived collection didn't happen."""
    counts = {"downloaded": 0, "marked_archived": 0, "skipped": 0, "unsaved": 0}
    failures = 0
    for e in entries:
        outcome = e.get("outcome", "")
        if outcome in counts:
            counts[outcome] += 1
        if outcome in ("downloaded", "marked_archived") and not e.get("archived"):
            failures += 1

    def part(n: int, one: str, many: str | None = None) -> str:
        return f"{n} {one if n == 1 else (many or one)}"

    parts = [part(n, label) for n, label in (
        (counts["downloaded"], "downloaded"),
        (counts["marked_archived"], "marked archived"),
        (counts["skipped"], "skipped"),
        (counts["unsaved"], "unsaved"),
    ) if n]
    if failures:
        parts.append(part(failures, "archive failure", "archive failures"))
    if already:
        parts.append(f"{already} already done")
    return (", ".join(parts) if parts else "nothing new"), failures


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path: Path, data) -> None:
    """Write JSON atomically: a temp file next to it, flushed to disk, then
    swapped in. A crash or power cut mid-save leaves the old file intact
    instead of a half-written one."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            # OneDrive / antivirus can hold the file for a moment on Windows.
            if attempt == 4:
                raise
            time.sleep(0.2)


# ---------- download history (downloaded.json) safety ----------
#
# downloaded.json is the ONLY record of what has been handled: nothing checks
# the download folder, so moving or deleting the files never makes a post
# count as new again. Losing this file would, so it gets daily backups and a
# careful loader.

HISTORY_BACKUP_KEEP = 10


def history_backup_dir(path: Path) -> Path:
    return path.parent / "history-backups"


def backup_history(path: Path, today: date | None = None, keep: int = HISTORY_BACKUP_KEEP) -> Path | None:
    """Copy the history file to history-backups/<name>-YYYY-MM-DD.json, once
    per day, keeping the newest `keep` copies. None if there's nothing yet."""
    if not path.exists():
        return None
    folder = history_backup_dir(path)
    folder.mkdir(exist_ok=True)
    dest = folder / f"{path.stem}-{(today or date.today()).isoformat()}.json"
    if not dest.exists():
        shutil.copy2(path, dest)
    for old in sorted(folder.glob(f"{path.stem}-*.json"))[:-keep]:
        old.unlink(missing_ok=True)
    return dest


def load_history(path: Path) -> tuple[dict, list[str]]:
    """Load downloaded.json without ever silently starting from empty.
    Unreadable JSON is moved aside (never overwritten) and the newest good
    backup is restored; a missing file is restored from backup too. Raises
    OSError if the file exists but can't be opened (e.g. locked), so the app
    stops rather than overwriting the history with an empty one.
    Returns (data, notes for the log)."""
    notes: list[str] = []
    if path.exists():
        text = path.read_text(encoding="utf-8")  # OSError propagates on purpose
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError("not a JSON object")
            return data, notes
        except ValueError as e:
            aside = path.with_name(f"{path.name}.corrupt-{datetime.now():%Y%m%d-%H%M%S}")
            path.replace(aside)
            notes.append(f"downloaded.json was unreadable ({e}); kept it as {aside.name}.")
    for backup in sorted(history_backup_dir(path).glob(f"{path.stem}-*.json"), reverse=True):
        try:
            data = json.loads(backup.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            save_json(path, data)
            notes.append(f"Restored download history from history-backups/{backup.name}.")
            return data, notes
    return {"shortcodes": [], "history": []}, notes


def migrate_cfg(cfg: dict) -> tuple[dict, bool]:
    """Migrate legacy single-account config to the multi-account shape.

    Returns (migrated_cfg, did_migrate).
    """
    if "accounts" in cfg:
        return cfg, False
    legacy_user = (cfg.get("username") or "").strip()
    legacy_cid = cfg.get("archived_collection_id") or ""
    new = {
        "download_folder": cfg.get("download_folder", ""),
        "last_used_account": legacy_user,
        "accounts": {},
    }
    if legacy_user:
        new["accounts"][legacy_user] = {"archived_collection_id": legacy_cid}
    return new, True


def next_available_name(out_dir: Path, date_str: str, ext: str) -> Path:
    candidate = out_dir / f"{date_str}{ext}"
    if not candidate.exists():
        return candidate
    n = 2
    while (out_dir / f"{date_str}-{n}{ext}").exists():
        n += 1
    return out_dir / f"{date_str}-{n}{ext}"


UNKNOWN_CREATOR = "_unknown creator"
_WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def creator_folder_name(username: str | None) -> str:
    """A Windows-safe folder/file prefix for a post owner's username.
    Instagram usernames are [a-z0-9._] so this is almost always the username
    unchanged; it only guards against empty names, trailing dots and the
    reserved device names Windows refuses."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (username or "").strip()).rstrip(". ")
    if not name:
        return UNKNOWN_CREATOR
    if name.lower() in _WINDOWS_RESERVED:
        name = f"{name}_"
    return name


def safe_tag(tag: str) -> str:
    """A tag as it can appear in a Windows file name."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(tag)).strip().rstrip(".")


def tag_label(tags) -> str:
    """'shirtless legs bulge' for the file name, or '' for no tags."""
    return " ".join(t for t in (safe_tag(t) for t in tags or []) if t)


_ITEM_SUFFIX_RE = re.compile(r"_(\d{2,})$")


def media_stem(date_str: str, creator: str, label: str = "") -> str:
    """File name (no extension) for a downloaded item: `YYYY-MM-DD - <tags> -
    <creator>`, or `YYYY-MM-DD - <creator>` untagged. Collisions add -2, -3
    ... at the very end (`next_available_name`); usernames never contain '-',
    so that suffix can't be mistaken for part of the creator."""
    return f"{date_str} - {label} - {creator}" if label else f"{date_str} - {creator}"


def post_media_nodes(post) -> list:
    """The media items of a post as sidecar-style nodes (display_url,
    is_video, video_url), so single-photo/video posts go through the same
    picker and download path as carousels."""
    if getattr(post, "typename", "") == "GraphSidecar":
        return list(post.get_sidecar_nodes())
    is_video = bool(getattr(post, "is_video", False))
    return [SimpleNamespace(display_url=post.url, is_video=is_video,
                            video_url=getattr(post, "video_url", None) if is_video else None)]


def rename_and_cleanup(temp_dir: Path, post_date: date, out_dir: Path, log, owner: str | None = None,
                       tags_for: dict | None = None) -> int:
    """Move a post's media out of its temp dir and give it its final name.

    With `owner` (the creator's username), files go to
    `out_dir/<owner>/YYYY-MM-DD - <owner>.ext`. Without it, the old flat
    `out_dir/YYYY-MM-DD.ext`. Same-day collisions get -2, -3, ... at the end.
    `tags_for` maps a 0-based item index (download_selected_assets ends each
    temp file name with the 1-based `_NN`) to its tags; tagged items become
    `YYYY-MM-DD - <tags> - <owner>.ext`.
    """
    if not temp_dir.exists():
        log(f"  (no folder {temp_dir.name} to process)")
        return 0
    media = sorted(
        (p for p in temp_dir.iterdir() if p.suffix.lower() in MEDIA_EXTS),
        key=lambda p: p.name,
    )
    date_str = post_date.strftime("%Y-%m-%d")
    if owner is not None:
        creator = creator_folder_name(owner)
        dest_dir = out_dir / creator
        stem = media_stem(date_str, creator)
        shown_prefix = f"{creator}/"
    else:
        dest_dir, stem, shown_prefix = out_dir, date_str, ""
    if media:
        dest_dir.mkdir(parents=True, exist_ok=True)
    moved = 0
    for media_file in media:
        item_stem = stem
        m = _ITEM_SUFFIX_RE.search(media_file.stem)
        label = tag_label((tags_for or {}).get(int(m.group(1)) - 1)) if m else ""
        if label:
            item_stem = media_stem(date_str, creator, label) if owner is not None else f"{date_str} - {label}"
        target = next_available_name(dest_dir, item_stem, media_file.suffix.lower())
        shutil.move(str(media_file), str(target))
        log(f"  -> {shown_prefix}{target.name}")
        moved += 1
    try:
        shutil.rmtree(temp_dir)
    except OSError as e:
        log(f"  (left {temp_dir.name} in place: {e})")
    return moved


def download_selected_assets(loader: Instaloader, post: Post, selected_indices, out_dir: Path) -> Path:
    """Download a chosen subset of a carousel post's media into out_dir/<shortcode>/.
    selected_indices is a sorted list of 0-based child indices.
    Returns the temp directory containing the downloaded files."""
    temp_dir = out_dir / post.shortcode
    temp_dir.mkdir(parents=True, exist_ok=True)
    date_prefix = post.date_utc.strftime("%Y-%m-%d_%H-%M-%S")
    nodes = post_media_nodes(post)
    for idx in selected_indices:
        node = nodes[idx]
        url = node.video_url if node.is_video and node.video_url else node.display_url
        filename_stem = str(temp_dir / f"{date_prefix}_{idx + 1:02d}")
        loader.download_pic(filename=filename_stem, url=url, mtime=post.date_utc)
    return temp_dir


class InlineVideoPlayer:
    """Plays a local video file inside a Tk widget, muted, using PyAV.

    A background thread decodes frames, shrinks each to `size_fn()` and hands
    them over through a small queue (so decoding never runs far ahead). The Tk
    side calls `tick()` from `after()` to show each frame at its timestamp.
    `on_frame(img)` gets a PIL image, `on_end()` runs once when the clip ends
    or `stop()` is called."""

    _END = object()  # queued after the last frame

    def __init__(self, widget: tk.Widget, path: Path, size_fn, on_frame, on_end) -> None:
        self.widget = widget
        self.path = path
        self.size_fn = size_fn
        self.on_frame = on_frame
        self.on_end = on_end
        self.frames: queue.Queue = queue.Queue(maxsize=8)
        self._stop = threading.Event()
        self.paused = False
        self._t0 = 0.0          # wall-clock time that corresponds to video time 0
        self._paused_at = 0.0
        self._pending = None    # next (t, img) waiting for its moment
        self._ended = False
        self._after: str | None = None
        self.error: Exception | None = None

    def start(self) -> None:
        threading.Thread(target=self._decode, daemon=True).start()
        self._t0 = time.monotonic()
        self._schedule()

    def _decode(self) -> None:
        try:
            with av.open(str(self.path)) as container:
                stream = container.streams.video[0]
                stream.thread_type = "AUTO"
                for frame in container.decode(stream):
                    if self._stop.is_set():
                        return
                    img = frame.to_image()
                    img.thumbnail(self.size_fn())
                    t = float(frame.time or 0.0)
                    while not self._stop.is_set():
                        try:
                            self.frames.put((t, img), timeout=0.2)
                            break
                        except queue.Full:
                            continue
        except Exception as e:  # noqa: BLE001 - reported through on_end
            self.error = e
        finally:
            while not self._stop.is_set():
                try:
                    self.frames.put(self._END, timeout=0.2)
                    break
                except queue.Full:
                    continue

    def _schedule(self) -> None:
        try:
            self._after = self.widget.after(10, self.tick)
        except tk.TclError:
            self.stop()

    def tick(self) -> None:
        self._after = None
        if self._ended:
            return
        if not self.paused:
            now = time.monotonic() - self._t0
            due = None  # newest frame whose time has come; older late ones are dropped
            while True:
                if self._pending is None:
                    try:
                        self._pending = self.frames.get_nowait()
                    except queue.Empty:
                        break
                if self._pending is self._END:  # end of clip
                    if due is not None:
                        self.on_frame(due)
                    self._finish()
                    return
                t, img = self._pending
                if t > now:
                    break
                self._pending = None
                due = img
            if due is not None:
                self.on_frame(due)
        self._schedule()

    def toggle_pause(self) -> None:
        if self.paused:
            self._t0 += time.monotonic() - self._paused_at
            self.paused = False
        else:
            self._paused_at = time.monotonic()
            self.paused = True

    def stop(self) -> None:
        self._stop.set()
        self._finish()

    def _finish(self) -> None:
        if self._ended:
            return
        self._ended = True
        self._stop.set()
        if self._after is not None:
            try:
                self.widget.after_cancel(self._after)
            except tk.TclError:
                pass
            self._after = None
        self.on_end()


class MediaViewer:
    """Full-size viewer for one carousel post, opened from the picker's expand
    button. Left/Right (keys or the on-screen arrows) move between items,
    Space or the select button toggles the current item (kept in sync with
    the picker grid), photos zoom with the wheel and pan by dragging, videos
    play muted in place (PyAV) or open in the default player without it.
    Esc or Close shuts it."""

    BG = "#000000"

    def __init__(self, picker: "CarouselPickerDialog", idx: int) -> None:
        self.picker = picker
        self.n = len(picker.originals)
        self.idx = idx
        self.zoom = 1.0
        self.photo = None          # anti-GC for the canvas image
        self.player: InlineVideoPlayer | None = None
        self._fetching: set[int] = set()

        top = self.top = tk.Toplevel(picker.win)
        top.transient(picker.win)
        top.configure(bg=self.BG)
        top.grab_set()
        top.focus_set()
        top.protocol("WM_DELETE_WINDOW", self.close)

        # Top bar: position + select toggle.
        bar = tk.Frame(top, bg=self.BG)
        bar.pack(side="top", fill="x", padx=16, pady=(12, 6))
        self.pos_var = tk.StringVar()
        tk.Label(bar, textvariable=self.pos_var, bg=self.BG, fg="#cfcfcf",
                 font=("Segoe UI Semibold", 11)).pack(side="left")
        self.count_var = tk.StringVar()
        tk.Label(bar, textvariable=self.count_var, bg=self.BG, fg="#8a8a8a",
                 font=("Segoe UI", 10)).pack(side="left", padx=(14, 0))
        self.select_btn = tk.Label(bar, bg=self.BG, fg="#ffffff", cursor="hand2",
                                   font=("Segoe UI Semibold", 11), compound="left", padx=6)
        self.select_btn.pack(side="right")
        self.select_btn.bind("<Button-1>", lambda _e: self.toggle_select())

        # Bottom bar: hint + close.
        bottom = tk.Frame(top, bg=self.BG)
        bottom.pack(side="bottom", fill="x", padx=16, pady=(6, 12))
        ttk.Button(bottom, text="Close", command=self.close, cursor="hand2").pack(side="right")
        self.hint_var = tk.StringVar()
        tk.Label(bottom, textvariable=self.hint_var, bg=self.BG, fg="#777777",
                 font=("Segoe UI", 9)).pack(side="left")

        # Tag bar: same tags as the picker chips; Q W E R ... toggle them.
        self.tag_chips: dict[str, tk.Label] = {}
        if picker.tag_names:
            tag_bar = tk.Frame(top, bg=self.BG)
            tag_bar.pack(side="bottom", pady=(8, 0))
            for t_i, tag in enumerate(picker.tag_names):
                key = VIEWER_TAG_KEYS[t_i].upper() if t_i < len(VIEWER_TAG_KEYS) else ""
                chip = tk.Label(tag_bar, text=f"{key}  {tag}" if key else tag, cursor="hand2",
                                font=CHIP_FONT, padx=CHIP_PADX, pady=CHIP_PADY, bd=0)
                chip.pack(side="left", padx=4)
                chip.bind("<Button-1>", lambda _e, t=tag: self.toggle_tag(t))
                self.tag_chips[tag] = chip
                if key:
                    for k in (key.lower(), key):
                        top.bind(f"<KeyPress-{k}>", lambda _e, t=tag: self.toggle_tag(t))

        self.canvas = tk.Canvas(top, bg=self.BG, bd=0, highlightthickness=0)
        self.canvas.pack(side="top", fill="both", expand=True)

        # On-screen arrows, floating over the left and right edges.
        self.prev_btn = self._arrow_button("‹", -1)
        self.next_btn = self._arrow_button("›", +1)
        self.prev_btn.place(relx=0.0, rely=0.5, anchor="w", x=14)
        self.next_btn.place(relx=1.0, rely=0.5, anchor="e", x=-14)

        # Zoom + pan for photos.
        self._drag_start = None
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_motion)
        self.canvas.bind("<Configure>", lambda _e: self.render())

        for key in ("<Left>", "<Up>", "<Prior>"):
            top.bind(key, lambda _e: self.step(-1))
        for key in ("<Right>", "<Down>", "<Next>"):
            top.bind(key, lambda _e: self.step(+1))
        top.bind("<space>", lambda _e: self.toggle_select())
        top.bind("<Return>", lambda _e: self.toggle_select())
        top.bind("<Escape>", lambda _e: self.close())

        # Reopen where the user last left the viewer, else 90% of the screen.
        if not apply_window_geometry(top, picker.viewer_geometry):
            sw, sh = top.winfo_screenwidth(), top.winfo_screenheight()
            w, h = int(sw * 0.9), int(sh * 0.9)
            top.geometry(f"{w}x{h}+{(sw - w) // 2}+{(sh - h) // 2}")
        self.show(idx)

    # ---- chrome ----

    def _arrow_button(self, glyph: str, delta: int) -> tk.Canvas:
        size = 52
        c = tk.Canvas(self.canvas, width=size, height=size, bg=self.BG, bd=0,
                      highlightthickness=0, cursor="hand2")
        circle = c.create_oval(2, 2, size - 2, size - 2, fill="#1f1f1f", outline="#4a4a4a")
        text = c.create_text(size / 2, size / 2 - 3, text=glyph, fill="#ffffff",
                             font=("Segoe UI", 26))
        c._circle = circle  # type: ignore[attr-defined]
        c._text = text      # type: ignore[attr-defined]
        c.bind("<Enter>", lambda _e: c.itemconfigure(circle, fill="#3a3a3a")
               if c.cget("cursor") else None)
        c.bind("<Leave>", lambda _e: c.itemconfigure(circle, fill="#1f1f1f"))
        c.bind("<Button-1>", lambda _e: self.step(delta))
        return c

    def _set_arrow_enabled(self, c: tk.Canvas, enabled: bool) -> None:
        c.itemconfigure(c._text, fill="#ffffff" if enabled else "#444444")  # type: ignore[attr-defined]
        c.itemconfigure(c._circle, outline="#4a4a4a" if enabled else "#262626")  # type: ignore[attr-defined]
        c.configure(cursor="hand2" if enabled else "")

    def refresh_selection(self) -> None:
        """Re-draw the select toggle, tag chips and counts (also called by the picker)."""
        on = self.picker.item_tags.get(self.idx, set())
        for tag, chip in self.tag_chips.items():
            bg, fg = CarouselPickerDialog.CHIP_ON if tag in on else ("#262626", "#cfcfcf")
            chip.configure(bg=bg, fg=fg)
        sel = self.idx in self.picker.selected
        badge = self.picker._badge(26, sel)
        bg = Image.new("RGBA", badge.size, (0, 0, 0, 255))
        bg.alpha_composite(badge)
        self._badge_photo = ImageTk.PhotoImage(bg)
        self.select_btn.configure(image=self._badge_photo,
                                  text="  Selected" if sel else "  Select")
        self.count_var.set(f"{len(self.picker.selected)} of {self.n} selected")

    # ---- navigation ----

    def show(self, idx: int) -> None:
        self._stop_player()
        self.idx = max(0, min(self.n - 1, idx))
        self.zoom = 1.0
        is_video = self.picker.is_videos[self.idx]
        self.pos_var.set(f"{self.idx + 1} / {self.n}" + ("  ·  video" if is_video else ""))
        try:
            author = f"@{self.picker.post.owner_username}"
        except Exception:
            author = self.picker.post.shortcode
        self.top.title(f"{author} · {self.idx + 1}/{self.n}")
        self._set_arrow_enabled(self.prev_btn, self.idx > 0)
        self._set_arrow_enabled(self.next_btn, self.idx < self.n - 1)
        self.hint_var.set(
            "← → to move  ·  Space to select" + self._tag_key_hint() + "  ·  Esc to close"
            + ("" if is_video else "  ·  scroll to zoom, drag to pan")
        )
        self.refresh_selection()
        self.render()
        if is_video:
            self._start_video(self.idx)

    def step(self, delta: int) -> None:
        new = self.idx + delta
        if 0 <= new < self.n:
            self.show(new)

    def toggle_select(self) -> None:
        self.picker._toggle(self.idx)  # updates grid, Download button and us

    def toggle_tag(self, tag: str) -> None:
        self.picker._toggle_tag(self.idx, tag)  # updates grid chips and us

    def close(self) -> None:
        self._stop_player()
        self.picker._viewer = None
        geom = capture_window_geometry(self.top)
        if geom:
            self.picker.viewer_geometry = geom
        try:
            self.top.grab_release()
            self.top.destroy()
            self.picker.win.grab_set()
        except tk.TclError:
            pass

    # ---- drawing ----

    def _fit(self, w: int, h: int) -> tuple[int, int]:
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        if cw <= 1 or ch <= 1:
            return 0, 0
        scale = min(cw / max(1, w), ch / max(1, h))
        return max(1, int(w * scale)), max(1, int(h * scale))

    def _draw(self, img) -> None:
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        self.photo = ImageTk.PhotoImage(img)
        sr_w, sr_h = max(img.width, cw), max(img.height, ch)
        self.canvas.delete("media")
        self.canvas.create_image(sr_w // 2, sr_h // 2, image=self.photo, anchor="center", tags="media")
        self.canvas.configure(scrollregion=(0, 0, sr_w, sr_h))

    def render(self) -> None:
        """Draw the current photo (or a video's poster frame) at the current zoom."""
        if self.player is not None:
            return  # the video player is drawing frames
        img = self.picker.originals[self.idx]
        base_w, base_h = self._fit(img.width, img.height)
        if not base_w:
            return
        resample = getattr(Image, "Resampling", Image).LANCZOS
        z = self.zoom if not self.picker.is_videos[self.idx] else 1.0
        self._draw(img.resize((max(1, int(base_w * z)), max(1, int(base_h * z))), resample))

    def _on_wheel(self, e):
        if self.picker.is_videos[self.idx]:
            return "break"
        old = self.zoom
        self.zoom = max(0.5, min(8.0, old * (1.15 if e.delta > 0 else 1 / 1.15)))
        if self.zoom != old:
            self.render()
        return "break"

    def _on_press(self, e) -> None:
        self.canvas.scan_mark(e.x, e.y)

    def _on_motion(self, e) -> None:
        self.canvas.scan_dragto(e.x, e.y, gain=1)

    # ---- video ----

    def _start_video(self, idx: int) -> None:
        fetcher = self.picker.video_fetcher
        if fetcher is None or idx in self._fetching:
            return
        self._fetching.add(idx)
        self.hint_var.set("Loading video…")
        job: dict = {"path": None, "error": None, "done": False}

        def work() -> None:
            try:
                job["path"] = fetcher(idx)
            except Exception as e:  # noqa: BLE001
                job["error"] = e
            job["done"] = True

        def poll() -> None:
            if not job["done"]:
                try:
                    self.top.after(100, poll)
                except tk.TclError:
                    pass
                return
            self._fetching.discard(idx)
            if self.picker._viewer is not self or self.idx != idx:
                return  # closed, or moved on while loading
            self.show_hint_for_video()
            if job["error"] is not None:
                self.hint_var.set(f"Couldn't load video {idx + 1}")
                return
            if not AV_AVAILABLE:
                try:
                    open_with_default_app(job["path"])
                except Exception:
                    self.hint_var.set(f"Couldn't play video {idx + 1}")
                return
            self.player = InlineVideoPlayer(
                self.canvas, job["path"],
                size_fn=lambda: self._video_size(idx),
                on_frame=self._draw, on_end=self._on_video_end,
            )
            self.player.start()

        threading.Thread(target=work, daemon=True).start()
        poll()

    def _video_size(self, idx: int) -> tuple[int, int]:
        """Box each decoded frame is shrunk into: the canvas, at the poster's aspect."""
        w, h = self._fit(*self.picker.originals[idx].size)
        return (w, h) if w else (640, 640)

    def show_hint_for_video(self) -> None:
        self.hint_var.set("← → to move  ·  Space to select" + self._tag_key_hint()
                          + "  ·  Esc to close  ·  P to pause")

    def _tag_key_hint(self) -> str:
        n = min(len(self.picker.tag_names), len(VIEWER_TAG_KEYS))
        return f"  ·  {' '.join(VIEWER_TAG_KEYS[:n].upper())} to tag" if n else ""
        self.top.bind("<p>", lambda _e: self.player and self.player.toggle_pause())

    def _on_video_end(self) -> None:
        self.player = None
        try:
            self.render()
        except tk.TclError:
            pass

    def _stop_player(self) -> None:
        if self.player is not None:
            player, self.player = self.player, None
            player.on_end = lambda: None
            player.stop()


class CarouselPickerDialog:
    """Modal dialog letting the user toggle which carousel children to download.
    Returns ('download', [indices]) | ('skip', None) | ('unsave', None) |
    ('mark_archived', None) | ('cancel', None) via run()."""

    # Selection is shown iPhone-Photos style: a check circle drawn into the
    # top-right corner of each thumbnail (blue + white tick when selected,
    # empty white ring when not), plus a slight dim on unselected thumbs.
    BG = "#1c1c1c"          # matches the main window background
    CHECK_BLUE = (10, 132, 255)
    BORDER_THICKNESS = 0

    SHORTCUT_HINT = "Click or 1–9 to select · tags select too · D download · S skip · A mark archived · F11 full screen"

    CELL_PADX = 6
    CELL_PADY = 6
    BADGE_H = 34  # rough height of the number label / Play button under each thumb
    CHIPS_PER_ROW = 2
    CHIP_ROW_H = 36  # one row of tag chips under a thumb
    CHIP_ON = ("#0a84ff", "#ffffff")
    CHIP_OFF = ("#2e2e2e", "#cfcfcf")

    def __init__(self, parent: tk.Tk, post: Post, pil_images: list, is_videos: list[bool],
                 video_fetcher=None, saved_geometry: dict | None = None,
                 viewer_geometry: dict | None = None, tags: list[str] | None = None):
        self.parent = parent
        # Tag chips under each item. item_tags[idx] is the set of tags on it;
        # tags_result() gives them per selected item, in tag-list order.
        self.tag_names: list[str] = list(DEFAULT_TAGS if tags is None else tags)
        self.item_tags: dict[int, set[str]] = {}
        self.chip_labels: dict[int, dict[str, tk.Label]] = {}
        # Where the user last left this window / the full-size viewer
        # ({"geometry": "WxH+X+Y", "zoomed": bool}). Updated on close so the
        # App can store them in config.json for the next picker.
        self.saved_geometry = saved_geometry
        self.viewer_geometry = viewer_geometry
        self.post = post
        self.is_videos = is_videos
        # Callable(idx) -> Path of a local copy of that carousel child's video,
        # used to play video previews on this PC. None = fall back to the web.
        self.video_fetcher = video_fetcher
        self._video_jobs: dict[int, dict] = {}
        self.play_buttons: dict[int, ttk.Button] = {}
        self._player: InlineVideoPlayer | None = None
        self._player_idx: int | None = None
        self._viewer: MediaViewer | None = None
        self.selected: set[int] = set()
        self.result: tuple[str, list | None] = ("skip", None)

        # PIL originals kept around so we can re-rasterize on window resize.
        self.originals = pil_images
        self.photos: list = []  # current ImageTk.PhotoImage refs (anti-GC)
        self.thumbs: list = []  # current-size PIL thumbnails, before the check overlay
        self.labels: list[tk.Label] = []
        self.frames: list[tk.Frame] = []
        self._last_avail: tuple[int, int] = (0, 0)
        self._resize_after_id: str | None = None

        self.win = tk.Toplevel(parent)
        try:
            author = f"@{post.owner_username}"
        except Exception:
            author = post.shortcode
        self.win.title(f"Pick assets — {author} · {post.shortcode} ({post.date_utc.date().isoformat()})")
        # Not transient: Windows gives transient windows no maximise button.
        # The grab keeps it modal; F11 toggles full screen.
        enable_fullscreen(self.win)
        self.win.configure(bg=self.BG)
        self.win.grab_set()
        self.win.protocol("WM_DELETE_WINDOW", self._on_skip)

        # Target window size: ~90% of screen.
        sw = self.win.winfo_screenwidth()
        sh = self.win.winfo_screenheight()
        target_w, target_h = int(sw * 0.90), int(sh * 0.90)

        n = len(pil_images)
        # Pick the column count that maximizes per-thumb area given the
        # average image aspect ratio and the window's usable area. A sqrt-based
        # grid wastes space when images are portrait (tall thumbs leave wide
        # horizontal gaps) or landscape (the inverse).
        avg_ar = sum(img.width / max(1, img.height) for img in pil_images) / n  # w/h
        usable_w = target_w - 40  # rough scrollbar + padding allowance
        usable_h = target_h - 80  # rough button row + padding allowance
        best_cols, best_area = 1, 0.0
        for c in range(1, n + 1):
            r = math.ceil(n / c)
            cell_w = usable_w / c
            cell_h = usable_h / r
            # Fit image aspect into cell, take the limiting dimension.
            thumb_w = min(cell_w, cell_h * avg_ar)
            thumb_h = thumb_w / avg_ar
            area = thumb_w * thumb_h
            if area > best_area:
                best_area = area
                best_cols = c
        self.cols = best_cols
        self.rows = math.ceil(n / self.cols)

        # Scrollable canvas wrapper so very-tall carousels still fit.
        canvas_frame = ttk.Frame(self.win)
        canvas_frame.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(canvas_frame, borderwidth=0, highlightthickness=0, bg=self.BG)
        scrollbar = ttk.Scrollbar(canvas_frame, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.grid_frame = tk.Frame(self.canvas, bg=self.BG)
        self.grid_window = self.canvas.create_window((0, 0), window=self.grid_frame, anchor="nw")

        # Equal-width columns so every cell gets the same horizontal share.
        for c in range(self.cols):
            self.grid_frame.grid_columnconfigure(c, weight=1, uniform="thumbcol")
        for r in range(self.rows):
            self.grid_frame.grid_rowconfigure(r, weight=1, uniform="thumbrow")

        for i, pil_img in enumerate(pil_images):
            cell = tk.Frame(self.grid_frame, bd=0, highlightthickness=0, bg=self.BG)
            cell.grid(row=i // self.cols, column=i % self.cols, padx=self.CELL_PADX, pady=self.CELL_PADY)
            lbl = tk.Label(cell, bd=0, cursor="hand2", bg=self.BG)
            lbl.pack()
            under = tk.Frame(cell, bg=self.BG)
            under.pack(pady=(4, 0))
            tk.Label(under, text=f"{i + 1}" + ("  · video" if is_videos[i] else ""),
                     font=("Segoe UI", 9), bg=self.BG, fg="#9a9a9a").pack(side="left")
            if is_videos[i]:
                btn = ttk.Button(under, text="▶  Play", style="Toolbar.TButton", cursor="hand2",
                                 command=lambda idx=i: self._toggle_play(idx))
                btn.pack(side="left", padx=(10, 0))
                self.play_buttons[i] = btn
            if self.tag_names:
                chips = tk.Frame(cell, bg=self.BG)
                chips.pack(pady=(4, 0))
                self.chip_labels[i] = {}
                for t_i, tag in enumerate(self.tag_names):
                    chip = tk.Label(chips, text=tag, font=CHIP_FONT, padx=CHIP_PADX, pady=CHIP_PADY,
                                    cursor="hand2", bd=0)
                    chip.grid(row=t_i // self.CHIPS_PER_ROW, column=t_i % self.CHIPS_PER_ROW, padx=3, pady=3)
                    chip.bind("<Button-1>", lambda _e, idx=i, t=tag: self._toggle_tag(idx, t))
                    self.chip_labels[i][tag] = chip
                self._render_chips(i)
            lbl.bind("<Button-1>", lambda _e, idx=i: self._toggle(idx))
            self._make_eye_button(lbl, i)
            self.frames.append(cell)
            self.labels.append(lbl)
            # Placeholder photo, replaced by first _relayout call.
            self.photos.append(None)

        def _on_grid_configure(_e=None):
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        self.grid_frame.bind("<Configure>", _on_grid_configure)

        # Resize handler: debounce, then recompute thumb size + re-rasterize.
        self.canvas.bind("<Configure>", self._on_canvas_configure)

        def _on_mousewheel(e):
            self.canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
        self.canvas.bind_all("<MouseWheel>", _on_mousewheel)
        self.win.bind("<Destroy>", lambda _e: self.canvas.unbind_all("<MouseWheel>"))
        self.win.bind("<Destroy>", lambda _e: self._stop_video(), add="+")

        # Buttons: rounded sv_ttk buttons, same as the main window.
        btn_row = tk.Frame(self.win, bg=self.BG)
        btn_row.pack(fill="x", padx=16, pady=(4, 14))
        self.download_btn = ttk.Button(
            btn_row, text=f"Download 0/{len(pil_images)}", command=self._on_download,
            style="Accent.TButton", state="disabled", cursor="hand2", underline=0,
        )
        self.download_btn.pack(side="left")
        ttk.Button(btn_row, text="Skip post", command=self._on_skip, cursor="hand2",
                   underline=0).pack(side="left", padx=(8, 0))
        ttk.Button(btn_row, text="Unsave (saved by mistake)", command=self._on_unsave,
                   cursor="hand2").pack(side="left", padx=(8, 0))
        # Bottom right: for posts already saved some other way. Archives the
        # post on Instagram without downloading anything.
        self.mark_archived_btn = ttk.Button(btn_row, text="Mark Archived",
                                            command=self._on_mark_archived, cursor="hand2",
                                            underline=0)
        self.mark_archived_btn.pack(side="right")
        self._mark_archived_tip = Tooltip(
            self.mark_archived_btn,
            "Already have this post? Moves it to your Archived collection on "
            "Instagram without downloading anything, records it as done, and "
            "goes on to the next post.",
            bg="#2e2e2e", fg="#e6e6e6", border="#3a3a3a",
        )
        ttk.Button(btn_row, text="Cancel run", command=self._on_cancel,
                   cursor="hand2").pack(side="right", padx=(0, 8))
        self.hint_var = tk.StringVar(value=self.SHORTCUT_HINT)
        tk.Label(btn_row, textvariable=self.hint_var, bg=self.BG, fg="#6f6f6f",
                 font=("Segoe UI", 9)).pack(side="right", padx=(0, 12))

        self._bind_shortcuts()
        self.win.focus_set()

        # Reopen where the user last left the picker; first time, centre the
        # auto-sized window on the main window.
        if not apply_window_geometry(self.win, saved_geometry):
            px = parent.winfo_rootx() + (parent.winfo_width() // 2)
            py = parent.winfo_rooty() + (parent.winfo_height() // 2)
            self.win.geometry(f"{target_w}x{target_h}+{max(0, px - target_w // 2)}+{max(0, py - target_h // 2)}")
        self.win.lift()
        self.win.focus_force()

    def _bind_shortcuts(self) -> None:
        """Picker keys. They live on the picker window only, so the full-size
        viewer (its own window) keeps its arrows / Space / Enter."""
        for key in ("d", "D"):
            self.win.bind(f"<KeyPress-{key}>", lambda _e: self._shortcut_download())
        for key in ("s", "S"):
            self.win.bind(f"<KeyPress-{key}>", lambda _e: self._on_skip())
        for key in ("a", "A"):
            self.win.bind(f"<KeyPress-{key}>", lambda _e: self._on_mark_archived())
        for n in range(10):
            idx = 9 if n == 0 else n - 1  # 1..9 = items 1..9, 0 = item 10
            self.win.bind(f"<KeyPress-{n}>", lambda _e, i=idx: self._shortcut_toggle(i))
            self.win.bind(f"<KeyPress-KP_{n}>", lambda _e, i=idx: self._shortcut_toggle(i))

    def _shortcut_download(self) -> None:
        if self.selected:
            self._on_download()

    def _shortcut_toggle(self, idx: int) -> None:
        if idx < len(self.originals):
            self._toggle(idx)

    def _close(self, result: tuple[str, list | None]) -> None:
        self.result = result
        geom = capture_window_geometry(self.win)
        if geom:
            self.saved_geometry = geom
        self.win.destroy()

    def _on_canvas_configure(self, e) -> None:
        # Stretch the inner window to fill canvas so column/row weights take effect.
        self.canvas.itemconfigure(self.grid_window, width=e.width, height=e.height)
        # Debounce: only re-rasterize after the user stops resizing for 80ms.
        if self._resize_after_id is not None:
            try:
                self.win.after_cancel(self._resize_after_id)
            except Exception:
                pass
        self._resize_after_id = self.win.after(80, self._relayout)

    def _relayout(self) -> None:
        self._resize_after_id = None
        cw = self.canvas.winfo_width()
        ch = self.canvas.winfo_height()
        if cw <= 1 or ch <= 1:
            return
        # Space taken per cell by chrome (border + padding + badge label).
        cell_chrome_w = 2 * self.CELL_PADX + 2 * self.BORDER_THICKNESS
        chip_rows = math.ceil(len(self.tag_names) / self.CHIPS_PER_ROW)
        cell_chrome_h = (2 * self.CELL_PADY + 2 * self.BORDER_THICKNESS + self.BADGE_H
                         + chip_rows * self.CHIP_ROW_H + (6 if chip_rows else 0))
        avail_w = max(1, (cw // self.cols) - cell_chrome_w)
        avail_h = max(1, (ch // self.rows) - cell_chrome_h)
        key = (avail_w, avail_h)
        if key == self._last_avail:
            return
        self._last_avail = key
        new_photos: list = []
        for i, pil_img in enumerate(self.originals):
            ar = pil_img.width / max(1, pil_img.height)
            thumb_w = min(avail_w, int(avail_h * ar))
            thumb_h = int(thumb_w / ar) if ar > 0 else avail_h
            thumb_w = max(60, thumb_w)
            thumb_h = max(60, thumb_h)
            disp = pil_img.copy()
            disp.thumbnail((thumb_w, thumb_h))
            if i < len(self.thumbs):
                self.thumbs[i] = disp
            else:
                self.thumbs.append(disp)
            photo = ImageTk.PhotoImage(self._with_check(disp, i in self.selected))
            new_photos.append(photo)
            self.labels[i].configure(image=photo)
        self.photos = new_photos  # drop old refs only after new ones are bound

    def _render_thumb(self, idx: int) -> None:
        """Re-draw one thumbnail's check overlay after its selection changed."""
        if idx >= len(self.thumbs):
            return  # first layout hasn't run yet; it will draw the right state
        photo = ImageTk.PhotoImage(self._with_check(self.thumbs[idx], idx in self.selected))
        self.labels[idx].configure(image=photo)
        self.photos[idx] = photo

    @classmethod
    def _with_check(cls, thumb, selected: bool):
        """Return a copy of `thumb` with an iPhone-style check circle in the
        top-right corner. Drawn at 4x and shrunk so the circle edge is smooth."""
        from PIL import ImageEnhance
        img = thumb.convert("RGB")
        if not selected:
            img = ImageEnhance.Brightness(img).enhance(0.78)
        d = max(22, min(34, min(img.size) // 7))  # circle diameter
        margin = max(6, d // 3)
        badge = cls._badge(d, selected)
        out = img.convert("RGBA")
        out.alpha_composite(badge, (out.width - d - margin, margin))
        return out.convert("RGB")

    _badge_cache: dict = {}

    @classmethod
    def _badge(cls, d: int, selected: bool):
        """The check-circle image for diameter `d`, cached (video frames reuse it)."""
        key = (d, selected)
        if key in cls._badge_cache:
            return cls._badge_cache[key]
        from PIL import ImageDraw
        k = 4
        big = d * k
        layer = Image.new("RGBA", (big, big), (0, 0, 0, 0))
        dr = ImageDraw.Draw(layer)
        ring = max(2, int(big * 0.07))
        # Soft shadow so the white ring reads on light photos too.
        dr.ellipse((0, 0, big - 1, big - 1), fill=(0, 0, 0, 70))
        inset = int(big * 0.06)
        box = (inset, inset, big - 1 - inset, big - 1 - inset)
        if selected:
            dr.ellipse(box, fill=cls.CHECK_BLUE + (255,), outline=(255, 255, 255, 255), width=ring)
            pts = [(big * 0.29, big * 0.52), (big * 0.44, big * 0.66), (big * 0.71, big * 0.37)]
            dr.line(pts, fill=(255, 255, 255, 255), width=max(3, int(big * 0.1)), joint="curve")
        else:
            dr.ellipse(box, fill=(0, 0, 0, 40), outline=(255, 255, 255, 235), width=ring)
        resample = getattr(Image, "Resampling", Image).LANCZOS
        badge = layer.resize((d, d), resample)
        cls._badge_cache[key] = badge
        return badge

    def _make_eye_button(self, parent: tk.Widget, idx: int) -> None:
        """Floating circular 'expand' button overlaid on the top-left of a
        thumbnail; opens the full-size viewer at this item."""
        size = 28
        bg_idle = "#1f1f1f"
        bg_hover = "#3a3a3a"
        outline = "#5a5a5a"
        c = tk.Canvas(
            parent, width=size, height=size, bd=0,
            highlightthickness=0, cursor="hand2", takefocus=0,
        )
        # Match the parent label's bg so the canvas corners blend in.
        try:
            c.configure(bg=parent.cget("bg"))
        except tk.TclError:
            pass
        pad = 2
        circle = c.create_oval(pad, pad, size - pad, size - pad,
                               fill=bg_idle, outline=outline, width=1)
        # "Expand" icon: four arrows pointing out to the corners.
        mid = size / 2
        inner, outer = 2.5, size / 2 - 6.5
        glyphs = []
        for dx, dy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
            glyphs.append(c.create_line(
                mid + dx * inner, mid + dy * inner, mid + dx * outer, mid + dy * outer,
                fill="#ffffff", width=1.6, arrow="last", arrowshape=(4, 4.5, 1.8),
                capstyle="round",
            ))
        c.place(relx=0.0, rely=0.0, anchor="nw", x=6, y=6)

        def on_enter(_e):
            c.itemconfigure(circle, fill=bg_hover)
        def on_leave(_e):
            c.itemconfigure(circle, fill=bg_idle)
        def on_click(_e):
            self._preview(idx)
            return "break"
        c.bind("<Enter>", on_enter)
        c.bind("<Leave>", on_leave)
        c.bind("<Button-1>", on_click)
        c.tag_bind(circle, "<Button-1>", on_click)
        for g in glyphs:
            c.tag_bind(g, "<Button-1>", on_click)

    def _preview(self, idx: int) -> None:
        """Open the full-size viewer at item `idx` (photos and videos)."""
        self._stop_video()  # only one clip plays at a time
        if self._viewer is not None:
            self._viewer.show(idx)
            return
        self._viewer = MediaViewer(self, idx)

    # ---- inline video ----

    def _set_play_label(self, idx: int, text: str) -> None:
        btn = self.play_buttons.get(idx)
        if btn is not None:
            try:
                btn.configure(text=text)
            except tk.TclError:
                pass

    def _toggle_play(self, idx: int) -> None:
        """Play button: start this clip in its own thumbnail spot, or
        pause/resume it if it's already the one playing."""
        if self._player is not None and self._player_idx == idx:
            self._player.toggle_pause()
            self._set_play_label(idx, "▶  Play" if self._player.paused else "❚❚  Pause")
            return
        self._stop_video()
        if self.video_fetcher is None or idx in self._video_jobs:
            return
        job: dict = {"path": None, "error": None, "done": False}
        self._video_jobs[idx] = job
        self._set_play_label(idx, "Loading…")

        def work() -> None:
            try:
                job["path"] = self.video_fetcher(idx)
            except Exception as e:  # noqa: BLE001
                job["error"] = e
            job["done"] = True

        threading.Thread(target=work, daemon=True).start()
        self._poll_video(idx)

    def _poll_video(self, idx: int) -> None:
        job = self._video_jobs.get(idx)
        if job is None:
            return
        if not job["done"]:
            try:
                self.win.after(100, lambda: self._poll_video(idx))
            except tk.TclError:
                pass  # picker closed while loading
            return
        del self._video_jobs[idx]
        self._set_play_label(idx, "▶  Play")
        if job["error"] is not None or not self.win.winfo_exists():
            self.hint_var.set(f"Couldn't load video {idx + 1}")
            return
        if not (AV_AVAILABLE and PIL_AVAILABLE) or idx >= len(self.thumbs):
            # No inline decoder installed: use the PC's video player instead.
            try:
                open_with_default_app(job["path"])
            except Exception:
                self.hint_var.set(f"Couldn't play video {idx + 1}")
            return
        self._start_inline(idx, job["path"])

    def _start_inline(self, idx: int, path: Path) -> None:
        def on_frame(img) -> None:
            photo = ImageTk.PhotoImage(self._with_check(img, idx in self.selected))
            self.labels[idx].configure(image=photo)
            self.photos[idx] = photo

        def on_end() -> None:
            player = self._player
            if player is not None and player.error is not None:
                self.hint_var.set(f"Couldn't play video {idx + 1}")
            self._player = None
            self._player_idx = None
            self._set_play_label(idx, "▶  Play")
            try:
                self._render_thumb(idx)
            except tk.TclError:
                pass

        self._player = InlineVideoPlayer(
            self.labels[idx], path, size_fn=lambda: self.thumbs[idx].size,
            on_frame=on_frame, on_end=on_end,
        )
        self._player_idx = idx
        self._set_play_label(idx, "❚❚  Pause")
        self._player.start()

    def _stop_video(self) -> None:
        if self._player is not None:
            self._player.stop()

    def _toggle(self, idx: int) -> None:
        if idx in self.selected:
            self.selected.remove(idx)
        else:
            self.selected.add(idx)
        self._render_thumb(idx)
        n = len(self.selected)
        self.download_btn.configure(
            text=f"Download {n}/{len(self.is_videos)}", state="normal" if n else "disabled",
        )
        if self._viewer is not None:
            self._viewer.refresh_selection()

    def _on_download(self) -> None:
        self._close(("download", sorted(self.selected)))

    def _on_skip(self) -> None:
        self._close(("skip", None))

    def _on_unsave(self) -> None:
        if not messagebox.askyesno(
            "Unsave post",
            f"Remove {self.post.shortcode} from your Instagram Saved list?\n\n"
            "Nothing will be downloaded. This is for posts you saved by mistake.",
            parent=self.win, icon="warning", default="no",
        ):
            return
        self._close(("unsave", None))

    def _toggle_tag(self, idx: int, tag: str) -> None:
        """Click on a tag chip: toggle the tag; adding one also selects the
        item. Removing the last tag leaves the selection alone."""
        tags = self.item_tags.setdefault(idx, set())
        if tag in tags:
            tags.discard(tag)
        else:
            tags.add(tag)
            if idx not in self.selected:
                self._toggle(idx)  # also refreshes the viewer
        self._render_chips(idx)
        if self._viewer is not None:
            self._viewer.refresh_selection()

    def _render_chips(self, idx: int) -> None:
        on = self.item_tags.get(idx, set())
        for tag, chip in self.chip_labels.get(idx, {}).items():
            bg, fg = self.CHIP_ON if tag in on else self.CHIP_OFF
            chip.configure(bg=bg, fg=fg)

    def tags_for(self, idx: int) -> list[str]:
        """Tags on one item, in tag-list order."""
        on = self.item_tags.get(idx, set())
        return [t for t in self.tag_names if t in on]

    def tags_result(self) -> dict[int, list[str]]:
        """{item index: [tags]} for selected items that have any tags."""
        return {i: self.tags_for(i) for i in sorted(self.selected) if self.tags_for(i)}

    def _on_mark_archived(self) -> None:
        self._close(("mark_archived", None))

    def _on_cancel(self) -> None:
        self._close(("cancel", None))

    def run(self) -> tuple[str, list | None]:
        self.win.wait_window()
        return self.result


# ---------- library re-process (tag files already downloaded) ----------

_LIB_REST_RE = re.compile(r"^(?:(?P<tags>.+?) - )?(?P<date>\d{4}-\d{2}-\d{2})(?:-(?P<n>\d+))?$")


@dataclass
class LibraryItem:
    """A downloaded file in <download folder>/<creator>/, parsed from its name:
    `YYYY-MM-DD - [<tags> - ]<creator>[-N].ext`, or the older
    `<creator> - [<tags> - ]YYYY-MM-DD[-N].ext` (before Dec 6 2026)."""
    path: Path
    creator: str
    date: str
    tags: list[str]

    @property
    def is_video(self) -> bool:
        return self.path.suffix.lower() == ".mp4"


def parse_library_name(path: Path, creator: str) -> LibraryItem | None:
    """Read creator/tags/date from a downloaded file's name (new date-first or
    old creator-first format), or None if it isn't one of ours."""
    if path.suffix.lower() not in MEDIA_EXTS:
        return None
    m = re.fullmatch(r"(?P<date>\d{4}-\d{2}-\d{2}) - (?:(?P<tags>.+?) - )?" + re.escape(creator)
                     + r"(?:-(?P<n>\d+))?", path.stem)
    if m is None:
        prefix = f"{creator} - "
        if not path.name.startswith(prefix):
            return None
        m = _LIB_REST_RE.match(path.stem[len(prefix):])
        if not m:
            return None
    raw = (m.group("tags") or "").replace(",", " ")  # a few early files joined tags with ", "
    return LibraryItem(path=path, creator=creator, date=m.group("date"), tags=raw.split())


def scan_library(root: Path, only_untagged: bool = True) -> list[LibraryItem]:
    """Every downloaded file under root/<creator>/ (files loose in root, from
    before creator folders, are left out). Creators are interleaved so a page
    of 8 mixes creators; each creator's files run newest first."""
    per_creator: list[list[LibraryItem]] = []
    try:
        folders = sorted((d for d in root.iterdir() if d.is_dir()), key=lambda d: d.name.lower())
    except OSError:
        return []
    for folder in folders:
        items = [it for f in folder.iterdir() if f.is_file()
                 for it in [parse_library_name(f, folder.name)] if it is not None]
        if only_untagged:
            items = [it for it in items if not it.tags]
        if items:
            items.sort(key=lambda it: (it.date, it.path.name), reverse=True)
            per_creator.append(items)
    out: list[LibraryItem] = []
    for row in range(max((len(c) for c in per_creator), default=0)):
        out.extend(c[row] for c in per_creator if row < len(c))
    return out


def retag_file(item: LibraryItem, tags: list[str]) -> Path:
    """Rename item's file in place for a new tag list: `<date> - <tags> -
    <creator>`, or `<date> - <creator>` with none (old creator-first names
    move to the new format). Picks a free -2, -3 ...
    suffix rather than overwrite anything; never deletes. Updates item."""
    label = tag_label(tags)
    stem = media_stem(item.date, item.creator, label)
    ext = item.path.suffix.lower()
    current = item.path
    if current.stem == stem or re.fullmatch(re.escape(stem) + r"-\d+", current.stem):
        target = current  # already named for these tags
    else:
        target = next_available_name(current.parent, stem, ext)
        if target.exists():  # belt and braces: never overwrite
            raise FileExistsError(target)
        current.rename(target)
    item.path, item.tags = target, list(tags)
    return target


def library_thumbnail(item: LibraryItem, box: tuple[int, int]):
    """A PIL thumbnail for a photo, or a video's first frame (gray tile if
    PyAV can't read it)."""
    img = None
    try:
        if item.is_video:
            if AV_AVAILABLE:
                with av.open(str(item.path)) as container:
                    for frame in container.decode(video=0):
                        img = frame.to_image()
                        break
        else:
            with Image.open(item.path) as im:
                img = im.convert("RGB")
    except Exception:  # noqa: BLE001 - unreadable file: show a placeholder
        img = None
    if img is None:
        img = Image.new("RGB", (box[0], int(box[0] * 1.25)), (60, 60, 60))
    img.thumbnail(box)
    return img



class ReprocessDialog:
    """Offline tagging of files already in the download folder: 8 per page,
    creators mixed, the same tag chips as the picker. A tag click renames the
    file in place right away (`retag_file`); nothing is ever deleted. Keys:
    ← → or PgUp/PgDn page, 1–8 pick the item that Q W E R ... tag (the
    mouse also picks it), F11 full screen, Esc leaves full screen / closes.
    Click a thumbnail to open the file. Resizable and maximisable; the
    thumbnails grow to fill the window. Where it was left comes back via
    `saved_geometry` / `on_close`."""

    BG = "#1c1c1c"
    PER_PAGE = 8
    COLS = 4
    THUMB = (160, 190)  # smallest thumbnail box; it grows with the window
    CELL_CHROME_H = 125  # caption, file name and two rows of chips under a thumb
    FOCUS = "#0a84ff"

    def __init__(self, parent: tk.Tk, root_dir: Path, tags: list[str], log,
                 saved_geometry: dict | None = None, on_close=None) -> None:
        self.root_dir = root_dir
        self.on_close = on_close
        self.thumb = self.THUMB
        self._resize_job: str | None = None
        self.tag_names = list(tags)
        self.log = log
        self.page = 0
        self.focus = 0
        self.items: list[LibraryItem] = []
        self.photos: list = []
        self.show_all = tk.BooleanVar(value=False)

        self.win = tk.Toplevel(parent)
        self.win.title(f"Re-process downloads — {root_dir}")
        self.win.configure(bg=self.BG)
        self.win.minsize(900, 780)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        # Not transient: Windows gives transient windows no maximise button.

        top = tk.Frame(self.win, bg=self.BG)
        top.pack(fill="x", padx=16, pady=(12, 4))
        self.count_var = tk.StringVar()
        tk.Label(top, textvariable=self.count_var, bg=self.BG, fg="#e6e6e6",
                 font=("Segoe UI Semibold", 12)).pack(side="left")
        ttk.Checkbutton(top, text="Show already-tagged too", variable=self.show_all,
                        command=self.rescan).pack(side="right")

        self.grid = tk.Frame(self.win, bg=self.BG)  # packed after the bottom bar so it never clips it
        for c in range(self.COLS):
            self.grid.grid_columnconfigure(c, weight=1, uniform="col")

        bottom = tk.Frame(self.win, bg=self.BG)
        bottom.pack(side="bottom", fill="x", padx=16, pady=(4, 14))
        self.grid.pack(fill="both", expand=True, padx=10, pady=6)
        self.prev_btn = ttk.Button(bottom, text="‹  Prev", command=lambda: self.goto(self.page - 1), cursor="hand2")
        self.prev_btn.pack(side="left")
        self.page_var = tk.StringVar()
        tk.Label(bottom, textvariable=self.page_var, bg=self.BG, fg="#9a9a9a",
                 font=("Segoe UI", 10)).pack(side="left", padx=12)
        self.next_btn = ttk.Button(bottom, text="Next  ›", command=lambda: self.goto(self.page + 1), cursor="hand2")
        self.next_btn.pack(side="left")
        ttk.Button(bottom, text="Close", command=self.close, cursor="hand2").pack(side="right")
        n = min(len(self.tag_names), len(VIEWER_TAG_KEYS))
        keys = " ".join(VIEWER_TAG_KEYS[:n].upper())
        tk.Label(bottom, text=f"← → page  ·  1–8 or mouse picks a photo  ·  {keys} tag it  ·  F11 full screen  ·  click photo to open",
                 bg=self.BG, fg="#6f6f6f", font=("Segoe UI", 9)).pack(side="right", padx=12)

        for key in ("<Left>", "<Prior>"):
            self.win.bind(key, lambda _e: self.goto(self.page - 1))
        for key in ("<Right>", "<Next>"):
            self.win.bind(key, lambda _e: self.goto(self.page + 1))
        for i in range(self.PER_PAGE):
            self.win.bind(f"<KeyPress-{i + 1}>", lambda _e, k=i: self.set_focus(k))
        for t_i, tag in enumerate(self.tag_names[:len(VIEWER_TAG_KEYS)]):
            for k in (VIEWER_TAG_KEYS[t_i], VIEWER_TAG_KEYS[t_i].upper()):
                self.win.bind(f"<KeyPress-{k}>", lambda _e, t=tag: self.toggle_tag(self.focus, t))
        enable_fullscreen(self.win, on_escape=self.close)

        if not apply_window_geometry(self.win, saved_geometry):
            self.win.geometry("1120x940")
        self.rescan()
        self.grid.bind("<Configure>", self._on_grid_configure)
        self.win.lift()
        self.win.focus_force()

    def close(self) -> None:
        geom = capture_window_geometry(self.win)
        if geom and self.on_close is not None:
            self.on_close(geom)
        self.win.destroy()

    def thumb_box_for(self, width: int, height: int) -> tuple[int, int]:
        """Thumbnail box that fills a grid area of width x height (4 x 2 cells),
        never smaller than THUMB."""
        rows = math.ceil(self.PER_PAGE / self.COLS)
        w = width // self.COLS - 2 * 6 - 4
        h = height // rows - 2 * 6 - 4 - self.CELL_CHROME_H
        return max(self.THUMB[0], w), max(self.THUMB[1], h)

    def _on_grid_configure(self, e) -> None:
        if self._resize_job is not None:
            self.win.after_cancel(self._resize_job)
        self._resize_job = self.win.after(120, lambda: self._apply_size(e.width, e.height))

    def _apply_size(self, width: int, height: int) -> None:
        self._resize_job = None
        box = self.thumb_box_for(width, height)
        if abs(box[0] - self.thumb[0]) < 8 and abs(box[1] - self.thumb[1]) < 8:
            return
        self.thumb = box
        focus = self.focus
        self.goto(self.page)
        self.set_focus(focus)

    # ---- data ----

    def rescan(self) -> None:
        self.items = scan_library(self.root_dir, only_untagged=not self.show_all.get())
        self.goto(0)

    @property
    def pages(self) -> int:
        return max(1, math.ceil(len(self.items) / self.PER_PAGE))

    def page_items(self) -> list[LibraryItem]:
        start = self.page * self.PER_PAGE
        return self.items[start:start + self.PER_PAGE]

    def toggle_tag(self, slot: int, tag: str) -> None:
        items = self.page_items()
        if not 0 <= slot < len(items):
            return
        item = items[slot]
        have = set(item.tags)
        have.symmetric_difference_update({tag})
        # Known tags in tag-list order, then any others the file already had.
        new = [t for t in self.tag_names if t in have] + [t for t in item.tags if t in have and t not in self.tag_names]
        old_name = item.path.name
        try:
            retag_file(item, new)
        except OSError as e:
            self.log(f"Re-process: couldn't rename {old_name}: {e}")
            return
        self.log(f"Re-process: {item.creator}/{old_name} -> {item.path.name}")
        self.set_focus(slot)
        self._render_cell(slot)

    # ---- drawing ----

    def goto(self, page: int) -> None:
        if not 0 <= page < self.pages:
            return
        self.page = page
        self.focus = 0
        for w in self.grid.winfo_children():
            w.destroy()
        self.cells: list[dict] = []
        self.photos = []
        for slot, item in enumerate(self.page_items()):
            cell = tk.Frame(self.grid, bg=self.BG, highlightthickness=2, highlightbackground=self.BG)
            cell.grid(row=slot // self.COLS, column=slot % self.COLS, padx=6, pady=6, sticky="n")
            # Fixed-size box so square and portrait photos line up in rows.
            thumb = tk.Label(cell, bg=self.BG, cursor="hand2", bd=0,
                             width=self.thumb[0], height=self.thumb[1])
            thumb.pack()
            photo = ImageTk.PhotoImage(library_thumbnail(item, self.thumb))
            thumb.configure(image=photo)
            self.photos.append(photo)
            thumb.bind("<Button-1>", lambda _e, it=item: open_with_default_app(it.path))
            caption = tk.Label(cell, bg=self.BG, fg="#cfcfcf", font=("Segoe UI", 9))
            caption.pack(pady=(4, 0))
            name = tk.Label(cell, bg=self.BG, fg="#6f6f6f", font=("Segoe UI", 8), wraplength=self.thumb[0])
            name.pack()
            chips_row = tk.Frame(cell, bg=self.BG)
            chips_row.pack(pady=(4, 0))
            chips = {}
            for t_i, tag in enumerate(self.tag_names):
                chip = tk.Label(chips_row, text=tag, font=CHIP_FONT, padx=CHIP_PADX, pady=CHIP_PADY,
                                cursor="hand2", bd=0)
                chip.grid(row=t_i // 2, column=t_i % 2, padx=3, pady=3)
                chip.bind("<Button-1>", lambda _e, k=slot, t=tag: self.toggle_tag(k, t))
                chips[tag] = chip
            for w in (cell, thumb, caption, name, chips_row, *chips.values()):
                w.bind("<Enter>", lambda _e, k=slot: self.set_focus(k), add="+")
            self.cells.append({"frame": cell, "caption": caption, "name": name, "chips": chips})
            self._render_cell(slot)
        total = len(self.items)
        what = "files" if self.show_all.get() else "untagged files"
        self.count_var.set(f"{total} {what}" if total else
                           f"No {what} in creator folders under {self.root_dir}")
        self.page_var.set(f"Page {self.page + 1} of {self.pages}")
        self.prev_btn.configure(state="normal" if self.page > 0 else "disabled")
        self.next_btn.configure(state="normal" if self.page < self.pages - 1 else "disabled")
        self.set_focus(0)

    def _render_cell(self, slot: int) -> None:
        item = self.page_items()[slot]
        cell = self.cells[slot]
        cell["caption"].configure(text=f"{item.creator}  ·  {item.date}" + ("  ·  video" if item.is_video else ""))
        cell["name"].configure(text=item.path.name)
        for tag, chip in cell["chips"].items():
            bg, fg = CarouselPickerDialog.CHIP_ON if tag in item.tags else CarouselPickerDialog.CHIP_OFF
            chip.configure(bg=bg, fg=fg)

    def set_focus(self, slot: int) -> None:
        if not 0 <= slot < len(getattr(self, "cells", [])):
            return
        self.focus = slot
        for k, cell in enumerate(self.cells):
            cell["frame"].configure(highlightbackground=self.FOCUS if k == slot else self.BG)


# ---------- duplicate finder (offline: review groups, recycle the extras) ----------

DUP_HASH_BITS = 64
DUP_NEAR_DISTANCE = 6  # max differing bits (of 64) for two dHashes to count as the same picture
DUP_ASPECT_TOLERANCE = 0.08  # near-dupes must have about the same shape (a crop isn't a dupe)
DUP_COLOR_DISTANCE = 12  # max mean difference (0-255) of 4x4 colour thumbnails; dHash alone is greyscale


@dataclass
class DupFile:
    """One file in a duplicate group."""
    path: Path
    size: int
    width: int = 0
    height: int = 0

    @property
    def is_video(self) -> bool:
        return self.path.suffix.lower() == ".mp4"

    @property
    def pixels(self) -> int:
        return self.width * self.height


def dhash(img, bits: int = 8) -> int:
    """64-bit difference hash of a PIL image: survives re-encoding, resizing
    and small edits, so the same photo saved twice hashes (nearly) the same."""
    resample = getattr(Image, "Resampling", Image).LANCZOS
    small = img.convert("L").resize((bits + 1, bits), resample)
    px = small.tobytes()  # one byte per pixel in mode "L"
    value = 0
    for row in range(bits):
        for col in range(bits):
            left = px[row * (bits + 1) + col]
            right = px[row * (bits + 1) + col + 1]
            value = (value << 1) | (left > right)
    return value


def color_signature(img) -> bytes:
    """A 4x4 RGB thumbnail (48 bytes). dHash only sees light/dark structure,
    so two different photos with the same layout can collide; this catches it."""
    resample = getattr(Image, "Resampling", Image).BOX
    return img.convert("RGB").resize((4, 4), resample).tobytes()


def color_distance(a: bytes, b: bytes) -> float:
    return sum(abs(x - y) for x, y in zip(a, b)) / max(1, len(a))


def _file_digest(path: Path) -> str:
    import hashlib
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _first_frame(path: Path):
    """A PIL image of a video's first frame, or None without PyAV / on error."""
    if not AV_AVAILABLE:
        return None
    try:
        with av.open(str(path)) as container:
            for frame in container.decode(video=0):
                return frame.to_image()
    except Exception:  # noqa: BLE001 - unreadable video: exact matching only
        return None
    return None


def find_duplicate_groups(root: Path, progress=None, cancel: threading.Event | None = None) -> list[list[DupFile]]:
    """Groups of files under root (every subfolder, loose files too) that are
    the same picture: byte-identical (SHA-1), or near-identical photos/videos
    (dHash within DUP_NEAR_DISTANCE bits, the same shape and the same
    colours). A video is only
    compared with videos, a photo with photos. Each group runs best first
    (most pixels, then biggest file). progress(done, total) is called as files
    are read. Read-only: nothing is moved or deleted here."""
    files = sorted((p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in MEDIA_EXTS),
                   key=lambda p: str(p).lower())
    entries: list[DupFile] = []
    digests: list[str] = []
    hashes: list[int | None] = []
    colors: list[bytes] = []
    for i, path in enumerate(files):
        if cancel is not None and cancel.is_set():
            return []
        try:
            entry = DupFile(path=path, size=path.stat().st_size)
            digest = _file_digest(path)
        except OSError:
            continue
        value = None
        img = _first_frame(path) if entry.is_video else None
        try:
            if not entry.is_video:
                with Image.open(path) as im:
                    im.load()
                    img = im.copy()
            if img is not None:
                entry.width, entry.height = img.size
                value = dhash(img)
                color = color_signature(img)
        except Exception:  # noqa: BLE001 - unreadable image: exact matching only
            value = None
        entries.append(entry)
        digests.append(digest)
        hashes.append(value)
        colors.append(color if value is not None else b"")
        if progress is not None:
            progress(i + 1, len(files))

    parent = list(range(len(entries)))

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    first_with: dict[str, int] = {}
    for i, digest in enumerate(digests):
        if digest in first_with:
            union(first_with[digest], i)
        else:
            first_with[digest] = i
    for i in range(len(entries)):
        if hashes[i] is None:
            continue
        for j in range(i + 1, len(entries)):
            if hashes[j] is None or entries[i].is_video != entries[j].is_video:
                continue
            if (hashes[i] ^ hashes[j]).bit_count() > DUP_NEAR_DISTANCE:
                continue
            ar_i = entries[i].width / max(1, entries[i].height)
            ar_j = entries[j].width / max(1, entries[j].height)
            if abs(ar_i - ar_j) > DUP_ASPECT_TOLERANCE * max(ar_i, ar_j):
                continue
            if color_distance(colors[i], colors[j]) > DUP_COLOR_DISTANCE:
                continue
            union(i, j)

    groups: dict[int, list[DupFile]] = {}
    for i, entry in enumerate(entries):
        groups.setdefault(find(i), []).append(entry)
    out = [sorted(g, key=lambda e: (e.pixels, e.size), reverse=True) for g in groups.values() if len(g) > 1]
    out.sort(key=lambda g: str(g[0].path).lower())
    return out


def human_size(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def recycle_files(paths: list[Path], send=None) -> tuple[list[Path], list[tuple[Path, str]]]:
    """Move files to the Recycle Bin (send2trash). Never a hard delete: with
    no send2trash installed this raises instead of falling back to os.remove.
    Returns (recycled, [(path, error)])."""
    if send is None:
        from send2trash import send2trash as send  # noqa: PLC0415 - optional dependency
    done: list[Path] = []
    failed: list[tuple[Path, str]] = []
    for path in paths:
        try:
            send(str(path))
            done.append(path)
        except Exception as e:  # noqa: BLE001 - report each failure, carry on
            failed.append((path, str(e)))
    return done, failed


def _send2trash_available() -> bool:
    try:
        import send2trash  # noqa: F401, PLC0415
        return True
    except ImportError:
        return False


class DuplicatesDialog:
    """Offline duplicate review. Scans the download folder on a background
    thread (`find_duplicate_groups`), then shows one group at a time side by
    side with the picker's check circles: checked = KEEP. The largest file
    starts checked; any number can be kept, at least one. "Recycle the rest"
    asks first (count + size) and sends the un-kept files to the Recycle Bin
    (`recycle_files`); nothing is deleted outright and downloaded.json is not
    touched. Keys: 1–9 toggle keep, Enter recycle the rest, S skip group,
    ←/→ previous/next group, F11 full screen, Esc leaves full screen / closes.
    Click a thumbnail to toggle; "View" opens the file in the default app."""

    BG = "#1c1c1c"
    MIN_THUMB = (160, 190)
    CELL_CHROME_H = 110  # name, details and View button under a thumb

    def __init__(self, parent: tk.Tk, root_dir: Path, log, saved_geometry: dict | None = None,
                 on_close=None, scanner=find_duplicate_groups) -> None:
        self.root_dir = root_dir
        self.log = log
        self.on_close = on_close
        self.groups: list[list[DupFile]] = []
        self.index = 0
        self.keep: set[int] = set()
        self.photos: list = []
        self.thumb_cache: dict[Path, object] = {}
        self.thumb = self.MIN_THUMB
        self._resize_job: str | None = None
        self._cancel = threading.Event()
        self.can_recycle = _send2trash_available()

        self.win = tk.Toplevel(parent)
        self.win.title(f"Find duplicates — {root_dir}")
        self.win.configure(bg=self.BG)
        self.win.minsize(820, 600)
        self.win.protocol("WM_DELETE_WINDOW", self.close)

        top = tk.Frame(self.win, bg=self.BG)
        top.pack(fill="x", padx=16, pady=(12, 4))
        self.title_var = tk.StringVar(value="Looking for duplicates…")
        tk.Label(top, textvariable=self.title_var, bg=self.BG, fg="#e6e6e6",
                 font=("Segoe UI Semibold", 12)).pack(side="left")
        self.sub_var = tk.StringVar()
        tk.Label(top, textvariable=self.sub_var, bg=self.BG, fg="#9a9a9a",
                 font=("Segoe UI", 10)).pack(side="right")

        bottom = tk.Frame(self.win, bg=self.BG)
        bottom.pack(side="bottom", fill="x", padx=16, pady=(4, 14))
        self.prev_btn = ttk.Button(bottom, text="‹", width=3, command=lambda: self.goto(self.index - 1))
        self.prev_btn.pack(side="left")
        self.next_btn = ttk.Button(bottom, text="›", width=3, command=lambda: self.goto(self.index + 1))
        self.next_btn.pack(side="left", padx=(6, 0))
        self.apply_btn = ttk.Button(bottom, text="Recycle the rest", style="Accent.TButton",
                                    command=self.apply, cursor="hand2")
        self.apply_btn.pack(side="left", padx=(14, 0))
        self.skip_btn = ttk.Button(bottom, text="Skip group", command=self.skip, cursor="hand2")
        self.skip_btn.pack(side="left", padx=(8, 0))
        ttk.Button(bottom, text="Close", command=self.close, cursor="hand2").pack(side="right")
        hint = ("Checked = keep  ·  click or 1–9 toggles  ·  Enter recycle the rest  ·  S skip  ·  "
                "← → groups  ·  F11 full screen")
        if not self.can_recycle:
            hint = "send2trash isn't installed, so nothing can be recycled yet (pip install send2trash)"
        tk.Label(bottom, text=hint, bg=self.BG, fg="#6f6f6f", font=("Segoe UI", 9)).pack(side="right", padx=12)

        self.body = tk.Frame(self.win, bg=self.BG)
        self.body.pack(fill="both", expand=True, padx=10, pady=6)
        self.progress = ttk.Progressbar(self.body, mode="determinate", length=420)
        self.progress.pack(pady=(160, 8))
        self.progress_var = tk.StringVar(value="Reading files…")
        tk.Label(self.body, textvariable=self.progress_var, bg=self.BG, fg="#9a9a9a",
                 font=("Segoe UI", 10)).pack()

        for i in range(9):
            self.win.bind(f"<KeyPress-{i + 1}>", lambda _e, k=i: self.toggle(k))
        self.win.bind("<Return>", lambda _e: self.apply())
        for k in ("s", "S"):
            self.win.bind(f"<KeyPress-{k}>", lambda _e: self.skip())
        self.win.bind("<Left>", lambda _e: self.goto(self.index - 1))
        self.win.bind("<Right>", lambda _e: self.goto(self.index + 1))
        enable_fullscreen(self.win, on_escape=self.close)
        if not apply_window_geometry(self.win, saved_geometry):
            self.win.geometry("1120x820")
        self._set_buttons(False)
        self.win.lift()
        self.win.focus_force()

        def worker():
            def progress(done, total):
                self.win.after(0, lambda: self._on_progress(done, total))
            try:
                groups = scanner(root_dir, progress=progress, cancel=self._cancel)
            except Exception as e:  # noqa: BLE001 - show it rather than hang on "Reading files"
                groups, err = None, str(e)
            else:
                err = ""
            if not self._cancel.is_set():
                self.win.after(0, lambda: self._on_scanned(groups, err))
        threading.Thread(target=worker, daemon=True).start()

    # ---- scan ----

    def _on_progress(self, done: int, total: int) -> None:
        if not self.win.winfo_exists():
            return
        self.progress.configure(maximum=max(1, total), value=done)
        self.progress_var.set(f"Reading files… {done:,} of {total:,}")

    def _on_scanned(self, groups, err: str) -> None:
        if not self.win.winfo_exists():
            return
        if groups is None:
            self.title_var.set("Couldn't scan the folder")
            self.progress_var.set(err)
            return
        self.groups = groups
        files = sum(len(g) for g in groups)
        self.log(f"Find duplicates: {len(groups)} group(s), {files} files, under {self.root_dir}")
        for w in self.body.winfo_children():
            w.destroy()
        self.grid = tk.Frame(self.body, bg=self.BG)
        self.grid.pack(fill="both", expand=True)
        self.grid.bind("<Configure>", self._on_grid_configure)
        self.goto(0)

    # ---- groups ----

    def goto(self, index: int) -> None:
        if not self.groups:
            self.title_var.set("No duplicates found")
            self.sub_var.set("")
            self._set_buttons(False)
            if hasattr(self, "grid"):
                for w in self.grid.winfo_children():
                    w.destroy()
                tk.Label(self.grid, text="Nothing to review.", bg=self.BG, fg="#9a9a9a",
                         font=("Segoe UI", 11)).pack(pady=120)
            return
        if not 0 <= index < len(self.groups):
            return
        self.index = index
        self.keep = {0}  # best (largest) first: keep it by default
        self._draw()

    def _set_buttons(self, on: bool) -> None:
        state = "normal" if on else "disabled"
        for b in (self.skip_btn, self.prev_btn, self.next_btn):
            b.configure(state=state)
        self.apply_btn.configure(state=state if self.can_recycle else "disabled")

    def _draw(self) -> None:
        group = self.groups[self.index]
        for w in self.grid.winfo_children():
            w.destroy()
        self.photos = []
        self.labels: list[tk.Label] = []
        cols = len(group)
        for c in range(max(cols, 1)):
            self.grid.grid_columnconfigure(c, weight=1, uniform="dup")
        for slot, item in enumerate(group):
            cell = tk.Frame(self.grid, bg=self.BG)
            cell.grid(row=0, column=slot, padx=8, pady=6, sticky="n")
            lbl = tk.Label(cell, bg=self.BG, bd=0, cursor="hand2",
                           width=self.thumb[0], height=self.thumb[1])
            lbl.pack()
            lbl.bind("<Button-1>", lambda _e, k=slot: self.toggle(k))
            self.labels.append(lbl)
            try:
                where = str(item.path.relative_to(self.root_dir))
            except ValueError:
                where = str(item.path)
            tk.Label(cell, text=f"{slot + 1}.  {where}", bg=self.BG, fg="#cfcfcf", font=("Segoe UI", 9),
                     wraplength=self.thumb[0]).pack(pady=(6, 0))
            dims = f"{item.width}×{item.height}" if item.width else "size unknown"
            kind = "video  ·  " if item.is_video else ""
            tk.Label(cell, text=f"{kind}{dims}  ·  {human_size(item.size)}", bg=self.BG, fg="#8a8a8a",
                     font=("Segoe UI", 9)).pack()
            ttk.Button(cell, text="⤢  View", style="Toolbar.TButton", cursor="hand2",
                       command=lambda p=item.path: open_with_default_app(p)).pack(pady=(6, 0))
            self._render(slot)
        self._refresh_labels()
        self._set_buttons(True)
        self.prev_btn.configure(state="normal" if self.index > 0 else "disabled")
        self.next_btn.configure(state="normal" if self.index < len(self.groups) - 1 else "disabled")

    def _thumb_image(self, item: DupFile):
        if item.path not in self.thumb_cache:
            self.thumb_cache[item.path] = library_thumbnail(SimpleNamespace(path=item.path, is_video=item.is_video),
                                                            (1200, 1200))
        img = self.thumb_cache[item.path].copy()
        img.thumbnail(self.thumb)
        return img

    def _render(self, slot: int) -> None:
        item = self.groups[self.index][slot]
        img = CarouselPickerDialog._with_check(self._thumb_image(item), slot in self.keep)
        photo = ImageTk.PhotoImage(img)
        while len(self.photos) <= slot:
            self.photos.append(None)
        self.photos[slot] = photo
        self.labels[slot].configure(image=photo)

    def _refresh_labels(self) -> None:
        group = self.groups[self.index]
        drop = [g for i, g in enumerate(group) if i not in self.keep]
        self.title_var.set(f"Duplicate group {self.index + 1} of {len(self.groups)}  ·  "
                           f"keeping {len(self.keep)} of {len(group)}")
        self.sub_var.set(f"{len(drop)} to recycle ({human_size(sum(g.size for g in drop))})" if drop
                         else "keeping all")
        self.apply_btn.configure(text=f"Recycle the rest ({len(drop)})" if drop else "Keep all")

    def toggle(self, slot: int) -> None:
        if not self.groups or not 0 <= slot < len(self.groups[self.index]):
            return
        self.keep.symmetric_difference_update({slot})
        self._render(slot)
        self._refresh_labels()

    def kept_and_dropped(self) -> tuple[list[DupFile], list[DupFile]]:
        group = self.groups[self.index]
        return ([g for i, g in enumerate(group) if i in self.keep],
                [g for i, g in enumerate(group) if i not in self.keep])

    def skip(self) -> None:
        if self.groups:
            self._next_group(remove=False)

    def apply(self, confirm=None) -> None:
        if not self.groups or str(self.apply_btn.cget("state")) == "disabled":
            return
        kept, drop = self.kept_and_dropped()
        if not kept:
            messagebox.showinfo("Find duplicates", "Keep at least one file in the group.", parent=self.win)
            return
        if not drop:
            self._next_group(remove=True)
            return
        size = human_size(sum(d.size for d in drop))
        ask = confirm or (lambda msg: messagebox.askyesno("Recycle duplicates", msg, parent=self.win))
        names = "\n".join(f"  {d.path.name}" for d in drop[:6]) + ("\n  …" if len(drop) > 6 else "")
        if not ask(f"Move {len(drop)} file(s), {size}, to the Recycle Bin?\n\n{names}\n\n"
                   "You can restore them from the Recycle Bin."):
            return
        done, failed = recycle_files([d.path for d in drop])
        for p in done:
            self.log(f"Find duplicates: recycled {p.relative_to(self.root_dir) if p.is_relative_to(self.root_dir) else p}")
        for p, err in failed:
            self.log(f"Find duplicates: couldn't recycle {p.name}: {err}")
        if failed:
            messagebox.showwarning("Find duplicates", f"{len(failed)} file(s) couldn't be recycled; see the log.",
                                   parent=self.win)
            gone = set(done)
            self.groups[self.index] = [g for g in self.groups[self.index] if g.path not in gone]
            if len(self.groups[self.index]) > 1:
                self.goto(self.index)
                return
        self._next_group(remove=True)

    def _next_group(self, remove: bool) -> None:
        if remove:
            del self.groups[self.index]
            if self.index >= len(self.groups):
                self.index = max(0, len(self.groups) - 1)
            self.goto(self.index)
        elif self.index < len(self.groups) - 1:
            self.goto(self.index + 1)
        else:
            self.title_var.set(f"Last group ({len(self.groups)} left unreviewed or skipped)")

    # ---- window ----

    def _on_grid_configure(self, e) -> None:
        if self._resize_job is not None:
            self.win.after_cancel(self._resize_job)
        self._resize_job = self.win.after(120, lambda: self._apply_size(e.width, e.height))

    def thumb_box_for(self, width: int, height: int, count: int) -> tuple[int, int]:
        """Thumbnail box for `count` files side by side in width x height."""
        w = width // max(1, count) - 2 * 8
        h = height - 2 * 6 - self.CELL_CHROME_H
        return max(self.MIN_THUMB[0], w), max(self.MIN_THUMB[1], h)

    def _apply_size(self, width: int, height: int) -> None:
        self._resize_job = None
        if not self.groups:
            return
        box = self.thumb_box_for(width, height, len(self.groups[self.index]))
        if abs(box[0] - self.thumb[0]) < 8 and abs(box[1] - self.thumb[1]) < 8:
            return
        self.thumb = box
        self._draw()  # keeps the current keep/recycle choices

    def close(self) -> None:
        self._cancel.set()
        geom = capture_window_geometry(self.win)
        if geom and self.on_close is not None:
            self.on_close(geom)
        self.win.destroy()


class RecentDownloadsDialog:
    """Read-only modal listing recent download-log entries (shortcode, time, archive status)."""

    BADGE_OK = ("✓ archived", "#3a3")
    BADGE_FAIL = ("✗ not archived", "#d33")
    BADGE_MARKED = ("✓ marked archived", "#3a3")
    BADGE_SKIP = ("— skipped", "#888")
    BADGE_UNSAVED = ("⌫ unsaved", "#d33")

    def __init__(self, parent: tk.Tk, entries: list[dict]):
        self.win = tk.Toplevel(parent)
        self.win.title("Recent downloads")
        self.win.transient(parent)
        self.win.grab_set()
        self.win.geometry("560x480")

        if not entries:
            ttk.Label(self.win, text="No downloads recorded yet.", padding=24).pack(expand=True)
            ttk.Button(self.win, text="Close", command=self.win.destroy).pack(pady=(0, 12))
            return

        outer = ttk.Frame(self.win)
        outer.pack(fill="both", expand=True, padx=8, pady=8)
        canvas = tk.Canvas(outer, borderwidth=0, highlightthickness=0)
        scrollbar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        rows = ttk.Frame(canvas)
        rows_window = canvas.create_window((0, 0), window=rows, anchor="nw")

        # Show newest first.
        for entry in reversed(entries):
            self._build_row(rows, entry)

        def _on_configure(_e=None):
            canvas.configure(scrollregion=canvas.bbox("all"))
        rows.bind("<Configure>", _on_configure)
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(rows_window, width=e.width))

        def _on_wheel(e):
            canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
        canvas.bind_all("<MouseWheel>", _on_wheel)
        self.win.bind("<Destroy>", lambda _e: canvas.unbind_all("<MouseWheel>"))

        ttk.Button(self.win, text="Close", command=self.win.destroy).pack(pady=(0, 10))

    def _build_row(self, parent: tk.Widget, entry: dict) -> None:
        row = ttk.Frame(parent, padding=(8, 6))
        row.pack(fill="x")
        ttk.Separator(parent, orient="horizontal").pack(fill="x")

        shortcode = entry.get("shortcode", "?")
        outcome = entry.get("outcome", "downloaded")
        archived = bool(entry.get("archived", False))
        ts_raw = entry.get("downloaded_at", "")
        try:
            ts = datetime.fromisoformat(ts_raw).strftime("%Y-%m-%d %H:%M")
        except (ValueError, TypeError):
            ts = ts_raw or "(unknown time)"

        link = tk.Label(row, text=shortcode, font=("Consolas", 11, "underline"),
                        fg="#5aa3ff", cursor="hand2")
        link.pack(side="left")
        link.bind("<Button-1>", lambda _e, sc=shortcode: webbrowser.open(f"https://instagram.com/p/{sc}/"))

        ttk.Label(row, text=ts, foreground="#aaa").pack(side="left", padx=12)

        if outcome == "unsaved":
            text, color = self.BADGE_UNSAVED
        elif outcome == "skipped":
            text, color = self.BADGE_SKIP
        elif archived and outcome == "marked_archived":
            text, color = self.BADGE_MARKED
        elif archived:
            text, color = self.BADGE_OK
        else:
            text, color = self.BADGE_FAIL
        tk.Label(row, text=text, fg=color).pack(side="right")

    def run(self) -> None:
        self.win.wait_window()


class ThumbnailPrefetcher:
    """Fetches sidecar thumbnails for upcoming posts in a background thread.
    Lookahead is bounded; cancel() drops queued work without waiting."""

    def __init__(self, loader, log_fn, max_ahead: int = 3, max_dim: int = 1080):
        self.loader = loader
        self.log = log_fn
        self.max_ahead = max_ahead
        self.max_dim = max_dim
        self.cache: dict[str, tuple[list, list[bool]]] = {}
        self.errors: dict[str, str] = {}
        self.cancelled = False
        self._cv = threading.Condition()
        self._queue: list = []
        self._enqueued: set[str] = set()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def enqueue(self, post) -> None:
        with self._cv:
            if post.shortcode in self._enqueued or self.cancelled:
                return
            self._queue.append(post)
            self._enqueued.add(post.shortcode)
            self._cv.notify()

    def get_or_fetch(self, post):
        """Block until this post's thumbnails are ready. Returns (images, is_videos)
        or raises whatever the fetch raised. Returns None if cancelled."""
        with self._cv:
            while (
                post.shortcode not in self.cache
                and post.shortcode not in self.errors
                and not self.cancelled
            ):
                self._cv.wait()
            if self.cancelled and post.shortcode not in self.cache and post.shortcode not in self.errors:
                return None
        if post.shortcode in self.errors:
            raise RuntimeError(self.errors[post.shortcode])
        return self.cache.get(post.shortcode)

    def evict(self, shortcode: str) -> None:
        with self._cv:
            self.cache.pop(shortcode, None)
            self.errors.pop(shortcode, None)
            self._enqueued.discard(shortcode)

    def cancel(self) -> None:
        with self._cv:
            self.cancelled = True
            self._queue.clear()
            self._cv.notify_all()

    def _loop(self) -> None:
        while True:
            with self._cv:
                while not self._queue and not self.cancelled:
                    self._cv.wait()
                if self.cancelled:
                    return
                post = self._queue.pop(0)
            try:
                nodes = post_media_nodes(post)
                images = []
                for node in nodes:
                    raw = self.loader.context.get_raw(node.display_url).content
                    img = Image.open(BytesIO(raw))
                    img.thumbnail((self.max_dim, self.max_dim))
                    images.append(img.copy())
                with self._cv:
                    self.cache[post.shortcode] = (images, [n.is_video for n in nodes])
                    self._cv.notify_all()
            except Exception as e:
                with self._cv:
                    self.errors[post.shortcode] = str(e)
                    self._cv.notify_all()


class BackgroundDownloader:
    """Serializes post-download jobs on a single worker thread so the picker
    can advance to the next post while the previous download (and IG-side
    archive move) finishes in the background.

    Bounded queue (maxsize) backs up the picker if downloads can't keep up —
    that's intentional: it prevents an unbounded backlog if the user clicks
    much faster than IG's CDN can serve.
    """

    def __init__(self, log_fn, maxsize: int = 3):
        self.log = log_fn
        self._queue: "queue.Queue[callable]" = queue.Queue(maxsize=maxsize)
        self._stopped = False
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def enqueue(self, job) -> None:
        """Block if the queue is at capacity (back-pressure on the picker)."""
        if self._stopped:
            return
        self._queue.put(job)

    def stop_and_drain(self) -> None:
        """Stop accepting new jobs and wait for the queue to fully drain. Idempotent."""
        if self._stopped:
            self._thread.join()
            return
        self._stopped = True
        self._queue.put(None)  # sentinel
        self._thread.join()

    def _loop(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            try:
                job()
            except Exception as e:
                self.log(f"  background download failed: {e}")


class Tooltip:
    """Small hover tip for a widget, in the app's colours. Appears after a
    short delay, follows the widget (below it, or above near the screen
    bottom) and hides on leave or click."""

    DELAY_MS = 450

    def __init__(self, widget: tk.Widget, text: str, *, bg: str, fg: str, border: str) -> None:
        self.widget = widget
        self.text = text
        self.colors = (bg, fg, border)
        self._after: str | None = None
        self._tip: tk.Toplevel | None = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _e=None) -> None:
        self._cancel()
        self._after = self.widget.after(self.DELAY_MS, self._show)

    def _cancel(self) -> None:
        if self._after:
            self.widget.after_cancel(self._after)
            self._after = None

    def _show(self) -> None:
        self._after = None
        if self._tip or not self.widget.winfo_exists():
            return
        bg, fg, border = self.colors
        tip = tk.Toplevel(self.widget)
        tip.wm_overrideredirect(True)
        try:
            tip.wm_attributes("-topmost", True)
        except tk.TclError:
            pass
        tip.configure(bg=border)  # 1px border via padding
        tk.Label(
            tip, text=self.text, bg=bg, fg=fg, justify="left", wraplength=300,
            font=("Segoe UI", 9), padx=10, pady=7,
        ).pack(padx=1, pady=1)
        tip.update_idletasks()
        w, h = tip.winfo_reqwidth(), tip.winfo_reqheight()
        x = self.widget.winfo_rootx() + self.widget.winfo_width() // 2 - w // 2
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        sw, sh = tip.winfo_screenwidth(), tip.winfo_screenheight()
        x = max(4, min(x, sw - w - 4))
        if y + h > sh - 4:
            y = self.widget.winfo_rooty() - h - 6
        tip.wm_geometry(f"+{x}+{y}")
        self._tip = tip

    def _hide(self, _e=None) -> None:
        self._cancel()
        if self._tip:
            self._tip.destroy()
            self._tip = None


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title("Instagram Downloader")
        root.geometry("760x820")
        root.minsize(680, 640)
        self._apply_theme()

        raw_cfg = load_json(CONFIG_PATH, {"download_folder": "", "last_used_account": "", "accounts": {}})
        self.cfg, migrated = migrate_cfg(raw_cfg)
        try:
            _dl, history_notes = load_history(DOWNLOADED_PATH)
        except OSError as e:
            messagebox.showerror(
                "Download history",
                f"Couldn't open downloaded.json ({e}).\n\nThe app will close so it doesn't "
                "start over with an empty history. Close anything using the file "
                "(or wait for OneDrive to finish syncing) and open the app again.",
            )
            raise SystemExit(1)
        self.downloaded = set(_dl.get("shortcodes", []))
        self.history: list[dict] = list(_dl.get("history", []))
        # Protects self.downloaded / self.history when written from the
        # background download thread alongside the picker-worker thread.
        self._history_lock = threading.Lock()

        self.loader: Instaloader | None = None
        self.logged_in_user: str | None = None
        self.worker: threading.Thread | None = None
        self.log_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        for note in history_notes:
            self.log(note)
        try:
            backup_history(DOWNLOADED_PATH)
        except OSError as e:
            self.log(f"(couldn't back up downloaded.json: {e})")

        self.archived_collection_id: str | None = None
        self._archive_disabled_reason: str | None = None

        # Merge any disk-discovered .session files into cfg so the dropdown sees them.
        disk_discovered = False
        for p in SCRIPT_DIR.glob("*.session"):
            if p.stem and p.stem not in self.cfg.setdefault("accounts", {}):
                self.cfg["accounts"][p.stem] = {"archived_collection_id": ""}
                disk_discovered = True
        if "tags" not in self.cfg:
            # Write the default tag list out so it can be edited in config.json.
            self.cfg["tags"] = list(DEFAULT_TAGS)
            migrated = True
        if migrated or disk_discovered:
            save_json(CONFIG_PATH, self.cfg)

        self._build_ui()
        clean_preview_dir()
        self._poll_log_queue()
        if not PIL_AVAILABLE:
            self.log("Pillow not installed — carousel picker disabled, will download all assets. Run: pip install Pillow")

    # ---------- UI ----------

    def _apply_theme(self) -> None:
        sv_ttk.set_theme("dark")
        style = ttk.Style()
        ui_font = ("Segoe UI", 10)
        ui_font_bold = ("Segoe UI Semibold", 10)
        for widget in ("TLabel", "TButton", "TEntry", "TRadiobutton", "TCheckbutton", "TLabelframe.Label"):
            style.configure(widget, font=ui_font)
        style.configure("Accent.TButton", font=ui_font_bold)
        # Smaller rounded buttons for the secondary toolbar (same look as Remove).
        style.configure("Toolbar.TButton", font=("Segoe UI", 9))
        # Flat header utility button: borderless until hovered, muted text.
        style.configure("Header.Toolbutton", font=("Segoe UI", 9), padding=(8, 2, 8, 3))
        style.configure("Status.TLabel", font=ui_font_bold)
        # Slimmer progress bar — lives in a status strip now, not its own row.
        style.configure("TProgressbar", thickness=6)

        # Palette — sv_ttk dark uses near-black canvas. Cards are a step lighter.
        self._bg = "#1c1c1c"
        self._panel = "#262626"
        self._panel2 = "#2e2e2e"
        self._border = "#3a3a3a"
        self._ink = "#e6e6e6"
        self._mute = "#9a9a9a"
        self._mute2 = "#6f6f6f"
        self._accent = "#5aa3ff"
        self._accent_bg = "#1f3a5b"
        self._status_idle = "#cfcfcf"
        self._status_ok = "#5fb878"
        self._status_err = "#ff7676"
        self._log_bg = "#1c1c1c"
        self._log_fg = "#e6e6e6"

        # Bigger, bolder primary action button — has its own font/padding.
        style.configure(
            "Primary.TButton",
            font=("Segoe UI Semibold", 12),
            padding=(20, 10),
        )

    def _known_accounts(self) -> list[str]:
        """Union of accounts known from cfg and from <user>.session files on disk."""
        from_cfg = list(self.cfg.get("accounts", {}).keys())
        from_disk = [p.stem for p in SCRIPT_DIR.glob("*.session")]
        seen: set[str] = set()
        out: list[str] = []
        for u in from_cfg + from_disk:
            if u and u not in seen:
                seen.add(u)
                out.append(u)
        return sorted(out)

    def _get_account_cid(self, username: str) -> str:
        return (self.cfg.get("accounts", {}).get(username, {}) or {}).get("archived_collection_id", "")

    def _set_account_cid(self, username: str, cid: str) -> None:
        self.cfg.setdefault("accounts", {}).setdefault(username, {})["archived_collection_id"] = cid
        save_json(CONFIG_PATH, self.cfg)

    # ---------- Instagram back-off ----------

    def _blocked_until(self, username: str) -> float:
        acct = self.cfg.get("accounts", {}).get(username, {}) or {}
        try:
            return float(acct.get("blocked_until") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _note_instagram_block(self, err: BaseException, username: str | None = None,
                              quiet: bool = False) -> None:
        """Record a back-off for an account (default: the current one), explain
        it in the log, and unless `quiet`, show the warning dialog.
        Called from worker threads; UI work goes through _ui. Pass `username`
        from background work that may finish after an account switch, so the
        back-off lands on the account that actually made the request."""
        user = username or self.logged_in_user or ""
        until = time.time() + BLOCK_COOLDOWN_SECS
        if user:
            self.cfg.setdefault("accounts", {}).setdefault(user, {})["blocked_until"] = until
            save_json(CONFIG_PATH, self.cfg)
        resume_at = datetime.fromtimestamp(until).strftime("%H:%M")
        self.log(f"Instagram pushed back on @{user}: {err}")
        if quiet:
            self.log(
                f"Nothing else was sent. The app will ask before contacting Instagram for @{user} "
                f"again until {resume_at}."
            )
            return
        self.log(
            f"Stopped this run so we don't keep hammering Instagram. Wait until at least {resume_at} "
            "before trying again. If it keeps happening, open the Instagram app on your phone, "
            "check for a security prompt or 'we restrict certain activity' notice, and confirm it's you."
        )
        self._progress_reset()
        self._ui(lambda: messagebox.showwarning(
            "Instagram asked us to slow down",
            "Instagram refused a request (\"feedback_required\" or similar). This is Instagram "
            "rate-limiting or flagging the account, so the run was stopped.\n\n"
            f"Wait until at least {resume_at} before trying again. If it persists, open the "
            "Instagram app, clear any security prompt, then log in here again.",
            parent=self.root,
        ))

    def _confirm_not_cooling_down(self) -> bool:
        """If Instagram pushed back recently, ask before sending more requests."""
        user = self.logged_in_user or ""
        remaining = self._blocked_until(user) - time.time()
        if remaining <= 0:
            return True
        mins = max(1, math.ceil(remaining / 60))
        return messagebox.askyesno(
            "Instagram asked us to slow down",
            f"Instagram pushed back on @{user} recently. Waiting about {mins} more minute(s) "
            "is the safe move; retrying early can extend the block.\n\nTry anyway?",
            default="no",
            parent=self.root,
        )

    def _iter_saved_posts(self):
        """Saved posts as instaloader Post objects, via the web saved feed
        (instaloader's own get_saved_posts() now gets feedback_required)."""
        assert self.loader is not None and self.logged_in_user is not None
        context = self.loader.context
        for media in archive_api.iter_saved_media(self._session(), self.logged_in_user):
            try:
                yield Post.from_iphone_struct(context, media)
            except (KeyError, TypeError) as e:
                self.log(f"  skipping saved item {media.get('code', '?')}: unrecognised shape ({e})")

    # ---------- UI helpers ----------

    def _make_card(self, parent: tk.Widget, *, label: str | None = None) -> tk.Frame:
        """A card-style container: subtle 1px border on a lighter panel background.
        Optional uppercase label above the content."""
        outer = tk.Frame(
            parent, bg=self._panel,
            highlightthickness=1, highlightbackground=self._border, highlightcolor=self._border,
            bd=0,
        )
        if label:
            tk.Label(
                outer, text=label.upper(), bg=self._panel, fg=self._mute2,
                font=("Segoe UI Semibold", 9), anchor="w",
            ).pack(fill="x", padx=16, pady=(12, 6))
            inner = tk.Frame(outer, bg=self._panel)
            inner.pack(fill="both", expand=True, padx=16, pady=(0, 14))
            outer._inner = inner  # type: ignore[attr-defined]
            return outer
        # No label — body fills the card directly.
        outer._inner = outer  # type: ignore[attr-defined]
        return outer

    def _card_body(self, card: tk.Frame) -> tk.Frame:
        """Return the inner frame of a card (where children should be packed)."""
        return getattr(card, "_inner", card)

    # ---------- Instagram profile picture ----------

    def _avatar_path(self, username: str) -> Path:
        return SCRIPT_DIR / "avatars" / f"{username}.jpg"

    def _refresh_avatar(self, username: str) -> None:
        """Show the logged-in account's real profile picture. Uses the cached
        copy when it's under a week old; otherwise fetches it once in the
        background (one Instagram request). Any failure keeps the letter
        avatar. Needs Pillow for the circular crop."""
        self._draw_avatar(self.avatar_canvas, self.username_var.get())
        if not PIL_AVAILABLE or not self.loader:
            return
        path = self._avatar_path(username)
        try:
            fresh = time.time() - path.stat().st_mtime < AVATAR_MAX_AGE_SECS
        except OSError:
            fresh = False
        if fresh or self._blocked_until(username) > time.time():
            return
        acct = self.cfg.get("accounts", {}).get(username, {}) or {}
        if time.time() - float(acct.get("avatar_failed_at") or 0) < AVATAR_RETRY_SECS:
            return  # it failed recently; don't spend a request on it at every switch
        session = self._session()

        def work() -> None:
            try:
                data = archive_api.fetch_profile_pic(session, username)
                Image.open(BytesIO(data)).verify()  # refuse anything that isn't an image
                path.parent.mkdir(exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_bytes(data)
                tmp.replace(path)
            except Exception as e:
                self.cfg.setdefault("accounts", {}).setdefault(username, {})["avatar_failed_at"] = time.time()
                save_json(CONFIG_PATH, self.cfg)
                if archive_api.is_block_error(e):
                    # The profile picture is cosmetic: record the back-off for this
                    # account (so the next real action asks first) but don't pop
                    # a dialog just for switching accounts.
                    self.log("(Profile picture request was refused, keeping the letter avatar.)")
                    self._note_instagram_block(e, username=username, quiet=True)
                else:
                    self.log(f"(Couldn't fetch the profile picture, keeping the letter avatar: {e})")
                return
            self._ui(lambda: self._draw_avatar(self.avatar_canvas, self.username_var.get()))

        threading.Thread(target=work, daemon=True).start()

    def _avatar_photo(self, username: str, size: int):
        """Circular PhotoImage of the cached profile picture, or None."""
        if not PIL_AVAILABLE:
            return None
        try:
            from PIL import ImageDraw, ImageOps
            big = size * 4  # draw large and shrink, for a smooth edge
            img = ImageOps.fit(Image.open(self._avatar_path(username)).convert("RGB"), (big, big))
            mask = Image.new("L", (big, big), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, big - 1, big - 1), fill=255)
            img.putalpha(mask)
            return ImageTk.PhotoImage(img.resize((size, size), Image.LANCZOS))
        except Exception:
            return None

    def _draw_avatar(self, canvas: tk.Canvas, username: str) -> None:
        """Draw the signed-in account's profile picture, or a coloured circle
        with the first letter of the username."""
        canvas.delete("all")
        size = int(canvas["width"])
        if username and username == getattr(self, "logged_in_user", None):
            photo = self._avatar_photo(username, size - 2)
            if photo is not None:
                canvas._photo = photo  # keep a reference or Tk drops the image
                canvas.create_image(size // 2, size // 2, image=photo)
                canvas.create_oval(1, 1, size - 1, size - 1, outline=self._border, width=1)
                return
        if not username:
            canvas.create_oval(2, 2, size - 2, size - 2,
                               fill=self._panel2, outline=self._border, width=1)
            canvas.create_text(size // 2, size // 2, text="?",
                               fill=self._mute, font=("Segoe UI Semibold", 14))
            return
        # Deterministic-ish color from the username (so each account looks different).
        palette = [
            ("#d62976", "#fa7e1e"),  # IG pink → orange
            ("#5aa3ff", "#1f6feb"),  # blue
            ("#5fb878", "#3a8c52"),  # green
            ("#b265d8", "#7e3ea8"),  # purple
            ("#ff7676", "#c43838"),  # red
            ("#d4a73a", "#8a6a18"),  # amber
        ]
        c1, c2 = palette[sum(ord(ch) for ch in username) % len(palette)]
        # Tk canvas doesn't do gradients — pick the brighter color and call it done.
        canvas.create_oval(2, 2, size - 2, size - 2, fill=c1, outline=c2, width=1)
        canvas.create_text(
            size // 2, size // 2 + 1,
            text=username[0].upper(), fill="white",
            font=("Segoe UI Semibold", int(size * 0.45)),
        )

    def _build_segmented(self, parent: tk.Widget, options: list[tuple[str, str]]) -> tk.Frame:
        """Render `self.mode_var` as a pair of rounded toggle buttons.
        `options` is [(value, label), ...]. sv_ttk's Toggle.TButton style
        shows the selected one in the accent colour."""
        seg = tk.Frame(parent, bg=self._panel)
        self._mode_buttons: dict[str, ttk.Radiobutton] = {}
        for value, label in options:
            btn = ttk.Radiobutton(
                seg, text=label, value=value, variable=self.mode_var,
                style="Toggle.TButton", cursor="hand2",
            )
            btn.pack(side="left", padx=(0, 6))
            self._mode_buttons[value] = btn
        return seg

    def _toolbar_button(self, parent: tk.Widget, text: str, command) -> ttk.Button:
        """Small rounded button used in the secondary toolbar at the bottom of the saved card."""
        return ttk.Button(parent, text=text, command=command, style="Toolbar.TButton", cursor="hand2")

    def _build_ui(self) -> None:
        # All state vars first so helpers can reference them.
        self.username_var = tk.StringVar(value=self.cfg.get("last_used_account", ""))
        self.folder_var = tk.StringVar(value=self.cfg.get("download_folder", ""))
        self.mode_var = tk.StringVar(value="only_new")
        self.count_var = tk.StringVar(value="")
        self.url_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Not logged in")
        self.progress_var = tk.StringVar(value="Idle")
        self.primary_action_var = tk.StringVar(value="Download saved posts")

        # Make the root background match the card backdrop.
        self.root.configure(bg=self._bg)

        # Outer container so we control padding around all the cards uniformly.
        body = tk.Frame(self.root, bg=self._bg)
        body.pack(fill="both", expand=True, padx=16, pady=14)
        CARD_GAP = 10

        # ---------- Header strip ----------
        # App-level utilities live here, outside the cards, so they don't read
        # as download actions. Reload is a flat Toolbutton (no fill until hover).
        header = tk.Frame(body, bg=self._bg)
        header.pack(fill="x", pady=(0, 8))
        tk.Label(header, text="Instagram Downloader", bg=self._bg, fg=self._mute,
                 font=("Segoe UI Semibold", 10)).pack(side="left", padx=(2, 0))
        self.reload_btn = ttk.Button(header, text="⟳  Reload app", command=self.on_relaunch,
                                     style="Header.Toolbutton", cursor="hand2")
        self.reload_btn.pack(side="right")

        # ---------- Account card ----------
        acct_card = self._make_card(body)
        acct_card.pack(fill="x")
        acct_body = self._card_body(acct_card)
        acct_inner = tk.Frame(acct_body, bg=self._panel)
        acct_inner.pack(fill="x", padx=16, pady=14)

        AVATAR_SIZE = 40
        self.avatar_canvas = tk.Canvas(
            acct_inner, width=AVATAR_SIZE, height=AVATAR_SIZE,
            bg=self._panel, bd=0, highlightthickness=0,
        )
        self.avatar_canvas.pack(side="left", padx=(0, 12))
        self._draw_avatar(self.avatar_canvas, self.username_var.get())

        info_col = tk.Frame(acct_inner, bg=self._panel)
        info_col.pack(side="left", fill="x", expand=True)

        # Top row of info: name (or dropdown if not logged in) + status pill.
        name_row = tk.Frame(info_col, bg=self._panel)
        name_row.pack(fill="x", anchor="w")
        self.account_combo = ttk.Combobox(
            name_row, textvariable=self.username_var,
            values=self._known_accounts(), width=22,
        )
        self.account_combo.pack(side="left")
        self.account_combo.bind("<<ComboboxSelected>>", lambda e: self._on_account_chosen())

        self.status_lbl = tk.Label(
            info_col, textvariable=self.status_var,
            bg=self._panel, fg=self._status_err,
            font=("Segoe UI Semibold", 10), anchor="w",
        )
        self.status_lbl.pack(fill="x", anchor="w", pady=(4, 0))

        acct_actions = tk.Frame(acct_inner, bg=self._panel)
        acct_actions.pack(side="right")
        self.login_btn = ttk.Button(acct_actions, text="Log in", command=self.on_login, style="Accent.TButton")
        self.login_btn.pack(side="left", padx=(0, 6))
        self.remove_btn = ttk.Button(acct_actions, text="Remove", command=self.on_remove_account)
        self.remove_btn.pack(side="left")

        # ---------- Folder card ----------
        folder_card = self._make_card(body, label="Download folder")
        folder_card.pack(fill="x", pady=(CARD_GAP, 0))
        folder_body = self._card_body(folder_card)
        folder_row = tk.Frame(folder_body, bg=self._panel)
        folder_row.pack(fill="x")
        tk.Label(folder_row, text="📁", bg=self._panel, fg=self._ink, font=("Segoe UI", 16)).pack(side="left", padx=(0, 10))
        # Path entry styled to blend with the card — flat, no visible border.
        path_entry = tk.Entry(
            folder_row, textvariable=self.folder_var,
            bg=self._panel, fg=self._ink, bd=0, relief="flat",
            insertbackground=self._ink, font=("Consolas", 10),
            highlightthickness=0,
        )
        path_entry.pack(side="left", fill="x", expand=True)
        self.change_btn = ttk.Button(folder_row, text="Change", command=self.on_browse)
        self.change_btn.pack(side="left", padx=(8, 0))
        self.reprocess_btn = ttk.Button(folder_row, text="Re-process", command=self.on_reprocess, cursor="hand2")
        self.reprocess_btn.pack(side="left", padx=(8, 0))
        self.dupes_btn = ttk.Button(folder_row, text="Find duplicates", command=self.on_find_duplicates,
                                    cursor="hand2")
        self.dupes_btn.pack(side="left", padx=(8, 0))

        # ---------- Saved-posts card ----------
        saved_card = self._make_card(body, label="Saved posts")
        saved_card.pack(fill="x", pady=(CARD_GAP, 0))
        saved_body = self._card_body(saved_card)

        # Meta row: count + recheck link, right-aligned next to the label.
        meta_row = tk.Frame(saved_body, bg=self._panel)
        meta_row.pack(fill="x")
        seg = self._build_segmented(meta_row, [("only_new", "Only new"), ("all", "All saved")])
        seg.pack(side="left")
        meta_right = tk.Frame(meta_row, bg=self._panel)
        meta_right.pack(side="right")
        tk.Label(meta_right, textvariable=self.count_var, bg=self._panel, fg=self._mute,
                 font=("Segoe UI", 10)).pack(side="left", padx=(0, 10))
        self.check_btn = ttk.Button(meta_right, text="Recheck", command=self.on_check_counts, cursor="hand2")
        self.check_btn.pack(side="left")

        # Primary action button.
        self.saved_btn = ttk.Button(
            saved_body, textvariable=self.primary_action_var,
            command=self.on_download_saved, style="Primary.TButton",
        )
        self.saved_btn.pack(fill="x", pady=(14, 0))

        # Toolbar divider + flat secondary buttons.
        tk.Frame(saved_body, bg=self._border, height=1).pack(fill="x", pady=(14, 0))
        toolbar = tk.Frame(saved_body, bg=self._panel)
        toolbar.pack(fill="x", pady=(8, 0))
        self.retry_archive_btn = self._toolbar_button(toolbar, "⟲  Retry archive failures", self.on_retry_archive)
        self.retry_archive_btn.pack(side="left", padx=(0, 6))
        self.review_skipped_btn = self._toolbar_button(toolbar, "↩  Review skipped", self.on_review_skipped)
        self.review_skipped_btn.pack(side="left", padx=(0, 6))
        self.test_btn = self._toolbar_button(toolbar, "⏵  Test archive", self.on_test_archive)
        self.test_btn.pack(side="left", padx=(0, 6))
        self.review_btn = self._toolbar_button(toolbar, "📜  Recent downloads", self.on_review_recent)
        self.review_btn.pack(side="left", padx=(0, 6))

        # ---------- Single URL card ----------
        url_card = self._make_card(body, label="Single post URL")
        url_card.pack(fill="x", pady=(CARD_GAP, 0))
        url_body = self._card_body(url_card)
        url_row = tk.Frame(url_body, bg=self._panel)
        url_row.pack(fill="x")
        url_entry = ttk.Entry(url_row, textvariable=self.url_var, font=("Consolas", 10))
        url_entry.pack(side="left", fill="x", expand=True, ipady=3, padx=(0, 8))
        self.fetch_btn = ttk.Button(url_row, text="Fetch", command=self.on_fetch_url, style="Accent.TButton")
        self.fetch_btn.pack(side="left")

        # ---------- Progress / Log card ----------
        # Progress strip on top (always visible), then the live log below.
        activity_card = self._make_card(body, label="Progress / Log")
        activity_card.pack(fill="both", expand=True, pady=(CARD_GAP, 0))
        self.activity_card = activity_card
        activity_body = self._card_body(activity_card)

        progress_row = tk.Frame(activity_body, bg=self._panel)
        progress_row.pack(fill="x")
        self.progress = ttk.Progressbar(progress_row, orient="horizontal", mode="determinate")
        self.progress.pack(side="left", fill="x", expand=True)
        tk.Label(progress_row, textvariable=self.progress_var,
                 bg=self._panel, fg=self._mute, font=("Segoe UI", 9),
                 width=36, anchor="e").pack(side="left", padx=(12, 0))

        tk.Frame(activity_body, bg=self._border, height=1).pack(fill="x", pady=(10, 0))

        # Collapsible log: clicking the header row hides/shows the ScrolledText.
        # Collapsed state is remembered in config.json across launches.
        self.log_entry_count = 0
        self.log_count_var = tk.StringVar(value="0 entries")
        log_header = tk.Frame(activity_body, bg=self._panel, cursor="hand2")
        log_header.pack(fill="x", pady=(8, 0))
        self.log_chevron = tk.Label(log_header, text="▾", bg=self._panel, fg=self._mute,
                                    font=("Segoe UI", 10), cursor="hand2")
        self.log_chevron.pack(side="left")
        log_title = tk.Label(log_header, text="Log", bg=self._panel, fg=self._ink,
                             font=("Segoe UI Semibold", 10), cursor="hand2")
        log_title.pack(side="left", padx=(4, 0))
        log_count = tk.Label(log_header, textvariable=self.log_count_var, bg=self._panel,
                             fg=self._mute2, font=("Segoe UI", 9), cursor="hand2")
        log_count.pack(side="left", padx=(8, 0))
        for w in (log_header, self.log_chevron, log_title, log_count):
            w.bind("<Button-1>", lambda _e: self._toggle_log())

        self.log_widget = scrolledtext.ScrolledText(
            activity_body, height=10, wrap="word", state="disabled",
            font=("Consolas", 10), background=self._log_bg, foreground=self._log_fg,
            insertbackground=self._log_fg, borderwidth=0, relief="flat",
        )
        self.log_widget.tag_configure("ts", foreground=self._mute2)
        self.log_collapsed = False
        self._set_log_collapsed(bool(self.cfg.get("log_collapsed", False)), persist=False)

        # Live updates: avatar follows the username dropdown, primary action
        # label follows mode + count so we can show "Download 12 new saved posts".
        self.username_var.trace_add(
            "write", lambda *_: self._draw_avatar(self.avatar_canvas, self.username_var.get())
        )
        self.mode_var.trace_add("write", lambda *_: self._refresh_primary_label())
        self.count_var.trace_add("write", lambda *_: self._refresh_primary_label())

        self._refresh_button_state()
        self._refresh_primary_label()
        self._add_tooltips()

    # Hover help for every main-window button. Shown even when a button is
    # disabled, so you can find out what it does before logging in.
    BUTTON_TIPS = {
        "login_btn": "Log in to the account picked in the dropdown. Uses its saved login "
                     "if there is one; otherwise asks for your password (and a 2FA code if "
                     "Instagram wants one).",
        "remove_btn": "Forget this account: deletes its saved login and settings from this "
                      "computer. Your download history is kept.",
        "change_btn": "Pick the folder downloads are saved to. Files are named by the post's "
                      "date, like 2026-12-06.jpg.",
        "only_new": "Only go through saved posts you haven't already downloaded, skipped "
                    "or unsaved.",
        "all": "Go through every saved post, including ones you've already downloaded.",
        "check_btn": "Count your saved posts and how many are new. Doesn't download anything.",
        "saved_btn": "Download your saved posts (only new ones or all, per the toggle above). "
                     "Carousels open a picker so you choose which photos to keep. Each "
                     "finished post is moved to your \"Archived\" collection on Instagram so "
                     "it leaves your main Saved list.",
        "retry_archive_btn": "Try again to move posts to \"Archived\" on Instagram that "
                             "downloaded fine but failed to archive.",
        "review_skipped_btn": "Reopen the picker for posts you skipped earlier, so you can "
                              "download or unsave them.",
        "test_btn": "Run the full download + archive on just one saved post you haven't "
                    "downloaded yet, to check archiving works.",
        "review_btn": "Show your last 10 downloads and whether each one was archived.",
        "dupes_btn": "Find photos and videos saved more than once and pick which copies to keep. "
                     "The rest go to the Recycle Bin. Works without logging in.",
        "reprocess_btn": "Tag photos you've already downloaded, 8 at a time, without logging "
                         "in. Tagging renames the file to date - tag - creator. Nothing is deleted.",
        "reload_btn": "Restart the app. Asks first if a download is running.",
        "fetch_btn": "Download a single post from a pasted Instagram link (post, reel or "
                     "IGTV), with the same picker and archive steps.",
    }

    def _add_tooltips(self) -> None:
        self._tooltips: dict[str, Tooltip] = {}
        for name, text in self.BUTTON_TIPS.items():
            widget = getattr(self, name, None) or self._mode_buttons.get(name)
            if widget is not None:
                self._tooltips[name] = Tooltip(widget, text, bg=self._panel2, fg=self._ink,
                                               border=self._border)

    def _refresh_primary_label(self) -> None:
        """Set the big-button label based on mode + (if known) the latest count."""
        mode = self.mode_var.get()
        if mode == "all":
            self.primary_action_var.set("Download all saved posts")
            return
        m = re.match(r"(\d+) new", self.count_var.get())
        if m:
            n = int(m.group(1))
            self.primary_action_var.set(
                f"Download {n} new saved post{'' if n == 1 else 's'}"
            )
        else:
            self.primary_action_var.set("Download new saved posts")

    def _refresh_button_state(self) -> None:
        folder_ok = bool(self.folder_var.get())
        logged_in = self.logged_in_user is not None
        state = "normal" if (folder_ok and logged_in) else "disabled"
        # Folder isn't required for archive test — only login is.
        login_only = "normal" if logged_in else "disabled"
        self.saved_btn.configure(state=state)
        self.fetch_btn.configure(state=state)
        self.test_btn.configure(state=state)
        self.check_btn.configure(state=login_only)
        self.retry_archive_btn.configure(state=login_only)
        self.review_skipped_btn.configure(state=state)
        self.reprocess_btn.configure(state="normal" if folder_ok and PIL_AVAILABLE else "disabled")
        self.dupes_btn.configure(state="normal" if folder_ok and PIL_AVAILABLE else "disabled")

    # ---------- thread-safe UI helpers ----------

    def _ui(self, fn) -> None:
        """Schedule a callable on the Tk main loop from a worker thread."""
        self.root.after(0, fn)

    def log(self, msg: str) -> None:
        # Timestamp at call time (not drain time) so lines stay accurate even
        # when the 100ms poller batches several messages from a worker thread.
        self.log_queue.put((datetime.now().strftime("%H:%M:%S"), msg))

    def _poll_log_queue(self) -> None:
        added = 0
        try:
            while True:
                ts, msg = self.log_queue.get_nowait()
                self.log_widget.configure(state="normal")
                self.log_widget.insert("end", ts + "  ", ("ts",))
                self.log_widget.insert("end", msg + "\n")
                self.log_widget.see("end")
                self.log_widget.configure(state="disabled")
                added += 1
        except queue.Empty:
            pass
        if added:
            self.log_entry_count += added
            n = self.log_entry_count
            self.log_count_var.set(f"{n} entr{'y' if n == 1 else 'ies'}")
        self.root.after(100, self._poll_log_queue)

    def _toggle_log(self) -> None:
        self._set_log_collapsed(not self.log_collapsed)

    def _set_log_collapsed(self, collapsed: bool, *, persist: bool = True) -> None:
        """Show/hide the log text. When collapsed, the activity card stops
        expanding so the window doesn't keep an empty log-sized gap."""
        self.log_collapsed = collapsed
        if collapsed:
            self.log_widget.pack_forget()
            self.log_chevron.configure(text="▸")
            self.activity_card.pack_configure(fill="x", expand=False)
        else:
            self.log_widget.pack(fill="both", expand=True, pady=(10, 0))
            self.log_chevron.configure(text="▾")
            self.activity_card.pack_configure(fill="both", expand=True)
        if persist:
            self.cfg["log_collapsed"] = collapsed
            save_json(CONFIG_PATH, self.cfg)

    def _progress_indeterminate(self, label: str) -> None:
        def apply():
            self.progress.configure(mode="indeterminate")
            self.progress.start(80)
            self.progress_var.set(label)
        self._ui(apply)

    def _progress_set(self, current: int, total: int, label_extra: str = "") -> None:
        def apply():
            self.progress.stop()
            self.progress.configure(mode="determinate", maximum=max(total, 1))
            self.progress["value"] = current
            text = f"{current} of {total}"
            if label_extra:
                text += f" — {label_extra}"
            self.progress_var.set(text)
        self._ui(apply)

    def _progress_done(self, downloaded: int, skipped: int, total: int, text: str | None = None) -> None:
        def apply():
            self.progress.stop()
            self.progress.configure(mode="determinate", maximum=max(total, 1))
            self.progress["value"] = total
            self.progress_var.set(text or f"Done — {downloaded} downloaded, {skipped} skipped")
        self._ui(apply)

    def _progress_reset(self) -> None:
        def apply():
            self.progress.stop()
            self.progress.configure(mode="determinate", maximum=1)
            self.progress["value"] = 0
            self.progress_var.set("Idle")
        self._ui(apply)

    # ---------- themed prompt ----------

    def _ask_text(self, title: str, heading: str, message: str, *, ok_label: str = "OK",
                  show: str | None = None, code: bool = False) -> str | None:
        """Modal text prompt styled like the main window (replaces simpledialog,
        whose tiny native dialog didn't match the app). Returns the entered
        text, or None if cancelled. Enter submits, Escape cancels."""
        win = tk.Toplevel(self.root)
        win.title(title)
        win.configure(bg=self._bg)
        win.resizable(False, False)
        win.transient(self.root)

        card = tk.Frame(win, bg=self._panel, highlightthickness=1,
                        highlightbackground=self._border, highlightcolor=self._border)
        card.pack(fill="both", expand=True, padx=16, pady=16)
        body = tk.Frame(card, bg=self._panel)
        body.pack(fill="both", expand=True, padx=24, pady=20)

        tk.Label(body, text=heading, bg=self._panel, fg=self._ink, anchor="w",
                 font=("Segoe UI Semibold", 13)).pack(fill="x")
        tk.Label(body, text=message, bg=self._panel, fg=self._mute, anchor="w", justify="left",
                 wraplength=360, font=("Segoe UI", 10)).pack(fill="x", pady=(6, 14))

        var = tk.StringVar()
        if code:
            entry = ttk.Entry(body, textvariable=var, font=("Consolas", 18), justify="center", width=10)
            entry.pack(ipady=4)
        else:
            entry = ttk.Entry(body, textvariable=var, font=("Segoe UI", 11), show=show or "")
            entry.pack(fill="x", ipady=4)

        result: list[str | None] = [None]

        def submit(_e=None) -> None:
            text = var.get().strip() if code else var.get()
            if text:
                result[0] = text
                win.destroy()

        def cancel(_e=None) -> None:
            win.destroy()

        buttons = tk.Frame(body, bg=self._panel)
        buttons.pack(fill="x", pady=(20, 0))
        ok_btn = ttk.Button(buttons, text=ok_label, style="Accent.TButton", command=submit, cursor="hand2")
        ok_btn.pack(side="right")
        ttk.Button(buttons, text="Cancel", command=cancel, cursor="hand2").pack(side="right", padx=(0, 8))

        def refresh(*_a) -> None:
            ok_btn.configure(state="normal" if var.get().strip() else "disabled")
        var.trace_add("write", refresh)
        refresh()

        win.bind("<Return>", submit)
        win.bind("<KP_Enter>", submit)
        win.bind("<Escape>", cancel)
        win.protocol("WM_DELETE_WINDOW", cancel)

        # Centre over the main window.
        win.update_idletasks()
        w, h = max(win.winfo_reqwidth(), 440), win.winfo_reqheight()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 3
        win.geometry(f"{w}x{h}+{max(0, x)}+{max(0, y)}")
        win.grab_set()
        entry.focus_set()
        self.root.wait_window(win)
        return result[0]

    # ---------- actions ----------

    def on_browse(self) -> None:
        initial = self.folder_var.get() or str(SCRIPT_DIR)
        chosen = filedialog.askdirectory(initialdir=initial, title="Choose download folder")
        if chosen:
            self.folder_var.set(chosen)
            self.cfg["download_folder"] = chosen
            save_json(CONFIG_PATH, self.cfg)
            self._refresh_button_state()

    def on_login(self) -> None:
        username = self.username_var.get().strip()
        if not username:
            messagebox.showerror("Login", "Enter or select a username first.")
            return
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Busy", "Another operation is in progress.")
            return
        if username == self.logged_in_user:
            return

        # Fresh loader + reset run-scoped archive state when switching accounts.
        self.loader = self._new_loader()
        self._archive_disabled_reason = None
        session_file = SCRIPT_DIR / f"{username}.session"

        if session_file.exists():
            try:
                self.loader.load_session_from_file(username, filename=str(session_file))
                self._switch_account(username)
                self.log(f"Loaded saved session for @{username}.")
                return
            except Exception as e:
                self.log(f"Could not load saved session ({e}); prompting for password.")

        password = self._ask_text(
            "Instagram login", f"Log in as @{username}",
            "Your password goes only to Instagram. The app keeps a login "
            "session afterwards, never the password itself.",
            ok_label="Log in", show="•",
        )
        if not password:
            return

        try:
            self.loader.login(username, password)
        except TwoFactorAuthRequiredException:
            code = self._ask_text(
                "Two-factor code", "Enter your 6-digit code",
                "Instagram sent a code to your authenticator app or by SMS.",
                ok_label="Verify", code=True,
            )
            if not code:
                self.log("2FA cancelled.")
                return
            try:
                self.loader.two_factor_login(code.strip())
            except Exception as e:
                messagebox.showerror("2FA failed", str(e))
                self.log(f"2FA failed: {e}")
                return
        except BadCredentialsException as e:
            messagebox.showerror("Login failed", str(e))
            self.log(f"Login failed: {e}")
            return
        except ConnectionException as e:
            messagebox.showerror("Login failed", str(e))
            self.log(f"Login failed: {e}")
            return

        try:
            self.loader.save_session_to_file(filename=str(session_file))
        except Exception as e:
            self.log(f"(could not save session file: {e})")
        self._switch_account(username)
        self.log(f"Logged in as @{username}.")

    def _switch_account(self, username: str) -> None:
        self.logged_in_user = username
        self.cfg["last_used_account"] = username
        self.cfg.setdefault("accounts", {}).setdefault(username, {"archived_collection_id": ""})
        save_json(CONFIG_PATH, self.cfg)
        self.archived_collection_id = self._get_account_cid(username) or None
        self._archive_disabled_reason = None
        self.status_var.set(f"Logged in as @{username}")
        self.status_lbl.configure(foreground=self._status_ok)
        self.account_combo["values"] = self._known_accounts()
        self._refresh_button_state()
        self._refresh_avatar(username)

    def _on_account_chosen(self) -> None:
        chosen = self.username_var.get().strip()
        if chosen and chosen in self._known_accounts() and chosen != self.logged_in_user:
            self.on_login()

    def on_remove_account(self) -> None:
        username = self.username_var.get().strip()
        if not username:
            return
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Busy", "Another operation is in progress.")
            return
        if not messagebox.askyesno(
            "Remove account",
            f"Forget @{username}? This deletes the cached session file and removes it from the dropdown.\n\n"
            "Downloaded posts and history are kept.",
        ):
            return
        session_file = SCRIPT_DIR / f"{username}.session"
        try:
            if session_file.exists():
                session_file.unlink()
        except OSError as e:
            self.log(f"(could not delete session file: {e})")
        try:
            self._avatar_path(username).unlink(missing_ok=True)
        except OSError:
            pass
        self.cfg.get("accounts", {}).pop(username, None)
        if self.cfg.get("last_used_account") == username:
            self.cfg["last_used_account"] = ""
        save_json(CONFIG_PATH, self.cfg)

        if self.logged_in_user == username:
            self.loader = None
            self.logged_in_user = None
            self.archived_collection_id = None
            self._archive_disabled_reason = None
            self.status_var.set("Not logged in")
            self.status_lbl.configure(foreground=self._status_err)

        self.username_var.set(self.cfg.get("last_used_account", ""))
        self.account_combo["values"] = self._known_accounts()
        self.log(f"Removed account @{username}.")
        self._refresh_button_state()

    def _new_loader(self) -> Instaloader:
        return Instaloader(
            download_videos=True,
            download_video_thumbnails=False,
            download_geotags=False,
            download_comments=False,
            save_metadata=False,
            compress_json=False,
            post_metadata_txt_pattern="",
            filename_pattern="{date_utc:%Y-%m-%d_%H-%M-%S}",
            quiet=True,
        )

    def on_download_saved(self) -> None:
        if not self._preflight():
            return
        mode = self.mode_var.get()
        self._run_in_thread(lambda: self._download_saved_worker(mode))

    def on_fetch_url(self) -> None:
        if not self._preflight():
            return
        url = self.url_var.get().strip()
        m = SHORTCODE_RE.search(url)
        if not m:
            messagebox.showerror("URL", "Could not find a post shortcode in that URL.")
            return
        shortcode = m.group(1)
        self._run_in_thread(lambda: self._download_single_worker(shortcode))

    def _preflight(self, require_folder: bool = True) -> bool:
        if self.loader is None or self.logged_in_user is None:
            messagebox.showerror("Not logged in", "Log in first.")
            return False
        if require_folder and not self.folder_var.get():
            messagebox.showerror("No folder", "Pick a download folder first.")
            return False
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Busy", "Another operation is in progress.")
            return False
        return self._confirm_not_cooling_down()

    def on_check_counts(self) -> None:
        if not self._preflight(require_folder=False):
            return
        self._run_in_thread(self._check_counts_worker)

    def on_test_archive(self) -> None:
        if not self._preflight(require_folder=True):
            return
        self._run_in_thread(self._test_archive_worker)

    def on_reprocess(self) -> None:
        """Open the offline re-tag window on the download folder. No login needed."""
        folder = Path(self.folder_var.get())
        if not self.folder_var.get() or not folder.is_dir():
            messagebox.showinfo("Re-process", "Pick an existing download folder first.", parent=self.root)
            return
        def remember(geom: dict) -> None:
            self.cfg["reprocess_geometry"] = geom
            save_json(CONFIG_PATH, self.cfg)
        ReprocessDialog(self.root, folder, self._tag_names(), self.log,
                        saved_geometry=self.cfg.get("reprocess_geometry"), on_close=remember)

    def on_find_duplicates(self) -> None:
        """Open the offline duplicate review on the download folder."""
        folder = Path(self.folder_var.get())
        if not self.folder_var.get() or not folder.is_dir():
            messagebox.showinfo("Find duplicates", "Pick an existing download folder first.", parent=self.root)
            return
        def remember(geom: dict) -> None:
            self.cfg["duplicates_geometry"] = geom
            save_json(CONFIG_PATH, self.cfg)
        DuplicatesDialog(self.root, folder, self.log,
                         saved_geometry=self.cfg.get("duplicates_geometry"), on_close=remember)

    def on_review_recent(self) -> None:
        RecentDownloadsDialog(self.root, self.history[-10:]).run()

    def _offer_archive_retry(self, failures: int) -> None:
        """After a run with archive failures, offer to retry them right away.
        Waits for the run's worker thread to finish first."""
        if self.worker is not None and self.worker.is_alive():
            self.root.after(150, lambda: self._offer_archive_retry(failures))
            return
        noun = "post wasn't" if failures == 1 else "posts weren't"
        if messagebox.askyesno(
            "Archive failures",
            f"Run finished, but {failures} {noun} moved to {ARCHIVED_COLLECTION_NAME} on Instagram.\n\n"
            "Retry archiving now? (You can also do it later with Retry archive failures.)",
            parent=self.root,
        ):
            self.on_retry_archive()

    def on_retry_archive(self) -> None:
        if not self._preflight(require_folder=False):
            return
        self._run_in_thread(self._retry_archive_worker)

    def on_review_skipped(self) -> None:
        if not self._preflight(require_folder=True):
            return
        self._run_in_thread(lambda: self._download_saved_worker("review_skipped"))

    def _run_in_thread(self, fn) -> None:
        self.saved_btn.configure(state="disabled")
        self.fetch_btn.configure(state="disabled")
        self.check_btn.configure(state="disabled")
        self.test_btn.configure(state="disabled")
        self.retry_archive_btn.configure(state="disabled")
        self.review_skipped_btn.configure(state="disabled")
        self.login_btn.configure(state="disabled")
        self._archive_disabled_reason = None

        def wrapper():
            try:
                fn()
            except Exception as e:
                if archive_api.is_block_error(e):
                    self._note_instagram_block(e)
                else:
                    self.log(f"ERROR: {e}")
                    self._progress_reset()
            finally:
                self._ui(self._refresh_button_state)
                self._ui(lambda: self.login_btn.configure(state="normal"))

        self.worker = threading.Thread(target=wrapper, daemon=True)
        self.worker.start()

    # ---------- archived-collection helpers ----------

    def _session(self):
        assert self.loader is not None
        return self.loader.context._session

    def _ensure_archived_collection(self, seed_media_id: int | None) -> str | None:
        """Find or create the 'Archived' collection. Returns collection_id or None."""
        if self.archived_collection_id:
            return self.archived_collection_id
        assert self.logged_in_user is not None
        cid, reason = archive_api.ensure_archived_collection(
            self._session(), self.logged_in_user, ARCHIVED_COLLECTION_NAME, seed_media_id,
        )
        if cid:
            self.archived_collection_id = cid
            self._set_account_cid(self.logged_in_user, cid)
            self.log(f"Resolved '{ARCHIVED_COLLECTION_NAME}' collection (id {cid}).")
            return cid
        self._archive_disabled_reason = reason or "unknown reason"
        self.log(f"(archive disabled for this run: {self._archive_disabled_reason})")
        return None

    def _move_to_archived(self, media_id: int) -> bool:
        if self._archive_disabled_reason is not None:
            return False
        cid = self.archived_collection_id
        if not cid:
            # ensure_archived_collection seeds the new collection with media_id, so if
            # we just created it the post is already filed — no extra call needed.
            cid = self._ensure_archived_collection(seed_media_id=media_id)
            if not cid:
                return False
            return True
        assert self.logged_in_user is not None
        ok, reason = archive_api.move_to_archived(self._session(), self.logged_in_user, media_id, cid)
        if ok:
            return True
        self._archive_disabled_reason = reason or "unknown reason"
        self.log(f"(archive disabled for rest of run: {self._archive_disabled_reason})")
        return False

    def on_relaunch(self) -> None:
        import os
        import sys
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno("Reload", "A download is in progress. Relaunch anyway?"):
                return
        self.log("Relaunching app...")
        try:
            self.root.destroy()
        except Exception:
            pass
        os.execv(sys.executable, [sys.executable, *sys.argv])

    # ---------- carousel picker ----------

    def _fetch_thumbnails(self, nodes, max_dim: int = 1080) -> list:
        """Fetch and downsize each sidecar node's display_url. Returns a list of PIL Images."""
        assert self.loader is not None
        images = []
        for node in nodes:
            raw = self.loader.context.get_raw(node.display_url).content
            img = Image.open(BytesIO(raw))
            img.thumbnail((max_dim, max_dim))
            images.append(img.copy())
        return images

    def _fetch_preview_video(self, post: Post, idx: int) -> Path:
        """Save carousel child `idx`'s video to PREVIEW_DIR and return the path.
        The video URL comes from the post data already loaded, so this is one
        download from Instagram's CDN; a clip already on disk is reused."""
        PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        path = PREVIEW_DIR / f"{post.shortcode}_{idx + 1:02d}.mp4"
        if path.exists() and path.stat().st_size > 0:
            return path
        node = post_media_nodes(post)[idx]
        if not node.is_video or not node.video_url:
            raise RuntimeError("no video URL for this carousel item")
        data = self.loader.context.get_raw(node.video_url).content
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(path)
        return path

    def _remember_picker_geometry(self, dlg: "CarouselPickerDialog") -> None:
        """Store where the picker (and its viewer) were left, so the next one
        opens in the same spot, this run and after a restart."""
        changed = False
        for key, value in (("picker_geometry", dlg.saved_geometry),
                           ("viewer_geometry", dlg.viewer_geometry)):
            if value and self.cfg.get(key) != value:
                self.cfg[key] = value
                changed = True
        if changed:
            save_json(CONFIG_PATH, self.cfg)

    def _tag_names(self) -> list[str]:
        tags = self.cfg.get("tags")
        if isinstance(tags, list):
            return [str(t) for t in tags if str(t).strip()]
        return list(DEFAULT_TAGS)

    def _show_picker(self, post: Post, pil_images: list, is_videos: list[bool]):
        """Worker-side blocking call. Returns (action, selected indices or None,
        {index: [tags]}); action is download / skip / unsave / mark_archived / cancel."""
        result_holder: dict = {}
        done = threading.Event()

        def open_dialog():
            try:
                dlg = CarouselPickerDialog(self.root, post, pil_images, is_videos,
                                           video_fetcher=lambda i: self._fetch_preview_video(post, i),
                                           saved_geometry=self.cfg.get("picker_geometry"),
                                           viewer_geometry=self.cfg.get("viewer_geometry"),
                                           tags=self._tag_names())
                action, selected = dlg.run()
                result_holder["value"] = (action, selected, dlg.tags_result() if action == "download" else {})
                self._remember_picker_geometry(dlg)
            except Exception as e:
                result_holder["value"] = ("skip", None, {})
                self.log(f"  picker error ({e}); skipping post")
            finally:
                done.set()

        self._ui(open_dialog)
        done.wait()
        return result_holder.get("value", ("skip", None, {}))

    # ---------- download workers ----------

    def _record_history(self, shortcode: str, outcome: str, archived: bool, owner: str | None = None,
                        tags: dict[int, list[str]] | None = None) -> None:
        """Append a history entry and persist the full downloaded.json (shortcodes + history).
        `owner` (the creator's username) is stored for downloads so files can be traced back."""
        with self._history_lock:
            self.downloaded.add(shortcode)
            entry = {
                "shortcode": shortcode,
                "downloaded_at": datetime.now().isoformat(timespec="seconds"),
                "outcome": outcome,
                "archived": archived,
                "account": self.logged_in_user,
            }
            if owner is not None:
                entry["owner"] = owner
            if tags:
                # {"<item number, 1-based>": [tags]} for tagged items
                entry["tags"] = {str(i + 1): list(t) for i, t in sorted(tags.items()) if t}
            self.history.append(entry)
            save_json(DOWNLOADED_PATH, {
                "shortcodes": sorted(self.downloaded),
                "history": self.history,
            })

    def _unsave_post(self, post: Post) -> None:
        """Remove the post from Instagram's Saved list and record it as 'unsaved'."""
        assert self.logged_in_user is not None
        ok, reason = archive_api.remove_from_saved(self._session(), self.logged_in_user, post.mediaid)
        if ok:
            self.log(f"  Unsaved {post.shortcode} on Instagram.")
        else:
            self.log(f"  Unsave FAILED for {post.shortcode}: {reason}")
        # Either way, record it locally so we don't re-prompt for the same post next run.
        self._record_history(post.shortcode, "unsaved", False)

    def _mark_archived(self, post: Post) -> None:
        """'Mark Archived' in the picker: the user already has this post, so
        skip the download and only move it to the Archived collection. Same
        archive path (and failure handling) as after a normal download; a
        failure is recorded as archived=False so Retry archive failures can
        pick it up later."""
        self.log(f"Marking {post.shortcode} archived (no download)...")
        if self._archive_disabled_reason is not None:
            self.log(f"  not moved on Instagram: archiving is off for this run "
                     f"({self._archive_disabled_reason}). Use Retry archive failures later.")
        archived = self._try_archive(post)
        if not archived and self._archive_disabled_reason is None:
            self.log("  not moved on Instagram. Use Retry archive failures later.")
        self._record_history(post.shortcode, "marked_archived", archived,
                             owner=self._post_owner(post))

    def _try_archive(self, post: Post) -> bool:
        """Attempt to move post into the Archived collection. Returns True iff it succeeded.
        Swallows exceptions, sets _archive_disabled_reason on first failure."""
        if self._archive_disabled_reason is not None:
            return False
        try:
            if self._move_to_archived(post.mediaid):
                self.log("  archived in Instagram")
                return True
        except Exception as e:
            self._archive_disabled_reason = f"unexpected error: {e}"
            self.log(f"(archive disabled for rest of run: {self._archive_disabled_reason})")
        return False

    def _download_one_subset(self, post: Post, indices: list[int], out_dir: Path,
                             tags: dict[int, list[str]] | None = None) -> None:
        assert self.loader is not None
        total = len(post_media_nodes(post))
        self.log(f"Downloading {post.shortcode} ({post.date_utc.date().isoformat()}) — {len(indices)} of {total} assets...")
        download_selected_assets(self.loader, post, indices, out_dir)
        owner = self._post_owner(post)
        rename_and_cleanup(out_dir / post.shortcode, post.date_utc.date(), out_dir, self.log,
                           owner=owner, tags_for=tags)
        archived = self._try_archive(post)
        self._record_history(post.shortcode, "downloaded", archived, owner=owner, tags=tags)

    def _post_owner(self, post: Post) -> str:
        """The creator's username, or a placeholder if Instagram didn't give one."""
        try:
            name = post.owner_username
        except Exception as e:  # noqa: BLE001 - owner lookup can need a network call
            self.log(f"  (could not read creator of {post.shortcode}: {e})")
            return ""
        return name or ""

    def _handle_post(
        self, post: Post, out_dir: Path,
        prefetcher: "ThumbnailPrefetcher | None" = None,
        bg_downloader: "BackgroundDownloader | None" = None,
    ) -> str:
        """Download a post, going through the carousel picker if it's a multi-asset post.
        Returns one of 'downloaded' | 'skipped' | 'unsaved' | 'marked_archived' | 'cancelled'."""
        # Every post goes through the picker (single photos too, so they can be
        # tagged or marked archived), as long as Pillow is there to show it.
        if PIL_AVAILABLE:
            try:
                if prefetcher is not None:
                    prefetcher.enqueue(post)  # idempotent if already queued
                    self._progress_indeterminate(f"Loading thumbnails for {post.shortcode}...")
                    cached = prefetcher.get_or_fetch(post)
                    if cached is None:
                        raise RuntimeError("prefetcher cancelled")
                    pil_images, is_videos = cached
                else:
                    nodes = post_media_nodes(post)
                    self._progress_indeterminate(f"Loading thumbnails for {post.shortcode}...")
                    pil_images = self._fetch_thumbnails(nodes)
                    is_videos = [n.is_video for n in nodes]
            except Exception as e:
                self.log(f"  could not fetch thumbnails ({e}); downloading all")
                if bg_downloader is not None:
                    bg_downloader.enqueue(lambda p=post: self._download_one(p, out_dir))
                else:
                    self._download_one(post, out_dir)
                return "downloaded"

            action, selected, tags = self._show_picker(post, pil_images, is_videos)
            if action == "cancel":
                return "cancelled"
            if action == "unsave":
                self._unsave_post(post)
                return "unsaved"
            if action == "mark_archived":
                # Through the background worker when there is one, so archive
                # requests stay in order with the downloads queued before it.
                if bg_downloader is not None:
                    bg_downloader.enqueue(lambda p=post: self._mark_archived(p))
                else:
                    self._mark_archived(post)
                return "marked_archived"
            if action == "skip" or not selected:
                self.log(f"Skipped {post.shortcode}.")
                self._record_history(post.shortcode, "skipped", False)
                return "skipped"
            if bg_downloader is not None:
                bg_downloader.enqueue(
                    lambda p=post, s=selected, t=tags: self._download_one_subset(p, s, out_dir, t)
                )
            else:
                self._download_one_subset(post, selected, out_dir, tags)
            return "downloaded"

        # Pillow missing: no picker, download everything
        if bg_downloader is not None:
            bg_downloader.enqueue(lambda p=post: self._download_one(p, out_dir))
        else:
            self._download_one(post, out_dir)
        return "downloaded"

    def _download_one(self, post: Post, out_dir: Path) -> None:
        assert self.loader is not None
        temp_dir = out_dir / post.shortcode
        self.log(f"Downloading {post.shortcode} ({post.date_utc.date().isoformat()})...")
        prev_dirname = self.loader.dirname_pattern
        self.loader.dirname_pattern = str(out_dir / "{target}")
        try:
            self.loader.download_post(post, target=post.shortcode)
        finally:
            self.loader.dirname_pattern = prev_dirname
        owner = self._post_owner(post)
        rename_and_cleanup(temp_dir, post.date_utc.date(), out_dir, self.log, owner=owner)
        archived = self._try_archive(post)
        self._record_history(post.shortcode, "downloaded", archived, owner=owner)

    def _check_counts_worker(self) -> None:
        assert self.loader is not None and self.logged_in_user is not None
        self.log("Checking saved-posts counts...")
        self._progress_indeterminate("Counting saved posts...")
        # Big pages: Recheck only needs shortcodes, so 100 per page means ~5x
        # fewer requests than the feed's default. Don't stop early at the first
        # already-downloaded post: older never-downloaded saves sit behind them.
        total = new = 0
        for media in archive_api.iter_saved_media(
            self._session(), self.logged_in_user, page_size=RECHECK_PAGE_SIZE
        ):
            total += 1
            if media["code"] not in self.downloaded:
                new += 1
            if total % RECHECK_PAGE_SIZE == 0:
                self._progress_indeterminate(f"Counting saved posts... {total} so far ({new} new)")
        self._progress_reset()
        self._ui(lambda: self.count_var.set(f"{new} new of {total} total saved"))
        self.log(f"Check: {new} new of {total} total saved.")

    def _test_archive_worker(self) -> None:
        assert self.loader is not None and self.logged_in_user is not None
        out_dir = Path(self.folder_var.get())
        out_dir.mkdir(parents=True, exist_ok=True)
        self.log("Test: running the full download flow on the first saved post...")
        self._progress_indeterminate("Finding a saved post to test with...")
        post = None
        skipped_already = 0
        for candidate in self._iter_saved_posts():
            if candidate.shortcode in self.downloaded:
                skipped_already += 1
                continue
            post = candidate
            break
        if post is None:
            self._progress_reset()
            self.log(f"No untested saved posts to test with ({skipped_already} already in downloaded.json).")
            return
        if skipped_already:
            self.log(f"Skipped {skipped_already} already-downloaded saved post(s) to find a fresh one.")
        self.log(f"Test target: shortcode={post.shortcode} mediaid={post.mediaid}")
        self._progress_set(0, 1, post.shortcode)
        try:
            outcome = self._handle_post(post, out_dir)
            if outcome == "cancelled":
                self._progress_reset()
                self.log("Test cancelled by user.")
                return
            if outcome == "skipped":
                self._progress_done(0, 1, 1)
                self.log("Test: post skipped via picker — archive step did not run.")
                return
            if outcome == "marked_archived":
                self._progress_done(0, 1, 1)
                self.log("Test: marked archived via picker — nothing downloaded, archive step ran.")
                return
            self._progress_done(1, 0, 1)
            archive_status = (
                "archived in Instagram"
                if self._archive_disabled_reason is None
                else f"archive FAILED: {self._archive_disabled_reason}"
            )
            self.log(
                f"Test complete: files saved to {out_dir}, {archive_status}. "
                f"Verify in Instagram -> Saved -> Collections -> {ARCHIVED_COLLECTION_NAME}."
            )
        except Exception as e:
            if archive_api.is_block_error(e):
                raise
            self._progress_reset()
            self.log(f"Test FAILED: {e}")

    def _retry_archive_worker(self) -> None:
        """Re-attempt archive for every history entry where archived is False
        (excluding 'unsaved' / 'skipped'). Each post gets a fresh _archive_disabled_reason
        so one transient failure doesn't poison the rest."""
        assert self.loader is not None and self.logged_in_user is not None
        targets = [
            (idx, e) for idx, e in enumerate(self.history)
            if not e.get("archived")
            and e.get("outcome") not in ("unsaved", "skipped")
            and e.get("shortcode")
        ]
        if not targets:
            self.log("Retry archive: nothing to do (no failed archive entries in history).")
            return
        self.log(f"Retry archive: {len(targets)} entr{'y' if len(targets) == 1 else 'ies'} to retry.")
        self._progress_set(0, len(targets))
        succeeded = 0
        still_failed = 0
        consecutive_rate_limit = 0
        backoff_secs = [30, 120, 300]  # progressive backoff between attempts
        for n, (idx, entry) in enumerate(targets, start=1):
            shortcode = entry["shortcode"]
            self._progress_set(n - 1, len(targets), shortcode)
            # Fresh attempt per post — don't let one failure disable the rest.
            self._archive_disabled_reason = None
            if n > 1:
                time.sleep(RETRY_ARCHIVE_GAP_SECS)
            try:
                # The media id is derived from the shortcode, so no lookup request
                # is needed (Post.from_shortcode cost one Instagram query per entry).
                media_id = Post.shortcode_to_mediaid(shortcode)
            except Exception as e:
                self.log(f"  {shortcode}: not a valid shortcode ({e}); skipping")
                still_failed += 1
                continue
            try:
                ok = self._move_to_archived(media_id)
            except Exception as e:
                self.log(f"  {shortcode}: archive raised ({e})")
                ok = False
            reason = self._archive_disabled_reason or ""
            if reason and archive_api.is_block_error(reason) and archive_api.RATE_LIMIT_MARKER not in reason:
                # feedback/checkpoint/challenge_required: stop, don't push through.
                still_failed += len(targets) - n + 1
                self._progress_done(succeeded, still_failed, max(len(targets), 1))
                raise archive_api.InstagramBlockedError(f"archive move for {shortcode}: {reason}")
            hit_rate_limit = archive_api.RATE_LIMIT_MARKER in reason
            if hit_rate_limit:
                consecutive_rate_limit += 1
                if consecutive_rate_limit >= 3:
                    self.log(
                        f"  Aborting retry: {consecutive_rate_limit} consecutive rate-limit failures. "
                        f"Wait at least an hour and try again."
                    )
                    still_failed += 1
                    break
                sleep_for = backoff_secs[min(consecutive_rate_limit - 1, len(backoff_secs) - 1)]
                self.log(f"  Rate-limited by Instagram. Backing off {sleep_for}s before next attempt...")
                time.sleep(sleep_for)
            else:
                consecutive_rate_limit = 0
            if ok:
                self.history[idx]["archived"] = True
                self.log(f"  {shortcode}: archived ✓")
                succeeded += 1
            else:
                still_failed += 1
            # Persist after each one so a crash mid-run doesn't lose progress.
            save_json(DOWNLOADED_PATH, {
                "shortcodes": sorted(self.downloaded),
                "history": self.history,
            })
            self._progress_set(n, len(targets), shortcode)
        self._progress_done(succeeded, still_failed, max(len(targets), 1))
        self.log(f"Retry archive done. Newly archived: {succeeded}, still failing: {still_failed}.")

    def _download_saved_worker(self, mode: str) -> None:
        assert self.loader is not None and self.logged_in_user is not None
        out_dir = Path(self.folder_var.get())
        out_dir.mkdir(parents=True, exist_ok=True)

        # For review_skipped: collect shortcodes whose *latest* history outcome
        # is "skipped". Pull them out of the dedupe set so _handle_post treats
        # them as fresh; we'll re-suppress any that get re-skipped at the end.
        skipped_set: set[str] = set()
        if mode == "review_skipped":
            latest: dict[str, str] = {}
            for entry in self.history:
                sc = entry.get("shortcode")
                if sc:
                    latest[sc] = entry.get("outcome", "")
            skipped_set = {sc for sc, oc in latest.items() if oc == "skipped"}
            if not skipped_set:
                self.log("Review skipped: nothing to review (no skipped posts in history).")
                self._progress_done(0, 0, 1)
                return
            self.log(f"Review skipped: {len(skipped_set)} post(s) to review.")
            with self._history_lock:
                self.downloaded -= skipped_set
            history_len_before = len(self.history)
        else:
            history_len_before = len(self.history)

        self.log(f"Fetching saved posts ({mode})...")
        self._progress_indeterminate("Starting...")
        posts_iter = self._iter_saved_posts()

        prefetcher = ThumbnailPrefetcher(self.loader, self.log, max_ahead=3, max_dim=1080) if PIL_AVAILABLE else None
        bg_downloader = BackgroundDownloader(self.log, maxsize=3)
        LOOKAHEAD = 3
        lookahead: deque[Post] = deque()
        state_cv = threading.Condition()
        skipped_already = 0
        exhausted = False
        producer_stop = False
        producer_error: BaseException | None = None

        def _pull_one():
            """Pull the next eligible post (filtered by mode) from the generator.
            Only the producer thread (and the one synchronous pull for post #1) calls this."""
            nonlocal skipped_already
            for post in posts_iter:
                if mode == "only_new" and post.shortcode in self.downloaded:
                    with state_cv:
                        skipped_already += 1
                    continue
                if mode == "review_skipped" and post.shortcode not in skipped_set:
                    with state_cv:
                        skipped_already += 1
                    continue
                return post
            return None

        # Synchronously pull post #1 so we can enqueue it to the prefetcher *first* —
        # its thumbnails should win the race against #2 and #3.
        try:
            first = _pull_one()
        except BaseException:
            bg_downloader.stop_and_drain()
            if prefetcher is not None:
                prefetcher.cancel()
            raise
        if first is None:
            with state_cv:
                final_skipped = skipped_already
            self._progress_done(0, final_skipped, max(final_skipped, 1))
            self.log(f"Done. Nothing to download (already-downloaded {final_skipped}).")
            if prefetcher is not None:
                prefetcher.cancel()
            return
        if prefetcher is not None:
            prefetcher.enqueue(first)
        with state_cv:
            lookahead.append(first)
            state_cv.notify_all()

        def _producer():
            """Keep the lookahead topped up to LOOKAHEAD posts ahead so the main
            worker never blocks on _pull_one() between posts."""
            nonlocal exhausted, producer_error
            while True:
                with state_cv:
                    while not producer_stop and len(lookahead) >= LOOKAHEAD:
                        state_cv.wait()
                    if producer_stop:
                        return
                try:
                    p = _pull_one()
                except Exception as e:
                    # Without this the thread dies silently and the main loop
                    # waits forever for a post that never comes.
                    with state_cv:
                        producer_error = e
                        exhausted = True
                        state_cv.notify_all()
                    return
                if p is None:
                    with state_cv:
                        exhausted = True
                        state_cv.notify_all()
                    return
                if prefetcher is not None:
                    prefetcher.enqueue(p)
                with state_cv:
                    lookahead.append(p)
                    state_cv.notify_all()

        producer_thread = threading.Thread(target=_producer, daemon=True)
        producer_thread.start()

        try:
            count_new = 0
            count_user_skipped = 0
            count_unsaved = 0
            count_marked = 0
            cancelled = False
            i = 0
            try:
                while True:
                    with state_cv:
                        while not lookahead and not exhausted:
                            state_cv.wait()
                        if not lookahead and exhausted:
                            break
                        post = lookahead.popleft()
                        state_cv.notify_all()  # let producer refill
                        pending = len(lookahead)
                        is_exhausted = exhausted
                    i += 1
                    discovered = i + pending + (0 if is_exhausted else 1)
                    suffix = "" if is_exhausted else "+"
                    label = f"{post.shortcode} ({i}/{discovered}{suffix})"
                    self._progress_set(i - 1, discovered, label)
                    try:
                        outcome = self._handle_post(post, out_dir, prefetcher=prefetcher, bg_downloader=bg_downloader)
                    except Exception as e:
                        if archive_api.is_block_error(e):
                            raise  # stop the whole run; the worker wrapper explains and backs off
                        self.log(f"  failed {post.shortcode}: {e}")
                        outcome = "error"
                    if prefetcher is not None:
                        prefetcher.evict(post.shortcode)
                    if outcome == "downloaded":
                        count_new += 1
                    elif outcome == "skipped":
                        count_user_skipped += 1
                    elif outcome == "unsaved":
                        count_unsaved += 1
                    elif outcome == "marked_archived":
                        count_marked += 1
                    elif outcome == "cancelled":
                        self.log("Run cancelled by user.")
                        cancelled = True
                        break
                    with state_cv:
                        pending = len(lookahead)
                        is_exhausted = exhausted
                    discovered = i + pending + (0 if is_exhausted else 1)
                    suffix = "" if is_exhausted else "+"
                    self._progress_set(i, discovered, f"{post.shortcode} ({i}/{discovered}{suffix})")
            finally:
                with state_cv:
                    producer_stop = True
                    state_cv.notify_all()
            if producer_error is not None and not cancelled:
                raise producer_error

            with state_cv:
                final_skipped = skipped_already
            final_total = i if cancelled else (count_new + count_user_skipped + count_unsaved + count_marked)
            tag = " (cancelled)" if cancelled else ""
            if count_new or count_marked:
                self.log(f"All picks queued{tag}. Waiting for background downloads to finish...")
                self._progress_indeterminate("Finishing background downloads...")
            bg_downloader.stop_and_drain()
            # Summarise from what was actually recorded (a queued download that
            # failed in the background isn't counted as downloaded).
            summary, failures = summarize_run(self.history[history_len_before:], final_skipped)
            self._progress_done(count_new, final_skipped + count_user_skipped + count_unsaved + count_marked,
                                max(final_total, 1), text=f"Done{tag}: {summary}")
            self.log(f"Run summary{tag}: {summary}.")
            if failures:
                self.log(f"  {failures} post(s) weren't moved to {ARCHIVED_COLLECTION_NAME} on Instagram. "
                         "Retry archive failures will try them again.")
                if not cancelled:
                    self._ui(lambda n=failures: self._offer_archive_retry(n))

            if mode == "review_skipped":
                # Keep re-skipped posts visible to future review runs: remove them
                # from the dedupe set so the next 'review skipped' picks them up again.
                re_skipped = {
                    e.get("shortcode") for e in self.history[history_len_before:]
                    if e.get("outcome") == "skipped" and e.get("shortcode")
                }
                if re_skipped:
                    with self._history_lock:
                        self.downloaded -= re_skipped
                        save_json(DOWNLOADED_PATH, {
                            "shortcodes": sorted(self.downloaded),
                            "history": self.history,
                        })
                    self.log(f"  {len(re_skipped)} post(s) re-skipped — will appear in future reviews.")
        finally:
            bg_downloader.stop_and_drain()
            if prefetcher is not None:
                prefetcher.cancel()

    def _download_single_worker(self, shortcode: str) -> None:
        assert self.loader is not None
        out_dir = Path(self.folder_var.get())
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            post = Post.from_shortcode(self.loader.context, shortcode)
        except InvalidArgumentException as e:
            self.log(f"Invalid shortcode: {e}")
            return
        self._progress_set(0, 1, shortcode)
        outcome = self._handle_post(post, out_dir)
        self._progress_done(1 if outcome == "downloaded" else 0, 0, 1)
        self.log("Done.")


def set_app_icon(root: tk.Tk) -> None:
    """Give the app its own icon in the title bar, Alt+Tab and the taskbar,
    for the main window and every dialog. Missing files are ignored."""
    if sys.platform == "win32":
        # Without its own AppUserModelID, Windows groups the window under
        # pythonw.exe and shows the Python icon on the taskbar.
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
        except Exception:
            pass
        if ICON_ICO.exists():
            try:
                root.iconbitmap(default=str(ICON_ICO))  # default= covers every Toplevel
                return
            except tk.TclError:
                pass
    if ICON_PNG.exists():
        try:
            root._app_icon = tk.PhotoImage(file=str(ICON_PNG))  # keep a reference
            root.iconphoto(True, root._app_icon)
        except tk.TclError:
            pass


def main() -> None:
    root = tk.Tk()
    set_app_icon(root)
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
