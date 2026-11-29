"""End-to-end pipeline tests, with Claude and the platform both stubbed.

These cover the paths that matter most: a good post becomes a draft that waits
for a human; a troll post is ignored; approval leads to exactly one reply; and
a request to stop is honoured permanently.
"""

from datetime import timedelta

from gbilewatch.models import (
    CAT_CRITICISM,
    CAT_HATE,
    CAT_TESTIMONY,
    iso,
    utcnow,
)
from gbilewatch.pipeline import Dispatcher

from conftest import FakeConnector, make_post


def attach(pipeline, posts, **kwargs):
    """Point the pipeline at a stub connector instead of YouTube."""
    connector = FakeConnector(pipeline.config, posts, **kwargs)
    pipeline._connectors["youtube"] = connector
    return connector


def test_good_post_becomes_a_pending_draft(pipeline, db):
    attach(pipeline, [make_post()])
    report = pipeline.run_cycle("youtube")

    assert report.collected == 1
    assert report.classified == 1
    assert report.drafted == 1
    assert report.queued_for_review == 1
    assert report.auto_approved == 0, "nothing may auto-post by default"

    pending = db.pending_drafts()
    assert len(pending) == 1
    assert pending[0]["category"] == CAT_TESTIMONY
    assert db.get_post(pending[0]["post_id"])["state"] == "awaiting_review"


def test_troll_post_is_ignored_and_never_drafted(pipeline, db, fake_claude):
    fake_claude.category = CAT_HATE
    attach(pipeline, [make_post(text="Gbile Akanni is a fraud and a liar")])
    report = pipeline.run_cycle("youtube")

    assert report.classified == 1
    assert report.drafted == 0
    assert db.count_drafts_by_status("pending") == 0
    assert report.ignored.get(CAT_HATE) == 1
    actions = [a["action"] for a in db.recent_actions()]
    assert "ignored" in actions


def test_minor_is_skipped_by_the_classifier_flag(pipeline, db, fake_claude):
    """Belt and braces: the regex filter catches declared ages, and the
    classifier flag catches the rest."""
    fake_claude.looks_like_minor = True
    attach(pipeline, [make_post()])
    report = pipeline.run_cycle("youtube")

    assert report.drafted == 0
    assert report.ignored.get("possible_minor") == 1


def test_unrelated_post_is_ignored(pipeline, db, fake_claude):
    fake_claude.is_about = False
    attach(pipeline, [make_post()])
    report = pipeline.run_cycle("youtube")
    assert report.drafted == 0


def test_stop_request_blocks_the_author_permanently(pipeline, db):
    post = make_post(text="Please stop replying to my comments, Peace House")
    attach(pipeline, [post])
    report = pipeline.run_cycle("youtube")

    assert report.stop_requests == 1
    assert db.is_do_not_engage("youtube", "UC_viewer")

    # A later, perfectly good post from the same person is still not replied to.
    attach(pipeline, [make_post(platform_post_id="c2")])
    second = pipeline.run_cycle("youtube")
    assert second.drafted == 0
    assert second.filtered.get("do_not_engage") == 1


def test_duplicate_post_is_only_processed_once(pipeline, db):
    attach(pipeline, [make_post()])
    pipeline.run_cycle("youtube")
    attach(pipeline, [make_post()])
    second = pipeline.run_cycle("youtube")
    assert second.classified == 0
    assert db.count_drafts_by_status("pending") == 1


def test_unsafe_draft_is_discarded_and_logged(pipeline, db, fake_claude):
    fake_claude.draft_text = "God will heal you completely of this sickness."
    attach(pipeline, [make_post()])
    report = pipeline.run_cycle("youtube")

    assert report.drafted == 0
    assert report.discarded_unsafe == 1
    assert db.count_drafts_by_status("pending") == 0
    actions = [a["action"] for a in db.recent_actions()]
    assert "draft_discarded" in actions


def test_drafter_retries_after_a_safety_failure(pipeline, db, fake_claude):
    """First attempt is unsafe, second is fine - the draft should survive."""
    fake_claude.draft_queue = [
        "A miracle is coming to you.",
        "Thank you for sharing that with us today.",
    ]
    attach(pipeline, [make_post()])
    report = pipeline.run_cycle("youtube")
    assert report.drafted == 1
    assert report.queued_for_review == 1


