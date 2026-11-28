"""The filter stage: what gets dropped before any tokens are spent."""

from datetime import timedelta

from gbilewatch.filters import (
    PostFilter,
    R_BOT,
    R_DO_NOT_ENGAGE,
    R_DUPLICATE,
    R_DUPLICATE_TEXT,
    R_EXCLUDED_TERM,
    R_MINOR,
    R_NO_KEYWORD,
    R_OWN_ACCOUNT,
    R_SPAM,
    R_TOO_OLD,
    R_TOO_SHORT,
)
from gbilewatch.matching import KeywordMatcher, content_hash
from gbilewatch.models import utcnow

from conftest import make_post


def build_filter(config, db):
    return PostFilter(
        config, db, KeywordMatcher(config.keywords),
        own_account_ids={"youtube": "UC_ministry"},
    )


def test_keeps_a_good_post(config, db):
    assert build_filter(config, db).check(make_post()).keep


def test_drops_own_account(config, db):
    post = make_post(author_id="UC_ministry")
    result = build_filter(config, db).check(post)
    assert not result.keep and result.reason == R_OWN_ACCOUNT


def test_drops_posts_older_than_the_age_limit(config, db):
    post = make_post(published_at=utcnow() - timedelta(hours=72))
    result = build_filter(config, db).check(post)
    assert not result.keep and result.reason == R_TOO_OLD


def test_drops_short_text(config, db):
    post = make_post(text="Gbile")
    result = build_filter(config, db).check(post)
    assert not result.keep and result.reason in (R_TOO_SHORT, R_NO_KEYWORD)


def test_drops_irrelevant_text(config, db):
    post = make_post(text="Does anyone know a good mechanic in Lagos please?")
    result = build_filter(config, db).check(post)
    assert not result.keep and result.reason == R_NO_KEYWORD


def test_drops_excluded_terms(config, db):
    post = make_post(text="Gbile Akanni fans, join my betting group for sure odds")
    result = build_filter(config, db).check(post)
    assert not result.keep and result.reason == R_EXCLUDED_TERM


def test_drops_link_spam(config, db):
    post = make_post(
        text="Gbile Akanni sermon http://a.com http://b.com http://c.com http://d.com"
    )
    result = build_filter(config, db).check(post)
    assert not result.keep and result.reason == R_SPAM


def test_drops_bot_names(config, db):
    post = make_post(author_name="Crypto Giveaway Bot")
    result = build_filter(config, db).check(post)
    assert not result.keep and result.reason == R_BOT


def test_drops_self_declared_minors(config, db):
    post = make_post(
        text="I am 15 years old and Bro Gbile Akanni's teaching helps me a lot"
    )
    result = build_filter(config, db).check(post)
    assert not result.keep and result.reason == R_MINOR


def test_drops_duplicate_post_id(config, db):
    post = make_post()
    db.insert_post(post, content_hash(post.text))
    result = build_filter(config, db).check(make_post())
    assert not result.keep and result.reason == R_DUPLICATE


def test_drops_same_text_under_a_different_id(config, db):
    """The same comment pasted under many videos is caught by the text hash."""
    first = make_post(platform_post_id="c1")
    db.insert_post(first, content_hash(first.text))
    again = make_post(platform_post_id="c2")
    result = build_filter(config, db).check(again)
    assert not result.keep and result.reason == R_DUPLICATE_TEXT


def test_drops_do_not_engage_authors(config, db):
    db.add_do_not_engage("youtube", "UC_viewer", "A Viewer", reason="asked to stop")
    result = build_filter(config, db).check(make_post())
    assert not result.keep and result.reason == R_DO_NOT_ENGAGE


def test_flags_stop_requests(config, db):
    post = make_post(text="Please stop replying to my comments about Gbile Akanni")
    result = build_filter(config, db).check(post)
    assert not result.keep and result.stop_request


def test_targeted_posts_bypass_the_keyword_check(config, db):
    """A human chose this post, so relevance is already established."""
    post = make_post(text="What a wonderful word this evening, thank you", from_target=True)
    assert build_filter(config, db).check(post).keep
