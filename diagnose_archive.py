"""Diagnostic script: tries every plausible 'add media to collection' endpoint
and prints the raw HTTP response so we can see what Instagram actually returns.

Usage:
    pythonw is no use here — we need the console output.
    python diagnose_archive.py <username> <shortcode_of_a_saved_post>

Example:
    python diagnose_archive.py guyforguyz DXRj8FrEewz
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

from instaloader import Instaloader, Post
from instaloader.instaloadercontext import copy_session  # type: ignore

SCRIPT_DIR = Path(__file__).resolve().parent
CFG = json.loads((SCRIPT_DIR / "config.json").read_text())
COLLECTION_ID = CFG.get("archived_collection_id") or ""

def hr(): print("-" * 70)

def show(resp):
    print(f"  status: {resp.status_code}  url: {resp.url}")
    body = resp.text or ""
    print(f"  body[:400]: {body[:400]!r}")
    print(f"  content-type: {resp.headers.get('content-type')}")

def try_post(session, url, data, headers_extra=None, label=""):
    print(f"[{label}] POST {url}")
    print(f"  body: {data}")
    hdrs = {"User-Agent": session.headers.get("User-Agent", "")}
    if headers_extra:
        hdrs.update(headers_extra)
    resp = session.post(url, data=data, headers=hdrs, timeout=20, allow_redirects=False)
    show(resp)
    return resp

def try_get(session, url, headers_extra=None, label=""):
    print(f"[{label}] GET {url}")
    hdrs = {"User-Agent": session.headers.get("User-Agent", "")}
    if headers_extra:
        hdrs.update(headers_extra)
    resp = session.get(url, headers=hdrs, timeout=20, allow_redirects=False)
    show(resp)
    return resp

def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    username, shortcode = sys.argv[1], sys.argv[2]

    L = Instaloader(quiet=True)
    session_file = SCRIPT_DIR / f"{username}.session"
    L.load_session_from_file(username, filename=str(session_file))
    ctx = L.context
    print(f"Logged in as @{username}.  user_id={ctx.user_id}")
    print(f"archived_collection_id from config: {COLLECTION_ID}")
    hr()

    post = Post.from_shortcode(ctx, shortcode)
    media_id = post.mediaid
    print(f"Post {shortcode}: mediaid={media_id}, typename={post.typename}, mediacount={post.mediacount}")
    hr()

    web_session = ctx._session  # logged-in web session, cookies set
    # Pick the .instagram.com-domain csrftoken (Instagram validates against that one).
    all_csrf = [c for c in web_session.cookies if c.name == "csrftoken"]
    dot_cookie = next((c for c in all_csrf if c.domain == ".instagram.com"), None)
    csrftoken = ((dot_cookie or (all_csrf[0] if all_csrf else None)) and (dot_cookie or all_csrf[0]).value) or ""
    print(f"csrftoken cookies: {len(all_csrf)}  domains={[c.domain for c in all_csrf]}  using-len={len(csrftoken)}")
    hr()

    # ---- Web endpoints (www.instagram.com) ----
    base = "https://www.instagram.com"
    browser_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
    web_headers = {
        "User-Agent": browser_ua,
        "X-CSRFToken": csrftoken,
        "X-Requested-With": "XMLHttpRequest",
        "X-IG-App-ID": "936619743392459",   # public web app id
        "Referer": f"{base}/{username}/saved/all-posts/",
        "Origin": base,
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }

    # ---- NEW: probe web list/create endpoints (Improvement 2) ----
    try_get(
        web_session,
        f'{base}/api/v1/collections/list/?collection_types=%5B%22MEDIA%22%5D',
        headers_extra=web_headers,
        label="WEB collections/list",
    )
    hr()

    try_post(
        web_session,
        f"{base}/api/v1/collections/create/",
        data={"name": "ArchivedDiagTest", "collection_type": "MEDIA"},
        headers_extra=web_headers,
        label="WEB collections/create (no seed)",
    )
    hr()

    try_post(
        web_session,
        f"{base}/api/v1/collections/create/",
        data={
            "name": "ArchivedDiagTestSeeded",
            "collection_type": "MEDIA",
            "added_media_ids": f"[{media_id}]",
        },
        headers_extra=web_headers,
        label="WEB collections/create (with seed)",
    )
    hr()

    try_post(
        web_session,
        f"{base}/web/save/{media_id}/save/",
        data={"collection_ids": f'["{COLLECTION_ID}"]'},
        headers_extra=web_headers,
        label="WEB save+collection",
    )
    hr()

    try_post(
        web_session,
        f"{base}/api/v1/web/save/{media_id}/save/",
        data={"collection_ids": f'["{COLLECTION_ID}"]'},
        headers_extra=web_headers,
        label="WEB-API save+collection",
    )
    hr()

    # ---- iPhone-API endpoints (i.instagram.com) ----
    with copy_session(ctx._session, ctx.request_timeout) as ip:
        ip.headers["ig-intended-user-id"] = str(ctx.user_id)
        ip.headers["x-pigeon-rawclienttime"] = f"{time.time():.6f}"
        ip.headers.update(ctx.iphone_headers)
        for h in ("Host", "Origin", "X-Instagram-AJAX", "X-Requested-With", "Referer"):
            ip.headers.pop(h, None)
        ip_base = "https://i.instagram.com"

        try_post(
            ip,
            f"{ip_base}/api/v1/collections/{COLLECTION_ID}/edit/",
            data={"added_media_ids": f"[{media_id}]"},
            label="IPHONE collections/<id>/edit",
        )
        hr()

        try_post(
            ip,
            f"{ip_base}/api/v1/feed/collection/{COLLECTION_ID}/edit/",
            data={"added_media_ids": f"[{media_id}]"},
            label="IPHONE feed/collection/<id>/edit",
        )
        hr()

        try_post(
            ip,
            f"{ip_base}/api/v1/media/{media_id}/save/",
            data={"added_collection_ids": f'["{COLLECTION_ID}"]'},
            label="IPHONE media/<id>/save",
        )
        hr()

        # List collections so we can confirm the id matches Instagram's own view
        print("[IPHONE collections/list/] GET")
        resp = ip.get(f"{ip_base}/api/v1/collections/list/?collection_types=%5B%22MEDIA%22%5D",
                      timeout=20, allow_redirects=False)
        show(resp)
        try:
            j = resp.json()
            for item in (j.get("items") or j.get("collections") or []):
                cid = item.get("collection_id") or item.get("id")
                name = item.get("collection_name") or item.get("name")
                print(f"    - id={cid}  name={name!r}")
        except Exception as e:
            print(f"    (could not parse list: {e})")

if __name__ == "__main__":
    main()
