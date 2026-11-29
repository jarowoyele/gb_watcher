"""Draft safety checks, reply limits and the auto-post gate."""

from datetime import timedelta

import pytest

from gbilewatch.config import model_supports_effort
from gbilewatch.limits import AutoPostGate, LimitGuard
from gbilewatch.models import (
    CAT_CRITICISM,
    CAT_QUESTION,
    CAT_TESTIMONY,
    Draft,
    iso,
    utcnow,
)
from gbilewatch.safety import SafetyChecker

from conftest import make_post


# --------------------------------------------------------------------- safety
def test_clean_two_sentence_reply_passes(config):
    checker = SafetyChecker(config)
    verdict = checker.check(
        "Thank you for sharing that. We are glad the message spoke to you. "
        "- Peace House team"
    )
    assert verdict.ok, verdict.summary


def test_signature_is_not_counted_as_a_sentence(config):
    """Regression: the appended signature used to push valid drafts to 3."""
    checker = SafetyChecker(config)
    verdict = checker.check("One sentence here. And a second one. - Peace House team")
    assert verdict.ok, verdict.summary


def test_three_sentences_rejected(config):
    checker = SafetyChecker(config)
    verdict = checker.check("One. Two. Three. - Peace House team")
    assert not verdict.ok
    assert "too many sentences" in verdict.summary


@pytest.mark.parametrize("text", [
    "God will heal you of that sickness.",
    "This is a guaranteed breakthrough for you.",
    "A miracle is coming your way.",
    "Please sow a seed into the ministry.",
    "Send money to our account number for prayer.",
    "DM me and we will pray.",
])
def test_banned_claims_rejected(config, text):
    verdict = SafetyChecker(config).check(text)
    assert not verdict.ok, "%r should have been refused" % text


def test_unapproved_links_rejected(config):
    verdict = SafetyChecker(config).check("Watch here http://not-ours.example.com")
    assert not verdict.ok
    assert "unapproved link" in verdict.summary


def test_approved_link_allowed(config):
    url = "https://example.org/sermons"
    verdict = SafetyChecker(config).check(
        "You can find it here. %s" % url, allowed_url=url
    )
    assert verdict.ok, verdict.summary


def test_speaking_as_bro_gbile_rejected(config):
    verdict = SafetyChecker(config).check("I, Gbile, am praying for you.")
    assert not verdict.ok


def test_near_duplicate_rejected(config):
    previous = ["Thank you for sharing that, we are glad it blessed you"]
    verdict = SafetyChecker(config).check(
        "Thank you for sharing that, we are glad it blessed you",
        previous_texts=previous,
    )
    assert not verdict.ok
    assert "too similar" in verdict.summary


def test_warn_patterns_pass_but_flag(config):
    verdict = SafetyChecker(config).check(
        "We pray this season of breakthrough encourages you. - Peace House team"
    )
    assert verdict.ok
    assert verdict.warnings


# --------------------------------------------------------------------- limits
def test_daily_cap_enforced(config, db):
    guard = LimitGuard(config, db)
    for i in range(20):
        db.log_action("youtube", "reply_posted", author_id="a%d" % i)
    verdict = guard.can_reply("youtube")
    assert not verdict.allowed and "daily cap" in verdict.reason


def test_spacing_enforced_and_reports_retry_after(config, db):
    guard = LimitGuard(config, db)
    db.log_action("youtube", "reply_posted", author_id="someone")
    verdict = guard.can_reply("youtube")
    assert not verdict.allowed
    assert verdict.retry_after and verdict.retry_after > 0


def test_one_reply_per_author_per_day(config, db):
    guard = LimitGuard(config, db)
    db.log_action("youtube", "reply_posted", author_id="UC_viewer")
    # Clear the spacing block so the author rule is what we are testing.
    db.store.execute(
        "UPDATE actions SET created_at = ?",
        (iso(utcnow() - timedelta(minutes=30)),),
    )
    db.store.commit()
    verdict = guard.can_reply("youtube", author_id="UC_viewer")
    assert not verdict.allowed and "author" in verdict.reason


def test_one_reply_per_post(config, db):
    post = make_post()
    from gbilewatch.matching import content_hash

    post_id = db.insert_post(post, content_hash(post.text))
    db.log_action("youtube", "reply_posted", post_id=post_id, author_id="other")
    db.store.execute(
        "UPDATE actions SET created_at = ?",
        (iso(utcnow() - timedelta(minutes=30)),),
    )
    db.store.commit()
    verdict = LimitGuard(config, db).can_reply("youtube", post_id=post_id)
    assert not verdict.allowed and "already replied" in verdict.reason


