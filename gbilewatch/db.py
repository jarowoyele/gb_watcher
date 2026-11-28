"""SQLite storage: dedupe, state machine, rate-limit accounting and the audit log.

Every outbound action is written to `actions`, so the log answers "what did this
agent post, when, and who approved it" without needing the platform APIs.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .models import Classification, Draft, Post, iso, parse_iso, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    platform         TEXT NOT NULL,
    platform_post_id TEXT NOT NULL,
    kind             TEXT NOT NULL,
    parent_id        TEXT DEFAULT '',
    parent_title     TEXT DEFAULT '',
    author_id        TEXT DEFAULT '',
    author_name      TEXT DEFAULT '',
    author_followers INTEGER,
    text             TEXT NOT NULL,
    url              TEXT DEFAULT '',
    published_at     TEXT,
    fetched_at       TEXT NOT NULL,
    content_hash     TEXT NOT NULL,
    matched_keywords TEXT DEFAULT '[]',
    from_target      INTEGER DEFAULT 0,
    state            TEXT NOT NULL DEFAULT 'new',
    filter_reason    TEXT DEFAULT '',
    UNIQUE (platform, platform_post_id)
);
CREATE INDEX IF NOT EXISTS idx_posts_state ON posts (state);
CREATE INDEX IF NOT EXISTS idx_posts_hash ON posts (platform, content_hash);
CREATE INDEX IF NOT EXISTS idx_posts_author ON posts (platform, author_id);

CREATE TABLE IF NOT EXISTS classifications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id     INTEGER NOT NULL REFERENCES posts (id),
    category    TEXT NOT NULL,
    confidence  REAL NOT NULL,
    reason      TEXT DEFAULT '',
    resource_fits         INTEGER DEFAULT 0,
    suggested_resource_id TEXT DEFAULT '',
    looks_like_minor      INTEGER DEFAULT 0,
    asks_to_stop          INTEGER DEFAULT 0,
    model       TEXT DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_class_post ON classifications (post_id);

CREATE TABLE IF NOT EXISTS drafts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id       INTEGER NOT NULL REFERENCES posts (id),
    text          TEXT NOT NULL,
    final_text    TEXT,
    resource_id   TEXT DEFAULT '',
    resource_url  TEXT DEFAULT '',
    warnings      TEXT DEFAULT '[]',
    model         TEXT DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'pending',
    auto_approved INTEGER DEFAULT 0,
    reviewer      TEXT DEFAULT '',
    review_note   TEXT DEFAULT '',
    edited        INTEGER DEFAULT 0,
    reviewed_at   TEXT,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_drafts_status ON drafts (status);
CREATE INDEX IF NOT EXISTS idx_drafts_post ON drafts (post_id);

CREATE TABLE IF NOT EXISTS actions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    platform          TEXT NOT NULL,
    post_id           INTEGER REFERENCES posts (id),
    draft_id          INTEGER REFERENCES drafts (id),
    author_id         TEXT DEFAULT '',
    action            TEXT NOT NULL,
    post_url          TEXT DEFAULT '',
    reply_text        TEXT DEFAULT '',
    reply_platform_id TEXT DEFAULT '',
    reply_url         TEXT DEFAULT '',
    approver          TEXT DEFAULT '',
    dry_run           INTEGER DEFAULT 0,
    error             TEXT DEFAULT '',
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_actions_platform_time ON actions (platform, action, created_at);
CREATE INDEX IF NOT EXISTS idx_actions_author ON actions (platform, author_id, created_at);

CREATE TABLE IF NOT EXISTS do_not_engage (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    platform    TEXT NOT NULL,
    author_id   TEXT NOT NULL,
    author_name TEXT DEFAULT '',
    reason      TEXT DEFAULT '',
    source      TEXT DEFAULT '',
    created_at  TEXT NOT NULL,
    UNIQUE (platform, author_id)
);

CREATE TABLE IF NOT EXISTS platform_health (
    platform      TEXT PRIMARY KEY,
    error_count   INTEGER DEFAULT 0,
    halted        INTEGER DEFAULT 0,
    halted_reason TEXT DEFAULT '',
    halted_until  TEXT,
    last_error_at TEXT,
    updated_at    TEXT
);

CREATE TABLE IF NOT EXISTS quota_usage (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    platform   TEXT NOT NULL,
    units      INTEGER NOT NULL,
    note       TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_quota ON quota_usage (platform, created_at);

CREATE TABLE IF NOT EXISTS kv (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT
);
"""

