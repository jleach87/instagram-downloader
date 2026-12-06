"""End-of-run summary line and archive-failure count."""
from __future__ import annotations


def _e(outcome, archived=True):
    return {"shortcode": "X", "outcome": outcome, "archived": archived}


def test_summary_counts_each_outcome(app_module):
    entries = [_e("downloaded")] * 12 + [_e("marked_archived")] * 3 + [_e("skipped", False)] * 2 \
        + [_e("unsaved", False)] + [_e("downloaded", False)]
    text, failures = app_module.summarize_run(entries, already=40)
    assert text == ("13 downloaded, 3 marked archived, 2 skipped, 1 unsaved, "
                    "1 archive failure, 40 already done")
    assert failures == 1


def test_failed_mark_archived_counts_as_failure(app_module):
    text, failures = app_module.summarize_run([_e("marked_archived", False)] * 2)
    assert failures == 2 and text.endswith("2 archive failures")


def test_skips_and_unsaves_are_not_failures(app_module):
    _, failures = app_module.summarize_run([_e("skipped", False), _e("unsaved", False)])
    assert failures == 0


def test_empty_run(app_module):
    assert app_module.summarize_run([]) == ("nothing new", 0)
