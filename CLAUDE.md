# Instagram Downloader — Project Index

> **Quick-orient doc for a new Claude session.** Read this first, then open `workflows.html` for the visual map.

## What this is

A Windows desktop app (Tkinter + `instaloader`) that downloads a user's **Instagram saved posts** to a local folder, then moves each post into an Instagram-side collection called **"Archived"** so it disappears from the default Saved view. Carousel posts open a picker so the user can choose which assets to keep.

Single-user, no server, no DB. State lives in three files next to the script.

## Run it

```
Instagram Downloader.bat        # launcher
python instagram_downloader.py  # equivalent
python diagnose_archive.py <user> <shortcode>  # debug archive API (console only)
pip install -r requirements-dev.txt && python -m pytest   # test suite
```

Dependencies: `instaloader`, `sv_ttk`, `Pillow` (optional but unlocks the carousel picker), `requests`.

## File map

| File | Purpose |
|---|---|
| `instagram_downloader.py` | Tk GUI, worker threads, download orchestration, carousel picker, history. Single file, ~1900 lines. |
| `archive_api.py` | Pure-function HTTP layer for Instagram "Saved collections": `list_collections`, `ensure_archived_collection`, `move_to_archived`, `remove_from_saved`. No Tk imports — `importlib.reload`-friendly. |
| `diagnose_archive.py` | Standalone CLI probe for Instagram archive endpoints. Not wired into the GUI; use when IG changes endpoint shape. |
| `tests/` | pytest suite. No network, no Tk window, never touches the real `config.json`/`downloaded.json` (the `app_module` fixture redirects paths to a temp dir). GUI-module tests skip if tkinter/instaloader/sv_ttk are missing. |
| `workflows.html` | **Visual wireframe of every workflow.** Open in a browser. |
| `config.json` | `username`, `download_folder`, `archived_collection_id`. |
| `downloaded.json` | `shortcodes` (dedupe set) + `history` (list of `{shortcode, downloaded_at, outcome, archived}`). |
| `<username>.session` | instaloader's pickled cookie jar; auto-loaded on next login. |

## Key classes in `instagram_downloader.py`

- **`App`** — the Tk window. UI build + all worker entry points.
- **`CarouselPickerDialog`** — modal grid for picking which children of a sidecar post to download. Auto-sized to maximise per-thumb area; re-rasterises on resize (80ms debounce). Returns one of `("download", [indices]) | ("skip", None) | ("unsave", None) | ("cancel", None)`.
- **`ThumbnailPrefetcher`** — background thread that fetches sidecar thumbnails up to `max_ahead=3` posts in advance so the picker opens instantly. `enqueue` / `get_or_fetch` (blocking) / `evict` / `cancel`.
- **`RecentDownloadsDialog`** — read-only list of the last 10 history entries with archive-status badges.

## Workflows (see `workflows.html` for diagrams)

1. **Login** — `on_login`. Try `<user>.session` first; fall back to password + optional 2FA. Saves session on success.
2. **Download saved** — `_download_saved_worker`. Mode `only_new` (skip shortcodes already in `downloaded.json`) or `all`. Uses a lookahead deque + `ThumbnailPrefetcher`. Per-post pipeline: pick (carousel) → download → rename → archive → record history.
3. **Single URL** — `on_fetch_url` → regex shortcode → `Post.from_shortcode` → `_handle_post` (same per-post pipeline).
4. **Carousel picker** — only triggers for `GraphSidecar` posts with `mediacount >= 2` when Pillow is available.
5. **Archive on Instagram** — `_try_archive` → `_move_to_archived`. Lazily resolves the "Archived" collection ID (`list_collections`, else `ensure_archived_collection` creates it seeded with the current media). **First archive failure disables archiving for the rest of the run** (`_archive_disabled_reason`); local downloads still continue.
6. **Unsave** — "Unsave" button in the picker calls `archive_api.remove_from_saved` and records the post as `outcome=unsaved` so it isn't re-prompted next run.
7. **Test archive** — `_test_archive_worker`. Runs the full pipeline on the first not-yet-downloaded saved post.
8. **Check counts** — `_check_counts_worker`. Iterates all saved posts and reports `N new of T total`.

## File-naming convention

Downloads end up as `YYYY-MM-DD.ext` in the chosen folder. Same-day collisions append `-2`, `-3`, ... Carousel children are renamed in batch by `rename_and_cleanup` after instaloader drops them into a `<shortcode>/` temp dir.

## Threading model

- Tk main loop on the main thread.
- One worker `threading.Thread` per user action (login / download / test / check). UI updates from the worker go through `self._ui(fn)` → `root.after(0, fn)`.
- Log messages cross threads via `self.log_queue` (drained by `_poll_log_queue` every 100ms).
- `ThumbnailPrefetcher` is its own daemon thread, coordinated by a `Condition`.

## Things to know before changing things

- **Instagram endpoints are fragile.** `archive_api.py` documents which host (`www.instagram.com`, not `i.instagram.com`) and which csrftoken cookie (the `.instagram.com`-domain one) actually work. The iPhone API path hangs. If archive starts failing, run `diagnose_archive.py` to probe each endpoint variant.
- **`_archive_disabled_reason` is sticky per run.** It's the signal that "archive is broken right now, don't keep hammering" — preserved on purpose.
- **`sv_ttk` doesn't respect inline colours on `ttk.Button`.** The carousel picker uses raw `tk.Button` for the coloured Download/Skip/Unsave/Cancel buttons.
- **`Pillow` is optional.** Without it, the carousel picker is disabled and the app downloads every asset of every carousel.
- **Single-file GUI on purpose.** Don't fragment `instagram_downloader.py` into a package unless the user asks.

## Visual map

Open `workflows.html` in a browser for boxed flow diagrams of every workflow above, plus a legend and an ASCII mock of the main window.

## Working in `instagram_downloader.py`

The file is ~1900 lines and exceeds the Read token cap in one shot. Don't read it whole. Use `Grep -n <symbol>` (or grep for one of the `# ---------- … ----------` section headers) to locate the line, then `Read` with `offset` + `limit`. The class/method list above is your TOC.