# Draft lifecycle:
#   pending -> approved -> posted
#   pending -> rejected | expired
#   approved -> failed      (platform refused the write)
OPEN_DRAFT_STATUSES = ("pending", "approved", "posted")


class Database:
    """Thread-local SQLite connections; safe for the scheduler + dashboard."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self.migrate()

    # ---------------------------------------------------------------- plumbing
    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            self._local.conn = conn
        return conn

    @contextmanager
    def tx(self):
        conn = self.conn
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def migrate(self) -> None:
        with self.tx() as conn:
            conn.executescript(SCHEMA)

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    # ------------------------------------------------------------------ kv
    def get_kv(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_kv(self, key: str, value: str) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                (key, value, iso(utcnow())),
            )

    # ---------------------------------------------------------------- posts
    def post_exists(self, platform: str, platform_post_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM posts WHERE platform = ? AND platform_post_id = ?",
            (platform, platform_post_id),
        ).fetchone()
        return row is not None

    def content_hash_seen(self, platform: str, content_hash: str) -> bool:
        """True if a post with identical normalised text is already stored.

        Catches the same comment copy-pasted under many different videos.
        """
        row = self.conn.execute(
            "SELECT 1 FROM posts WHERE platform = ? AND content_hash = ?",
            (platform, content_hash),
        ).fetchone()
        return row is not None

    def insert_post(
        self,
        post: Post,
        content_hash: str,
        state: str = "new",
        filter_reason: str = "",
    ) -> Optional[int]:
        """Insert a post. Returns its row id, or None if already stored."""
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO posts "
                "(platform, platform_post_id, kind, parent_id, parent_title, author_id, "
                " author_name, author_followers, text, url, published_at, fetched_at, "
                " content_hash, matched_keywords, from_target, state, filter_reason) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    post.platform,
                    post.platform_post_id,
                    post.kind,
                    post.parent_id,
                    post.parent_title,
                    post.author_id,
                    post.author_name,
                    post.author_followers,
                    post.text,
                    post.url,
                    iso(post.published_at),
                    iso(utcnow()),
                    content_hash,
                    json.dumps(post.matched_keywords),
                    1 if post.from_target else 0,
                    state,
                    filter_reason,
                ),
            )
            if cur.rowcount == 0:
                return None
            return int(cur.lastrowid)

    def set_post_state(self, post_id: int, state: str, filter_reason: str = "") -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE posts SET state = ?, filter_reason = ? WHERE id = ?",
                (state, filter_reason, post_id),
            )

    def get_post(self, post_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM posts WHERE id = ?", (post_id,)
        ).fetchone()

    def posts_in_state(self, state: str, limit: int = 200) -> List[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM posts WHERE state = ? ORDER BY id ASC LIMIT ?",
                (state, limit),
            ).fetchall()
        )

    def already_replied_to_post(self, post_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM actions WHERE post_id = ? AND action = 'reply_posted'",
            (post_id,),
        ).fetchone()
        return row is not None

    def has_open_draft(self, post_id: int) -> bool:
        placeholders = ",".join("?" for _ in OPEN_DRAFT_STATUSES)
        row = self.conn.execute(
            "SELECT 1 FROM drafts WHERE post_id = ? AND status IN (%s)" % placeholders,
            (post_id,) + OPEN_DRAFT_STATUSES,
        ).fetchone()
        return row is not None

    # ------------------------------------------------------- classifications
    def insert_classification(self, post_id: int, c: Classification) -> int:
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO classifications (post_id, category, confidence, reason, "
                " resource_fits, suggested_resource_id, looks_like_minor, asks_to_stop, "
                " model, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    post_id,
                    c.category,
                    c.confidence,
                    c.reason,
                    1 if c.resource_fits else 0,
                    c.suggested_resource_id,
                    1 if c.looks_like_minor else 0,
                    1 if c.asks_to_stop else 0,
                    c.model,
                    iso(utcnow()),
                ),
            )
            return int(cur.lastrowid)

    def latest_classification(self, post_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM classifications WHERE post_id = ? ORDER BY id DESC LIMIT 1",
            (post_id,),
        ).fetchone()

    # --------------------------------------------------------------- drafts
    def insert_draft(
        self,
        post_id: int,
        draft: Draft,
        status: str = "pending",
        auto_approved: bool = False,
    ) -> int:
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO drafts (post_id, text, resource_id, resource_url, warnings, "
                " model, status, auto_approved, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    post_id,
                    draft.text,
                    draft.resource_id,
                    draft.resource_url,
                    json.dumps(draft.warnings),
                    draft.model,
                    status,
                    1 if auto_approved else 0,
                    iso(utcnow()),
                ),
            )
            return int(cur.lastrowid)

    def get_draft(self, draft_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM drafts WHERE id = ?", (draft_id,)
        ).fetchone()

    def get_draft_detail(self, draft_id: int) -> Optional[sqlite3.Row]:
        """A draft joined with its post and latest classification."""
        return self.conn.execute(
            "SELECT d.*, p.platform, p.platform_post_id, p.parent_id, p.parent_title, "
            "       p.kind, p.url AS post_url, p.text AS post_text, p.author_id, "
            "       p.author_name, p.published_at, p.matched_keywords, p.from_target, "
            "       c.category, c.confidence, c.reason AS class_reason, "
            "       c.looks_like_minor, c.asks_to_stop "
            "FROM drafts d "
            "JOIN posts p ON p.id = d.post_id "
            "LEFT JOIN classifications c ON c.id = ("
            "    SELECT id FROM classifications WHERE post_id = p.id "
            "    ORDER BY id DESC LIMIT 1) "
            "WHERE d.id = ?",
            (draft_id,),
        ).fetchone()

    def drafts_by_status(
        self,
        status: str,
        limit: int = 50,
        offset: int = 0,
        platform: Optional[str] = None,
    ) -> List[sqlite3.Row]:
        sql = (
            "SELECT d.*, p.platform, p.url AS post_url, p.text AS post_text, "
            "       p.author_name, p.author_id, p.kind, p.parent_title, p.published_at, "
            "       p.from_target, c.category, c.confidence, c.reason AS class_reason, "
            "       c.looks_like_minor "
            "FROM drafts d "
            "JOIN posts p ON p.id = d.post_id "
            "LEFT JOIN classifications c ON c.id = ("
            "    SELECT id FROM classifications WHERE post_id = p.id "
            "    ORDER BY id DESC LIMIT 1) "
            "WHERE d.status = ? "
        )
        params: List[Any] = [status]
        if platform:
            sql += "AND p.platform = ? "
            params.append(platform)
        sql += "ORDER BY d.created_at ASC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        return list(self.conn.execute(sql, params).fetchall())

    def pending_drafts(
        self, limit: int = 50, offset: int = 0, platform: Optional[str] = None
    ) -> List[sqlite3.Row]:
        return self.drafts_by_status("pending", limit, offset, platform)

    def count_drafts_by_status(
        self, status: str, platform: Optional[str] = None
    ) -> int:
        sql = (
            "SELECT COUNT(*) AS n FROM drafts d JOIN posts p ON p.id = d.post_id "
            "WHERE d.status = ?"
        )
        params: List[Any] = [status]
        if platform:
            sql += " AND p.platform = ?"
            params.append(platform)
        return int(self.conn.execute(sql, params).fetchone()["n"])

    def approved_drafts(
        self, platform: Optional[str] = None, limit: int = 20
    ) -> List[sqlite3.Row]:
        """Approved drafts waiting to be posted, oldest decision first."""
        sql = (
            "SELECT d.*, p.platform, p.platform_post_id, p.parent_id, p.kind, "
            "       p.url AS post_url, p.author_id, p.author_name "
            "FROM drafts d JOIN posts p ON p.id = d.post_id "
            "WHERE d.status = 'approved' "
        )
        params: List[Any] = []
        if platform:
            sql += "AND p.platform = ? "
            params.append(platform)
        sql += "ORDER BY d.reviewed_at ASC, d.id ASC LIMIT ?"
        params.append(limit)
        return list(self.conn.execute(sql, params).fetchall())

    def review_draft(
        self,
        draft_id: int,
        status: str,
        reviewer: str,
        final_text: Optional[str] = None,
        note: str = "",
        edited: bool = False,
    ) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE drafts SET status = ?, reviewer = ?, "
                " final_text = COALESCE(?, final_text), review_note = ?, edited = ?, "
                " reviewed_at = ? WHERE id = ?",
                (
                    status,
                    reviewer,
                    final_text,
                    note,
                    1 if edited else 0,
                    iso(utcnow()),
                    draft_id,
                ),
            )

    def set_draft_status(self, draft_id: int, status: str) -> None:
        with self.tx() as conn:
            conn.execute("UPDATE drafts SET status = ? WHERE id = ?", (status, draft_id))

    def expire_stale_drafts(self, ttl_hours: int) -> int:
        cutoff = iso(utcnow() - timedelta(hours=ttl_hours))
        with self.tx() as conn:
            cur = conn.execute(
                "UPDATE drafts SET status = 'expired' "
                "WHERE status = 'pending' AND created_at < ?",
                (cutoff,),
            )
            return cur.rowcount or 0

    def recent_reply_texts(
        self, days: int, platform: Optional[str] = None, limit: int = 500
    ) -> List[str]:
        """Text of replies actually sent - input to the no-copy-paste check."""
        cutoff = iso(utcnow() - timedelta(days=days))
        sql = (
            "SELECT reply_text FROM actions WHERE action = 'reply_posted' "
            "AND created_at >= ?"
        )
        params: List[Any] = [cutoff]
        if platform:
            sql += " AND platform = ?"
            params.append(platform)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        return [r["reply_text"] for r in rows if r["reply_text"]]

    def recent_draft_texts(self, days: int, limit: int = 200) -> List[str]:
        """Text of drafts awaiting or cleared for review - also must be unique."""
        cutoff = iso(utcnow() - timedelta(days=days))
        rows = self.conn.execute(
            "SELECT text, final_text FROM drafts WHERE created_at >= ? "
            "AND status IN ('pending', 'approved', 'posted') ORDER BY id DESC LIMIT ?",
            (cutoff, limit),
        ).fetchall()
        return [(r["final_text"] or r["text"]) for r in rows]

    def resource_link_ratio(self, window: int = 50) -> float:
        """Share of the last N sent replies that carried an official link."""
        rows = self.conn.execute(
            "SELECT resource_url FROM drafts WHERE status = 'posted' "
            "ORDER BY id DESC LIMIT ?",
            (window,),
        ).fetchall()
        if not rows:
            return 0.0
        with_link = sum(1 for r in rows if (r["resource_url"] or "").strip())
        return with_link / float(len(rows))

    # -------------------------------------------------------------- actions
    def log_action(
        self,
        platform: str,
        action: str,
        post_id: Optional[int] = None,
        draft_id: Optional[int] = None,
        author_id: str = "",
        post_url: str = "",
        reply_text: str = "",
        reply_platform_id: str = "",
        reply_url: str = "",
        approver: str = "",
        dry_run: bool = False,
        error: str = "",
    ) -> int:
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO actions (platform, post_id, draft_id, author_id, action, "
                " post_url, reply_text, reply_platform_id, reply_url, approver, dry_run, "
                " error, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    platform,
                    post_id,
                    draft_id,
                    author_id,
                    action,
                    post_url,
                    reply_text,
                    reply_platform_id,
                    reply_url,
                    approver,
                    1 if dry_run else 0,
                    error,
                    iso(utcnow()),
                ),
            )
            return int(cur.lastrowid)

    def replies_today(self, platform: str) -> int:
        """Replies actually sent on this platform in the trailing 24 hours."""
        cutoff = iso(utcnow() - timedelta(hours=24))
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM actions WHERE platform = ? "
            "AND action = 'reply_posted' AND dry_run = 0 AND created_at >= ?",
            (platform, cutoff),
        ).fetchone()
        return int(row["n"])

    def last_reply_at(self, platform: str):
        row = self.conn.execute(
            "SELECT created_at FROM actions WHERE platform = ? "
            "AND action = 'reply_posted' AND dry_run = 0 ORDER BY id DESC LIMIT 1",
            (platform,),
        ).fetchone()
        return parse_iso(row["created_at"]) if row else None

    def replied_to_author_today(self, platform: str, author_id: str) -> int:
        if not author_id:
            return 0
        cutoff = iso(utcnow() - timedelta(hours=24))
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM actions WHERE platform = ? AND author_id = ? "
            "AND action = 'reply_posted' AND dry_run = 0 AND created_at >= ?",
            (platform, author_id, cutoff),
        ).fetchone()
        return int(row["n"])

    def recent_actions(self, limit: int = 100) -> List[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT a.*, p.author_name FROM actions a "
                "LEFT JOIN posts p ON p.id = a.post_id "
                "ORDER BY a.id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )

    # -------------------------------------------------------- do not engage
    def add_do_not_engage(
        self,
        platform: str,
        author_id: str,
        author_name: str = "",
        reason: str = "",
        source: str = "",
    ) -> bool:
        """Add an author permanently. Returns True if newly added."""
        if not author_id:
            return False
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO do_not_engage "
                "(platform, author_id, author_name, reason, source, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (platform, author_id, author_name, reason, source, iso(utcnow())),
            )
            return (cur.rowcount or 0) > 0

    def is_do_not_engage(self, platform: str, author_id: str) -> bool:
        if not author_id:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM do_not_engage WHERE platform = ? AND author_id = ?",
            (platform, author_id),
        ).fetchone()
        return row is not None

    def list_do_not_engage(self) -> List[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM do_not_engage ORDER BY created_at DESC"
            ).fetchall()
        )

    def cancel_pending_for_author(self, platform: str, author_id: str) -> int:
        """Withdraw queued drafts for an author who just asked us to stop."""
        if not author_id:
            return 0
        with self.tx() as conn:
            cur = conn.execute(
                "UPDATE drafts SET status = 'rejected', "
                " review_note = 'author on do-not-engage list', reviewer = 'system', "
                " reviewed_at = ? "
                "WHERE status IN ('pending', 'approved') AND post_id IN ("
                "    SELECT id FROM posts WHERE platform = ? AND author_id = ?)",
                (iso(utcnow()), platform, author_id),
            )
            return cur.rowcount or 0

    # ------------------------------------------------------ platform health
    def get_health(self, platform: str) -> Dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM platform_health WHERE platform = ?", (platform,)
        ).fetchone()
        if row is None:
            return {
                "platform": platform,
                "error_count": 0,
                "halted": 0,
                "halted_reason": "",
                "halted_until": None,
                "last_error_at": None,
            }
        return dict(row)

    def _upsert_health(self, platform: str, **fields: Any) -> None:
        current = self.get_health(platform)
        merged = {
            "error_count": current.get("error_count") or 0,
            "halted": current.get("halted") or 0,
            "halted_reason": current.get("halted_reason") or "",
            "halted_until": current.get("halted_until"),
            "last_error_at": current.get("last_error_at"),
        }
        merged.update(fields)
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO platform_health (platform, error_count, halted, "
                " halted_reason, halted_until, last_error_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT (platform) DO UPDATE SET "
                " error_count = excluded.error_count, halted = excluded.halted, "
                " halted_reason = excluded.halted_reason, "
                " halted_until = excluded.halted_until, "
                " last_error_at = excluded.last_error_at, "
                " updated_at = excluded.updated_at",
                (
                    platform,
                    merged["error_count"],
                    merged["halted"],
                    merged["halted_reason"],
                    merged["halted_until"],
                    merged["last_error_at"],
                    iso(utcnow()),
                ),
            )

    def record_platform_error(
        self,
        platform: str,
        reason: str,
        hard: bool = False,
        threshold: int = 3,
        cooldown_minutes: int = 60,
    ) -> bool:
        """Count an error; halt the platform if it is hard or over threshold.

        A hard halt has no expiry and needs `gbilewatch resume`. Returns True
        if the platform is now halted.
        """
        health = self.get_health(platform)
        count = (health.get("error_count") or 0) + 1
        halt = hard or count >= threshold
        until = None
        if halt and not hard:
            until = iso(utcnow() + timedelta(minutes=cooldown_minutes))
        self._upsert_health(
            platform,
            error_count=count,
            halted=1 if halt else 0,
            halted_reason=reason if halt else (health.get("halted_reason") or ""),
            halted_until=until,
            last_error_at=iso(utcnow()),
        )
        return halt

    def clear_platform_errors(self, platform: str) -> None:
        self._upsert_health(
            platform, error_count=0, halted=0, halted_reason="", halted_until=None
        )

    def is_platform_halted(self, platform: str) -> Tuple[bool, str]:
        """Return (halted, reason). A timed cooldown clears itself on expiry."""
        health = self.get_health(platform)
        if not health.get("halted"):
            return False, ""
        until = parse_iso(health.get("halted_until"))
        if until is not None and utcnow() >= until:
            self.clear_platform_errors(platform)
            return False, ""
        return True, health.get("halted_reason") or "halted"

    # --------------------------------------------------------------- quota
    def add_quota(self, platform: str, units: int, note: str = "") -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO quota_usage (platform, units, note, created_at) "
                "VALUES (?,?,?,?)",
                (platform, units, note, iso(utcnow())),
            )

    def quota_used_today(self, platform: str) -> int:
        """Units spent since the most recent Pacific-midnight reset.

        Google resets YouTube quota at midnight Pacific time. A trailing 24h
        window would over-report right after a reset, so we count from a fixed
        UTC-08:00 day boundary - close enough to stay inside the allowance
        year-round without a timezone dependency.
        """
        now = utcnow()
        shifted = now - timedelta(hours=8)
        boundary = shifted.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=8)
        if boundary > now:
            boundary -= timedelta(days=1)
        row = self.conn.execute(
            "SELECT COALESCE(SUM(units), 0) AS n FROM quota_usage "
            "WHERE platform = ? AND created_at >= ?",
            (platform, iso(boundary)),
        ).fetchone()
        return int(row["n"])

    # ----------------------------------------------------------- reporting
    def review_stats(self, days: int) -> Dict[str, Any]:
        """Human-decision stats. Feeds the auto-post readiness gate."""
        cutoff = iso(utcnow() - timedelta(days=days))
        row = self.conn.execute(
            "SELECT COUNT(*) AS reviewed, "
            " SUM(CASE WHEN status IN ('approved','posted') THEN 1 ELSE 0 END) AS approved, "
            " SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected, "
            " SUM(CASE WHEN edited = 1 THEN 1 ELSE 0 END) AS edited "
            "FROM drafts WHERE auto_approved = 0 AND reviewed_at IS NOT NULL "
            "AND reviewed_at >= ?",
            (cutoff,),
        ).fetchone()
        reviewed = int(row["reviewed"] or 0)
        approved = int(row["approved"] or 0)
        edited = int(row["edited"] or 0)
        return {
            "window_days": days,
            "reviewed": reviewed,
            "approved": approved,
            "rejected": int(row["rejected"] or 0),
            "edited": edited,
            "approval_rate": (approved / reviewed) if reviewed else 0.0,
            "edit_rate": (edited / reviewed) if reviewed else 0.0,
        }

    def counts_by_state(self) -> Dict[str, int]:
        rows = self.conn.execute(
            "SELECT state, COUNT(*) AS n FROM posts GROUP BY state"
        ).fetchall()
        return {r["state"]: int(r["n"]) for r in rows}

    def counts_by_category(self, days: int = 7) -> Dict[str, int]:
        cutoff = iso(utcnow() - timedelta(days=days))
        rows = self.conn.execute(
            "SELECT category, COUNT(*) AS n FROM classifications "
            "WHERE created_at >= ? GROUP BY category ORDER BY n DESC",
            (cutoff,),
        ).fetchall()
        return {r["category"]: int(r["n"]) for r in rows}
