"""archive_api: Instagram saved-collection HTTP layer, with HTTP mocked."""
from __future__ import annotations

import pytest
import requests

import archive_api as api

USER = "someuser"
CID = "17900000000000001"
MID = 3141592653589793


def _session(fake_session, responses=(), cookies=None):
    if cookies is None:
        cookies = [("csrftoken", "dot-token", ".instagram.com")]
    return fake_session(responses=responses, cookies=cookies)


# ---------- helpers ----------

def test_pick_csrftoken_prefers_dot_domain(fake_session):
    s = _session(fake_session, cookies=[
        ("csrftoken", "www-token", "www.instagram.com"),
        ("csrftoken", "dot-token", ".instagram.com"),
    ])
    assert api._pick_csrftoken(s) == "dot-token"


def test_pick_csrftoken_falls_back_to_any(fake_session):
    s = _session(fake_session, cookies=[("csrftoken", "www-token", "www.instagram.com")])
    assert api._pick_csrftoken(s) == "www-token"


def test_pick_csrftoken_missing(fake_session):
    assert api._pick_csrftoken(_session(fake_session, cookies=[])) == ""


def test_browser_headers_shape(fake_session):
    h = api._browser_headers(_session(fake_session), USER)
    assert h["X-CSRFToken"] == "dot-token"
    assert h["X-IG-App-ID"] == api.IG_APP_ID
    assert h["Referer"] == f"https://www.instagram.com/{USER}/saved/all-posts/"
    assert h["Origin"] == "https://www.instagram.com"


def test_is_login_redirect(fake_response):
    login = {"Location": "https://www.instagram.com/accounts/login/?next=/x"}
    assert api._is_login_redirect(fake_response(302, headers=login))
    assert api._is_login_redirect(fake_response(301, headers=login))
    assert not api._is_login_redirect(fake_response(302, headers={"Location": "/elsewhere/"}))
    assert not api._is_login_redirect(fake_response(302))
    assert not api._is_login_redirect(fake_response(200, headers=login))


# ---------- list_collections ----------

def test_list_collections_items_key(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"items": [{"collection_id": "1"}]})])
    assert api.list_collections(s, USER) == [{"collection_id": "1"}]
    call = s.calls[0]
    assert call.method == "GET"
    assert call.url.startswith("https://www.instagram.com/api/v1/collections/list/")
    assert call.allow_redirects is False


def test_list_collections_collections_key(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"collections": [{"id": "2"}]})])
    assert api.list_collections(s, USER) == [{"id": "2"}]


def test_list_collections_empty(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"status": "ok"})])
    assert api.list_collections(s, USER) == []


def test_list_collections_http_error_raises(fake_session, fake_response):
    s = _session(fake_session, [fake_response(500, {"status": "fail"})])
    try:
        api.list_collections(s, USER)
    except requests.HTTPError:
        pass
    else:
        raise AssertionError("expected HTTPError")


# ---------- ensure_archived_collection ----------

def test_ensure_finds_existing(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"items": [
        {"collection_id": "111", "collection_name": "Other"},
        {"collection_id": CID, "collection_name": "Archived"},
    ]})])
    assert api.ensure_archived_collection(s, USER, "Archived", MID) == (CID, None)
    assert len(s.calls) == 1  # no create call


def test_ensure_finds_existing_alt_keys(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"items": [{"id": 42, "name": "Archived"}]})])
    assert api.ensure_archived_collection(s, USER, "Archived", None) == ("42", None)


def test_ensure_creates_with_seed(fake_session, fake_response):
    s = _session(fake_session, [
        fake_response(200, {"items": []}),
        fake_response(200, {"collection_id": CID, "status": "ok"}),
    ])
    assert api.ensure_archived_collection(s, USER, "Archived", MID) == (CID, None)
    create = s.calls[1]
    assert create.method == "POST"
    assert create.url == "https://www.instagram.com/api/v1/collections/create/"
    assert create.data == {"name": "Archived", "collection_type": "MEDIA",
                           "added_media_ids": f"[{MID}]"}


def test_ensure_creates_without_seed(fake_session, fake_response):
    s = _session(fake_session, [
        fake_response(200, {"items": []}),
        fake_response(200, {"collection_id": CID}),
    ])
    api.ensure_archived_collection(s, USER, "Archived", None)
    assert "added_media_ids" not in s.calls[1].data


