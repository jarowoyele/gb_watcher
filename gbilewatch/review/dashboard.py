"""The human review dashboard.

This is where every draft is approved, edited or rejected. Approving does not
post the reply itself - it moves the draft to `approved`, and the dispatcher
sends it on its next pass, which is what keeps the spacing and daily caps
honest.

Auth is a shared token plus a reviewer name. The name is not a security
boundary; it is there so the audit log records who approved what. Bind the
server to localhost unless you put it behind a real reverse proxy with TLS.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template_string,
    request,
    session,
    url_for,
)

from ..config import Config, env, load_config
from ..db import Database
from ..limits import AutoPostGate, LimitGuard
from ..models import NEVER_AUTOPOST, parse_iso, utcnow

log = logging.getLogger(__name__)

BASE_CSS = """
:root {
  --bg: #faf9f7; --panel: #ffffff; --ink: #1f2430; --muted: #6b7280;
  --line: #e3e0da; --accent: #2f6f4f; --warn: #a1620a; --bad: #9b2c2c;
  --chip: #f1efe9;
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink);
  font: 15px/1.5 -apple-system, "Segoe UI", Roboto, sans-serif; }
a { color: var(--accent); }
header { background: var(--panel); border-bottom: 1px solid var(--line);
  padding: 14px 22px; display: flex; gap: 20px; align-items: baseline;
  position: sticky; top: 0; z-index: 5; }
header h1 { font-size: 17px; margin: 0; letter-spacing: -0.01em; }
header nav { display: flex; gap: 16px; font-size: 14px; margin-left: auto; }
main { max-width: 980px; margin: 0 auto; padding: 22px; }
.card { background: var(--panel); border: 1px solid var(--line);
  border-radius: 10px; padding: 18px; margin-bottom: 18px; }
.muted { color: var(--muted); font-size: 13px; }
.chip { display: inline-block; background: var(--chip); border-radius: 999px;
  padding: 2px 10px; font-size: 12px; margin-right: 6px; }
