"""Cron endpoint: one bounded poll cycle per platform.

Triggered by Vercel Cron (see vercel.json). Collects new posts, filters them,
classifies and drafts with Claude, and queues the drafts for human approval.
It never posts anything - that is `api/cron/dispatch.py`.

The work is time-bounded. Each Claude call takes a few seconds, so a busy cycle
would otherwise outlive the function timeout and be killed partway through.
Instead the pipeline stops cleanly when its budget runs out and leaves the rest
in the database for the next firing.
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
    time_budget,
)


class handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - name required by the runtime
        self._run()

    def do_POST(self) -> None:  # noqa: N802
        self._run()

    def _run(self) -> None:
        denied = check_cron_auth(self.headers)
        if denied:
            log.warning("poll rejected: %s", denied)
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
            from gbilewatch.pipeline import Pipeline

            pipeline = Pipeline(config, db)
            platforms = config.enabled_platforms
            if not platforms:
                json_response(self, 200, {
                    "ok": True,
                    "note": "no platforms enabled in config/settings.yaml",
                })
                return

            # Share the budget across platforms so one slow platform cannot
            # starve the others of their turn.
            budget = time_budget() / float(len(platforms))
            results = []
            for name in platforms:
                report = pipeline.run_cycle(name, time_budget=budget)
                log.info(report.summary())
                results.append({
                    "platform": name,
                    "collected": report.collected,
                    "stored": report.stored,
                    "classified": report.classified,
                    "drafted": report.drafted,
                    "queued_for_review": report.queued_for_review,
                    "auto_approved": report.auto_approved,
                    "discarded_unsafe": report.discarded_unsafe,
                    "stop_requests": report.stop_requests,
                    "deferred": report.deferred,
                    "filtered": report.filtered,
                    "ignored": report.ignored,
                    "errors": report.errors[:5],
                })

            json_response(self, 200, {
                "ok": True,
                "dry_run": config.dry_run,
                "pending_review": db.count_drafts_by_status("pending"),
                "results": results,
            })
        except Exception as exc:
            log.exception("poll cycle failed")
            json_response(self, 500, {"ok": False, "error": str(exc)[:500]})
