"""Cron endpoint: send approved replies.

This is the only code path that publishes anything. It sends at most one reply
per platform per firing, so the gap between two replies is whichever is larger:
the cron interval or `limits.min_seconds_between_replies`. Every limit is
re-checked here, immediately before the write, because time has passed since
the draft was approved and another reply may have used up the allowance.

Nothing reaches a platform unless a human approved the draft, or the auto-post
gate opened - and that gate is off in the shipped configuration.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler

from _bootstrap import (
    check_cron_auth,
    get_config,
    get_db,
    json_response,
    log,
    require_persistent_storage,
)


class handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - name required by the runtime
        self._run()

    def do_POST(self) -> None:  # noqa: N802
        self._run()

    def _run(self) -> None:
        denied = check_cron_auth(self.headers)
        if denied:
            log.warning("dispatch rejected: %s", denied)
            json_response(self, 401, {"ok": False, "error": denied})
            return

        problem = require_persistent_storage()
        if problem:
            log.error(problem)
            json_response(self, 503, {"ok": False, "error": problem})
            return

        try:
            config = get_config()
            db = get_db()
            from gbilewatch.pipeline import Dispatcher

            # Expire drafts nobody got to in time - a reply to a two-day-old
            # comment reads worse than no reply.
            expired = db.expire_stale_drafts(
                int(config.section("review", "draft_ttl_hours", default=36))
            )

            sent = Dispatcher(config, db).dispatch_all()
            for line in sent:
                log.info(line)

            held = {}
            from gbilewatch.limits import LimitGuard

            guard = LimitGuard(config, db)
            for name in config.enabled_platforms:
                verdict = guard.can_reply(name)
                if not verdict.allowed:
                    held[name] = verdict.reason

            json_response(self, 200, {
                "ok": True,
                "dry_run": config.dry_run,
                "sent": sent,
                "expired_drafts": expired,
                "approved_waiting": db.count_drafts_by_status("approved"),
                "pending_review": db.count_drafts_by_status("pending"),
                "holding_back": held,
            })
        except Exception as exc:
            log.exception("dispatch failed")
            json_response(self, 500, {"ok": False, "error": str(exc)[:500]})
