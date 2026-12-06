"""Instagram saved-posts downloader with a Tkinter GUI.

Login (with 2FA), pick a download folder via Explorer, then either download
all saved posts, only new ones since last run, or fetch a single pasted URL.
Files are renamed to YYYY-MM-DD[.ext], with -2, -3, ... suffixes for
carousels and same-day collisions. After each successful download, the post
is moved into the Instagram saved-collection named "Archived".
"""

from __future__ import annotations

import json
import math
import queue
import re
import shutil
import threading
import time
import webbrowser
import tkinter as tk
from collections import deque
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

import sv_ttk
from instaloader import Instaloader, Post, Profile

import archive_api

try:
    from PIL import Image, ImageTk
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False
from instaloader.exceptions import (
    BadCredentialsException,
    ConnectionException,
    InvalidArgumentException,
    TwoFactorAuthRequiredException,
)


SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config.json"
DOWNLOADED_PATH = SCRIPT_DIR / "downloaded.json"
MEDIA_EXTS = {".jpg", ".jpeg", ".png", ".mp4"}
SHORTCODE_RE = re.compile(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)")
ARCHIVED_COLLECTION_NAME = "Archived"

# ---------- themes ----------
# Every colour the main window uses comes from one of these palettes. ttk
# widgets are drawn with the built-in "clam" theme so that every colour
# (including accent buttons, combobox fields and the progress bar) follows
# the palette; sv_ttk's image-based widgets can't be recoloured.
THEMES: dict[str, dict[str, str]] = {
    "dusk": {
        "label": "Dusk",
        "bg": "#17111c", "panel": "#221828", "panel2": "#2e2135", "border": "#3d2c45",
        "field": "#120d16", "ink": "#f5ecf3", "mute": "#b19ca9", "mute2": "#7d6a76",
        "accent": "#e1306c", "accent_hover": "#f04a80", "accent_ink": "#ffffff",
        "accent_bg": "#4f1d36", "link": "#ff8fb4",
        "ok": "#7ddc95", "err": "#ff7a85",
        "ui_font": "Segoe UI", "ui_bold": "Segoe UI Semibold", "mono": "Consolas",
    },
    "paper": {
        "label": "Paper",
        "bg": "#efebe3", "panel": "#fbf9f4", "panel2": "#f1ece2", "border": "#ddd6c8",
        "field": "#f5f1e8", "ink": "#2a2620", "mute": "#776f63", "mute2": "#a59d90",
        "accent": "#c2532d", "accent_hover": "#d6653c", "accent_ink": "#ffffff",
        "accent_bg": "#f4ddd2", "link": "#b4471f",
        "ok": "#3b7f49", "err": "#b8382a",
        "ui_font": "Segoe UI", "ui_bold": "Segoe UI Semibold", "mono": "Consolas",
    },
    "nord": {
        "label": "Nord",
        "bg": "#2b303b", "panel": "#353c4a", "panel2": "#404859", "border": "#4a5368",
        "field": "#2b303b", "ink": "#eceff4", "mute": "#a7b1c2", "mute2": "#7a8496",
        "accent": "#88c0d0", "accent_hover": "#9fd0dd", "accent_ink": "#1f2530",
        "accent_bg": "#3e5a69", "link": "#8fbcbb",
        "ok": "#a3be8c", "err": "#e07a83",
        "ui_font": "Segoe UI", "ui_bold": "Segoe UI Semibold", "mono": "Consolas",
    },
    "phosphor": {
        "label": "Phosphor",
        "bg": "#070a07", "panel": "#0d120d", "panel2": "#152015", "border": "#1f3a22",
        "field": "#050705", "ink": "#c6f6c9", "mute": "#6fb176", "mute2": "#3f6c44",
        "accent": "#3ee07a", "accent_hover": "#6cf09a", "accent_ink": "#03140a",
        "accent_bg": "#123a20", "link": "#3ee07a",
        "ok": "#3ee07a", "err": "#ff6b5e",
        "ui_font": "Consolas", "ui_bold": "Consolas", "mono": "Consolas", "small": 8,
    },
}
DEFAULT_THEME = "dusk"


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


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


def rename_and_cleanup(temp_dir: Path, post_date: date, out_dir: Path, log) -> int:
    if not temp_dir.exists():
        log(f"  (no folder {temp_dir.name} to process)")
        return 0
    media = sorted(
        (p for p in temp_dir.iterdir() if p.suffix.lower() in MEDIA_EXTS),
        key=lambda p: p.name,
    )
    date_str = post_date.strftime("%Y-%m-%d")
    moved = 0
    for media_file in media:
        target = next_available_name(out_dir, date_str, media_file.suffix.lower())
        shutil.move(str(media_file), str(target))
        log(f"  -> {target.name}")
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
    nodes = list(post.get_sidecar_nodes())
    for idx in selected_indices:
        node = nodes[idx]
        url = node.video_url if node.is_video and node.video_url else node.display_url
        filename_stem = str(temp_dir / f"{date_prefix}_{idx + 1:02d}")
        loader.download_pic(filename=filename_stem, url=url, mtime=post.date_utc)
    return temp_dir


