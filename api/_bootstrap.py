"""Shared setup for the serverless entry points.

Vercel invokes each file under `api/` as its own function, in a fresh process
that may be reused for a few requests and then discarded. So:

  * the project root has to be on sys.path (the functions live in api/)
  * Config and Database are built once per process and cached, because
    `Database.__init__` runs the schema migration and a cold start should not
    repeat that on every request
  * cron endpoints must verify Vercel's CRON_SECRET, or anyone who finds the
    URL could make the agent poll and post on demand
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

logging.basicConfig(
    level=os.environ.get("GBILEWATCH_LOG_LEVEL", "INFO").upper(),
    format="%(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("gbilewatch.vercel")

_CACHE: Dict[str, Any] = {}


def get_config():
    """Load config once per process."""
    if "config" not in _CACHE:
        from gbilewatch.config import load_config

        _CACHE["config"] = load_config()
    return _CACHE["config"]


def get_db():
    """Open the database once per process (runs migrations on first use)."""
    if "db" not in _CACHE:
        from gbilewatch.db import Database

        config = get_config()
        _CACHE["db"] = Database(config.db_path)
    return _CACHE["db"]


def require_persistent_storage() -> Optional[str]:
    """Refuse to run on an ephemeral filesystem.

    SQLite on a serverless host loses the dedupe index and the rate-limit
    counters between invocations, which would let the agent re-reply to posts
    and blow past its daily cap. That is the one failure mode that could get
    the ministry's account struck, so it is a hard stop rather than a warning.
    """
    db = get_db()
    if not db.is_postgres and _on_serverless():
        return (
            "Refusing to run: state is on an ephemeral filesystem. Set "
            "DATABASE_URL to a Postgres connection string. Without durable "
            "storage the reply limits and duplicate checks cannot hold."
        )
    return None


def _on_serverless() -> bool:
    return bool(os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))


def check_cron_auth(headers) -> Optional[str]:
    """Verify the request really came from Vercel Cron.

    Vercel sends `Authorization: Bearer $CRON_SECRET` when that env var is set.
    If it is not set, the endpoint is refused outright rather than left open.
    """
    secret = (os.environ.get("CRON_SECRET") or "").strip()
    if not secret:
        return ("CRON_SECRET is not set. Set it in the Vercel project "
                "environment so these endpoints cannot be triggered by anyone.")

    supplied = ""
    getter = getattr(headers, "get", None)
    if getter:
        supplied = headers.get("authorization") or headers.get("Authorization") or ""
    if supplied.lower().startswith("bearer "):
        supplied = supplied[7:]

    if not hmac.compare_digest(supplied.strip(), secret):
        return "unauthorised"
    return None


def json_response(handler, status: int, payload: Dict[str, Any]) -> None:
    """Write a JSON body to a BaseHTTPRequestHandler."""
    body = json.dumps(payload, indent=2).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def time_budget(default: float = 45.0) -> float:
    """Seconds of work to attempt before stopping cleanly.

    Must stay comfortably under the function's configured maxDuration so the
    handler can finish writing its response instead of being killed mid-reply.
    """
    raw = os.environ.get("GBILEWATCH_TIME_BUDGET_SECONDS", "")
    try:
        return float(raw) if raw else default
    except ValueError:
        return default
