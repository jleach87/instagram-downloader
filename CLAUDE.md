# Instagram Downloader — Project Index

> **Quick-orient doc for a new Claude session.** Read this first, then open `workflows.html` for the visual map.

## What this is

A Windows desktop app (Tkinter + `instaloader`) that downloads a user's **Instagram saved posts** to a local folder, then moves each post into an Instagram-side collection called **"Archived"** so it disappears from the default Saved view. Carousel posts open a picker so the user can choose which assets to keep.

Supports multiple Instagram accounts (one at a time), no server, no DB. State lives in three files next to the script.

## Run it

```
Instagram Downloader.bat        # launcher
python instagram_downloader.py  # equivalent
python diagnose_archive.py <user> <shortcode>  # debug archive API (console only)
pip install -r requirements-dev.txt && python -m pytest   # test suite
```

GitHub Actions (`.github/workflows/tests.yml`) runs the same pytest suite on Python 3.10 for every pull request and every push to `main`.

The code is in a private GitHub repo. `*.session`, `config.json` and `downloaded.json` are gitignored on purpose: never commit them (the session file is a live Instagram login).

Dependencies: `instaloader`, `sv_ttk`, `Pillow` (optional but unlocks the carousel picker), `requests`, `av` (PyAV, optional: inline video playback in the picker; Python 3.10 gets av 17.x, newer av needs 3.11+), `send2trash` (optional: Find duplicates can only recycle with it; there is no hard-delete fallback).

## File map

| File | Purpose |
|---|---|
| `instagram_downloader.py` | Tk GUI, worker threads, download orchestration, carousel picker, history. Single file, ~2000 lines. |
| `archive_api.py` | Pure-function HTTP layer for Instagram "Saved collections": `list_collections`, `ensure_archived_collection`, `move_to_archived`, `remove_from_saved`, plus `iter_saved_media` (the saved-posts listing), `fetch_profile_pic` and `is_block_error` / `InstagramBlockedError`. No Tk imports — `importlib.reload`-friendly. |
| `diagnose_archive.py` | Standalone CLI probe for Instagram archive endpoints. Not wired into the GUI; use when IG changes endpoint shape. |
| `assets/` | App icon: `app-icon.svg` (source), `app.ico` (16–256 px, Windows title bar / taskbar / shortcut) and `app.png` (256 px). `set_app_icon` applies it at startup and sets an AppUserModelID so the taskbar shows it instead of Python's icon. |
| `tests/` | pytest suite. No network, no Tk window, never touches the real `config.json`/`downloaded.json` (the `app_module` fixture redirects paths to a temp dir). GUI-module tests skip if tkinter/instaloader/sv_ttk are missing. |
| `workflows.html` | **Visual wireframe of every workflow.** Open in a browser. |
| `ui_mockup.html` | Before/after mockup of the card-based main window. Fully implemented; kept as the design reference. |
| `config.json` | `download_folder` (global), `last_used_account`, `accounts: {<user>: {archived_collection_id}}`, `log_collapsed`, `tags` (picker tag list, written with the defaults on first launch), `picker_geometry` / `viewer_geometry` / `reprocess_geometry` / `duplicates_geometry` (`{geometry: "WxH+X+Y", zoomed}`: where the carousel picker, its full-size viewer and the Re-process window were last left; full screen is stored as `zoomed`). Old flat single-account configs are migrated on launch by `migrate_cfg`. |
| `downloaded.json` | `shortcodes` (dedupe set) + `history` (list of `{shortcode, downloaded_at, outcome, archived, account}`). Dedupe is across **all** accounts. `outcome` is `downloaded`, `skipped`, `unsaved` or `marked_archived`. |
| `avatars/<username>.jpg` | Cached Instagram profile picture of each account (gitignored). Fetched once after login by `_refresh_avatar` (one `web_profile_info` request), refreshed when over 7 days old, skipped during a back-off. Shown as a circle only for the signed-in account; otherwise the letter avatar. Needs Pillow. |
| `<username>.session` | instaloader's pickled cookie jar, one per account; auto-loaded on next login. Any `*.session` on disk shows up in the account dropdown. |

## Key classes in `instagram_downloader.py`