def test_hard_error_halts_the_platform(config, db):
    guard = LimitGuard(config, db)
    assert guard.record_error("youtube", "token revoked", status=401)
    halted, reason = db.is_platform_halted("youtube")
    assert halted
    assert not guard.can_reply("youtube").allowed
    # And a human can clear it.
    db.clear_platform_errors("youtube")
    assert not db.is_platform_halted("youtube")[0]


def test_soft_errors_halt_only_at_the_threshold(config, db):
    guard = LimitGuard(config, db)
    assert not guard.record_error("youtube", "timeout")
    assert not guard.record_error("youtube", "timeout")
    assert guard.record_error("youtube", "timeout")  # threshold is 3


# ----------------------------------------------------------------- auto-post
def test_autopost_off_by_default(config, db):
    """The shipped configuration must never auto-post."""
    gate = AutoPostGate(config, db)
    allowed, reason = gate.may_autopost(CAT_TESTIMONY, 0.99)
    assert not allowed
    assert not gate.status()["ready"]


def test_criticism_never_autoposts_even_if_configured(config, db):
    """Hard-coded refusal, independent of settings.yaml."""
    config.settings["autopost"].update({
        "enabled": True,
        "not_before": "2000-01-01",
        "categories": [CAT_TESTIMONY, CAT_CRITICISM, CAT_QUESTION],
        "gate": {"min_reviewed_drafts": 0, "min_approval_rate": 0.0,
                 "max_edit_rate": 1.0, "window_days": 14},
        "min_confidence": 0.5,
    })
    gate = AutoPostGate(config, db)
    for category in (CAT_CRITICISM, CAT_QUESTION):
        allowed, reason = gate.may_autopost(category, 0.99)
        assert not allowed, "%s must require a human" % category
        assert "requires a human" in reason
    # The low-risk one is permitted once everything else is satisfied.
    assert gate.may_autopost(CAT_TESTIMONY, 0.99)[0]


def test_autopost_blocked_before_the_start_date(config, db):
    config.settings["autopost"].update({
        "enabled": True,
        "not_before": "2099-01-01",
        "gate": {"min_reviewed_drafts": 0, "min_approval_rate": 0.0,
                 "max_edit_rate": 1.0, "window_days": 14},
    })
    allowed, reason = AutoPostGate(config, db).may_autopost(CAT_TESTIMONY, 0.99)
    assert not allowed and "not allowed before" in reason


def test_autopost_blocked_without_enough_human_decisions(config, db):
    config.settings["autopost"].update({
        "enabled": True, "not_before": "2000-01-01",
        "gate": {"min_reviewed_drafts": 60, "min_approval_rate": 0.9,
                 "max_edit_rate": 0.25, "window_days": 14},
    })
    allowed, reason = AutoPostGate(config, db).may_autopost(CAT_TESTIMONY, 0.99)
    assert not allowed and "human decisions" in reason


def test_low_confidence_blocks_autopost(config, db):
    config.settings["autopost"].update({
        "enabled": True, "not_before": "2000-01-01", "min_confidence": 0.85,
        "gate": {"min_reviewed_drafts": 0, "min_approval_rate": 0.0,
                 "max_edit_rate": 1.0, "window_days": 14},
    })
    allowed, reason = AutoPostGate(config, db).may_autopost(CAT_TESTIMONY, 0.5)
    assert not allowed and "confidence" in reason


# ------------------------------------------------------------------- effort
def test_effort_capability_detection():
    """Sonnet 4.5 rejects `effort` with a 400; 4.6+ accepts it."""
    assert not model_supports_effort("claude-sonnet-4-5")
    assert not model_supports_effort("claude-haiku-4-5")
    assert model_supports_effort("claude-opus-5")
    assert model_supports_effort("claude-sonnet-4-6")


def test_config_suppresses_effort_for_sonnet_45(config):
    config.llm.provider = "foundry"
    config.llm.deployment = "claude-sonnet-4-5"
    config.settings["classify"]["model"] = "auto"
    assert config.model_for("classify") == "claude-sonnet-4-5"
    assert config.effort_for("classify") is None


def test_config_keeps_effort_for_newer_models(config):
    config.settings["draft"]["model"] = "claude-opus-5"
    assert config.effort_for("draft") == "high"
