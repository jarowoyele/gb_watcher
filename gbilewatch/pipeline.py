"""The agent workflow.

    collect -> filter -> classify -> decide -> draft -> queue for review

and, separately, the dispatcher that sends approved replies.

Drafting and posting are deliberately decoupled. A poll cycle never posts:
it only produces drafts. The dispatcher runs on its own short interval and
sends at most one reply per platform per pass, which is what makes the 3-minute
spacing rule hold without any sleeping inside the pipeline.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .classifier import Classifier
from .claude_client import ClaudeClient, ClaudeError, ClaudeRefusal
from .config import Config
from .db import Database
from .drafter import Drafter
from .filters import PostFilter, R_STOP_REQUEST
from .limits import AutoPostGate, LimitGuard
from .matching import KeywordMatcher, content_hash
from .models import (
    Classification,
    Post,
    iso,
    utcnow,
)
from .platforms import Connector, PlatformError, build_connector
from .safety import SafetyChecker

log = logging.getLogger(__name__)


@dataclass
class CycleReport:
    platform: str
    collected: int = 0
    stored: int = 0
    filtered: Dict[str, int] = field(default_factory=dict)
    classified: int = 0
    ignored: Dict[str, int] = field(default_factory=dict)
    drafted: int = 0
    queued_for_review: int = 0
    auto_approved: int = 0
    discarded_unsafe: int = 0
    stop_requests: int = 0
    errors: List[str] = field(default_factory=list)

    def bump(self, bucket: Dict[str, int], key: str) -> None:
        bucket[key] = bucket.get(key, 0) + 1

    def summary(self) -> str:
        parts = [
            "%s: collected=%d stored=%d classified=%d drafted=%d queued=%d"
            % (self.platform, self.collected, self.stored, self.classified,
               self.drafted, self.queued_for_review)
        ]
        if self.auto_approved:
            parts.append("auto=%d" % self.auto_approved)
        if self.discarded_unsafe:
            parts.append("unsafe=%d" % self.discarded_unsafe)
        if self.stop_requests:
            parts.append("stop_requests=%d" % self.stop_requests)
        if self.filtered:
            top = sorted(self.filtered.items(), key=lambda kv: -kv[1])[:4]
            parts.append("filtered(%s)" % ", ".join("%s=%d" % kv for kv in top))
        if self.ignored:
            parts.append("ignored(%s)" % ", ".join(
                "%s=%d" % kv for kv in sorted(self.ignored.items(), key=lambda kv: -kv[1])
            ))
        if self.errors:
            parts.append("errors=%d" % len(self.errors))
        return " ".join(parts)


class Pipeline:
    def __init__(self, config: Config, db: Database,
                 claude: Optional[ClaudeClient] = None):
        self.config = config
        self.db = db
        self.claude = claude or ClaudeClient(llm=config.llm)
        self.matcher = KeywordMatcher(config.keywords)
        self.safety = SafetyChecker(config)
        self.classifier = Classifier(config, self.claude)
        self.drafter = Drafter(config, self.claude, self.safety)
        self.limits = LimitGuard(config, db)
        self.autopost = AutoPostGate(config, db)
        self._connectors: Dict[str, Connector] = {}

    # ----------------------------------------------------------- connectors
    def connector(self, platform: str) -> Connector:
        if platform not in self._connectors:
            self._connectors[platform] = build_connector(platform, self.config, self.db)
        return self._connectors[platform]

    def _own_account_ids(self) -> Dict[str, str]:
        out = {}
        for platform in self.config.enabled_platforms:
            try:
                out[platform] = self.connector(platform).own_account_id
            except Exception:
                out[platform] = ""
        return out

    # --------------------------------------------------------------- cursor
    def _cursor_key(self, platform: str) -> str:
        return "cursor:%s" % platform

    def _since(self, platform: str) -> Optional[str]:
        from datetime import timedelta

        stored = self.db.get_kv(self._cursor_key(platform))
        overlap = int(self.config.section("collect", "lookback_overlap_minutes", default=10))
        max_age = float(self.config.section("collect", "max_post_age_hours", default=48))

        floor = utcnow() - timedelta(hours=max_age)
        if not stored:
            return iso(floor)
        from .models import parse_iso

        cursor = parse_iso(stored)
        if cursor is None:
            return iso(floor)
        candidate = cursor - timedelta(minutes=overlap)
        # Never look further back than the age limit - posts older than that
        # get dropped anyway, so fetching them only burns quota.
        return iso(max(candidate, floor))

    def _advance_cursor(self, platform: str) -> None:
        self.db.set_kv(self._cursor_key(platform), iso(utcnow()))

    # ------------------------------------------------------------ main cycle
    def run_cycle(self, platform: str) -> CycleReport:
        """One full poll for one platform: collect through to queued drafts."""
        report = CycleReport(platform=platform)

        halted, reason = self.db.is_platform_halted(platform)
        if halted:
            report.errors.append("halted: %s" % reason)
            log.warning("%s is halted (%s) - skipping cycle", platform, reason)
            return report

        try:
            connector = self.connector(platform)
        except Exception as exc:
            report.errors.append(str(exc))
            self.limits.record_error(platform, str(exc), hard=True)
            return report

        # ---- 1. collect ----
        try:
            posts = connector.collect(self._since(platform))
            self.limits.record_success(platform)
        except PlatformError as exc:
            report.errors.append(str(exc))
            self.limits.record_error(platform, str(exc), status=exc.status, hard=exc.hard)
            return report
        except Exception as exc:
            report.errors.append("unexpected: %s" % exc)
            self.limits.record_error(platform, str(exc))
            log.exception("unexpected error collecting from %s", platform)
            return report

        cap = int(self.config.section("collect", "max_items_per_platform_per_cycle", default=120))
        if len(posts) > cap:
            log.info("%s returned %d items; capping at %d", platform, len(posts), cap)
            posts = posts[:cap]
        report.collected = len(posts)

        # ---- 2. filter ----
        post_filter = PostFilter(
            self.config, self.db, self.matcher, self._own_account_ids()
        )
        keepers: List[Post] = []
        for post in posts:
            verdict = post_filter.check(post)

            if verdict.stop_request:
                self._honour_stop_request(post, report)
                continue

            if not verdict.keep:
                report.bump(report.filtered, verdict.reason)
                # Store it so we never look at it again, but only if it is new.
                if verdict.reason not in ("duplicate",):
                    stored_id = self.db.insert_post(
                        post, content_hash(post.text), state="filtered",
                        filter_reason=("%s %s" % (verdict.reason, verdict.detail)).strip(),
                    )
                    if stored_id:
                        report.stored += 1
                continue

            post_id = self.db.insert_post(post, content_hash(post.text), state="new")
            if post_id is None:
                report.bump(report.filtered, "duplicate")
                continue
            post.db_id = post_id
            report.stored += 1
            keepers.append(post)

        # ---- 3-6. classify, decide, draft, queue ----
        for post in keepers:
            try:
                self._process_post(post, report)
            except ClaudeRefusal as exc:
                log.info("Claude declined on post %s: %s", post.platform_post_id, exc)
                self.db.set_post_state(post.db_id, "skipped", "claude declined")
                report.bump(report.ignored, "claude_declined")
            except ClaudeError as exc:
                # Leave the post in 'new' so the next cycle retries it.
                report.errors.append(str(exc))
                log.warning("Claude error on post %s: %s", post.platform_post_id, exc)
            except Exception as exc:
                report.errors.append("unexpected: %s" % exc)
                log.exception("unexpected error processing post %s", post.platform_post_id)

        self._advance_cursor(platform)

        expired = self.db.expire_stale_drafts(
            int(self.config.section("review", "draft_ttl_hours", default=36))
        )
        if expired:
            log.info("expired %d stale draft(s) past their review window", expired)

        return report

    # ------------------------------------------------------- per-post stages
    def _process_post(self, post: Post, report: CycleReport) -> None:
        assert post.db_id is not None

        # ---- classify ----
        classification = self.classifier.classify(post)
        self.db.insert_classification(post.db_id, classification)
        report.classified += 1

        # The classifier is a second chance to catch these, after the regexes.
        if classification.asks_to_stop:
            self._honour_stop_request(post, report, source="classifier")
            self.db.set_post_state(post.db_id, "skipped", "asked to stop")
            return

        if classification.looks_like_minor:
            self.db.set_post_state(post.db_id, "skipped", "possible minor (classifier)")
            report.bump(report.ignored, "possible_minor")
            self.db.log_action(
                platform=post.platform, action="ignored", post_id=post.db_id,
                author_id=post.author_id, post_url=post.url,
                error="possible minor",
            )
            return

        # ---- decide ----
        act_on = set(self.config.section("draft", "act_on_categories", default=[]) or [])
        if classification.category not in act_on:
            self.db.set_post_state(post.db_id, "ignored", classification.category)
            report.bump(report.ignored, classification.category)
            self.db.log_action(
                platform=post.platform, action="ignored", post_id=post.db_id,
                author_id=post.author_id, post_url=post.url,
                error=classification.category,
            )
            return

        if self.db.has_open_draft(post.db_id):
            report.bump(report.filtered, "draft_already_queued")
            return

        # Check the reply limits before spending tokens on a draft we could
        # not send anyway. Spacing is excluded here: it will have elapsed by
        # the time a human approves.
        verdict = self.limits.can_reply(post.platform, post.author_id, post.db_id)
        if not verdict.allowed and verdict.retry_after is None:
            self.db.set_post_state(post.db_id, "skipped", verdict.reason)
            report.bump(report.ignored, "limit:%s" % verdict.reason.split(":")[0])
            self.db.log_action(
                platform=post.platform, action="skipped", post_id=post.db_id,
                author_id=post.author_id, post_url=post.url, error=verdict.reason,
            )
            return

        # ---- draft ----
        previous = self._previous_texts(post.platform)
        draft, safety_verdict = self.drafter.draft(
            post, classification, previous,
            current_link_ratio=self.db.resource_link_ratio(),
        )

        if draft is None:
            report.discarded_unsafe += 1
            self.db.set_post_state(post.db_id, "skipped", safety_verdict.summary[:200])
            self.db.log_action(
                platform=post.platform, action="draft_discarded", post_id=post.db_id,
                author_id=post.author_id, post_url=post.url,
                error=safety_verdict.summary[:300],
            )
            log.info("no usable draft for %s: %s", post.platform_post_id,
                     safety_verdict.summary)
            return

        report.drafted += 1

        # ---- queue for review, or auto-approve if the gate allows ----
        may_auto, auto_reason = self.autopost.may_autopost(
            classification.category, classification.confidence
        )
        min_conf = float(self.config.section("classify", "min_confidence", default=0.6))
        if classification.confidence < min_conf:
            may_auto = False
            auto_reason = "confidence %.2f below classify.min_confidence" % (
                classification.confidence
            )

        if may_auto:
            draft_id = self.db.insert_draft(
                post.db_id, draft, status="approved", auto_approved=True
            )
            self.db.review_draft(
                draft_id, "approved", reviewer="auto",
                final_text=draft.text, note=auto_reason,
            )
            report.auto_approved += 1
            self.db.set_post_state(post.db_id, "approved")
            log.info("auto-approved draft %d (%s)", draft_id, auto_reason)
        else:
            draft_id = self.db.insert_draft(post.db_id, draft, status="pending")
            report.queued_for_review += 1
            self.db.set_post_state(post.db_id, "awaiting_review")
            log.info(
                "draft %d queued for review (%s, confidence %.2f)",
                draft_id, classification.category, classification.confidence,
            )
        draft.db_id = draft_id

    # -------------------------------------------------------------- helpers
    def _previous_texts(self, platform: str) -> List[str]:
        """Recent replies and queued drafts, for the no-copy-paste check."""
        days = int(self.config.section("draft", "similarity_window_days", default=60))
        sent = self.db.recent_reply_texts(days)
        queued = self.db.recent_draft_texts(days)
        seen, out = set(), []
        for text in list(sent) + list(queued):
            flat = " ".join((text or "").split())
            if flat and flat not in seen:
                seen.add(flat)
                out.append(flat)
        return out

    def _honour_stop_request(self, post: Post, report: CycleReport,
                             source: str = "keyword") -> None:
        """Add an author to the permanent do-not-engage list."""
        added = self.db.add_do_not_engage(
            post.platform, post.author_id, post.author_name,
            reason="asked to stop", source=source,
        )
        cancelled = self.db.cancel_pending_for_author(post.platform, post.author_id)
        report.stop_requests += 1
        self.db.log_action(
            platform=post.platform, action="do_not_engage_added",
            post_id=post.db_id, author_id=post.author_id, post_url=post.url,
            error="stop request (%s); cancelled %d queued draft(s)" % (source, cancelled),
        )
        if post.db_id is None:
            self.db.insert_post(
                post, content_hash(post.text), state="filtered",
                filter_reason=R_STOP_REQUEST,
            )
        if added:
            log.info(
                "added %s (%s) to do-not-engage permanently",
                post.author_name or post.author_id, post.platform,
            )


class Dispatcher:
    """Sends approved replies, one platform at a time, obeying the spacing rule.

    Called on a short interval by the scheduler. Each pass sends at most one
    reply per platform, so the minimum gap between replies is whichever is
    larger: the dispatcher interval or `limits.min_seconds_between_replies`.
    """

    def __init__(self, config: Config, db: Database,
                 pipeline: Optional[Pipeline] = None):
        self.config = config
        self.db = db
        self.pipeline = pipeline
        self.limits = LimitGuard(config, db)
        self._connectors: Dict[str, Connector] = {}

    def connector(self, platform: str) -> Connector:
        if self.pipeline is not None:
            return self.pipeline.connector(platform)
        if platform not in self._connectors:
            self._connectors[platform] = build_connector(platform, self.config, self.db)
        return self._connectors[platform]

    def dispatch_once(self, platform: str) -> Optional[str]:
        """Try to send one approved reply. Returns a log line, or None."""
        rows = self.db.approved_drafts(platform=platform, limit=5)
        if not rows:
            return None

        for row in rows:
            draft_id = row["id"]
            post_id = row["post_id"]
            author_id = row["author_id"] or ""

            verdict = self.limits.can_reply(platform, author_id, post_id)
            if not verdict.allowed:
                if verdict.retry_after is not None:
                    # Spacing - come back on the next pass.
                    return None
                # A real block: withdraw the draft rather than leave it stuck.
                self.db.review_draft(
                    draft_id, "rejected", reviewer="system",
                    note="withdrawn: %s" % verdict.reason,
                )
                self.db.log_action(
                    platform=platform, action="skipped", post_id=post_id,
                    draft_id=draft_id, author_id=author_id,
                    post_url=row["post_url"] or "", error=verdict.reason,
                )
                log.info("withdrew draft %d: %s", draft_id, verdict.reason)
                continue

            text = row["final_text"] or row["text"]
            approver = row["reviewer"] or "unknown"

            if self.config.dry_run:
                self.db.set_draft_status(draft_id, "posted")
                self.db.set_post_state(post_id, "posted")
                self.db.log_action(
                    platform=platform, action="reply_posted", post_id=post_id,
                    draft_id=draft_id, author_id=author_id,
                    post_url=row["post_url"] or "", reply_text=text,
                    reply_platform_id="dry-run", reply_url="",
                    approver=approver, dry_run=True,
                )
                return "[DRY RUN] would reply to %s: %s" % (row["post_url"], text)

            try:
                result = self.connector(platform).reply(row, text)
            except PlatformError as exc:
                self.db.set_draft_status(draft_id, "failed")
                self.db.log_action(
                    platform=platform, action="reply_failed", post_id=post_id,
                    draft_id=draft_id, author_id=author_id,
                    post_url=row["post_url"] or "", reply_text=text,
                    approver=approver, error=str(exc)[:300],
                )
                self.limits.record_error(platform, str(exc), status=exc.status,
                                         hard=exc.hard)
                return "reply FAILED on %s: %s" % (platform, exc)
            except Exception as exc:
                self.db.set_draft_status(draft_id, "failed")
                self.db.log_action(
                    platform=platform, action="reply_failed", post_id=post_id,
                    draft_id=draft_id, author_id=author_id,
                    post_url=row["post_url"] or "", reply_text=text,
                    approver=approver, error=str(exc)[:300],
                )
                self.limits.record_error(platform, str(exc))
                log.exception("unexpected error posting reply on %s", platform)
                return "reply FAILED on %s: %s" % (platform, exc)

            self.db.set_draft_status(draft_id, "posted")
            self.db.set_post_state(post_id, "posted")
            self.db.log_action(
                platform=platform, action="reply_posted", post_id=post_id,
                draft_id=draft_id, author_id=author_id,
                post_url=row["post_url"] or "", reply_text=text,
                reply_platform_id=result.reply_platform_id,
                reply_url=result.reply_url, approver=approver,
            )
            self.limits.record_success(platform)
            return "replied on %s to %s (approved by %s): %s" % (
                platform, row["post_url"], approver, result.reply_url or result.reply_platform_id
            )

        return None

    def dispatch_all(self) -> List[str]:
        lines = []
        for platform in self.config.enabled_platforms:
            line = self.dispatch_once(platform)
            if line:
                lines.append(line)
        return lines