class CarouselPickerDialog:
    """Modal dialog letting the user toggle which carousel children to download.
    Returns ('download', [indices]) | ('skip', None) | ('cancel', None) via run()."""

    BORDER_OFF = "#d33"
    BORDER_ON = "#3a3"
    BORDER_THICKNESS = 4

    CELL_PADX = 6
    CELL_PADY = 6
    BADGE_H = 22  # rough height of the number/video label under each thumb

    def __init__(self, parent: tk.Tk, post: Post, pil_images: list, is_videos: list[bool]):
        self.parent = parent
        self.post = post
        self.is_videos = is_videos
        self.selected: set[int] = set()
        self.result: tuple[str, list | None] = ("skip", None)

        # PIL originals kept around so we can re-rasterize on window resize.
        self.originals = pil_images
        self.photos: list = []  # current ImageTk.PhotoImage refs (anti-GC)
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
        self.win.transient(parent)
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
        self.canvas = tk.Canvas(canvas_frame, borderwidth=0, highlightthickness=0)
        scrollbar = ttk.Scrollbar(canvas_frame, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.grid_frame = ttk.Frame(self.canvas)
        self.grid_window = self.canvas.create_window((0, 0), window=self.grid_frame, anchor="nw")

        # Equal-width columns so every cell gets the same horizontal share.
        for c in range(self.cols):
            self.grid_frame.grid_columnconfigure(c, weight=1, uniform="thumbcol")
        for r in range(self.rows):
            self.grid_frame.grid_rowconfigure(r, weight=1, uniform="thumbrow")

        for i, pil_img in enumerate(pil_images):
            cell = tk.Frame(
                self.grid_frame, bd=0,
                highlightthickness=self.BORDER_THICKNESS,
                highlightbackground=self.BORDER_OFF,
                highlightcolor=self.BORDER_OFF,
            )
            cell.grid(row=i // self.cols, column=i % self.cols, padx=self.CELL_PADX, pady=self.CELL_PADY)
            lbl = tk.Label(cell, bd=0, cursor="hand2")
            lbl.pack()
            badge = f"{i + 1}" + ("  ▶ video" if is_videos[i] else "")
            tk.Label(cell, text=badge, font=("Segoe UI", 9)).pack()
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

        # Buttons. Use tk.Button (not ttk) so we can set bg/fg directly —
        # sv_ttk's styled buttons ignore inline colors.
        btn_row = ttk.Frame(self.win)
        btn_row.pack(fill="x", padx=12, pady=(0, 12))
        btn_font = ("Segoe UI", 10, "bold")
        self.download_btn = tk.Button(
            btn_row, text="Download selected (0)", command=self._on_download,
            state="disabled", font=btn_font,
            bg="#444", fg="#aaa", activebackground="#3a3", activeforeground="white",
            disabledforeground="#888", bd=0, padx=14, pady=6, cursor="hand2",
        )
        self.download_btn.pack(side="left")
        tk.Button(
            btn_row, text="Skip post", command=self._on_skip, font=btn_font,
            bg="#555", fg="white", activebackground="#666", activeforeground="white",
            bd=0, padx=14, pady=6, cursor="hand2",
        ).pack(side="left", padx=8)
        tk.Button(
            btn_row, text="Unsave (saved by mistake)", command=self._on_unsave, font=btn_font,
            bg="#a02929", fg="white", activebackground="#c43838", activeforeground="white",
            bd=0, padx=14, pady=6, cursor="hand2",
        ).pack(side="left", padx=8)
        tk.Button(
            btn_row, text="Cancel run", command=self._on_cancel, font=btn_font,
            bg="#555", fg="white", activebackground="#666", activeforeground="white",
            bd=0, padx=14, pady=6, cursor="hand2",
        ).pack(side="left")

        # Apply target geometry centred on parent.
        px = parent.winfo_rootx() + (parent.winfo_width() // 2)
        py = parent.winfo_rooty() + (parent.winfo_height() // 2)
        self.win.geometry(f"{target_w}x{target_h}+{max(0, px - target_w // 2)}+{max(0, py - target_h // 2)}")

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
        cell_chrome_h = 2 * self.CELL_PADY + 2 * self.BORDER_THICKNESS + self.BADGE_H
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
            photo = ImageTk.PhotoImage(disp)
            new_photos.append(photo)
            self.labels[i].configure(image=photo)
        self.photos = new_photos  # drop old refs only after new ones are bound

    def _make_eye_button(self, parent: tk.Widget, idx: int) -> None:
        """Floating circular 'view' button overlaid on the top-right of a thumbnail."""
        size = 26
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
        glyph = c.create_text(size // 2, size // 2 + 1, text="◉",
                              fill="#ffffff", font=("Segoe UI Symbol", 11, "bold"))
        c.place(relx=1.0, rely=0.0, anchor="ne", x=-6, y=6)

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
        c.tag_bind(glyph, "<Button-1>", on_click)

    def _preview(self, idx: int) -> None:
        if self.is_videos[idx]:
            # We can't play the video natively, so jump straight to the right
            # carousel slot on instagram.com. img_index is 1-based.
            webbrowser.open(
                f"https://www.instagram.com/p/{self.post.shortcode}/?img_index={idx + 1}"
            )
            return
        self._show_image_preview(idx)

    def _show_image_preview(self, idx: int) -> None:
        top = tk.Toplevel(self.win)
        top.title(f"Preview {idx + 1}/{len(self.originals)} — {self.post.shortcode}")
        top.transient(self.win)
        top.configure(bg="#000")
        # Without grab_set the picker's existing grab swallows the first click,
        # so closing the preview takes two clicks. Transferring the grab fixes
        # that and also lets us return "break" from MouseWheel so the picker's
        # bind_all wheel handler doesn't scroll the grid behind us.
        top.grab_set()
        top.focus_set()

        sw = top.winfo_screenwidth()
        sh = top.winfo_screenheight()
        max_w, max_h = int(sw * 0.9), int(sh * 0.9)
        pil_original = self.originals[idx]
        resample = getattr(Image, "Resampling", Image).LANCZOS

        btn_row = tk.Frame(top, bg="#000")
        btn_row.pack(side="bottom", fill="x", padx=16, pady=(6, 14))
        btn_font = ("Segoe UI", 11, "bold")

        def on_download():
            if idx not in self.selected:
                self._toggle(idx)
            top.destroy()

        def on_discard():
            if idx in self.selected:
                self._toggle(idx)
            top.destroy()

        tk.Button(
            btn_row, text="✓ Download", command=on_download, font=btn_font,
            bg="#2f8a2f", fg="white", activebackground="#3aa83a", activeforeground="white",
            bd=0, padx=18, pady=10, cursor="hand2",
        ).pack(side="left", expand=True, fill="x", padx=(0, 6))
        tk.Button(
            btn_row, text="✗ Discard", command=on_discard, font=btn_font,
            bg="#a02929", fg="white", activebackground="#c43838", activeforeground="white",
            bd=0, padx=18, pady=10, cursor="hand2",
        ).pack(side="left", expand=True, fill="x", padx=(6, 0))

        tk.Label(
            top, text="Scroll to zoom · drag to pan · click image or Esc to close",
            bg="#000", fg="#888", font=("Segoe UI", 9),
        ).pack(side="bottom", pady=(0, 2))

        # Canvas instead of a static Label so we get zoom + pan.
        canvas = tk.Canvas(top, bg="#000", bd=0, highlightthickness=0)
        canvas.pack(side="top", fill="both", expand=True)

        state = {"zoom": 1.0, "photo": None}

        def fit_base_size() -> tuple[int, int]:
            cw = canvas.winfo_width()
            ch = canvas.winfo_height()
            if cw <= 1 or ch <= 1:
                return 1, 1
            ar = pil_original.width / max(1, pil_original.height)
            if cw / max(1, ch) > ar:
                return max(1, int(ch * ar)), max(1, ch)
            return max(1, cw), max(1, int(cw / ar))

        def render() -> None:
            cw = canvas.winfo_width()
            ch = canvas.winfo_height()
            if cw <= 1 or ch <= 1:
                return
            base_w, base_h = fit_base_size()
            z = state["zoom"]
            new_w = max(1, int(base_w * z))
            new_h = max(1, int(base_h * z))
            img = pil_original.resize((new_w, new_h), resample)
            photo = ImageTk.PhotoImage(img)
            sr_w = max(new_w, cw)
            sr_h = max(new_h, ch)
            canvas.delete("all")
            canvas.create_image(sr_w // 2, sr_h // 2, image=photo, anchor="center")
            canvas.configure(scrollregion=(0, 0, sr_w, sr_h))
            state["photo"] = photo  # anti-GC

        def on_wheel(e):
            old = state["zoom"]
            factor = 1.15 if e.delta > 0 else 1 / 1.15
            new = max(0.5, min(8.0, old * factor))
            if new != old:
                state["zoom"] = new
                render()
            return "break"

        # Click without movement = close. Click + drag = pan (so the user can
        # navigate around a zoomed-in image without the press also closing).
        drag = {"start": None, "moved": False}

        def on_press(e):
            drag["start"] = (e.x, e.y)
            drag["moved"] = False
            canvas.scan_mark(e.x, e.y)

        def on_motion(e):
            if drag["start"] is None:
                return
            sx, sy = drag["start"]
            if abs(e.x - sx) > 3 or abs(e.y - sy) > 3:
                drag["moved"] = True
            canvas.scan_dragto(e.x, e.y, gain=1)

        def on_release(_e):
            if not drag["moved"]:
                top.destroy()
            drag["start"] = None

        canvas.bind("<MouseWheel>", on_wheel)
        canvas.bind("<ButtonPress-1>", on_press)
        canvas.bind("<B1-Motion>", on_motion)
        canvas.bind("<ButtonRelease-1>", on_release)
        canvas.bind("<Configure>", lambda _e: render())

        top.bind("<Escape>", lambda _e: top.destroy())
        top.geometry(f"{max_w}x{max_h}+{(sw - max_w)//2}+{(sh - max_h)//2}")

    def _toggle(self, idx: int) -> None:
        if idx in self.selected:
            self.selected.remove(idx)
            color = self.BORDER_OFF
        else:
            self.selected.add(idx)
            color = self.BORDER_ON
        self.frames[idx].configure(highlightbackground=color, highlightcolor=color)
        n = len(self.selected)
        if n > 0:
            self.download_btn.configure(
                text=f"Download selected ({n})", state="normal",
                bg="#2f8a2f", fg="white", activebackground="#3aa83a",
            )
        else:
            self.download_btn.configure(
                text="Download selected (0)", state="disabled",
                bg="#444", fg="#aaa",
            )

    def _on_download(self) -> None:
        self.result = ("download", sorted(self.selected))
        self.win.destroy()

    def _on_skip(self) -> None:
        self.result = ("skip", None)
        self.win.destroy()

    def _on_unsave(self) -> None:
        if not messagebox.askyesno(
            "Unsave post",
            f"Remove {self.post.shortcode} from your Instagram Saved list?\n\n"
            "Nothing will be downloaded. This is for posts you saved by mistake.",
            parent=self.win, icon="warning", default="no",
        ):
            return
        self.result = ("unsave", None)
        self.win.destroy()

    def _on_cancel(self) -> None:
        self.result = ("cancel", None)
        self.win.destroy()

    def run(self) -> tuple[str, list | None]:
        self.win.wait_window()
        return self.result


class RecentDownloadsDialog:
    """Read-only modal listing recent download-log entries (shortcode, time, archive status)."""

    BADGE_OK = ("✓ archived", "#3a3")
    BADGE_FAIL = ("✗ not archived", "#d33")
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
                nodes = list(post.get_sidecar_nodes())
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


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title("Instagram Downloader")
        root.geometry("760x820")
        root.minsize(680, 640)

        raw_cfg = load_json(CONFIG_PATH, {"download_folder": "", "last_used_account": "", "accounts": {}})
        self.cfg, migrated = migrate_cfg(raw_cfg)
        self._apply_theme(self.cfg.get("theme", DEFAULT_THEME))
        _dl = load_json(DOWNLOADED_PATH, {"shortcodes": [], "history": []})
        self.downloaded = set(_dl.get("shortcodes", []))
        self.history: list[dict] = list(_dl.get("history", []))
        # Protects self.downloaded / self.history when written from the
        # background download thread alongside the picker-worker thread.
        self._history_lock = threading.Lock()

        self.loader: Instaloader | None = None
        self.logged_in_user: str | None = None
        self.worker: threading.Thread | None = None
        self.log_queue: queue.Queue[tuple[str, str]] = queue.Queue()

        self.archived_collection_id: str | None = None
        self._archive_disabled_reason: str | None = None

        # Merge any disk-discovered .session files into cfg so the dropdown sees them.
        disk_discovered = False
        for p in SCRIPT_DIR.glob("*.session"):
            if p.stem and p.stem not in self.cfg.setdefault("accounts", {}):
                self.cfg["accounts"][p.stem] = {"archived_collection_id": ""}
                disk_discovered = True
        if migrated or disk_discovered:
            save_json(CONFIG_PATH, self.cfg)

        self._build_ui()
        self._poll_log_queue()
        if not PIL_AVAILABLE:
            self.log("Pillow not installed — carousel picker disabled, will download all assets. Run: pip install Pillow")

    # ---------- UI ----------

    def _apply_theme(self, name: str) -> None:
        t = THEMES.get(name) or THEMES[DEFAULT_THEME]
        self.theme_name = name if name in THEMES else DEFAULT_THEME
        self._bg = t["bg"]
        self._panel = t["panel"]
        self._panel2 = t["panel2"]
        self._border = t["border"]
        self._field = t["field"]
        self._ink = t["ink"]
        self._mute = t["mute"]
        self._mute2 = t["mute2"]
        self._accent = t["accent"]
        self._accent_hover = t["accent_hover"]
        self._accent_ink = t["accent_ink"]
        self._accent_bg = t["accent_bg"]
        self._link = t["link"]
        self._status_idle = t["mute"]
        self._status_ok = t["ok"]
        self._status_err = t["err"]
        self._log_bg = t["field"]
        self._log_fg = t["ink"]
        self._font = t["ui_font"]
        self._font_bold = t["ui_bold"]
        self._mono = t["mono"]
        self._small = int(t.get("small", 9))

        style = ttk.Style()
        style.theme_use("clam")
        ui_font = (self._font, 10)
        ui_font_bold = (self._font_bold, 10)
        style.configure(
            ".", background=self._panel, foreground=self._ink, font=ui_font,
            bordercolor=self._border, lightcolor=self._panel, darkcolor=self._panel,
            troughcolor=self._field, fieldbackground=self._field,
            selectbackground=self._accent, selectforeground=self._accent_ink,
            insertcolor=self._ink, focuscolor=self._accent,
        )
        style.configure("TLabel", background=self._panel, foreground=self._ink)
        style.configure("Status.TLabel", font=ui_font_bold)

        # Neutral buttons (Remove, Change, dialog buttons).
        style.configure(
            "TButton", background=self._panel2, foreground=self._ink,
            bordercolor=self._border, lightcolor=self._panel2, darkcolor=self._panel2,
            padding=(12, 5), relief="flat", focusthickness=0,
        )
        style.map(
            "TButton",
            background=[("disabled", self._panel), ("pressed", self._border), ("active", self._border)],
            foreground=[("disabled", self._mute2)],
            lightcolor=[("active", self._border)], darkcolor=[("active", self._border)],
        )
        # Accent buttons (Log in, Fetch) and the big primary action.
        for name_, font, pad in (("Accent.TButton", ui_font_bold, (14, 5)),
                                 ("Primary.TButton", (self._font_bold, 12), (20, 10))):
            style.configure(
                name_, background=self._accent, foreground=self._accent_ink, font=font,
                bordercolor=self._accent, lightcolor=self._accent, darkcolor=self._accent,
                padding=pad, relief="flat",
            )
            style.map(
                name_,
                background=[("disabled", self._panel2), ("pressed", self._accent_hover), ("active", self._accent_hover)],
                foreground=[("disabled", self._mute2)],
                bordercolor=[("disabled", self._border)],
                lightcolor=[("disabled", self._panel2), ("active", self._accent_hover)],
                darkcolor=[("disabled", self._panel2), ("active", self._accent_hover)],
            )

        style.configure(
            "TCombobox", fieldbackground=self._field, background=self._panel2,
            foreground=self._ink, arrowcolor=self._mute, bordercolor=self._border,
            lightcolor=self._field, darkcolor=self._field, padding=(6, 4),
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", self._field)],
            bordercolor=[("focus", self._accent)],
            arrowcolor=[("active", self._ink)],
        )
        self.root.option_add("*TCombobox*Listbox.background", self._field)
        self.root.option_add("*TCombobox*Listbox.foreground", self._ink)
        self.root.option_add("*TCombobox*Listbox.selectBackground", self._accent)
        self.root.option_add("*TCombobox*Listbox.selectForeground", self._accent_ink)

        style.configure(
            "TProgressbar", thickness=6, borderwidth=0, background=self._accent, troughcolor=self._field,
            bordercolor=self._field, lightcolor=self._accent, darkcolor=self._accent,
        )
        style.configure(
            "Vertical.TScrollbar", background=self._panel2, troughcolor=self._field,
            bordercolor=self._field, arrowcolor=self._mute, lightcolor=self._panel2,
            darkcolor=self._panel2, gripcount=0,
        )
        style.map("Vertical.TScrollbar", background=[("active", self._border)])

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
                font=(self._font_bold, 9), anchor="w",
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

    def _draw_avatar(self, canvas: tk.Canvas, username: str) -> None:
        """Draw a colored circle with the first letter of the username on a canvas."""
        canvas.delete("all")
        size = int(canvas["width"])
        if not username:
            canvas.create_oval(2, 2, size - 2, size - 2,
                               fill=self._panel2, outline=self._border, width=1)
            canvas.create_text(size // 2, size // 2, text="?",
                               fill=self._mute, font=(self._font_bold, 14))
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
            font=(self._font_bold, int(size * 0.45)),
        )

    def _build_segmented(self, parent: tk.Widget, options: list[tuple[str, str]]) -> tk.Frame:
        """Render `self.mode_var` as a segmented control. `options` is [(value, label), ...]."""
        seg = tk.Frame(
            parent, bg=self._field, padx=3, pady=3,
            highlightthickness=1, highlightbackground=self._border,
        )
        self._mode_buttons: dict[str, tk.Button] = {}

        def repaint() -> None:
            current = self.mode_var.get()
            for value, btn in self._mode_buttons.items():
                if value == current:
                    btn.configure(bg=self._accent_bg, fg=self._ink, activebackground=self._accent_bg)
                else:
                    btn.configure(bg=self._field, fg=self._mute, activebackground=self._panel2)

        def select(value: str) -> None:
            self.mode_var.set(value)
            repaint()

        for value, label in options:
            btn = tk.Button(
                seg, text=label, bd=0, padx=16, pady=5, highlightthickness=0, relief="flat",
                bg=self._field, fg=self._mute,
                activebackground=self._panel2, activeforeground=self._ink,
                font=(self._font, 10), cursor="hand2",
                command=lambda v=value: select(v),
            )
            btn.pack(side="left", padx=1)
            self._mode_buttons[value] = btn
        repaint()
        # Repaint if the var changes from somewhere else.
        self.mode_var.trace_add("write", lambda *_: repaint())
        return seg

    def _toolbar_button(self, parent: tk.Widget, text: str, command) -> tk.Button:
        """Flat, muted button used in the secondary toolbar at the bottom of the saved card."""
        btn = tk.Button(
            parent, text=text, command=command, bd=0,
            bg=self._panel, fg=self._mute,
            activebackground=self._panel2, activeforeground=self._ink,
            disabledforeground=self._mute2,
            font=(self._font, self._small), padx=8, pady=6, cursor="hand2",
            highlightthickness=0, relief="flat",
        )
        def on_enter(_e):
            if btn["state"] != "disabled":
                btn.configure(bg=self._panel2, fg=self._ink)
        def on_leave(_e):
            btn.configure(bg=self._panel, fg=self._mute)
        btn.bind("<Enter>", on_enter)
        btn.bind("<Leave>", on_leave)
        return btn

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
            values=self._known_accounts(), width=22, font=(self._font, 10),
        )
        self.account_combo.pack(side="left")
        self.account_combo.bind("<<ComboboxSelected>>", lambda e: self._on_account_chosen())

        self.status_lbl = tk.Label(
            info_col, textvariable=self.status_var,
            bg=self._panel, fg=self._status_err,
            font=(self._font_bold, 10), anchor="w",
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
            insertbackground=self._ink, font=(self._mono, 10),
            highlightthickness=0,
        )
        path_entry.pack(side="left", fill="x", expand=True)
        ttk.Button(folder_row, text="Change", command=self.on_browse).pack(side="left", padx=(8, 0))

        # ---------- Saved-posts card ----------
        saved_card = self._make_card(body, label="Saved posts")
        saved_card.pack(fill="x", pady=(CARD_GAP, 0))
        saved_body = self._card_body(saved_card)

        # Meta row: count + recheck link, right-aligned next to the label.
        meta_row = tk.Frame(saved_body, bg=self._panel)
        meta_row.pack(fill="x")
        seg = self._build_segmented(meta_row, [("only_new", "Only new"), ("all", "All saved")])
        seg.pack(side="left")
        # check_btn still exists for _refresh_button_state, but presented as a text link.
        meta_right = tk.Frame(meta_row, bg=self._panel)
        meta_right.pack(side="right")
        tk.Label(meta_right, textvariable=self.count_var, bg=self._panel, fg=self._mute,
                 font=(self._font, 10)).pack(side="left", padx=(0, 10))
        self.check_btn = tk.Button(
            meta_right, text="Recheck", command=self.on_check_counts,
            bd=0, bg=self._panel, fg=self._link,
            activebackground=self._panel, activeforeground=self._accent_hover,
            disabledforeground=self._mute2,
            font=(self._font, 10, "underline"), cursor="hand2",
            highlightthickness=0, relief="flat",
        )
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
        self.retry_archive_btn.pack(side="left")
        self.review_skipped_btn = self._toolbar_button(toolbar, "↩  Review skipped", self.on_review_skipped)
        self.review_skipped_btn.pack(side="left")
        self.test_btn = self._toolbar_button(toolbar, "⏵  Test archive", self.on_test_archive)
        self.test_btn.pack(side="left")
        self.review_btn = self._toolbar_button(toolbar, "📜  Recent downloads", self.on_review_recent)
        self.review_btn.pack(side="left")
        # Reload anchored to the right of the toolbar.
        self._toolbar_button(toolbar, "⟳  Reload app", self.on_relaunch).pack(side="right")

        # ---------- Single URL card ----------
        url_card = self._make_card(body, label="Single post URL")
        url_card.pack(fill="x", pady=(CARD_GAP, 0))
        url_body = self._card_body(url_card)
        url_row = tk.Frame(url_body, bg=self._panel)
        url_row.pack(fill="x")
        url_entry = tk.Entry(
            url_row, textvariable=self.url_var,
            bg=self._field, fg=self._ink, bd=0, relief="flat",
            insertbackground=self._ink, font=(self._mono, 10),
            highlightthickness=1, highlightbackground=self._border, highlightcolor=self._accent,
        )
        url_entry.configure()
        url_entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))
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
                 bg=self._panel, fg=self._mute, font=(self._font, 9),
                 width=36, anchor="e").pack(side="left", padx=(12, 0))

        tk.Frame(activity_body, bg=self._border, height=1).pack(fill="x", pady=(10, 0))

        # Collapsible log: clicking the header row hides/shows the ScrolledText.
        # Collapsed state is remembered in config.json across launches.
        self.log_entry_count = 0
        self.log_count_var = tk.StringVar(value="0 entries")
        log_header = tk.Frame(activity_body, bg=self._panel, cursor="hand2")
        log_header.pack(fill="x", pady=(8, 0))
        self.log_chevron = tk.Label(log_header, text="▾", bg=self._panel, fg=self._mute,
                                    font=(self._font, 10), cursor="hand2")
        self.log_chevron.pack(side="left")
        log_title = tk.Label(log_header, text="Log", bg=self._panel, fg=self._ink,
                             font=(self._font_bold, 10), cursor="hand2")
        log_title.pack(side="left", padx=(4, 0))
        log_count = tk.Label(log_header, textvariable=self.log_count_var, bg=self._panel,
                             fg=self._mute2, font=(self._font, 9), cursor="hand2")
        log_count.pack(side="left", padx=(8, 0))
        for w in (log_header, self.log_chevron, log_title, log_count):
            w.bind("<Button-1>", lambda _e: self._toggle_log())

        self.log_widget = scrolledtext.ScrolledText(
            activity_body, height=10, wrap="word", state="disabled",
            font=(self._mono, 10), background=self._log_bg, foreground=self._log_fg,
            insertbackground=self._log_fg, borderwidth=0, relief="flat",
            highlightthickness=0, padx=8, pady=6,
        )
        # Swap ScrolledText's classic tk scrollbar for a themed ttk one.
        self.log_widget.vbar.pack_forget()
        self.log_widget.vbar = ttk.Scrollbar(self.log_widget.frame, orient="vertical",
                                             command=self.log_widget.yview)
        self.log_widget.vbar.pack(side="right", fill="y")
        self.log_widget.configure(yscrollcommand=self.log_widget.vbar.set)
        self.log_widget.frame.configure(bg=self._log_bg)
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

    def _progress_done(self, downloaded: int, skipped: int, total: int) -> None:
        def apply():
            self.progress.stop()
            self.progress.configure(mode="determinate", maximum=max(total, 1))
            self.progress["value"] = total
            self.progress_var.set(f"Done — {downloaded} downloaded, {skipped} skipped")
        self._ui(apply)

    def _progress_reset(self) -> None:
        def apply():
            self.progress.stop()
            self.progress.configure(mode="determinate", maximum=1)
            self.progress["value"] = 0
            self.progress_var.set("Idle")
        self._ui(apply)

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

        password = simpledialog.askstring("Instagram login", f"Password for @{username}:", show="*", parent=self.root)
        if not password:
            return

        try:
            self.loader.login(username, password)
        except TwoFactorAuthRequiredException:
            code = simpledialog.askstring("2FA", "Enter the 6-digit code from your authenticator/SMS:", parent=self.root)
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
        return True

    def on_check_counts(self) -> None:
        if not self._preflight(require_folder=False):
            return
        self._run_in_thread(self._check_counts_worker)

    def on_test_archive(self) -> None:
        if not self._preflight(require_folder=True):
            return
        self._run_in_thread(self._test_archive_worker)

    def on_review_recent(self) -> None:
        RecentDownloadsDialog(self.root, self.history[-10:]).run()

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

    def _show_picker(self, post: Post, pil_images: list, is_videos: list[bool]):
        """Worker-side blocking call. Returns ('download', [indices]) | ('skip', None) | ('cancel', None)."""
        result_holder: dict = {}
        done = threading.Event()

        def open_dialog():
            try:
                dlg = CarouselPickerDialog(self.root, post, pil_images, is_videos)
                result_holder["value"] = dlg.run()
            except Exception as e:
                result_holder["value"] = ("skip", None)
                self.log(f"  picker error ({e}); skipping post")
            finally:
                done.set()

        self._ui(open_dialog)
        done.wait()
        return result_holder.get("value", ("skip", None))

    # ---------- download workers ----------

    def _record_history(self, shortcode: str, outcome: str, archived: bool) -> None:
        """Append a history entry and persist the full downloaded.json (shortcodes + history)."""
        with self._history_lock:
            self.downloaded.add(shortcode)
            self.history.append({
                "shortcode": shortcode,
                "downloaded_at": datetime.now().isoformat(timespec="seconds"),
                "outcome": outcome,
                "archived": archived,
                "account": self.logged_in_user,
            })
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

    def _download_one_subset(self, post: Post, indices: list[int], out_dir: Path) -> None:
        assert self.loader is not None
        self.log(f"Downloading {post.shortcode} ({post.date_utc.date().isoformat()}) — {len(indices)} of {post.mediacount} assets...")
        download_selected_assets(self.loader, post, indices, out_dir)
        rename_and_cleanup(out_dir / post.shortcode, post.date_utc.date(), out_dir, self.log)
        archived = self._try_archive(post)
        self._record_history(post.shortcode, "downloaded", archived)

    def _handle_post(
        self, post: Post, out_dir: Path,
        prefetcher: "ThumbnailPrefetcher | None" = None,
        bg_downloader: "BackgroundDownloader | None" = None,
    ) -> str:
        """Download a post, going through the carousel picker if it's a multi-asset post.
        Returns one of 'downloaded' | 'skipped' | 'unsaved' | 'cancelled'."""
        is_carousel = getattr(post, "typename", "") == "GraphSidecar" and post.mediacount >= 2
        if is_carousel and PIL_AVAILABLE:
            try:
                if prefetcher is not None:
                    prefetcher.enqueue(post)  # idempotent if already queued
                    self._progress_indeterminate(f"Loading thumbnails for {post.shortcode}...")
                    cached = prefetcher.get_or_fetch(post)
                    if cached is None:
                        raise RuntimeError("prefetcher cancelled")
                    pil_images, is_videos = cached
                else:
                    nodes = list(post.get_sidecar_nodes())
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

            action, selected = self._show_picker(post, pil_images, is_videos)
            if action == "cancel":
                return "cancelled"
            if action == "unsave":
                self._unsave_post(post)
                return "unsaved"
            if action == "skip" or not selected:
                self.log(f"Skipped {post.shortcode}.")
                self._record_history(post.shortcode, "skipped", False)
                return "skipped"
            if bg_downloader is not None:
                bg_downloader.enqueue(
                    lambda p=post, s=selected: self._download_one_subset(p, s, out_dir)
                )
            else:
                self._download_one_subset(post, selected, out_dir)
            return "downloaded"

        # Single-asset, or Pillow missing — full download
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
        rename_and_cleanup(temp_dir, post.date_utc.date(), out_dir, self.log)
        archived = self._try_archive(post)
        self._record_history(post.shortcode, "downloaded", archived)

    def _check_counts_worker(self) -> None:
        assert self.loader is not None and self.logged_in_user is not None
        self.log("Checking saved-posts counts...")
        self._progress_indeterminate("Counting saved posts...")
        profile = Profile.from_username(self.loader.context, self.logged_in_user)
        all_posts = list(profile.get_saved_posts())
        total = len(all_posts)
        new = sum(1 for p in all_posts if p.shortcode not in self.downloaded)
        self._progress_reset()
        self._ui(lambda: self.count_var.set(f"{new} new of {total} total saved"))
        self.log(f"Check: {new} new of {total} total saved.")

    def _test_archive_worker(self) -> None:
        assert self.loader is not None and self.logged_in_user is not None
        out_dir = Path(self.folder_var.get())
        out_dir.mkdir(parents=True, exist_ok=True)
        self.log("Test: running the full download flow on the first saved post...")
        self._progress_indeterminate("Finding a saved post to test with...")
        profile = Profile.from_username(self.loader.context, self.logged_in_user)
        post = None
        skipped_already = 0
        for candidate in profile.get_saved_posts():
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
            try:
                post = Post.from_shortcode(self.loader.context, shortcode)
            except Exception as e:
                self.log(f"  {shortcode}: could not load post ({e}); skipping")
                still_failed += 1
                continue
            try:
                ok = self._move_to_archived(post.mediaid)
            except Exception as e:
                self.log(f"  {shortcode}: archive raised ({e})")
                ok = False
            reason = self._archive_disabled_reason or ""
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
        profile = Profile.from_username(self.loader.context, self.logged_in_user)
        posts_iter = profile.get_saved_posts()

        prefetcher = ThumbnailPrefetcher(self.loader, self.log, max_ahead=3, max_dim=1080) if PIL_AVAILABLE else None
        bg_downloader = BackgroundDownloader(self.log, maxsize=3)
        LOOKAHEAD = 3
        lookahead: deque[Post] = deque()
        state_cv = threading.Condition()
        skipped_already = 0
        exhausted = False
        producer_stop = False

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
        first = _pull_one()
        if first is None:
            with state_cv:
                final_skipped = skipped_already
            self._progress_done(0, final_skipped, max(final_skipped, 1))
            self.log(f"Done. Nothing to download (already-downloaded {final_skipped}).")
            if prefetcher is not None:
                prefetcher.cancel()
            return
        if prefetcher is not None and getattr(first, "typename", "") == "GraphSidecar" and first.mediacount >= 2:
            prefetcher.enqueue(first)
        with state_cv:
            lookahead.append(first)
            state_cv.notify_all()

        def _producer():
            """Keep the lookahead topped up to LOOKAHEAD posts ahead so the main
            worker never blocks on _pull_one() between posts."""
            nonlocal exhausted
            while True:
                with state_cv:
                    while not producer_stop and len(lookahead) >= LOOKAHEAD:
                        state_cv.wait()
                    if producer_stop:
                        return
                p = _pull_one()
                if p is None:
                    with state_cv:
                        exhausted = True
                        state_cv.notify_all()
                    return
                if prefetcher is not None and getattr(p, "typename", "") == "GraphSidecar" and p.mediacount >= 2:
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

            with state_cv:
                final_skipped = skipped_already
            final_total = i if cancelled else (count_new + count_user_skipped + count_unsaved)
            tag = " (cancelled)" if cancelled else ""
            if count_new > 0:
                self.log(f"All picks queued{tag}. Waiting for background downloads to finish...")
                self._progress_indeterminate("Finishing background downloads...")
            bg_downloader.stop_and_drain()
            self._progress_done(count_new, final_skipped + count_user_skipped + count_unsaved, max(final_total, 1))
            self.log(
                f"Done{tag}. Downloaded {count_new}, user-skipped {count_user_skipped}, "
                f"unsaved {count_unsaved}, already-downloaded {final_skipped}."
            )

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


def main() -> None:
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
