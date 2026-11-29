"""The review dashboard, as a serverless function.

Vercel's Python runtime looks for a module-level WSGI callable named `app`,
which is exactly what `create_app()` returns - so the dashboard needs no
changes to run here.

Two things differ from running it locally:

  * state must be in Postgres, because the filesystem is ephemeral. If it is
    not, every page shows a blocking error rather than quietly operating with
    rate limits that reset on each invocation.
  * approving a draft only marks it approved. The cron dispatcher is what
    actually posts it, on its own schedule, which is what keeps the spacing
    and daily caps honest.
"""

from __future__ import annotations

from _bootstrap import get_config, get_db, require_persistent_storage, log

_PROBLEM = None
try:
    _PROBLEM = require_persistent_storage()
except Exception as exc:  # pragma: no cover - surfaced in the response below
    _PROBLEM = "Could not open the database: %s" % exc
    log.exception("database unavailable at cold start")

if _PROBLEM:
    log.error(_PROBLEM)

    def app(environ, start_response):
        """Stand-in that explains the misconfiguration instead of half-working."""
        body = (
            "GbileWatch is not ready.\n\n%s\n\n"
            "Set it in the Vercel project settings, then redeploy.\n" % _PROBLEM
        ).encode("utf-8")
        start_response(
            "503 Service Unavailable",
            [("Content-Type", "text/plain; charset=utf-8"),
             ("Content-Length", str(len(body))),
             ("Cache-Control", "no-store")],
        )
        return [body]
else:
    from gbilewatch.review.dashboard import create_app

    app = create_app(get_config(), get_db())
