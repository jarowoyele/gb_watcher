"""Reply limits and the auto-post readiness gate.

These are the brakes. They are checked twice: once when a draft is created,
and again immediately before the reply is sent, because time passes in
between and a limit may have been consumed by another reply.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, Optional, Tuple

from .config import Config
from .db import Database
from .models import NEVER_AUTOPOST, utcnow

log = logging.getLogger(__name__)


@dataclass
class LimitVerdict:
    allowed: bool
    reason: str = ""
    # Seconds to wait before this would be allowed, when the block is only
    # the spacing rule. None means waiting will not help today.
    retry_after: Optional[float] = None


class LimitGuard:
    def __init__(self, config: Config, db: Database):
        self.config = config
        self.db = db

    @property
    def _cfg(self) -> Dict[str, Any]:
        return self.config.section("limits", default={}) or {}

    # --------------------------------------------------------------- checks
    def can_reply(self, platform: str, author_id: str = "",
                  post_id: Optional[int] = None) -> LimitVerdict:
        """Every reply limit, in one call."""
        cfg = self._cfg

        halted, reason = self.db.is_platform_halted(platform)
        if halted:
            return LimitVerdict(False, "platform halted: %s" % reason)

        max_per_day = int(cfg.get("max_replies_per_platform_per_day", 20))
        sent_today = self.db.replies_today(platform)
        if sent_today >= max_per_day:
            return LimitVerdict(
                False, "daily cap reached (%d/%d on %s)" % (sent_today, max_per_day, platform)
            )

        min_gap = float(cfg.get("min_seconds_between_replies", 180))
        last = self.db.last_reply_at(platform)
        if last is not None:
            elapsed = (utcnow() - last).total_seconds()
            if elapsed < min_gap:
                return LimitVerdict(
                    False,
                    "spacing: %.0fs since last reply, need %.0fs" % (elapsed, min_gap),
                    retry_after=min_gap - elapsed,
                )

        if post_id is not None:
            max_per_post = int(cfg.get("max_replies_per_post", 1))
            if max_per_post <= 1 and self.db.already_replied_to_post(post_id):
                return LimitVerdict(False, "already replied to this post")

        if author_id:
            max_per_author = int(cfg.get("max_replies_per_author_per_day", 1))
            sent = self.db.replied_to_author_today(platform, author_id)
            if sent >= max_per_author:
                return LimitVerdict(
                    False,
                    "already replied to this author today (%d/%d)" % (sent, max_per_author),
                )

        return LimitVerdict(True)

    def remaining_today(self, platform: str) -> int:
        max_per_day = int(self._cfg.get("max_replies_per_platform_per_day", 20))
        return max(0, max_per_day - self.db.replies_today(platform))

    # ------------------------------------------------------- error handling
    def record_error(self, platform: str, message: str,
                     status: Optional[int] = None, hard: bool = False) -> bool:
        """Feed a platform error to the circuit breaker. Returns True if halted."""
        cb = self._cfg.get("circuit_breaker", {}) or {}
        hard_statuses = set(cb.get("hard_stop_statuses") or [])
        is_hard = hard or (status is not None and status in hard_statuses)
        halted = self.db.record_platform_error(
            platform,
            reason=("%s %s" % (status or "", message)).strip()[:300],
            hard=is_hard,
            threshold=int(cb.get("error_threshold", 3)),
            cooldown_minutes=int(cb.get("cooldown_minutes", 60)),
        )
        if halted:
            log.error(
                "%s halted%s: %s", platform,
                " (needs `gbilewatch resume`)" if is_hard else "", message,
            )
        return halted

    def record_success(self, platform: str) -> None:
        """A clean call resets the consecutive-error count."""
        health = self.db.get_health(platform)
        if (health.get("error_count") or 0) and not health.get("halted"):
            self.db.clear_platform_errors(platform)


class AutoPostGate:
    """Decides whether a draft may skip human review.

    Four independent conditions must all hold. The default configuration fails
    the first two, so nothing auto-posts until a human deliberately changes it.
    """

    def __init__(self, config: Config, db: Database):
        self.config = config
        self.db = db

    @property
    def _cfg(self) -> Dict[str, Any]:
        return self.config.section("autopost", default={}) or {}

    def status(self) -> Dict[str, Any]:
        """Everything the dashboard needs to explain the current state."""
        cfg = self._cfg
        gate = cfg.get("gate", {}) or {}
        window = int(gate.get("window_days", 14))
        stats = self.db.review_stats(window)

        enabled = bool(cfg.get("enabled"))
        not_before_ok, not_before_note = self._date_ok()
        quality_ok, quality_note = self._quality_ok(stats, gate)

        return {
            "enabled": enabled,
            "not_before": str(cfg.get("not_before", "")),
            "not_before_ok": not_before_ok,
            "not_before_note": not_before_note,
            "quality_ok": quality_ok,
            "quality_note": quality_note,
            "categories": list(cfg.get("categories") or []),
            "min_confidence": float(cfg.get("min_confidence", 0.85)),
            "stats": stats,
            "ready": enabled and not_before_ok and quality_ok,
        }

    def may_autopost(self, category: str, confidence: float) -> Tuple[bool, str]:
        """Can this specific draft post without a human? Default is no."""
        cfg = self._cfg

        if not cfg.get("enabled"):
            return False, "auto-posting is disabled in settings.yaml"

        # Hard-coded refusal, independent of config. Criticism, questions and
        # anything ignorable always need a person.
        if category in NEVER_AUTOPOST:
            return False, "category %s always requires a human" % category

        allowed = set(cfg.get("categories") or [])
        if category not in allowed:
            return False, "category %s is not in autopost.categories" % category

        min_conf = float(cfg.get("min_confidence", 0.85))
        if confidence < min_conf:
            return False, "confidence %.2f below %.2f" % (confidence, min_conf)

        date_ok, date_note = self._date_ok()
        if not date_ok:
            return False, date_note

        gate = cfg.get("gate", {}) or {}
        stats = self.db.review_stats(int(gate.get("window_days", 14)))
        quality_ok, quality_note = self._quality_ok(stats, gate)
        if not quality_ok:
            return False, quality_note

        return True, "auto-approved (%s, confidence %.2f)" % (category, confidence)

    # -------------------------------------------------------------- helpers
    def _date_ok(self) -> Tuple[bool, str]:
        raw = str(self._cfg.get("not_before", "") or "").strip()
        if not raw:
            return False, "autopost.not_before is not set"
        try:
            not_before = datetime.fromisoformat(raw).replace(tzinfo=timezone.utc).date()
        except ValueError:
            return False, "autopost.not_before %r is not a valid ISO date" % raw
        today = utcnow().date()
        if today < not_before:
            return False, "auto-posting not allowed before %s (today is %s)" % (
                not_before, today
            )
        return True, "past %s" % not_before

    @staticmethod
    def _quality_ok(stats: Dict[str, Any], gate: Dict[str, Any]) -> Tuple[bool, str]:
        min_reviewed = int(gate.get("min_reviewed_drafts", 60))
        min_approval = float(gate.get("min_approval_rate", 0.9))
        max_edit = float(gate.get("max_edit_rate", 0.25))

        if stats["reviewed"] < min_reviewed:
            return False, "only %d human decisions in the last %d days, need %d" % (
                stats["reviewed"], stats["window_days"], min_reviewed,
            )
        if stats["approval_rate"] < min_approval:
            return False, "approval rate %.0f%% below required %.0f%%" % (
                stats["approval_rate"] * 100, min_approval * 100,
            )
        if stats["edit_rate"] > max_edit:
            return False, "edit rate %.0f%% above allowed %.0f%%" % (
                stats["edit_rate"] * 100, max_edit * 100,
            )
        return True, "%d decisions, %.0f%% approved, %.0f%% edited" % (
            stats["reviewed"], stats["approval_rate"] * 100, stats["edit_rate"] * 100,
        )