.chip.warn { background: #fdf2e0; color: var(--warn); }
.chip.bad { background: #fdeaea; color: var(--bad); }
.chip.ok { background: #e8f3ec; color: var(--accent); }
blockquote { margin: 10px 0; padding: 10px 14px; background: #fbfaf8;
  border-left: 3px solid var(--line); white-space: pre-wrap;
  word-break: break-word; font-size: 14px; }
textarea { width: 100%; min-height: 76px; font: inherit; padding: 10px;
  border: 1px solid var(--line); border-radius: 7px; resize: vertical; }
input[type=text], input[type=password] { font: inherit; padding: 9px 10px;
  border: 1px solid var(--line); border-radius: 7px; width: 100%; }
button { font: inherit; padding: 8px 15px; border-radius: 7px; cursor: pointer;
  border: 1px solid var(--line); background: #fff; }
button.primary { background: var(--accent); color: #fff; border-color: var(--accent); }
button.danger { background: #fff; color: var(--bad); border-color: #e3bdbd; }
.row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
  margin-top: 12px; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { text-align: left; padding: 7px 9px; border-bottom: 1px solid var(--line);
  vertical-align: top; }
th { color: var(--muted); font-weight: 600; }
.flash { background: #e8f3ec; border: 1px solid #bcd9c7; color: #1d4d33;
  padding: 10px 14px; border-radius: 8px; margin-bottom: 16px; font-size: 14px; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 12px; }
.stat { background: #fbfaf8; border: 1px solid var(--line); border-radius: 8px;
  padding: 11px 13px; }
.stat b { display: block; font-size: 20px; font-weight: 600; }
.banner { padding: 11px 15px; border-radius: 8px; margin-bottom: 16px;
  font-size: 14px; }
.banner.dry { background: #fdf2e0; border: 1px solid #ecd9b0; color: #6d4708; }
.banner.halt { background: #fdeaea; border: 1px solid #e6c0c0; color: var(--bad); }
code { background: var(--chip); padding: 1px 5px; border-radius: 4px; font-size: 12px; }
"""

LAYOUT = """
<!doctype html>
<title>{{ title }} - GbileWatch</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>{{ css }}</style>
<header>
  <h1>GbileWatch</h1>
  <span class="muted">{{ ministry }}</span>
  <nav>
    <a href="{{ url_for('queue') }}">Queue{% if pending %} ({{ pending }}){% endif %}</a>
    <a href="{{ url_for('status') }}">Status</a>
    <a href="{{ url_for('activity') }}">Activity</a>
    <a href="{{ url_for('blocklist') }}">Do not engage</a>
    {% if reviewer %}<a href="{{ url_for('logout') }}">Sign out ({{ reviewer }})</a>{% endif %}
  </nav>
</header>
<main>
  {% if dry_run %}
  <div class="banner dry"><b>Dry-run mode.</b> Approved replies are logged and
  marked as posted, but nothing is sent to any platform. Set
  <code>GBILEWATCH_DRY_RUN=false</code> in .env to post for real.</div>
  {% endif %}
  {% for platform, reason in halted %}
  <div class="banner halt"><b>{{ platform }} is halted:</b> {{ reason }} &mdash;
  clear it with <code>python -m gbilewatch resume --platform {{ platform }}</code>
  once you have checked what happened.</div>
  {% endfor %}
  {% with messages = get_flashed_messages() %}
    {% for message in messages %}<div class="flash">{{ message }}</div>{% endfor %}
  {% endwith %}
  {{ body|safe }}
</main>
"""

LOGIN_PAGE = """
<!doctype html>
<title>Sign in - GbileWatch</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>{{ css }}</style>
<main style="max-width:400px;margin-top:60px">
  <div class="card">
    <h2 style="margin-top:0;font-size:17px">Sign in to GbileWatch</h2>
    <p class="muted">Your name is recorded against every reply you approve.</p>
    {% with messages = get_flashed_messages() %}
      {% for m in messages %}<div class="flash">{{ m }}</div>{% endfor %}
    {% endwith %}
    <form method="post">
      <p><label class="muted">Your name<br><input type="text" name="reviewer"
        required autofocus placeholder="e.g. Samuel"></label></p>
      <p><label class="muted">Dashboard token<br>
        <input type="password" name="token" required></label></p>
      <button class="primary" type="submit">Sign in</button>
    </form>
  </div>
</main>
"""

QUEUE_BODY = """
{% if not drafts %}
  <div class="card">
    <h2 style="margin-top:0;font-size:16px">Nothing waiting for review</h2>
    <p class="muted">New drafts appear here within a minute or two of the agent
    finding a matching post. The agent polls every
    {{ poll_minutes }} minutes.</p>
  </div>
{% endif %}

{% for d in drafts %}
<div class="card">
  <div>
    <span class="chip">{{ d.platform }}</span>
    <span class="chip">{{ d.kind }}</span>
    <span class="chip {{ 'ok' if d.confidence and d.confidence >= 0.8 else 'warn' }}">
      {{ d.category or 'unclassified' }}
      {%- if d.confidence %} &middot; {{ '%.0f'|format(d.confidence * 100) }}%{% endif %}
    </span>
    {% if d.category in never_auto %}<span class="chip warn">human only</span>{% endif %}
    {% if d.from_target %}<span class="chip">you targeted this</span>{% endif %}
    {% for w in d.warning_list %}<span class="chip warn">{{ w }}</span>{% endfor %}
    {% if d.looks_like_minor %}<span class="chip bad">possible minor</span>{% endif %}
  </div>

  <p class="muted" style="margin:10px 0 2px">
    {{ d.author_name or 'unknown author' }}
    &middot; posted {{ d.age }}
    {% if d.post_url %} &middot; <a href="{{ d.post_url }}" target="_blank"
      rel="noopener noreferrer">open on {{ d.platform }}</a>{% endif %}
  </p>
  {% if d.parent_title %}<p class="muted" style="margin:0">under: {{ d.parent_title }}</p>{% endif %}

  <blockquote>{{ d.post_text }}</blockquote>
  {% if d.class_reason %}<p class="muted">Triage note: {{ d.class_reason }}</p>{% endif %}

  <form method="post" action="{{ url_for('decide', draft_id=d.id) }}">
    <label class="muted">Proposed reply &mdash; edit it freely before approving</label>
    <textarea name="text" maxlength="500">{{ d.text }}</textarea>
    {% if d.resource_url %}
      <p class="muted">Includes official link: <code>{{ d.resource_url }}</code></p>
    {% endif %}
    <div class="row">
      <button class="primary" name="action" value="approve" type="submit">Approve &amp; queue</button>
      <button class="danger" name="action" value="reject" type="submit">Reject</button>
      <input type="text" name="note" placeholder="optional note for the log"
        style="flex:1;min-width:180px">
    </div>
  </form>
</div>
{% endfor %}

{% if pages > 1 %}
<div class="card">
  {% for p in range(pages) %}
    {% if p == page %}<b>{{ p + 1 }}</b>
    {% else %}<a href="{{ url_for('queue', page=p) }}">{{ p + 1 }}</a>{% endif %}
  {% endfor %}
</div>
{% endif %}
"""

STATUS_BODY = """
<div class="card">
  <h2 style="margin-top:0;font-size:16px">Today</h2>
  <div class="grid">
    {% for p in platforms %}
    <div class="stat">
      <span class="muted">{{ p.name }}</span>
      <b>{{ p.sent }} / {{ p.cap }}</b>
      <span class="muted">replies sent (24h)</span>
      {% if p.quota %}<div class="muted">quota {{ p.quota }}</div>{% endif %}
      <div class="muted">{{ 'halted: ' + p.halt_reason if p.halted else 'healthy' }}</div>
    </div>
    {% endfor %}
    <div class="stat"><span class="muted">Awaiting your review</span>
      <b>{{ pending }}</b><span class="muted">drafts</span></div>
    <div class="stat"><span class="muted">Approved, waiting to send</span>
      <b>{{ approved }}</b><span class="muted">drafts</span></div>
  </div>
</div>

<div class="card">
  <h2 style="margin-top:0;font-size:16px">Auto-posting</h2>
  <p>
    {% if gate.ready %}
      <span class="chip ok">active</span>
      Low-risk replies in {{ gate.categories|join(', ') }} can post without review.
    {% else %}
      <span class="chip warn">off &mdash; every draft needs you</span>
    {% endif %}
  </p>
  <table>
    <tr><th>Enabled in settings.yaml</th><td>{{ 'yes' if gate.enabled else 'no' }}</td></tr>
    <tr><th>Start date</th><td>{{ gate.not_before }} &mdash; {{ gate.not_before_note }}</td></tr>
    <tr><th>Quality gate</th><td>{{ gate.quality_note }}</td></tr>
    <tr><th>Allowed categories</th><td>{{ gate.categories|join(', ') or 'none' }}</td></tr>
  </table>
  <p class="muted">Decisions in the last {{ gate.stats.window_days }} days:
    {{ gate.stats.reviewed }} reviewed,
    {{ gate.stats.approved }} approved,
    {{ gate.stats.rejected }} rejected,
    {{ gate.stats.edited }} edited before approval.</p>
</div>

<div class="card">
  <h2 style="margin-top:0;font-size:16px">What the agent is seeing</h2>
  <table>
    <tr><th>Category (last 7 days)</th><th>Posts</th></tr>
    {% for name, n in categories %}<tr><td>{{ name }}</td><td>{{ n }}</td></tr>{% endfor %}
    {% if not categories %}<tr><td colspan="2" class="muted">nothing yet</td></tr>{% endif %}
  </table>
  <table style="margin-top:14px">
    <tr><th>Post state</th><th>Count</th></tr>
    {% for name, n in states %}<tr><td>{{ name }}</td><td>{{ n }}</td></tr>{% endfor %}
  </table>
</div>
"""

ACTIVITY_BODY = """
<div class="card">
  <h2 style="margin-top:0;font-size:16px">Everything the agent has done</h2>
  <p class="muted">Newest first. This is the full audit log: every reply, skip
  and failure, with who approved it.</p>
  <table>
    <tr><th>When</th><th>Platform</th><th>Action</th><th>Detail</th><th>Approver</th></tr>
    {% for a in actions %}
    <tr>
      <td>{{ a.when }}</td>
      <td>{{ a.platform }}</td>
      <td>{{ a.action }}{% if a.dry_run %} <span class="chip">dry run</span>{% endif %}</td>
      <td>
        {% if a.post_url %}<a href="{{ a.post_url }}" target="_blank"
          rel="noopener noreferrer">post</a>{% endif %}
        {% if a.reply_url %} &middot; <a href="{{ a.reply_url }}" target="_blank"
          rel="noopener noreferrer">our reply</a>{% endif %}
        {% if a.reply_text %}<div class="muted">{{ a.reply_text }}</div>{% endif %}
        {% if a.error %}<div class="muted">{{ a.error }}</div>{% endif %}
      </td>
      <td>{{ a.approver }}</td>
    </tr>
    {% endfor %}
    {% if not actions %}<tr><td colspan="5" class="muted">nothing yet</td></tr>{% endif %}
  </table>
</div>
"""

BLOCKLIST_BODY = """
<div class="card">
  <h2 style="margin-top:0;font-size:16px">Do not engage</h2>
  <p class="muted">Permanent. Anyone here is never replied to again, and any
  queued draft for them was withdrawn. Entries are added automatically when
  someone asks us to stop.</p>
  <table>
    <tr><th>Platform</th><th>Who</th><th>Reason</th><th>Added</th></tr>
    {% for e in entries %}
    <tr><td>{{ e.platform }}</td>
        <td>{{ e.author_name or e.author_id }}</td>
        <td>{{ e.reason }} <span class="muted">({{ e.source }})</span></td>
        <td>{{ e.created_at }}</td></tr>
    {% endfor %}
    {% if not entries %}<tr><td colspan="4" class="muted">empty</td></tr>{% endif %}
  </table>
  <form method="post" action="{{ url_for('block_add') }}">
    <div class="row">
      <input type="text" name="platform" placeholder="platform" style="max-width:120px" required>
      <input type="text" name="author_id" placeholder="account id" style="max-width:220px" required>
      <input type="text" name="author_name" placeholder="name (optional)" style="max-width:180px">
      <button type="submit">Add manually</button>
    </div>
  </form>
</div>
"""


def create_app(config: Optional[Config] = None, db: Optional[Database] = None) -> Flask:
    cfg = config or load_config()
    database = db or Database(cfg.db_path)

    app = Flask(__name__)
    token = env("DASHBOARD_TOKEN")
    app.secret_key = token or "gbilewatch-dev-only-secret"

    limits = LimitGuard(cfg, database)
    gate = AutoPostGate(cfg, database)

    # -------------------------------------------------------------- helpers
    def reviewer() -> str:
        return session.get("reviewer", "")

    def require_login():
        if not reviewer():
            return redirect(url_for("login", next=request.path))
        return None

    def halted_platforms() -> List[tuple]:
        out = []
        for platform in cfg.enabled_platforms:
            is_halted, reason = database.is_platform_halted(platform)
            if is_halted:
                out.append((platform, reason))
        return out

    def page(title: str, body: str, **ctx) -> str:
        rendered = render_template_string(body, **ctx)
        return render_template_string(
            LAYOUT,
            title=title,
            css=BASE_CSS,
            body=rendered,
            ministry=cfg.section("identity", "ministry_name", default="Ministry"),
            reviewer=reviewer(),
            dry_run=cfg.dry_run,
            halted=halted_platforms(),
            pending=database.count_drafts_by_status("pending"),
        )

    def humanise(value: Optional[str]) -> str:
        moment = parse_iso(value)
        if moment is None:
            return "unknown"
        seconds = (utcnow() - moment).total_seconds()
        if seconds < 90:
            return "just now"
        if seconds < 3600:
            return "%d min ago" % (seconds // 60)
        if seconds < 172800:
            return "%d h ago" % (seconds // 3600)
        return "%d days ago" % (seconds // 86400)

    # ----------------------------------------------------------------- auth
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            supplied = (request.form.get("token") or "").strip()
            name = (request.form.get("reviewer") or "").strip()[:60]
            if not token:
                flash("DASHBOARD_TOKEN is not set in .env - set it before signing in.")
            elif supplied != token:
                flash("That token is not right.")
            elif not name:
                flash("Please enter your name.")
            else:
                session["reviewer"] = name
                return redirect(request.args.get("next") or url_for("queue"))
        return render_template_string(LOGIN_PAGE, css=BASE_CSS)

    @app.route("/logout")
    def logout():
        session.pop("reviewer", None)
        return redirect(url_for("login"))

    # ---------------------------------------------------------------- queue
    @app.route("/")
    def queue():
        guard = require_login()
        if guard:
            return guard

        page_size = int(cfg.section("review", "page_size", default=25))
        page_no = max(0, int(request.args.get("page", 0) or 0))
        total = database.count_drafts_by_status("pending")
        rows = database.pending_drafts(limit=page_size, offset=page_no * page_size)

        drafts = []
        for row in rows:
            item = dict(row)
            try:
                item["warning_list"] = json.loads(row["warnings"] or "[]")
            except (ValueError, TypeError):
                item["warning_list"] = []
            item["age"] = humanise(row["published_at"])
            drafts.append(item)

        pages = max(1, (total + page_size - 1) // page_size)
        return page(
            "Queue", QUEUE_BODY,
            drafts=drafts, page=page_no, pages=pages,
            never_auto=NEVER_AUTOPOST,
            poll_minutes=cfg.section("collect", "poll_interval_minutes", default=15),
        )

    @app.route("/draft/<int:draft_id>", methods=["POST"])
    def decide(draft_id: int):
        guard = require_login()
        if guard:
            return guard

        row = database.get_draft(draft_id)
        if row is None:
            abort(404)
        if row["status"] != "pending":
            flash("That draft was already %s." % row["status"])
            return redirect(url_for("queue"))

        action = request.form.get("action")
        note = (request.form.get("note") or "").strip()[:300]
        submitted = (request.form.get("text") or "").strip()

        if action == "reject":
            database.review_draft(draft_id, "rejected", reviewer(), note=note)
            database.set_post_state(row["post_id"], "rejected")
            database.log_action(
                platform=_platform_of(database, row["post_id"]),
                action="draft_rejected", post_id=row["post_id"], draft_id=draft_id,
                approver=reviewer(), error=note,
            )
            flash("Rejected. Nothing will be sent.")
            return redirect(url_for("queue"))

        if action != "approve":
            abort(400)

        if not submitted:
            flash("The reply was empty, so nothing was approved.")
            return redirect(url_for("queue"))

        # An edited reply is re-checked: a human can shorten or reword, but not
        # introduce a banned claim or an unapproved link.
        edited = submitted != (row["text"] or "").strip()
        from ..safety import SafetyChecker

        verdict = SafetyChecker(cfg).check(
            submitted, previous_texts=None, allowed_url=row["resource_url"] or ""
        )
        if not verdict.ok:
            flash("Not approved - the edited reply fails a check: %s" % verdict.summary)
            return redirect(url_for("queue"))

        database.review_draft(
            draft_id, "approved", reviewer(), final_text=submitted,
            note=note, edited=edited,
        )
        database.set_post_state(row["post_id"], "approved")
        flash(
            "Approved%s. It will be sent on the next dispatcher pass, respecting "
            "the %ss gap between replies."
            % (" with your edit" if edited else "",
               cfg.section("limits", "min_seconds_between_replies", default=180))
        )
        return redirect(url_for("queue"))

    # --------------------------------------------------------------- status
    @app.route("/status")
    def status():
        guard = require_login()
        if guard:
            return guard

        cap = int(cfg.section("limits", "max_replies_per_platform_per_day", default=20))
        platforms = []
        for name in cfg.enabled_platforms:
            is_halted, reason = database.is_platform_halted(name)
            quota = ""
            if name == "youtube":
                allowance = int(cfg.platform_settings(name).get("daily_quota_units", 9000))
                quota = "%d / %d units" % (database.quota_used_today(name), allowance)
            platforms.append({
                "name": name,
                "sent": database.replies_today(name),
                "cap": cap,
                "quota": quota,
                "halted": is_halted,
                "halt_reason": reason,
            })

        return page(
            "Status", STATUS_BODY,
            platforms=platforms,
            pending=database.count_drafts_by_status("pending"),
            approved=database.count_drafts_by_status("approved"),
            gate=gate.status(),
            categories=sorted(database.counts_by_category(7).items(), key=lambda kv: -kv[1]),
            states=sorted(database.counts_by_state().items(), key=lambda kv: -kv[1]),
        )

    @app.route("/activity")
    def activity():
        guard = require_login()
        if guard:
            return guard
        actions = []
        for row in database.recent_actions(200):
            item = dict(row)
            item["when"] = humanise(row["created_at"])
            actions.append(item)
        return page("Activity", ACTIVITY_BODY, actions=actions)

    @app.route("/blocklist")
    def blocklist():
        guard = require_login()
        if guard:
            return guard
        return page("Do not engage", BLOCKLIST_BODY,
                    entries=[dict(r) for r in database.list_do_not_engage()])

    @app.route("/blocklist/add", methods=["POST"])
    def block_add():
        guard = require_login()
        if guard:
            return guard
        platform = (request.form.get("platform") or "").strip().lower()
        author_id = (request.form.get("author_id") or "").strip()
        author_name = (request.form.get("author_name") or "").strip()
        if platform and author_id:
            database.add_do_not_engage(
                platform, author_id, author_name,
                reason="added by reviewer", source=reviewer(),
            )
            database.cancel_pending_for_author(platform, author_id)
            flash("Added. We will never reply to that account again.")
        return redirect(url_for("blocklist"))

    @app.route("/healthz")
    def healthz():
        return {"ok": True, "pending": database.count_drafts_by_status("pending")}

    return app


def _platform_of(db: Database, post_id: int) -> str:
    row = db.get_post(post_id)
    return row["platform"] if row else ""


def run(host: Optional[str] = None, port: Optional[int] = None,
        debug: bool = False) -> None:
    cfg = load_config()
    app = create_app(cfg)
    if not env("DASHBOARD_TOKEN"):
        log.warning(
            "DASHBOARD_TOKEN is not set in .env - no one will be able to sign in."
        )
    app.run(
        host=host or env("DASHBOARD_HOST", "127.0.0.1"),
        port=port or int(env("DASHBOARD_PORT", "8713")),
        debug=debug,
    )