- **`App`** — the Tk window. UI build + all worker entry points.
- **`CarouselPickerDialog`** — modal grid for picking which items of a post to download (every post, single photos too: `post_media_nodes` turns a single photo/video into a one-item list). Under each item are **tag chips** (`config.json` `tags`, default shirtless / legs / boring / bulge): clicking one toggles that tag and selects the item (removing a tag doesn't deselect); `tags_result()` returns `{index: [tags]}` for selected items, in tag-list order. Auto-sized to maximise per-thumb area; re-rasterises on resize (80ms debounce). Selection is shown iPhone-Photos style: `_with_check` draws a blue check circle (selected) or white ring (unselected, thumb dimmed) into the top-right of each thumbnail; the expand button (four outward arrows) sits top-left and opens **`MediaViewer`**. The **Download** button reads "Download N/total" live. Video items have a **▶ Play** button under the thumbnail: `_fetch_preview_video` downloads the clip once (CDN, from the post data already loaded) into `PREVIEW_DIR` (temp, cleared after 24h), then `InlineVideoPlayer` plays it muted in that thumbnail's spot via PyAV. Without PyAV it opens in the default Windows player instead. Reopens where it was last left (`apply_window_geometry` / `capture_window_geometry`, clamped to the desktop by `clamp_geometry`, all monitors on Windows); first time it centres on the main window. A **Mark Archived** button (bottom right, with a hover tip) is for posts the user already has. Keys (bound on the picker window only, so the viewer keeps its own): **1–9** (0 = 10th) toggle items, **D** download (if anything is selected), **S** skip, **A** Mark Archived, **F11** full screen (Esc leaves it; `enable_fullscreen`). The picker and Re-process windows are deliberately **not** `transient`: on Windows a transient window gets no maximise button. The picker stays modal via `grab_set`. Tag chips everywhere share `CHIP_FONT` / `CHIP_PADX` / `CHIP_PADY`. Returns one of `("download", [indices]) | ("skip", None) | ("unsave", None) | ("mark_archived", None) | ("cancel", None)`.
- **`MediaViewer`** — full-size popup over the picker. A tag bar under the photo mirrors the chips; **Q W E R** toggle tags 1–4. ←/→ (or ↑/↓, PgUp/PgDn) and the on-screen ‹ › arrows step through every item; Space/Enter toggles selection via `picker._toggle`, so grid, viewer and Download label stay in sync; wheel zooms and drag pans photos; videos play inline (P pauses); Esc closes and hands the grab back to the picker.
- **`ThumbnailPrefetcher`** — background thread that fetches sidecar thumbnails up to `max_ahead=3` posts in advance so the picker opens instantly. `enqueue` / `get_or_fetch` (blocking) / `evict` / `cancel`.
- **`BackgroundDownloader`** — single worker thread with a bounded queue (`maxsize=3`) that runs the download + archive for a post while the picker moves on to the next one. A full queue blocks the picker on purpose (back-pressure).
- **`Tooltip`** — themed hover tip (450ms delay). Every main-window button gets one from `App.BUTTON_TIPS` via `_add_tooltips`; add a line there when you add a button.
- **`ReprocessDialog`** — offline tagging of files already in the download folder (the **Re-process** button in the Download folder card; works logged out). `scan_library` reads `<folder>/<creator>/` (loose root files are skipped), parses names with `parse_library_name`, shows untagged files by default (checkbox: all), 8 per page with creators interleaved round-robin. Same chips as the picker; a click renames the file at once via `retag_file` (collision-safe `-N`, never overwrites or deletes). Resizable/maximisable; thumbnails grow to fill the window (`thumb_box_for`, re-laid out 120ms after a resize). Keys: ←/→ page, 1–8 pick a photo (hover also picks), Q W E R tag it, F11 full screen, Esc leaves full screen or closes; clicking a thumbnail opens the file. Nothing is written to `downloaded.json` (file names don't carry the shortcode).
- **`DuplicatesDialog`** — **Find duplicates** button (Download folder card, works logged out). `find_duplicate_groups` runs on a background thread with a progress bar: every media file under the folder (subfolders and loose files), grouped when byte-identical (SHA-1) or near-identical (64-bit `dhash` within `DUP_NEAR_DISTANCE` bits, same aspect ratio within `DUP_ASPECT_TOLERANCE`, and `color_distance` of 4x4 colour thumbnails ≤ `DUP_COLOR_DISTANCE`; dHash alone is greyscale and lumps same-layout photos together). Videos compare by first frame (PyAV) or exact bytes only. One group at a time, side by side, picker check circles = KEEP; the best copy (most pixels, then biggest file) starts kept, any number can be kept, at least one. **Recycle the rest** confirms (count + size) then `recycle_files` → `send2trash`; **Skip group** leaves it alone. Keys: 1–9 toggle, Enter recycle, S skip, ←/→ groups, F11, Esc. **View** opens a file in the default app. Never touches `downloaded.json`.
- **`RecentDownloadsDialog`** — read-only list of the last 10 history entries with archive-status badges.

## Workflows (see `workflows.html` for diagrams)

1. **Login / switch account** — `on_login`. Try `<user>.session` first; fall back to password + optional 2FA. Saves session on success, then `_switch_account` resets run-scoped archive state and loads that account's collection ID. Picking another known account in the dropdown logs into it. **Remove** deletes the session file and the config entry but keeps history.
2. **Download saved** — `_download_saved_worker`. Saved posts are listed by `_iter_saved_posts` → `archive_api.iter_saved_media` (web feed `/api/v1/feed/saved/posts/`, page requests start ≥3s apart; Recheck asks for 100 per page) → `Post.from_iphone_struct`; instaloader's own `Profile.get_saved_posts()` gets `400 feedback_required` since late 2026, don't go back to it. Mode `only_new` (skip shortcodes already in `downloaded.json`) or `all`. Uses a lookahead deque + `ThumbnailPrefetcher`. At the end, `summarize_run` builds one line from the history entries the run added ("12 downloaded, 3 marked archived, 1 archive failure, …"), shown in the progress label and log; if any archive moves failed, `_offer_archive_retry` asks to run Retry archive failures right away. Per-post pipeline: pick (carousel) → download → rename → archive → record history.
3. **Single URL** — `on_fetch_url` → regex shortcode → `Post.from_shortcode` → `_handle_post` (same per-post pipeline).
4. **Picker** — opens for every post (carousel or single) when Pillow is available; without Pillow everything downloads untagged.
5. **Archive on Instagram** — `_try_archive` → `_move_to_archived`. Lazily resolves the "Archived" collection ID (`list_collections`, else `ensure_archived_collection` creates it seeded with the current media). **First archive failure disables archiving for the rest of the run** (`_archive_disabled_reason`); local downloads still continue.
6. **Unsave** — "Unsave" button in the picker calls `archive_api.remove_from_saved` and records the post as `outcome=unsaved` so it isn't re-prompted next run.
7. **Mark Archived** — picker button → `App._mark_archived` (on the `BackgroundDownloader` thread when there is one). No download: runs the normal `_try_archive` and records `outcome=marked_archived` (so Recheck stops counting it as new). A failed move is stored `archived=false`, so **Retry archive failures** picks it up.
8. **Test archive** — `_test_archive_worker`. Runs the full pipeline on the first not-yet-downloaded saved post.
9. **Check counts** — `_check_counts_worker` (the **Recheck** link). Iterates all saved posts (100 per page, shortcodes only) and reports `N new of T total`. It must walk the whole feed: never-downloaded older saves sit behind already-downloaded ones, so stopping at the first known post undercounts; the primary button label then reads "Download N new saved posts".
10. **Retry archive failures** — `_retry_archive_worker`. Re-runs the archive move for history entries with `archived=false` (outcome `downloaded` or `marked_archived`). Media id comes from `Post.shortcode_to_mediaid` (no lookup request); moves are ≥3s apart; backs off on login-redirects, stops on feedback/checkpoint/challenge_required, saves after each one.
11. **Review skipped** — `_download_saved_worker("review_skipped")`. Re-opens the picker for posts whose latest outcome is `skipped`.
12. **Re-process downloads** — `on_reprocess` → `ReprocessDialog`. Offline, no Instagram requests; only renames files.
12b. **Find duplicates** — `on_find_duplicates` → `DuplicatesDialog`. Offline; only ever moves files to the Recycle Bin.
13. **Reload app** — `on_relaunch`. Restarts the process (asks first if a download is running).

## File-naming convention

Downloads end up as `<username>/YYYY-MM-DD - <username>.ext`, or `<username>/YYYY-MM-DD - <tags> - <username>.ext` for items tagged in the picker (several tags join with spaces, e.g. `shirtless legs bulge`; `rename_and_cleanup` maps each temp file's `_NN` suffix back to its item's tags; download history entries carry `tags: {"<item #>": [..]}`) under the chosen folder: one subfolder per creator (the post owner), date = post UTC date (`creator_folder_name` makes the username Windows-safe; no username → `_unknown creator`). Same-day collisions append `-2`, `-3`, ... at the very end (`2026-12-05 - legs - j_runs-2.jpg`; usernames never contain `-`). All names come from `media_stem`. Files saved earlier in Dec 2026 use the older creator-first `<username> - [<tags> - ]YYYY-MM-DD.ext`; `parse_library_name` reads both, and Re-process moves a file to the new format whenever it retags it. History entries for downloads carry `owner`. Files saved before Dec 2026 are flat `YYYY-MM-DD.ext`. Carousel children are renamed in batch by `rename_and_cleanup` after instaloader drops them into a `<shortcode>/` temp dir.

## Main window layout

A slim header strip sits above the cards: app name on the left, a flat **Reload app** utility button on the right. Cards, top to bottom: Account (avatar, dropdown, status, Log in / Remove), Download folder (Change, Re-process, Find duplicates), Saved posts (Only new / All saved toggle, Recheck, primary Download button, secondary toolbar), Single post URL, Progress / Log. Card helpers are `_make_card` / `_card_body`; toolbar buttons come from `_toolbar_button`.

The log is collapsible: click the **Log** header row (`_toggle_log`). Collapsed state persists in `config.json` as `log_collapsed`. Each line is prefixed with an `HH:MM:SS` timestamp captured when `log()` is called, not when the queue drains.

Password and 2FA prompts use `App._ask_text`, a modal card in the app's palette (not `simpledialog`).

## Threading model

- Tk main loop on the main thread.
- One worker `threading.Thread` per user action (login / download / test / check). UI updates from the worker go through `self._ui(fn)` → `root.after(0, fn)`.
- Log messages cross threads via `self.log_queue` as `(timestamp, message)` tuples (drained by `_poll_log_queue` every 100ms).
- Per-post download + archive runs on the `BackgroundDownloader` thread; `self._history_lock` guards `self.downloaded` / `self.history`.
- `ThumbnailPrefetcher` is its own daemon thread, coordinated by a `Condition`.

## Things to know before changing things

- **Instagram endpoints are fragile.** `archive_api.py` documents which host (`www.instagram.com`, not `i.instagram.com`) and which csrftoken cookie (the `.instagram.com`-domain one) actually work. The iPhone API path hangs. If archive starts failing, run `diagnose_archive.py` to probe each endpoint variant.
- **Instagram back-off.** Any `feedback_required` / `checkpoint_required` / `challenge_required` / 429 / login-redirect (`archive_api.is_block_error`) stops the whole run, logs a plain explanation, and stores `accounts.<user>.blocked_until` (now + `BLOCK_COOLDOWN_SECS`, 1h) in `config.json`. `_preflight` asks before sending more requests while that's in the future.
- **`downloaded.json` is the only record of what's been handled.** Nothing checks the download folder, so Jordan can move or delete the files and posts still won't count as new (Recheck, Only new, Retry, Review skipped, Mark Archived all key off its shortcodes). Keep it that way. It's written atomically (`save_json`: temp file + `os.replace`), backed up once a day to `history-backups/downloaded-YYYY-MM-DD.json` (newest 10 kept, gitignored) by `backup_history`, and loaded by `load_history`, which never silently starts empty: unreadable JSON is moved aside as `downloaded.json.corrupt-<time>` and the newest good backup restored; a locked file stops the app instead.
- **`_archive_disabled_reason` is sticky per run.** It's the signal that "archive is broken right now, don't keep hammering" — preserved on purpose.
- **`sv_ttk` doesn't respect inline colours on `ttk.Button`.** Buttons everywhere (including the carousel picker) use sv_ttk styles: `Accent.TButton` for the main action, plain `TButton` otherwise. Don't try to colour them.
- **`Pillow` is optional.** Without it, the carousel picker is disabled and the app downloads every asset of every carousel.
- **Single-file GUI on purpose.** Don't fragment `instagram_downloader.py` into a package unless the user asks.

## Visual map

Open `workflows.html` in a browser for boxed flow diagrams of every workflow above, plus a legend and an ASCII mock of the main window.

## Working in `instagram_downloader.py`

The file is ~2000 lines and exceeds the Read token cap in one shot. Don't read it whole. Use `Grep -n <symbol>` (or grep for one of the `# ---------- … ----------` section headers) to locate the line, then `Read` with `offset` + `limit`. The class/method list above is your TOC.
