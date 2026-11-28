"""Stage 2 of the pipeline: drop what we should not act on, before spending
any Claude tokens on it.

Order matters. Cheap, certain checks run first (already seen, too old,
do-not-engage); fuzzy heuristics run last. Every drop is recorded with a
reason so the dashboard can show why a post was passed over.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Pattern

from .config import Config
from .db import Database
from .matching import (
    KeywordMatcher,
    caps_ratio,
    content_hash,
    count_hashtags,
    count_links,
    count_mentions,
    emoji_ratio,
    normalize,
    unique_word_ratio,
)
from .models import Post

# Reasons, as stored in posts.filter_reason.
R_DUPLICATE = "duplicate"
R_DUPLICATE_TEXT = "duplicate_text"
R_TOO_OLD = "too_old"
R_NO_DATE = "no_publish_date"
R_TOO_SHORT = "too_short"
R_EXCLUDED_TERM = "excluded_term"
R_NO_KEYWORD = "no_keyword_match"
R_SPAM = "spam"
R_BOT = "bot_account"
R_MINOR = "possible_minor"
R_DO_NOT_ENGAGE = "do_not_engage"
R_OWN_ACCOUNT = "own_account"
R_ALREADY_REPLIED = "already_replied"
R_OPEN_DRAFT = "draft_already_queued"
R_STOP_REQUEST = "stop_request"


@dataclass
class FilterResult:
    keep: bool
    reason: str = ""
    detail: str = ""
    # Set when the post is an explicit request to stop engaging. The caller
    # adds the author to the do-not-engage list permanently.
    stop_request: bool = False


def _compile(patterns) -> List[Pattern]:
    out = []
    for raw in patterns or []:
        try:
            out.append(re.compile(raw))
        except re.error:
            # A bad regex in config must not take the agent down.
            continue
    return out


class PostFilter:
    def __init__(self, config: Config, db: Database, matcher: KeywordMatcher,
                 own_account_ids: Optional[Dict[str, str]] = None):
        self.config = config
        self.db = db
        self.matcher = matcher
        self.own_account_ids = own_account_ids or {}

        f = config.section("filters", default={}) or {}
        self.min_text_length = int(f.get("min_text_length", 8))
        self.spam_cfg = f.get("spam", {}) or {}
        self.bots_cfg = f.get("bots", {}) or {}
        self.minors_cfg = f.get("minors", {}) or {}

        self.max_age_hours = float(
            config.section("collect", "max_post_age_hours", default=48)
        )
        self.minor_text_patterns = _compile(
            self.minors_cfg.get("self_description_patterns")
        )
        self.minor_name_patterns = _compile(self.minors_cfg.get("name_patterns"))
        self.stop_patterns = _compile(
            config.section("stop_requests", "patterns", default=[])
        )

    # ------------------------------------------------------------------ main
    def check(self, post: Post) -> FilterResult:
        """Run every filter. The first one to reject wins."""
        text = post.text or ""
        norm = normalize(text)

        # --- our own account: never reply to ourselves ---
        own = self.own_account_ids.get(post.platform, "")
        if own and post.author_id and post.author_id == own:
            return FilterResult(False, R_OWN_ACCOUNT)

        # --- explicit request to stop: honour it before anything else ---
        if self._matches_any(self.stop_patterns, text):
            return FilterResult(False, R_STOP_REQUEST, stop_request=True)

        # --- permanent do-not-engage list ---
        if self.db.is_do_not_engage(post.platform, post.author_id):
            return FilterResult(False, R_DO_NOT_ENGAGE)

        # --- already seen this exact post ---
        if self.db.post_exists(post.platform, post.platform_post_id):
            return FilterResult(False, R_DUPLICATE)

        # --- age ---
        if post.published_at is None:
            return FilterResult(False, R_NO_DATE)
        age = post.age_hours
        if age is None or age > self.max_age_hours:
            return FilterResult(
                False, R_TOO_OLD, "age=%.1fh" % (age if age is not None else -1)
            )

        # --- length ---
        if len(norm) < self.min_text_length:
            return FilterResult(False, R_TOO_SHORT, "len=%d" % len(norm))

        # --- hard exclusion terms ---
        excluded, term = self.matcher.excluded(text)
        if excluded:
            return FilterResult(False, R_EXCLUDED_TERM, term)

        # --- keyword relevance (targets bypass this: a human chose them) ---
        if not post.from_target:
            hits = self.matcher.match(text)
            if not hits:
                return FilterResult(False, R_NO_KEYWORD)
            post.matched_keywords = hits
        elif not post.matched_keywords:
            post.matched_keywords = ["(targeted post)"]

        # --- same text already stored under another id ---
        if self.db.content_hash_seen(post.platform, content_hash(text)):
            return FilterResult(False, R_DUPLICATE_TEXT)

        # --- bot-looking author ---
        bot_reason = self._bot_reason(post)
        if bot_reason:
            return FilterResult(False, R_BOT, bot_reason)

        # --- spam-looking text ---
        spam_reason = self._spam_reason(text)
        if spam_reason:
            return FilterResult(False, R_SPAM, spam_reason)

        # --- possible minor (heuristic; see README "Known limits") ---
        if self.minors_cfg.get("enabled", True):
            minor_reason = self._minor_reason(post)
            if minor_reason:
                return FilterResult(False, R_MINOR, minor_reason)

        return FilterResult(True)

    def check_stored(self, post_id: int) -> FilterResult:
        """Re-check the per-post reply limits just before posting.

        Time passes between drafting and posting, so these are verified again
        at dispatch rather than trusted from the earlier pass.
        """
        if self.db.already_replied_to_post(post_id):
            return FilterResult(False, R_ALREADY_REPLIED)
        return FilterResult(True)

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _matches_any(patterns: List[Pattern], text: str) -> bool:
        if not text:
            return False
        return any(p.search(text) for p in patterns)

    def _bot_reason(self, post: Post) -> str:
        name = (post.author_name or "").lower()
        for token in self.bots_cfg.get("name_blocklist") or []:
            if str(token).lower() in name:
                return "name contains %r" % token
        min_followers = self.bots_cfg.get("min_author_followers")
        if (
            min_followers is not None
            and post.author_followers is not None
            and post.author_followers < int(min_followers)
        ):
            return "followers=%d" % post.author_followers
        return ""

    def _spam_reason(self, text: str) -> str:
        cfg = self.spam_cfg
        checks = (
            ("links", count_links(text), cfg.get("max_links")),
            ("hashtags", count_hashtags(text), cfg.get("max_hashtags")),
            ("mentions", count_mentions(text), cfg.get("max_mentions")),
        )
        for label, value, limit in checks:
            if limit is not None and value > int(limit):
                return "%s=%d" % (label, value)

        ratios = (
            ("emoji_ratio", emoji_ratio(text), cfg.get("max_emoji_ratio"), True),
            ("caps_ratio", caps_ratio(text), cfg.get("max_caps_ratio"), True),
            (
                "unique_word_ratio",
                unique_word_ratio(text),
                cfg.get("min_unique_word_ratio"),
                False,
            ),
        )
        for label, value, limit, is_max in ratios:
            if limit is None:
                continue
            limit = float(limit)
            if (is_max and value > limit) or ((not is_max) and value < limit):
                return "%s=%.2f" % (label, value)
        return ""

    def _minor_reason(self, post: Post) -> str:
        if self._matches_any(self.minor_text_patterns, post.text or ""):
            return "self-described age/school in post text"
        if self._matches_any(self.minor_name_patterns, post.author_name or ""):
            return "age marker in display name"
        return ""
