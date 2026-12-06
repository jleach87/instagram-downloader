"""Instagram "Saved collections" HTTP layer.

Pure-function module — no Tk imports. Designed to be importlib.reload()-able
from the GUI while iterating on Instagram endpoint shapes.

All calls go to www.instagram.com using browser-style headers and the
.instagram.com-domain csrftoken cookie. The iPhone-API (i.instagram.com)
path turned out to hang/timeout for this account.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Iterator

import requests

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
IG_APP_ID = "936619743392459"
BASE = "https://www.instagram.com"

# Distinct error prefix the GUI can detect to trigger backoff / abort behavior.
RATE_LIMIT_MARKER = "rate-limited or session stale"

# Instagram's "stop what you're doing" answers. instaloader raises
# AbortDownloadException with one of these in the text; our own calls raise
# InstagramBlockedError. Either way the right response is to stop and wait,
# never to retry straight away.
BLOCK_MESSAGES = ("feedback_required", "checkpoint_required", "challenge_required")

SAVED_FEED_URL = f"{BASE}/api/v1/feed/saved/posts/"


class InstagramBlockedError(Exception):
    """Instagram refused a request in a way that means "back off"."""


def is_block_error(err: BaseException | str) -> bool:
    """True if an exception (or its text) is Instagram telling us to back off:
    feedback/checkpoint/challenge_required, HTTP 429, or our login-redirect marker."""
    if isinstance(err, InstagramBlockedError):
        return True
    text = str(err)
    if any(m in text for m in BLOCK_MESSAGES):
        return True
    if "429" in text and "Too Many Requests" in text:
        return True
    return RATE_LIMIT_MARKER in text


def _is_login_redirect(resp) -> bool:
    """Detect Instagram's 'you're not logged in / rate-limited' response.

    The server responds with 302 to /accounts/login/?next=... when a session
    cookie is otherwise valid but the endpoint has been rate-limited or the
    session has lost feature access. This is distinct from real auth errors
    (which return 401/403 with a JSON body)."""
    if resp.status_code not in (301, 302):
        return False
    loc = resp.headers.get("Location") or ""
    return "/accounts/login/" in loc


def _pick_csrftoken(session: requests.Session) -> str:
    # Instagram sets csrftoken on both .instagram.com and www.instagram.com;
    # the CSRF check compares X-CSRFToken against the .instagram.com (domain-wide) cookie.
    all_csrf = [c for c in session.cookies if c.name == "csrftoken"]
    if not all_csrf:
        return ""
    dot_cookie = next((c for c in all_csrf if c.domain == ".instagram.com"), None)
    return (dot_cookie or all_csrf[0]).value or ""


def _browser_headers(session: requests.Session, logged_in_user: str) -> dict[str, str]:
    return {
        "User-Agent": BROWSER_UA,
        "X-CSRFToken": _pick_csrftoken(session),
        "X-Requested-With": "XMLHttpRequest",
        "X-IG-App-ID": IG_APP_ID,
        "Referer": f"{BASE}/{logged_in_user}/saved/all-posts/",
        "Origin": BASE,
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }


def list_collections(session: requests.Session, logged_in_user: str) -> list[dict[str, Any]]:
    """Return list of collection dicts (each typically has collection_id, collection_name)."""
    headers = _browser_headers(session, logged_in_user)
    resp = session.get(
        f'{BASE}/api/v1/collections/list/?collection_types=%5B%22MEDIA%22%5D',
        headers=headers, timeout=20, allow_redirects=False,
    )
    resp.raise_for_status()
    data = resp.json()
    return data.get("items") or data.get("collections") or []


def ensure_archived_collection(
    session: requests.Session,
    logged_in_user: str,
    name: str,
    seed_media_id: int | None,
) -> tuple[str | None, str | None]:
    """Find or create the collection named `name`.

    Returns (collection_id, None) on success, or (None, reason) on failure.
    """
    # Look it up first.
    try:
        items = list_collections(session, logged_in_user)
    except Exception as e:
        return None, f"could not list collections: {e}"

    for item in items:
        item_name = item.get("collection_name") or item.get("name") or ""
        if item_name == name:
            cid = str(item.get("collection_id") or item.get("id") or "")
            if cid:
                return cid, None

    # Not found — create it.
    headers = _browser_headers(session, logged_in_user)
    data: dict[str, str] = {"name": name, "collection_type": "MEDIA"}
    if seed_media_id is not None:
        # Some account states require a seed media to create a collection.
        data["added_media_ids"] = f"[{seed_media_id}]"
    try:
        resp = session.post(
            f"{BASE}/api/v1/collections/create/",
            data=data, headers=headers, timeout=20, allow_redirects=False,
        )
    except Exception as e:
        return None, f"could not create collection: {e}"
    if resp.status_code != 200:
        return None, f"create returned {resp.status_code}: {resp.text[:160]!r}"
    try:
        body = resp.json()
    except Exception as e:
        return None, f"create returned non-JSON: {e}"
    cid = str(body.get("collection_id") or body.get("id") or "")
    if not cid:
        return None, f"create returned no id: {body}"
    return cid, None


def move_to_archived(
    session: requests.Session,
    logged_in_user: str,
    media_id: int,
    collection_id: str,
) -> tuple[bool, str | None]:
    """Add a media item to a saved-collection.

    Uses /api/v1/collections/{cid}/edit/ — that endpoint actually files the
    media. /web/save/{mid}/save/ with collection_ids returns status=ok but
    is silently broken on Instagram's side (does not honor collection_ids)."""
    headers = _browser_headers(session, logged_in_user)
    url = f"{BASE}/api/v1/collections/{collection_id}/edit/"
    body = {"added_media_ids": f"[{media_id}]"}
    try:
        resp = session.post(url, data=body, headers=headers, timeout=20, allow_redirects=False)
    except Exception as e:
        return False, f"collection edit POST failed: {e}"
    if _is_login_redirect(resp):
        return False, f"{RATE_LIMIT_MARKER} (collection edit POST 302 -> login)"
    if resp.status_code != 200:
        return False, f"collection edit returned {resp.status_code}: {resp.text[:200]!r}"
    try:
        body_json = resp.json()
    except Exception as e:
        return False, f"collection edit returned non-JSON: {e}"
    # Successful edit echoes back the collection object (with collection_id);
    # an error response would have status:fail or similar.
    if body_json.get("status") == "fail":
        return False, f"collection edit failed: {body_json.get('message') or body_json}"
    if str(body_json.get("collection_id") or "") != str(collection_id):
        return False, f"collection edit returned unexpected payload: {body_json!r}"
    return True, None