def test_approval_then_dispatch_posts_exactly_one_reply(pipeline, config, db):
    connector = attach(pipeline, [make_post()])
    pipeline.run_cycle("youtube")

    draft = db.pending_drafts()[0]
    db.review_draft(draft["id"], "approved", "Samuel", final_text=draft["text"])

    # Dry run is on in the fixtures, so nothing should reach the connector.
    dispatcher = Dispatcher(config, db, pipeline)
    line = dispatcher.dispatch_once("youtube")
    assert line and "DRY RUN" in line
    assert connector.replies == []

    logged = [a for a in db.recent_actions() if a["action"] == "reply_posted"]
    assert len(logged) == 1
    assert logged[0]["approver"] == "Samuel"
    assert logged[0]["dry_run"] == 1
    assert db.get_draft(draft["id"])["status"] == "posted"

    # A second pass must not send it again.
    assert dispatcher.dispatch_once("youtube") is None


def test_live_dispatch_actually_calls_the_connector(pipeline, config, db):
    config.dry_run = False
    connector = attach(pipeline, [make_post()])
    pipeline.run_cycle("youtube")

    draft = db.pending_drafts()[0]
    db.review_draft(draft["id"], "approved", "Samuel", final_text="Thank you for sharing.")

    line = Dispatcher(config, db, pipeline).dispatch_once("youtube")
    assert line and "replied on youtube" in line
    assert len(connector.replies) == 1
    assert connector.replies[0][1] == "Thank you for sharing."

    logged = [a for a in db.recent_actions() if a["action"] == "reply_posted"]
    assert logged[0]["dry_run"] == 0
    assert logged[0]["reply_url"]


def test_dispatch_failure_marks_the_draft_failed(pipeline, config, db):
    from gbilewatch.platforms import PlatformError

    config.dry_run = False
    attach(pipeline, [make_post()], fail_reply=PlatformError("comments disabled", status=403))
    pipeline.run_cycle("youtube")

    draft = db.pending_drafts()[0]
    db.review_draft(draft["id"], "approved", "Samuel", final_text=draft["text"])

    line = Dispatcher(config, db, pipeline).dispatch_once("youtube")
    assert line and "FAILED" in line
    assert db.get_draft(draft["id"])["status"] == "failed"
    # A 403 is a hard stop, so the platform is halted for a human to look at.
    assert db.is_platform_halted("youtube")[0]


def test_dispatch_respects_spacing(pipeline, config, db):
    config.dry_run = False
    attach(pipeline, [make_post(platform_post_id="c1", author_id="a1"),
                      make_post(platform_post_id="c2", author_id="a2",
                                text="Bro Gbile Akanni's teaching on prayer helped me greatly")])
    pipeline.run_cycle("youtube")

    for draft in db.pending_drafts():
        db.review_draft(draft["id"], "approved", "Samuel", final_text=draft["text"])

    dispatcher = Dispatcher(config, db, pipeline)
    first = dispatcher.dispatch_once("youtube")
    assert first and "replied" in first
    # The second is held back by the 3-minute rule.
    assert dispatcher.dispatch_once("youtube") is None


def test_halted_platform_is_not_polled(pipeline, db):
    db.record_platform_error("youtube", "token revoked", hard=True)
    attach(pipeline, [make_post()])
    report = pipeline.run_cycle("youtube")
    assert report.collected == 0
    assert report.errors


def test_stale_drafts_expire(pipeline, db):
    attach(pipeline, [make_post()])
    pipeline.run_cycle("youtube")
    draft_id = db.pending_drafts()[0]["id"]

    db.store.execute(
        "UPDATE drafts SET created_at = ? WHERE id = ?",
        (iso(utcnow() - timedelta(hours=72)), draft_id),
    )
    db.store.commit()

    assert db.expire_stale_drafts(36) == 1
    assert db.get_draft(draft_id)["status"] == "expired"


def test_criticism_is_drafted_but_queued_for_a_human(pipeline, db, fake_claude):
    """Your decision: criticism always gets a draft, never auto-posts."""
    fake_claude.category = CAT_CRITICISM
    fake_claude.draft_text = "Thank you for sharing your view on that passage."
    attach(pipeline, [make_post(text="I disagree with Bro Gbile Akanni on tithing")])
    report = pipeline.run_cycle("youtube")

    assert report.drafted == 1
    assert report.queued_for_review == 1
    assert report.auto_approved == 0
    assert db.pending_drafts()[0]["category"] == CAT_CRITICISM


def test_no_link_is_added_when_no_resource_is_ready(pipeline, db, fake_claude):
    """resources.yaml ships with TODO placeholders, so replies must be linkless."""
    fake_claude.resource_fits = True
    fake_claude.resource_id = "youtube_channel"
    attach(pipeline, [make_post()])
    pipeline.run_cycle("youtube")

    draft = db.pending_drafts()[0]
    assert not draft["resource_url"]
    assert "http" not in draft["text"]