def test_ensure_list_failure(fake_session):
    s = _session(fake_session, [requests.ConnectionError("boom")])
    cid, reason = api.ensure_archived_collection(s, USER, "Archived", MID)
    assert cid is None and reason.startswith("could not list collections")


def test_ensure_create_exception(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"items": []}), requests.Timeout("slow")])
    cid, reason = api.ensure_archived_collection(s, USER, "Archived", MID)
    assert cid is None and reason.startswith("could not create collection")


def test_ensure_create_non_200(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"items": []}),
                                fake_response(400, text="bad request")])
    cid, reason = api.ensure_archived_collection(s, USER, "Archived", MID)
    assert cid is None and "create returned 400" in reason


def test_ensure_create_non_json(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"items": []}),
                                fake_response(200, text="<html>")])
    cid, reason = api.ensure_archived_collection(s, USER, "Archived", MID)
    assert cid is None and "non-JSON" in reason


def test_ensure_create_no_id(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"items": []}),
                                fake_response(200, {"status": "ok"})])
    cid, reason = api.ensure_archived_collection(s, USER, "Archived", MID)
    assert cid is None and "no id" in reason


# ---------- move_to_archived ----------

def test_move_success(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"collection_id": CID, "status": "ok"})])
    assert api.move_to_archived(s, USER, MID, CID) == (True, None)
    call = s.calls[0]
    assert call.url == f"https://www.instagram.com/api/v1/collections/{CID}/edit/"
    assert call.data == {"added_media_ids": f"[{MID}]"}
    assert call.headers["X-CSRFToken"] == "dot-token"


def test_move_success_int_collection_id(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"collection_id": int(CID)})])
    assert api.move_to_archived(s, USER, MID, CID) == (True, None)


def test_move_login_redirect_is_rate_limit(fake_session, fake_response):
    s = _session(fake_session, [fake_response(
        302, headers={"Location": "https://www.instagram.com/accounts/login/?next=x"})])
    ok, reason = api.move_to_archived(s, USER, MID, CID)
    assert not ok and reason.startswith(api.RATE_LIMIT_MARKER)


def test_move_exception(fake_session):
    s = _session(fake_session, [requests.ConnectionError("down")])
    ok, reason = api.move_to_archived(s, USER, MID, CID)
    assert not ok and "POST failed" in reason


def test_move_non_200(fake_session, fake_response):
    s = _session(fake_session, [fake_response(403, {"message": "nope"})])
    ok, reason = api.move_to_archived(s, USER, MID, CID)
    assert not ok and "returned 403" in reason


def test_move_non_json(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, text="<html>")])
    ok, reason = api.move_to_archived(s, USER, MID, CID)
    assert not ok and "non-JSON" in reason


def test_move_status_fail(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"status": "fail", "message": "invalid media"})])
    ok, reason = api.move_to_archived(s, USER, MID, CID)
    assert not ok and "invalid media" in reason


def test_move_wrong_collection_echo(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"collection_id": "999", "status": "ok"})])
    ok, reason = api.move_to_archived(s, USER, MID, CID)
    assert not ok and "unexpected payload" in reason


# ---------- remove_from_saved ----------

def test_unsave_first_url_ok(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"status": "ok"})])
    assert api.remove_from_saved(s, USER, MID) == (True, None)
    assert s.calls[0].url == f"https://www.instagram.com/web/save/{MID}/unsave/"
    assert len(s.calls) == 1


def test_unsave_falls_back_to_second_url(fake_session, fake_response):
    s = _session(fake_session, [fake_response(404, text="nope"),
                                fake_response(200, {"status": "ok"})])
    assert api.remove_from_saved(s, USER, MID) == (True, None)
    assert s.calls[1].url == f"https://www.instagram.com/api/v1/web/save/{MID}/unsave/"


def test_unsave_both_fail(fake_session, fake_response):
    s = _session(fake_session, [fake_response(500, text="err"),
                                requests.ConnectionError("down")])
    ok, reason = api.remove_from_saved(s, USER, MID)
    assert not ok and reason.startswith("web unsave failed") and "down" in reason


def test_unsave_200_but_not_ok_status(fake_session, fake_response):
    s = _session(fake_session, [fake_response(200, {"status": "fail"}),
                                fake_response(200, text="<html>")])
    ok, reason = api.remove_from_saved(s, USER, MID)
    assert not ok


