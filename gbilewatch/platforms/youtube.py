"""YouTube Data API v3 connector.

Reads with an API key; writes need OAuth2 as the ministry channel.

Quota is the real constraint here, not rate limits. The default project
allowance is 10,000 units/day and the costs are lopsided:

    search.list          100 units   <- expensive, used sparingly
    videos.list            1 unit
    commentThreads.list    1 unit
    comments.list          1 unit
    comments.insert       50 units
    commentThreads.insert 50 units

So the connector searches a handful of configured queries, then does its real
work through the cheap comment endpoints, and every call is metered against a
budget held in the database.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import env
from ..db import Database
from ..models import Post, parse_iso
from .base import Connector, NotConfigured, PlatformError, ReplyResult

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]

COST_SEARCH = 100
COST_LIST = 1
COST_INSERT = 50


class YouTubeConnector(Connector):
    name = "youtube"

    def __init__(self, config, db: Database):
        super().__init__(config)
        self.db = db
        self.api_key = env("YOUTUBE_API_KEY")
        self.channel_id = env("YOUTUBE_MINISTRY_CHANNEL_ID")
        self.client_secrets = env("YOUTUBE_OAUTH_CLIENT_SECRETS")
        self.token_file = env("YOUTUBE_OAUTH_TOKEN_FILE")
        self._read_client = None
        self._write_client = None

    # ----------------------------------------------------------- api clients
    def _build(self, **kwargs):
        try:
            from googleapiclient.discovery import build
        except ImportError as exc:  # pragma: no cover
            raise NotConfigured(
                "google-api-python-client is not installed (pip install -r requirements.txt)"
            ) from exc
        return build("youtube", "v3", cache_discovery=False, **kwargs)

    @property
    def read_client(self):
        """API-key client for search and reads."""
        if self._read_client is None:
            if not self.api_key:
                # Fall back to the OAuth client if we have one - reads work
                # with user credentials too.
                if self._have_oauth_token():
                    self._read_client = self.write_client
                    return self._read_client
                raise NotConfigured("YOUTUBE_API_KEY is not set in .env")
            self._read_client = self._build(developerKey=self.api_key)
        return self._read_client

    @property
    def write_client(self):
        """OAuth2 client that posts as the ministry channel."""
        if self._write_client is None:
            self._write_client = self._build(credentials=self._credentials())
        return self._write_client

    # ---- OAuth credential storage -------------------------------------
    # On a serverless host the filesystem is ephemeral, so a refreshed token
    # written to disk is lost. The token therefore lives in the `kv` table,
    # with the local file and an env var as alternative sources:
    #
    #   1. YOUTUBE_OAUTH_TOKEN_JSON  - the whole JSON in one env var
    #   2. the kv table              - written by `gbilewatch youtube-token push`
    #   3. the local file            - what scripts/youtube_auth.py writes
    #
    # A refresh is persisted back to whichever durable stores are available.
    KV_TOKEN_KEY = "youtube_oauth_token"

    def _token_json(self) -> str:
        from .. config import env as _env

        inline = _env("YOUTUBE_OAUTH_TOKEN_JSON")
        if inline:
            return inline

        stored = self.db.get_kv(self.KV_TOKEN_KEY)
        if stored:
            return stored

        if self.token_file:
            path = Path(self.token_file)
            if path.exists():
                return path.read_text(encoding="utf-8")
        return ""

    def _save_token_json(self, payload: str) -> None:
        """Persist a refreshed token everywhere durable."""
        try:
            self.db.set_kv(self.KV_TOKEN_KEY, payload)
        except Exception as exc:  # pragma: no cover - storage hiccup
            log.warning("could not store the refreshed YouTube token: %s", exc)
        if self.token_file:
            try:
                path = Path(self.token_file)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(payload, encoding="utf-8")
            except OSError:
                # Read-only filesystem on a serverless host. The kv copy above
                # is the one that matters there.
                pass

    def _have_oauth_token(self) -> bool:
        return bool(self._token_json())

    def _credentials(self):
        try:
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials
        except ImportError as exc:  # pragma: no cover
            raise NotConfigured("google-auth is not installed") from exc

        payload = self._token_json()
        if not payload:
            raise NotConfigured(
                "No YouTube OAuth token available. Run "
                "`python scripts/youtube_auth.py` locally, then "
                "`python -m gbilewatch youtube-token push` to store it."
            )

        try:
            info = json.loads(payload)
        except ValueError as exc:
            raise PlatformError(
                "the stored YouTube OAuth token is not valid JSON", hard=True
            ) from exc

        creds = Credentials.from_authorized_user_info(info, SCOPES)
        if not creds.valid:
            if creds.expired and creds.refresh_token:
                creds.refresh(Request())
                self._save_token_json(creds.to_json())
            else:
                raise PlatformError(
                    "YouTube OAuth credentials are invalid - re-run "
                    "python scripts/youtube_auth.py",
                    hard=True,
                )
        return creds

    # ---------------------------------------------------------------- quota
    def _budget_left(self, for_reply: bool = False) -> int:
        allowance = int(self.settings.get("daily_quota_units", 9000))
        reserve = int(self.settings.get("reserve_units_for_replies", 1500))
        used = self.db.quota_used_today(self.name)
        if for_reply:
            return allowance - used
        return (allowance - reserve) - used

    def _spend(self, units: int, note: str) -> None:
        self.db.add_quota(self.name, units, note)

    def _can_spend(self, units: int, for_reply: bool = False) -> bool:
        return self._budget_left(for_reply=for_reply) >= units

    # ---------------------------------------------------------- api helpers
    def _execute(self, request, units: int, note: str):
        """Run a Google API request, meter it, and normalise the errors."""
        try:
            from googleapiclient.errors import HttpError
        except ImportError as exc:  # pragma: no cover
            raise NotConfigured("google-api-python-client is not installed") from exc

        try:
            result = request.execute()
        except HttpError as exc:
            status = getattr(getattr(exc, "resp", None), "status", None)
            detail = _http_error_detail(exc)
            # Quota exhaustion and permission problems need a human.
            hard = status in (401, 403) or "quotaExceeded" in detail
            self._spend(units, note + " (failed)")
            raise PlatformError(
                "YouTube %s failed: %s %s" % (note, status, detail),
                status=status,
                hard=hard,
            ) from exc
        except Exception as exc:
            raise PlatformError("YouTube %s failed: %s" % (note, exc)) from exc

        self._spend(units, note)
        return result

    # ------------------------------------------------------------- discovery
    def collect(self, since_iso: Optional[str]) -> List[Post]:
        posts: List[Post] = []
        seen_ids = set()

        def add(items: List[Post]) -> None:
            for item in items:
                key = (item.kind, item.platform_post_id)
                if key not in seen_ids:
                    seen_ids.add(key)
                    posts.append(item)

        # 1. Videos matching the configured search queries.
        add(self._collect_search_videos(since_iso))

        # 2. Comments on the videos those searches found, plus comments on our
        #    own channel's recent videos.
        add(self._collect_comments_for_videos(
            [p.platform_post_id for p in posts if p.kind == "video"]
        ))
        if self.settings.get("watch_own_channel_comments") and self.channel_id:
            add(self._collect_own_channel_comments())

        # 3. Anything a human put in config/targets.yaml.
        add(self._collect_targets())

        return posts

    def _collect_search_videos(self, since_iso: Optional[str]) -> List[Post]:
        queries = self.config.keywords.get("youtube_search_queries") or []
        per_query = int(self.settings.get("search_results_per_query", 25))
        order = self.settings.get("search_order", "date")
        out: List[Post] = []

        for query in queries:
            if not self._can_spend(COST_SEARCH):
                log.warning(
                    "YouTube quota budget exhausted; skipping remaining searches "
                    "(used %d today)", self.db.quota_used_today(self.name)
                )
                break
            params: Dict[str, Any] = {
                "part": "snippet",
                "q": query,
                "type": "video",
                "order": order,
                "maxResults": min(per_query, 50),
            }
            if since_iso:
                params["publishedAfter"] = since_iso
            data = self._execute(
                self.read_client.search().list(**params),
                COST_SEARCH,
                "search.list %r" % query,
            )
            for item in data.get("items", []):
                video_id = (item.get("id") or {}).get("videoId")
                snippet = item.get("snippet") or {}
                if not video_id:
                    continue
                title = snippet.get("title") or ""
                description = snippet.get("description") or ""
                out.append(
                    Post(
                        platform=self.name,
                        platform_post_id=video_id,
                        kind="video",
                        text=("%s\n\n%s" % (title, description)).strip(),
                        url="https://www.youtube.com/watch?v=%s" % video_id,
                        published_at=parse_iso(snippet.get("publishedAt")),
                        author_id=snippet.get("channelId") or "",
                        author_name=snippet.get("channelTitle") or "",
                        parent_title=title,
                        raw={"source": "search", "query": query},
                    )
                )
        return out

    def _collect_comments_for_videos(self, video_ids: List[str]) -> List[Post]:
        out: List[Post] = []
        for video_id in video_ids:
            if not self._can_spend(COST_LIST):
                break
            out.extend(self._comment_threads(video_id=video_id))
        return out

    def _collect_own_channel_comments(self) -> List[Post]:
        """Comments across the ministry's own channel.

        `allThreadsRelatedToChannelId` returns threads on all of a channel's
        videos in one call, which is far cheaper than walking each video.
        """
        if not self._can_spend(COST_LIST):
            return []
        return self._comment_threads(all_threads_channel_id=self.channel_id)

    def _comment_threads(
        self,
        video_id: Optional[str] = None,
        all_threads_channel_id: Optional[str] = None,
    ) -> List[Post]:
        params: Dict[str, Any] = {
            "part": "snippet,replies",
            "maxResults": 100,
            "order": "time",
            "textFormat": "plainText",
        }
        if video_id:
            params["videoId"] = video_id
            note = "commentThreads.list video=%s" % video_id
        else:
            params["allThreadsRelatedToChannelId"] = all_threads_channel_id
            note = "commentThreads.list channel=%s" % all_threads_channel_id

        try:
            data = self._execute(
                self.read_client.commentThreads().list(**params), COST_LIST, note
            )
        except PlatformError as exc:
            # Comments disabled on a video is a 403 for that video only, not a
            # reason to halt the platform.
            if exc.status == 403 and video_id:
                log.debug("comments unavailable for video %s", video_id)
                return []
            raise

        out: List[Post] = []
        for thread in data.get("items", []):
            top = ((thread.get("snippet") or {}).get("topLevelComment") or {})
            out.extend(self._comment_to_posts(top))
            for reply in ((thread.get("replies") or {}).get("comments") or []):
                out.extend(self._comment_to_posts(reply))
        return out

    def _comment_to_posts(self, comment: Dict[str, Any]) -> List[Post]:
        comment_id = comment.get("id")
        snippet = comment.get("snippet") or {}
        if not comment_id:
            return []
        video_id = snippet.get("videoId") or ""
        author_channel = (snippet.get("authorChannelId") or {}).get("value") or ""
        url = snippet.get("authorChannelUrl") or ""
        link = (
            "https://www.youtube.com/watch?v=%s&lc=%s" % (video_id, comment_id)
            if video_id
            else url
        )
        return [
            Post(
                platform=self.name,
                platform_post_id=comment_id,
                kind="comment",
                text=snippet.get("textOriginal") or snippet.get("textDisplay") or "",
                url=link,
                published_at=parse_iso(snippet.get("publishedAt")),
                author_id=author_channel,
                author_name=snippet.get("authorDisplayName") or "",
                parent_id=video_id,
                raw={"source": "commentThreads"},
            )
        ]

    def _collect_targets(self) -> List[Post]:
        """Pull comments from the specific videos/threads a human listed."""
        out: List[Post] = []
        for target in self.config.targets_for(self.name):
            if not target.id:
                continue
            if target.kind == "video":
                for post in self._comment_threads(video_id=target.id):
                    post.from_target = True
                    out.append(post)
            elif target.kind == "comment":
                post = self._fetch_comment(target.id)
                if post is not None:
                    post.from_target = True
                    out.append(post)
            else:
                log.warning(
                    "targets.yaml: unsupported youtube kind %r (use video or comment)",
                    target.kind,
                )
        return out

    def _fetch_comment(self, comment_id: str) -> Optional[Post]:
        if not self._can_spend(COST_LIST):
            return None
        data = self._execute(
            self.read_client.comments().list(
                part="snippet", id=comment_id, textFormat="plainText"
            ),
            COST_LIST,
            "comments.list id=%s" % comment_id,
        )
        items = data.get("items") or []
        if not items:
            return None
        posts = self._comment_to_posts(items[0])
        return posts[0] if posts else None

    # ---------------------------------------------------------------- write
    def reply(self, post_row, text: str) -> ReplyResult:
        """Reply to a comment, or add a top-level comment under a video."""
        if not self._can_spend(COST_INSERT, for_reply=True):
            raise PlatformError(
                "YouTube daily quota would be exceeded by this reply "
                "(used %d units today)" % self.db.quota_used_today(self.name),
                hard=False,
            )

        kind = post_row["kind"]
        target_id = post_row["platform_post_id"]

        if kind == "comment":
            body = {"snippet": {"parentId": target_id, "textOriginal": text}}
            data = self._execute(
                self.write_client.comments().insert(part="snippet", body=body),
                COST_INSERT,
                "comments.insert parent=%s" % target_id,
            )
            reply_id = data.get("id") or ""
            video_id = post_row["parent_id"] or ""
            url = (
                "https://www.youtube.com/watch?v=%s&lc=%s" % (video_id, reply_id)
                if video_id and reply_id
                else ""
            )
            return ReplyResult(reply_platform_id=reply_id, reply_url=url)

        if kind == "video":
            body = {
                "snippet": {
                    "videoId": target_id,
                    "topLevelComment": {"snippet": {"textOriginal": text}},
                }
            }
            data = self._execute(
                self.write_client.commentThreads().insert(part="snippet", body=body),
                COST_INSERT,
                "commentThreads.insert video=%s" % target_id,
            )
            thread_id = data.get("id") or ""
            top_id = (
                ((data.get("snippet") or {}).get("topLevelComment") or {}).get("id")
                or thread_id
            )
            url = "https://www.youtube.com/watch?v=%s&lc=%s" % (target_id, top_id)
            return ReplyResult(reply_platform_id=top_id, reply_url=url)

        raise PlatformError("cannot reply to YouTube item of kind %r" % kind)

    # --------------------------------------------------------------- health
    def self_check(self) -> str:
        if not self.api_key and not self._have_oauth_token():
            raise NotConfigured(
                "neither YOUTUBE_API_KEY nor a YouTube OAuth token is available"
            )
        data = self._execute(
            self.read_client.videos().list(part="id", chart="mostPopular", maxResults=1),
            COST_LIST,
            "self_check videos.list",
        )
        read_ok = "read ok" if "items" in data else "read returned no items"

        if self._have_oauth_token():
            try:
                self._credentials()
                write_ok = "write credentials ok"
            except Exception as exc:
                write_ok = "write credentials NOT usable (%s)" % exc
        else:
            write_ok = "no OAuth token yet - run scripts/youtube_auth.py to post replies"

        used = self.db.quota_used_today(self.name)
        allowance = int(self.settings.get("daily_quota_units", 9000))
        return "%s; %s; quota %d/%d units used today" % (
            read_ok, write_ok, used, allowance,
        )

    @property
    def own_account_id(self) -> str:
        return self.channel_id


def _http_error_detail(exc) -> str:
    """Pull the useful message out of a googleapiclient HttpError."""
    try:
        import json

        payload = json.loads(exc.content.decode("utf-8"))
        error = payload.get("error") or {}
        reasons = [e.get("reason", "") for e in error.get("errors", [])]
        return "%s %s" % (error.get("message", ""), " ".join(r for r in reasons if r)).strip()
    except Exception:
        return str(exc)[:300]