def remove_from_saved(
    session: requests.Session,
    logged_in_user: str,
    media_id: int,
) -> tuple[bool, str | None]:
    """Unsave a post (as if the user had un-bookmarked it in the Instagram UI)."""
    headers = _browser_headers(session, logged_in_user)
    urls = [
        f"{BASE}/web/save/{media_id}/unsave/",
        f"{BASE}/api/v1/web/save/{media_id}/unsave/",
    ]
    last_err = ""
    saw_rate_limit = False
    for url in urls:
        try:
            resp = session.post(url, headers=headers, timeout=20, allow_redirects=False)
            if _is_login_redirect(resp):
                saw_rate_limit = True
                last_err = f"{url}: 302 -> login"
                continue
            try:
                body_json = resp.json()
            except Exception:
                body_json = None
            if resp.status_code == 200 and body_json and body_json.get("status") == "ok":
                return True, None
            last_err = f"{url} -> {resp.status_code} {resp.text[:160]!r}"
        except Exception as e:
            last_err = f"{url}: {e}"
    if saw_rate_limit:
        return False, f"{RATE_LIMIT_MARKER} (unsave POST 302 -> login)"
    return False, f"web unsave failed: {last_err}"


def iter_saved_media(
    session: requests.Session,
    logged_in_user: str,
    page_size: int | None = None,
    min_interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[dict[str, Any]]:
    """Yield the raw media dict of every saved post, newest first.

    Uses the web app's own saved feed (/api/v1/feed/saved/posts/), paging with
    next_max_id. This replaces instaloader's Profile.get_saved_posts(), whose
    legacy graphql/query hash Instagram now answers with 400 feedback_required
    for logged-in sessions (still true in instaloader 4.16.1).

    `page_size` asks for that many posts per page (Instagram's default is
    about 21; it honours up to at least 100). Fewer, larger pages mean fewer
    requests, which is both faster and gentler.

    Page requests start at least `min_interval` seconds apart. The time a
    request itself takes counts toward that, so with slow responses there is
    no extra wait at all, and a full walk never turns into a burst. Raises InstagramBlockedError when Instagram
    says to back off, RuntimeError for any other unexpected answer.
    """
    headers = _browser_headers(session, logged_in_user)
    max_id: str | None = None
    while True:
        params: dict[str, Any] = {"max_id": max_id} if max_id else {}
        if page_size:
            params["count"] = page_size
        started = clock()
        resp = session.get(SAVED_FEED_URL, params=params, headers=headers, timeout=20, allow_redirects=False)
        if _is_login_redirect(resp):
            raise InstagramBlockedError(f"{RATE_LIMIT_MARKER} (saved feed 302 -> login)")
        try:
            body = resp.json()
        except Exception:
            body = None
        message = (body or {}).get("message") if isinstance(body, dict) else None
        if resp.status_code == 429:
            raise InstagramBlockedError(f"saved feed returned 429 Too Many Requests: {message or ''}".rstrip(": "))
        if message in BLOCK_MESSAGES:
            raise InstagramBlockedError(f"saved feed returned {resp.status_code} {message}")
        if resp.status_code != 200 or not isinstance(body, dict) or body.get("status") != "ok":
            snippet = message or (resp.text or "")[:160]
            raise RuntimeError(f"saved feed returned {resp.status_code}: {snippet!r}")
        for item in body.get("items") or []:
            media = item.get("media") if isinstance(item, dict) and "media" in item else item
            if isinstance(media, dict) and media.get("code"):
                yield media
        max_id = body.get("next_max_id")
        if not body.get("more_available") or not max_id:
            return
        wait = min_interval - (clock() - started)
        if wait > 0:
            sleep(wait)


PROFILE_INFO_URL = f"{BASE}/api/v1/users/web_profile_info/"


def fetch_profile_pic(session: requests.Session, logged_in_user: str, username: str | None = None) -> bytes:
    """Return the image bytes of `username`'s profile picture (default: the
    logged-in user). Costs one Instagram API request (web_profile_info, the
    same call the web app makes when you open a profile) plus one CDN image
    download. Raises InstagramBlockedError when Instagram says to back off,
    RuntimeError for any other unexpected answer."""
    username = username or logged_in_user
    headers = _browser_headers(session, logged_in_user)
    headers["Referer"] = f"{BASE}/{username}/"
    resp = session.get(PROFILE_INFO_URL, params={"username": username}, headers=headers,
                       timeout=20, allow_redirects=False)
    if _is_login_redirect(resp):
        raise InstagramBlockedError(f"{RATE_LIMIT_MARKER} (profile info 302 -> login)")
    try:
        body = resp.json()
    except Exception:
        body = None
    message = body.get("message") if isinstance(body, dict) else None
    if resp.status_code == 429:
        raise InstagramBlockedError(f"profile info returned 429 Too Many Requests: {message or ''}".rstrip(": "))
    if message in BLOCK_MESSAGES:
        raise InstagramBlockedError(f"profile info returned {resp.status_code} {message}")
    user = ((body or {}).get("data") or {}).get("user") if isinstance(body, dict) else None
    url = (user or {}).get("profile_pic_url_hd") or (user or {}).get("profile_pic_url")
    if resp.status_code != 200 or not url:
        snippet = message or (resp.text or "")[:160]
        raise RuntimeError(f"profile info returned {resp.status_code}: {snippet!r}")
    img = session.get(url, headers={"User-Agent": BROWSER_UA, "Referer": f"{BASE}/"}, timeout=20)
    if img.status_code != 200 or not img.content:
        raise RuntimeError(f"profile picture download returned {img.status_code}")
    return img.content