def test_unsave_rate_limit_reported(fake_session, fake_response):
    redirect = {"Location": "/accounts/login/?next=/"}
    s = _session(fake_session, [fake_response(302, headers=redirect),
                                fake_response(500, text="err")])
    ok, reason = api.remove_from_saved(s, USER, MID)
    assert not ok and reason.startswith(api.RATE_LIMIT_MARKER)


# ---------- block detection ----------

@pytest.mark.parametrize("text", [
    '400 Bad Request - "fail" status, message "feedback_required" when accessing https://www.instagram.com/graphql/query',
    "checkpoint_required",
    "challenge_required",
    "429 Too Many Requests when accessing ...",
    f"{api.RATE_LIMIT_MARKER} (collection edit POST 302 -> login)",
])
def test_is_block_error_true(text):
    assert api.is_block_error(RuntimeError(text))
    assert api.is_block_error(text)


def test_is_block_error_false():
    assert not api.is_block_error(RuntimeError("404 Not Found"))
    assert api.is_block_error(api.InstagramBlockedError("anything"))


# ---------- iter_saved_media ----------

def _media(code, media_type=1):
    return {"code": code, "pk": "1", "media_type": media_type}


def test_iter_saved_media_pages_and_sleeps(fake_session, fake_response):
    s = _session(fake_session, [
        fake_response(200, {"status": "ok", "items": [{"media": _media("A")}, {"media": _media("B")}],
                            "more_available": True, "next_max_id": "NEXT"}),
        fake_response(200, {"status": "ok", "items": [{"media": _media("C")}],
                            "more_available": False, "next_max_id": None}),
    ])
    sleeps = []
    ticks = iter([0.0, 0.5, 3.0])  # first request took 0.5s
    codes = [m["code"] for m in api.iter_saved_media(
        s, USER, min_interval=3.0, sleep=sleeps.append, clock=lambda: next(ticks))]
    assert codes == ["A", "B", "C"]
    assert sleeps == [2.5]  # only the rest of the 3s interval
    assert s.calls[0].url == api.SAVED_FEED_URL
    assert s.calls[0].params == {}
    assert s.calls[1].params == {"max_id": "NEXT"}
    assert s.calls[0].allow_redirects is False
    assert s.calls[0].headers["X-IG-App-ID"] == api.IG_APP_ID


def test_iter_saved_media_feedback_required(fake_session, fake_response):
    s = _session(fake_session, [
        fake_response(400, {"status": "fail", "message": "feedback_required"}),
    ])
    with pytest.raises(api.InstagramBlockedError, match="feedback_required"):
        list(api.iter_saved_media(s, USER, sleep=lambda _: None))


def test_iter_saved_media_429(fake_session, fake_response):
    s = _session(fake_session, [fake_response(429, text="slow down")])
    with pytest.raises(api.InstagramBlockedError):
        list(api.iter_saved_media(s, USER, sleep=lambda _: None))


def test_iter_saved_media_login_redirect(fake_session, fake_response):
    s = _session(fake_session, [
        fake_response(302, headers={"Location": "https://www.instagram.com/accounts/login/?next=/"}),
    ])
    with pytest.raises(api.InstagramBlockedError, match="302"):
        list(api.iter_saved_media(s, USER, sleep=lambda _: None))


def test_iter_saved_media_other_error_is_not_a_block(fake_session, fake_response):
    s = _session(fake_session, [fake_response(500, text="oops")])
    with pytest.raises(RuntimeError) as exc:
        list(api.iter_saved_media(s, USER, sleep=lambda _: None))
    assert not isinstance(exc.value, api.InstagramBlockedError)
    assert not api.is_block_error(exc.value)


def test_iter_saved_media_page_size_and_slow_responses_skip_sleep(fake_session, fake_response):
    s = _session(fake_session, [
        fake_response(200, {"status": "ok", "items": [{"media": _media("A")}],
                            "more_available": True, "next_max_id": "N1"}),
        fake_response(200, {"status": "ok", "items": [{"media": _media("B")}],
                            "more_available": False}),
    ])
    sleeps = []
    ticks = iter([0.0, 4.0, 4.0])  # first request took 4s, longer than the interval
    list(api.iter_saved_media(s, USER, page_size=100, min_interval=3.0,
                              sleep=sleeps.append, clock=lambda: next(ticks)))
    assert sleeps == []
    assert s.calls[0].params == {"count": 100}
    assert s.calls[1].params == {"max_id": "N1", "count": 100}
