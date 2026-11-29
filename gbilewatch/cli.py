"""Command line interface.

    python -m gbilewatch doctor              check credentials and config
    python -m gbilewatch run                 start the agent (polling loop)
    python -m gbilewatch run --with-dashboard   agent + dashboard in one process
    python -m gbilewatch once                one poll of each platform, then exit
    python -m gbilewatch dashboard           review dashboard only
    python -m gbilewatch dispatch            send one approved reply per platform
    python -m gbilewatch queue               list drafts awaiting review
    python -m gbilewatch approve <id>        approve from the terminal
    python -m gbilewatch reject <id>         reject from the terminal
    python -m gbilewatch stats               counts and the auto-post gate
    python -m gbilewatch log                 recent actions
    python -m gbilewatch resume --platform X clear a halted platform
    python -m gbilewatch block ...           manage the do-not-engage list
    python -m gbilewatch target ...          manage config/targets.yaml
    python -m gbilewatch test-draft "text"   classify + draft one made-up post
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import List, Optional

from .config import CONFIG_DIR, Config, env, load_config
from .db import Database
from .limits import AutoPostGate, LimitGuard
from .models import Post, utcnow
from .platforms import ALL_PLATFORMS, NotConfigured, PlatformError, build_connector

log = logging.getLogger("gbilewatch")


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    # These are chatty and rarely useful.
    for noisy in ("googleapiclient.discovery_cache", "urllib3", "apscheduler.executors"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# Models whose end-of-life date the agent should warn about, so a silent
# shutdown does not come as a surprise. Dates from Anthropic's deprecation
# page; the API also returns a DeprecationWarning for these.
_MODEL_EOL = {
    "claude-sonnet-4-5": "2026-11-30",
    "claude-haiku-4-5": "2026-11-30",
    "claude-opus-4-1": "2026-11-30",
}


def _model_warnings(config) -> List[str]:
    """Warn when a configured model is deprecated or already past EOL."""
    from datetime import date

    out: List[str] = []
    today = date.today()
    seen = set()
    for stage in ("classify", "draft"):
        model = config.model_for(stage)
        if model in seen:
            continue
        seen.add(model)
        for known, eol_raw in _MODEL_EOL.items():
            if known not in model.lower():
                continue
            eol = date.fromisoformat(eol_raw)
            if today > eol:
                out.append(
                    "%r reached end-of-life on %s. Classification and drafting "
                    "will fail until you point AZURE_CLAUDE_DEPLOYMENT (or the "
                    "model in config/settings.yaml) at a current model."
                    % (model, eol_raw)
                )
            else:
                days = (eol - today).days
                out.append(
                    "%r reaches end-of-life on %s (%d day%s away). Deploy a "
                    "newer model and update AZURE_CLAUDE_DEPLOYMENT before then."
                    % (model, eol_raw, days, "" if days == 1 else "s")
                )
    return out


# ------------------------------------------------------------------ commands
def cmd_doctor(args, config: Config, db: Database) -> int:
    print("GbileWatch configuration check")
    print("=" * 62)
    problems: List[str] = []

    print("\nGeneral")
    print("  database          %s" % config.db_path)
    print("  dry run           %s" % ("YES - nothing will be posted" if config.dry_run
                                      else "no - replies WILL be posted"))

    print("\nClaude (classification + drafting)")
    print("  provider          %s" % config.llm.describe())
    print("  classify          model=%s effort=%s" % (
        config.model_for("classify"), config.effort_for("classify") or "(not sent)"))
    print("  draft             model=%s effort=%s" % (
        config.model_for("draft"), config.effort_for("draft") or "(not sent)"))
    if not config.llm.configured:
        problems.append("Claude credentials are incomplete - see .env")
        print("  NOT CONFIGURED - fill in the credentials in .env")
    elif args.skip_api:
        print("  (skipped the live check)")
    else:
        from .claude_client import ClaudeClient, ClaudeError

        try:
            client = ClaudeClient(llm=config.llm)
            print("  %s" % client.ping(config.model_for("classify")))
        except ClaudeError as exc:
            print("  ERROR: %s" % exc)
            problems.append("Claude: %s" % exc)
        except Exception as exc:
            print("  ERROR: %s" % exc)
            problems.append("Claude: %s" % exc)

    for warning in _model_warnings(config):
        print("  WARNING: %s" % warning)
        problems.append(warning)

    print("\nReview")
    channel = config.section("review", "channel", default="dashboard")
    print("  channel           %s" % channel)
    if env("DASHBOARD_TOKEN") in ("", "change-me-to-a-long-random-string"):
        problems.append("DASHBOARD_TOKEN is unset or still the example value")
        print("  token             NOT SET - no one can sign in")
    else:
        print("  token             set")
    print("  url               http://%s:%s" % (env("DASHBOARD_HOST", "127.0.0.1"),
                                                env("DASHBOARD_PORT", "8713")))

    print("\nResources (links replies may include)")
    usable = config.usable_resources()
    if usable:
        for resource in usable:
            print("  ready   %-22s %s" % (resource.id, resource.url))
    else:
        print("  none ready - replies will never contain a link")
        print("  (fill in config/resources.yaml and set ready: true to enable)")

    print("\nAuto-posting")
    gate = AutoPostGate(config, db).status()
    print("  %s" % ("ACTIVE for %s" % ", ".join(gate["categories"])
                    if gate["ready"] else "off - every draft needs a human"))
    if not gate["ready"]:
        print("    enabled:      %s" % gate["enabled"])
        print("    date:         %s" % gate["not_before_note"])
        print("    quality gate: %s" % gate["quality_note"])

    print("\nTargets (config/targets.yaml)")
    if config.targets:
        for target in config.targets:
            print("  %-10s %-8s %s %s" % (target.platform, target.kind,
                                          target.id, target.note))
    else:
        print("  none - the agent is running on keyword search only")

    print("\nPlatforms")
    for name in ALL_PLATFORMS:
        enabled = config.platform_enabled(name)
        label = "enabled" if enabled else "disabled"
        print("\n  %-9s [%s]" % (name, label))
        if not enabled:
            continue
        halted, reason = db.is_platform_halted(name)
        if halted:
            print("    HALTED: %s" % reason)
            problems.append("%s is halted" % name)
        try:
            connector = build_connector(name, config, db)
            print("    %s" % connector.self_check())
        except NotConfigured as exc:
            print("    NOT CONFIGURED: %s" % exc)
            problems.append("%s: %s" % (name, exc))
        except PlatformError as exc:
            print("    ERROR: %s" % exc)
            problems.append("%s: %s" % (name, exc))
        except Exception as exc:
            print("    UNEXPECTED: %s" % exc)
            problems.append("%s: %s" % (name, exc))

    print("\n" + "=" * 62)
    if problems:
        print("%d thing(s) to fix:" % len(problems))
        for problem in problems:
            print("  - %s" % problem)
        return 1
    print("Everything checks out.")
    return 0


def cmd_run(args, config: Config, db: Database) -> int:
    from .scheduler import Agent

    agent = Agent(config, db)
    if not config.enabled_platforms:
        print("No platforms enabled. Edit config/settings.yaml.")
        return 1

    if args.with_dashboard:
        from .review.dashboard import create_app

        scheduler = agent.background()
        app = create_app(config, db)
        host = env("DASHBOARD_HOST", "127.0.0.1")
        port = int(env("DASHBOARD_PORT", "8713"))
        print("Agent polling in the background; dashboard on http://%s:%s" % (host, port))
        try:
            app.run(host=host, port=port, use_reloader=False)
        finally:
            scheduler.shutdown(wait=False)
        return 0

    agent.serve()
    return 0


def cmd_once(args, config: Config, db: Database) -> int:
    from .scheduler import Agent

    Agent(config, db).run_once(args.platform)
    return 0


def cmd_dashboard(args, config: Config, db: Database) -> int:
    from .review.dashboard import create_app

    app = create_app(config, db)
    host = args.host or env("DASHBOARD_HOST", "127.0.0.1")
    port = args.port or int(env("DASHBOARD_PORT", "8713"))
    print("Review dashboard on http://%s:%s" % (host, port))
    app.run(host=host, port=port, use_reloader=False)
    return 0


def cmd_dispatch(args, config: Config, db: Database) -> int:
    from .pipeline import Dispatcher

    lines = Dispatcher(config, db).dispatch_all()
    if not lines:
        print("Nothing to send.")
        for platform in config.enabled_platforms:
            guard = LimitGuard(config, db).can_reply(platform)
            if not guard.allowed:
                print("  %s: %s" % (platform, guard.reason))
    for line in lines:
        print(line)
    return 0


def cmd_queue(args, config: Config, db: Database) -> int:
    rows = db.pending_drafts(limit=args.limit)
    if not rows:
        print("No drafts awaiting review.")
        return 0
    for row in rows:
        print("-" * 72)
        print("draft %d  %s  %s  confidence=%s" % (
            row["id"], row["platform"], row["category"] or "?",
            ("%.2f" % row["confidence"]) if row["confidence"] else "?",
        ))
        print("  from : %s" % (row["author_name"] or "unknown"))
        print("  post : %s" % (row["post_url"] or ""))
        print("  said : %s" % " ".join((row["post_text"] or "").split())[:200])
        print("  reply: %s" % row["text"])
    print("-" * 72)
    print("%d draft(s). Approve with: python -m gbilewatch approve <id> --as \"Your Name\""
          % len(rows))
    return 0


def cmd_approve(args, config: Config, db: Database) -> int:
    from .safety import SafetyChecker

    row = db.get_draft(args.draft_id)
    if row is None:
        print("No draft %d." % args.draft_id)
        return 1
    if row["status"] != "pending":
        print("Draft %d is already %s." % (args.draft_id, row["status"]))
        return 1

    text = args.text or row["text"]
    edited = bool(args.text) and args.text.strip() != (row["text"] or "").strip()
    verdict = SafetyChecker(config).check(
        text, previous_texts=None, allowed_url=row["resource_url"] or ""
    )
    if not verdict.ok:
        print("Refused - the reply fails a safety check: %s" % verdict.summary)
        return 1

    db.review_draft(args.draft_id, "approved", args.reviewer, final_text=text,
                    note=args.note or "", edited=edited)
    db.set_post_state(row["post_id"], "approved")
    print("Draft %d approved by %s. It will go out on the next dispatch pass."
          % (args.draft_id, args.reviewer))
    print("  %s" % text)
    return 0


def cmd_reject(args, config: Config, db: Database) -> int:
    row = db.get_draft(args.draft_id)
    if row is None:
        print("No draft %d." % args.draft_id)
        return 1
    db.review_draft(args.draft_id, "rejected", args.reviewer, note=args.note or "")
    db.set_post_state(row["post_id"], "rejected")
    print("Draft %d rejected." % args.draft_id)
    return 0


def cmd_stats(args, config: Config, db: Database) -> int:
    cap = int(config.section("limits", "max_replies_per_platform_per_day", default=20))
    print("Replies sent in the last 24 hours")
    for platform in config.enabled_platforms:
        halted, reason = db.is_platform_halted(platform)
        extra = "  HALTED: %s" % reason if halted else ""
        line = "  %-9s %d / %d" % (platform, db.replies_today(platform), cap)
        if platform == "youtube":
            allowance = int(config.platform_settings(platform).get("daily_quota_units", 9000))
            line += "   quota %d / %d units" % (db.quota_used_today(platform), allowance)
        print(line + extra)

    print("\nDrafts")
    for status in ("pending", "approved", "posted", "rejected", "failed", "expired"):
        print("  %-9s %d" % (status, db.count_drafts_by_status(status)))

    print("\nPosts by state")
    for state, count in sorted(db.counts_by_state().items(), key=lambda kv: -kv[1]):
        print("  %-16s %d" % (state, count))

    print("\nCategories (last 7 days)")
    categories = db.counts_by_category(7)
    if categories:
        for name, count in sorted(categories.items(), key=lambda kv: -kv[1]):
            print("  %-22s %d" % (name, count))
    else:
        print("  nothing yet")

    gate = AutoPostGate(config, db).status()
    print("\nAuto-posting: %s" % ("ACTIVE" if gate["ready"] else "off"))
    print("  enabled in config : %s" % gate["enabled"])
    print("  start date        : %s" % gate["not_before_note"])
    print("  quality gate      : %s" % gate["quality_note"])
    stats = gate["stats"]
    print("  last %d days      : %d reviewed, %.0f%% approved, %.0f%% edited"
          % (stats["window_days"], stats["reviewed"],
             stats["approval_rate"] * 100, stats["edit_rate"] * 100))
    return 0


def cmd_log(args, config: Config, db: Database) -> int:
    rows = db.recent_actions(args.limit)
    if not rows:
        print("Nothing logged yet.")
        return 0
    for row in rows:
        marker = " [DRY RUN]" if row["dry_run"] else ""
        print("%s  %-9s %-20s%s" % (row["created_at"][:19], row["platform"],
                                    row["action"], marker))
        if row["post_url"]:
            print("    post    %s" % row["post_url"])
        if row["reply_text"]:
            print("    reply   %s" % " ".join(row["reply_text"].split()))
        if row["reply_url"]:
            print("    link    %s" % row["reply_url"])
        if row["approver"]:
            print("    by      %s" % row["approver"])
        if row["error"]:
            print("    note    %s" % row["error"])
    return 0


def cmd_resume(args, config: Config, db: Database) -> int:
    platforms = [args.platform] if args.platform else list(ALL_PLATFORMS)
    for platform in platforms:
        halted, reason = db.is_platform_halted(platform)
        db.clear_platform_errors(platform)
        if halted:
            print("%s resumed (was halted: %s)" % (platform, reason))
        else:
            print("%s was not halted; error count reset." % platform)
    return 0


def cmd_block(args, config: Config, db: Database) -> int:
    if args.block_action == "list":
        rows = db.list_do_not_engage()
        if not rows:
            print("The do-not-engage list is empty.")
            return 0
        for row in rows:
            print("%-9s %-28s %-20s %s" % (
                row["platform"], row["author_name"] or row["author_id"],
                row["reason"], row["created_at"][:19],
            ))
        return 0

    if args.block_action == "add":
        added = db.add_do_not_engage(
            args.platform, args.author_id, args.name or "",
            reason=args.reason or "added manually", source="cli",
        )
        cancelled = db.cancel_pending_for_author(args.platform, args.author_id)
        print("%s %s on %s.%s" % (
            "Added" if added else "Already on the list:",
            args.author_id, args.platform,
            " Withdrew %d queued draft(s)." % cancelled if cancelled else "",
        ))
        return 0

    return 1


def cmd_target(args, config: Config, db: Database) -> int:
    """Manage config/targets.yaml - the posts you hand the agent directly."""
    import yaml

    path = CONFIG_DIR / "targets.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    entries = [e for e in (raw.get("targets") or []) if isinstance(e, dict)]

    if args.target_action == "list":
        if not entries:
            print("No targets. The agent is running on keyword search only.")
            return 0
        for entry in entries:
            print("%-10s %-8s %-28s %s" % (
                entry.get("platform", "?"), entry.get("kind", "?"),
                entry.get("id", "?"), entry.get("note", ""),
            ))
        return 0

    if args.target_action == "add":
        parsed = _parse_target_url(args.url)
        if parsed is None:
            print("Could not work out the platform and id from: %s" % args.url)
            print("Add it to config/targets.yaml by hand instead.")
            return 1
        platform, kind, item_id = parsed
        if any(e.get("platform") == platform and e.get("id") == item_id for e in entries):
            print("Already targeted: %s %s" % (platform, item_id))
            return 0
        entries.append({
            "platform": platform, "kind": kind, "id": item_id,
            "note": args.note or "added %s" % utcnow().date().isoformat(),
        })
        _write_targets(path, entries)
        print("Targeting %s %s %s. The next poll will pick up its comments."
              % (platform, kind, item_id))
        return 0

    if args.target_action == "remove":
        if ":" in args.ref:
            platform, item_id = args.ref.split(":", 1)
        else:
            platform, item_id = "", args.ref
        before = len(entries)
        entries = [
            e for e in entries
            if not (e.get("id") == item_id and (not platform or e.get("platform") == platform))
        ]
        if len(entries) == before:
            print("No target matching %s" % args.ref)
            return 1
        _write_targets(path, entries)
        print("Removed %s" % args.ref)
        return 0

    return 1


def cmd_youtube_token(args, config: Config, db: Database) -> int:
    """Push the local OAuth token file into the database.

    Needed once after `scripts/youtube_auth.py`, and again any time that
    script is re-run on your machine. On Vercel the filesystem is wiped
    between invocations, so the token has to live in the database (or in
    the YOUTUBE_OAUTH_TOKEN_JSON env var) for posting to work there - see
    YouTubeConnector._token_json in gbilewatch/platforms/youtube.py.
    """
    from .config import env

    path_str = args.file or env("YOUTUBE_OAUTH_TOKEN_FILE", "secrets/token_youtube.json")
    path = Path(path_str)
    if not path.exists():
        print("No token file at %s" % path)
        print("Run scripts/youtube_auth.py first.")
        return 1

    payload = path.read_text(encoding="utf-8")
    try:
        import json

        json.loads(payload)
    except ValueError as exc:
        print("%s does not contain valid JSON: %s" % (path, exc))
        return 1

    db.set_kv("youtube_oauth_token", payload)
    print("Stored the token from %s in the database." % path)
    print("The deployed agent will read it from there and refresh it as needed.")
    return 0


def cmd_test_draft(args, config: Config, db: Database) -> int:
    """Classify and draft a reply to text typed on the command line.

    Nothing is stored and nothing is posted - this is for checking the tone of
    the replies before pointing the agent at anything real.
    """
    from .claude_client import ClaudeClient, ClaudeError
    from .classifier import Classifier
    from .drafter import Drafter
    from .safety import SafetyChecker

    claude = ClaudeClient(llm=config.llm)
    post = Post(
        platform=args.platform,
        platform_post_id="test",
        kind="comment",
        text=args.text,
        url="",
        published_at=utcnow(),
        author_name=args.author or "A viewer",
        matched_keywords=["(test)"],
    )

    try:
        classification = Classifier(config, claude).classify(post)
    except ClaudeError as exc:
        print("Classification failed: %s" % exc)
        return 1

    print("category     : %s" % classification.category)
    print("confidence   : %.2f" % classification.confidence)
    print("reason       : %s" % classification.reason)
    print("resource fits: %s %s" % (classification.resource_fits,
                                    classification.suggested_resource_id))
    # These two stop the real pipeline before it drafts anything, so the
    # preview must stop here too rather than showing a reply that would
    # never be sent.
    if classification.asks_to_stop:
        print("\nThe agent would NOT reply: this reads as a request to stop, so the")
        print("author would go on the do-not-engage list permanently.")
        return 0
    if classification.looks_like_minor:
        print("\nThe agent would NOT reply: the author appears to be a minor.")
        return 0

    act_on = set(config.section("draft", "act_on_categories", default=[]) or [])
    if classification.category not in act_on:
        print("\nThe agent would ignore this post (category not in act_on_categories).")
        return 0

    safety = SafetyChecker(config)
    drafter = Drafter(config, claude, safety)
    previous = db.recent_reply_texts(60) + db.recent_draft_texts(60)
    try:
        draft, verdict = drafter.draft(post, classification, previous)
    except ClaudeError as exc:
        print("Drafting failed: %s" % exc)
        return 1

    print()
    if draft is None:
        print("No reply would be sent: %s" % verdict.summary)
        return 0
    print("reply        : %s" % draft.text)
    if draft.resource_url:
        print("link         : %s" % draft.resource_url)
    if draft.warnings:
        print("warnings     : %s" % "; ".join(draft.warnings))
    print("\n(Nothing was stored or posted.)")
    return 0


# ------------------------------------------------------------------- helpers
def _parse_target_url(url: str):
    """Work out (platform, kind, id) from a pasted post URL."""
    import re
    from urllib.parse import parse_qs, urlparse

    text = (url or "").strip()
    parsed = urlparse(text)
    host = (parsed.netloc or "").lower().replace("www.", "")
    query = parse_qs(parsed.query or "")

    if "youtube.com" in host or "youtu.be" in host:
        # A comment link carries &lc=<comment id>.
        if query.get("lc"):
            return "youtube", "comment", query["lc"][0]
        if query.get("v"):
            return "youtube", "video", query["v"][0]
        if "youtu.be" in host and parsed.path.strip("/"):
            return "youtube", "video", parsed.path.strip("/")
        match = re.search(r"/(?:shorts|live|embed)/([A-Za-z0-9_-]{6,})", parsed.path)
        if match:
            return "youtube", "video", match.group(1)
        return None

    if host in ("x.com", "twitter.com", "mobile.twitter.com"):
        match = re.search(r"/status/(\d+)", parsed.path)
        if match:
            return "x", "tweet", match.group(1)
        return None

    if "facebook.com" in host or host == "fb.com":
        if query.get("story_fbid") and query.get("id"):
            return "facebook", "post", "%s_%s" % (query["id"][0], query["story_fbid"][0])
        # A Facebook post id is either numeric or the whole `pfbid...` token -
        # the prefix is part of the id and must not be stripped.
        match = re.search(
            r"/(?:posts|videos|photos)/(pfbid[A-Za-z0-9]+|\d+)", parsed.path
        )
        if match:
            return "facebook", "post", match.group(1)
        return None

    # Bare ids: a plain number is an X tweet, otherwise assume a YouTube video.
    if re.fullmatch(r"\d{15,25}", text):
        return "x", "tweet", text
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", text):
        return "youtube", "video", text
    return None


def _write_targets(path: Path, entries) -> None:
    import yaml

    header = (
        "# ============================================================================\n"
        "# GbileWatch - specific posts you want watched directly\n"
        "#\n"
        "# Managed with: python -m gbilewatch target add|list|remove\n"
        "# Comments on every target run through the same pipeline as anything the\n"
        "# keyword search finds: filter -> classify -> draft -> your approval.\n"
        "# ============================================================================\n\n"
    )
    body = yaml.safe_dump({"targets": entries}, sort_keys=False, allow_unicode=True)
    path.write_text(header + body, encoding="utf-8")


# -------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gbilewatch",
        description="Social listening and reply drafting for Bro Gbile Akanni's ministry.",
    )
    parser.add_argument("--log-level", default="")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doctor = sub.add_parser(
        "doctor", help="check credentials, config and platform access")
    p_doctor.add_argument("--skip-api", action="store_true",
                          help="do not make a live Claude call")

    p_run = sub.add_parser("run", help="start the polling agent")
    p_run.add_argument("--with-dashboard", action="store_true",
                       help="also serve the review dashboard in this process")

    p_once = sub.add_parser("once", help="run one poll cycle and exit")
    p_once.add_argument("--platform", choices=ALL_PLATFORMS)

    p_dash = sub.add_parser("dashboard", help="serve the review dashboard only")
    p_dash.add_argument("--host")
    p_dash.add_argument("--port", type=int)

    sub.add_parser("dispatch", help="send one approved reply per platform, now")

    p_queue = sub.add_parser("queue", help="list drafts awaiting review")
    p_queue.add_argument("--limit", type=int, default=20)

    p_approve = sub.add_parser("approve", help="approve a draft")
    p_approve.add_argument("draft_id", type=int)
    p_approve.add_argument("--as", dest="reviewer", required=True,
                           help="your name, recorded in the audit log")
    p_approve.add_argument("--text", help="replace the reply text")
    p_approve.add_argument("--note")

    p_reject = sub.add_parser("reject", help="reject a draft")
    p_reject.add_argument("draft_id", type=int)
    p_reject.add_argument("--as", dest="reviewer", required=True)
    p_reject.add_argument("--note")

    sub.add_parser("stats", help="counts, limits and the auto-post gate")

    p_log = sub.add_parser("log", help="recent actions")
    p_log.add_argument("--limit", type=int, default=40)

    p_resume = sub.add_parser("resume", help="clear a halted platform")
    p_resume.add_argument("--platform", choices=ALL_PLATFORMS)

    p_block = sub.add_parser("block", help="manage the do-not-engage list")
    block_sub = p_block.add_subparsers(dest="block_action", required=True)
    block_sub.add_parser("list")
    p_block_add = block_sub.add_parser("add")
    p_block_add.add_argument("platform", choices=ALL_PLATFORMS)
    p_block_add.add_argument("author_id")
    p_block_add.add_argument("--name")
    p_block_add.add_argument("--reason")

    p_target = sub.add_parser("target", help="manage the posts you hand the agent")
    target_sub = p_target.add_subparsers(dest="target_action", required=True)
    target_sub.add_parser("list")
    p_target_add = target_sub.add_parser("add")
    p_target_add.add_argument("url", help="paste the post/video URL")
    p_target_add.add_argument("--note")
    p_target_remove = target_sub.add_parser("remove")
    p_target_remove.add_argument("ref", help="platform:id, or just the id")

    p_ytoken = sub.add_parser(
        "youtube-token",
        help="push the local YouTube OAuth token into the database "
             "(needed for a deployed agent, whose filesystem is ephemeral)",
    )
    ytoken_sub = p_ytoken.add_subparsers(dest="youtube_token_action", required=True)
    p_ytoken_push = ytoken_sub.add_parser("push")
    p_ytoken_push.add_argument("--file", help="defaults to YOUTUBE_OAUTH_TOKEN_FILE in .env")

    p_test = sub.add_parser("test-draft",
                            help="classify and draft a reply to text you type")
    p_test.add_argument("text")
    p_test.add_argument("--platform", default="youtube", choices=ALL_PLATFORMS)
    p_test.add_argument("--author")

    return parser


HANDLERS = {
    "doctor": cmd_doctor,
    "run": cmd_run,
    "once": cmd_once,
    "dashboard": cmd_dashboard,
    "dispatch": cmd_dispatch,
    "queue": cmd_queue,
    "approve": cmd_approve,
    "reject": cmd_reject,
    "stats": cmd_stats,
    "log": cmd_log,
    "resume": cmd_resume,
    "block": cmd_block,
    "target": cmd_target,
    "youtube-token": cmd_youtube_token,
    "test-draft": cmd_test_draft,
}


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config()
    setup_logging(args.log_level or config.log_level)
    db = Database(config.db_path)
    try:
        return HANDLERS[args.command](args, config, db)
    except KeyboardInterrupt:
        print("\nInterrupted.")
        return 130
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
