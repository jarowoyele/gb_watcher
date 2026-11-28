"""Facebook Graph API connector.

Facebook has no public-post search, and has not had one since the Public Feed
API was retired. There is no compliant way to "search all of Facebook" for
mentions, so this connector reads only what the Page is actually entitled to:

  1. the ministry Page's own posts, and the comments under them
     GET /{page-id}/posts, GET /{post-id}/comments
  2. content that tags or mentions the Page
     GET /{page-id}/tagged
  3. Pages and Groups explicitly listed in .env that the Page has access to
     GET /{page-id}/feed, GET /{group-id}/feed

Writes:
  reply to a comment  -> POST /{comment-id}/comments
  comment on a post   -> POST /{post-id}/comments

Permissions needed on the Page token: pages_read_engagement,
pages_manage_engagement (to write comments), and pages_show_list. Reading
`/tagged` additionally needs pages_read_user_content. Group reading needs the
Groups API permissions and the app installed in the group.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import requests

from ..config import env, env_list
from ..db import Database
from ..models import Post, parse_iso
from .base import Connector, NotConfigured, PlatformError, ReplyResult

log = logging.getLogger(__name__)

TIMEOUT = 30


class FacebookConnector(Connector):
    name = "facebook"

    def __init__(self, config, db: Database):
        super().__init__(config)
        self.db = db
        self.token = env("FACEBOOK_PAGE_ACCESS_TOKEN")
        self.page_id = env("FACEBOOK_PAGE_ID")
        self.watch_pages = env_list("FACEBOOK_WATCH_PAGE_IDS")
        self.watch_groups = env_list("FACEBOOK_WATCH_GROUP_IDS")
        self.version = str(self.settings.get("graph_api_version", "v23.0"))
        self._session = requests.Session()

    @property
    def base(self) -> str:
        return "https://graph.facebook.com/%s" % self.version

    # ----------------------------------------------------------- http helper
    def _require_token(self) -> str:
        if not self.token:
            raise NotConfigured("FACEBOOK_PAGE_ACCESS_TOKEN is not set in .env")
        return self.token

    def _request(self, method: str, path: str, params: Optional[Dict[str, Any]] = None,
                 data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        params = dict(params or {})
        params["access_token"] = self._require_token()
        url = "%s/%s" % (self.base, path.lstrip("/"))
        try:
            response = self._session.request(
                method, url, params=params, data=data, timeout=TIMEOUT
            )
        except requests.RequestException as exc:
            raise PlatformError("Facebook request failed: %s" % exc) from exc

        if response.status_code >= 400:
            detail = _graph_error(response)
            # 190 = invalid/expired token, 200/10 = missing permission.
            hard = response.status_code in (401, 403) or detail.get("code") in (190, 200, 10)
            raise PlatformError(
                "Facebook API %s: %s" % (response.status_code, detail.get("message", "")),
                status=response.status_code,
                hard=hard,
            )
        try:
            return response.json()
        except ValueError as exc:
            raise PlatformError("Facebook returned non-JSON response") from exc

    def _paged(self, path: str, params: Dict[str, Any], limit: int) -> List[Dict[str, Any]]:
        """Follow Graph paging until `limit` items or the pages run out."""
        out: List[Dict[str, Any]] = []
        page_params = dict(params)
        page_params["limit"] = min(limit, 100)
        data = self._request("GET", path, params=page_params)
        while True:
            out.extend(data.get("data") or [])
            if len(out) >= limit:
                return out[:limit]
            next_url = ((data.get("paging") or {}).get("next"))
            if not next_url:
                return out
            try:
                response = self._session.get(next_url, timeout=TIMEOUT)
                if response.status_code >= 400:
                    return out
                data = response.json()
            except (requests.RequestException, ValueError):
                return out

    # ------------------------------------------------------------- discovery
    def collect(self, since_iso: Optional[str]) -> List[Post]:
        if not self.page_id:
            raise NotConfigured("FACEBOOK_PAGE_ID is not set in .env")

        sources = self.settings.get("sources", {}) or {}
        posts: List[Post] = []
        seen = set()

        def add(items: List[Post]) -> None:
            for item in items:
                if item.platform_post_id and item.platform_post_id not in seen:
                    seen.add(item.platform_post_id)
                    posts.append(item)

        if sources.get("own_posts", True):
            add(self._collect_own_posts())
        if sources.get("tagged", True):
            add(self._collect_tagged())
        if sources.get("watch_pages", True):
            for page_id in self.watch_pages:
                add(self._collect_feed(page_id, "page"))
        if sources.get("watch_groups", True):
            for group_id in self.watch_groups:
                add(self._collect_feed(group_id, "group"))
        add(self._collect_targets())
        return posts

    def _collect_own_posts(self) -> List[Post]:
        """Our own posts are not reply targets, but their comments are."""
        limit = int(self.settings.get("own_post_limit", 25))
        out: List[Post] = []
        try:
            rows = self._paged(
                "%s/posts" % self.page_id,
                {"fields": "id,message,created_time,permalink_url"},
                limit,
            )
        except PlatformError as exc:
            if exc.status == 403:
                log.warning("cannot read own Page posts: %s", exc)
                return out
            raise
        for row in rows:
            out.extend(self._collect_comments(row.get("id") or "",
                                              row.get("message") or ""))
        return out

    def _collect_tagged(self) -> List[Post]:
        """Posts elsewhere that tagged or mentioned the Page."""
        try:
            rows = self._paged(
                "%s/tagged" % self.page_id,
                {"fields": "id,message,created_time,permalink_url,from"},
                int(self.settings.get("own_post_limit", 25)),
            )
        except PlatformError as exc:
            # /tagged needs pages_read_user_content; a missing permission here
            # should not take the whole platform down.
            if exc.status in (400, 403):
                log.warning("cannot read /tagged (permission?): %s", exc)
                return []
            raise
        out = [self._row_to_post(row, kind="post") for row in rows]
        for row in rows:
            out.extend(self._collect_comments(row.get("id") or "",
                                              row.get("message") or ""))
        return [p for p in out if p is not None]

    def _collect_feed(self, container_id: str, label: str) -> List[Post]:
        try:
            rows = self._paged(
                "%s/feed" % container_id,
                {"fields": "id,message,created_time,permalink_url,from"},
                int(self.settings.get("own_post_limit", 25)),
            )
        except PlatformError as exc:
            log.warning("cannot read %s %s feed: %s", label, container_id, exc)
            return []
        out = [self._row_to_post(row, kind="post") for row in rows]
        for row in rows:
            out.extend(self._collect_comments(row.get("id") or "",
                                              row.get("message") or ""))
        return [p for p in out if p is not None]

    def _collect_comments(self, post_id: str, parent_message: str) -> List[Post]:
        if not post_id:
            return []
        limit = int(self.settings.get("comments_per_post_limit", 50))
        try:
            rows = self._paged(
                "%s/comments" % post_id,
                {
                    "fields": "id,message,created_time,from,permalink_url",
                    "filter": "stream",
                    "order": "reverse_chronological",
                },
                limit,
            )
        except PlatformError as exc:
            if exc.status in (400, 403):
                return []
            raise
        out: List[Post] = []
        for row in rows:
            post = self._row_to_post(row, kind="comment", parent_id=post_id,
                                     parent_title=parent_message[:120])
            if post is not None:
                out.append(post)
        return out

    def _row_to_post(self, row: Dict[str, Any], kind: str, parent_id: str = "",
                     parent_title: str = "") -> Optional[Post]:
        item_id = row.get("id")
        if not item_id:
            return None
        author = row.get("from") or {}
        return Post(
            platform=self.name,
            platform_post_id=str(item_id),
            kind=kind,
            text=row.get("message") or "",
            url=row.get("permalink_url") or "https://www.facebook.com/%s" % item_id,
            published_at=parse_iso(row.get("created_time")),
            author_id=str(author.get("id") or ""),
            author_name=str(author.get("name") or ""),
            parent_id=parent_id,
            parent_title=parent_title,
            raw={"source": kind},
        )

    def _collect_targets(self) -> List[Post]:
        out: List[Post] = []
        for target in self.config.targets_for(self.name):
            if not target.id:
                continue
            if target.kind == "post":
                for post in self._collect_comments(target.id, target.note):
                    post.from_target = True
                    out.append(post)
            elif target.kind == "comment":
                try:
                    row = self._request(
                        "GET", target.id,
                        params={"fields": "id,message,created_time,from,permalink_url"},
                    )
                except PlatformError as exc:
                    log.warning("cannot read target comment %s: %s", target.id, exc)
                    continue
                post = self._row_to_post(row, kind="comment")
                if post is not None:
                    post.from_target = True
                    out.append(post)
            else:
                log.warning(
                    "targets.yaml: unsupported facebook kind %r (use post or comment)",
                    target.kind,
                )
        return out

    # ---------------------------------------------------------------- write
    def reply(self, post_row, text: str) -> ReplyResult:
        """Both replying to a comment and commenting on a post use the same
        edge: POST /{object-id}/comments."""
        object_id = post_row["platform_post_id"]
        if post_row["kind"] not in ("comment", "post"):
            raise PlatformError(
                "cannot reply to Facebook item of kind %r" % post_row["kind"]
            )
        data = self._request(
            "POST", "%s/comments" % object_id, data={"message": text}
        )
        reply_id = str(data.get("id") or "")
        if not reply_id:
            raise PlatformError("Facebook accepted the request but returned no id")
        return ReplyResult(
            reply_platform_id=reply_id,
            reply_url="https://www.facebook.com/%s" % reply_id,
        )

    # --------------------------------------------------------------- health
    def self_check(self) -> str:
        self._require_token()
        if not self.page_id:
            raise NotConfigured("FACEBOOK_PAGE_ID is not set")
        me = self._request("GET", self.page_id, params={"fields": "id,name,fan_count"})
        notes = ["page %r ok" % me.get("name", "?")]
        try:
            self._request("GET", "%s/tagged" % self.page_id, params={"limit": 1})
            notes.append("/tagged readable")
        except PlatformError as exc:
            notes.append("/tagged NOT readable (%s)" % str(exc)[:80])
        if self.watch_pages:
            notes.append("%d watched page(s)" % len(self.watch_pages))
        if self.watch_groups:
            notes.append("%d watched group(s)" % len(self.watch_groups))
        return "; ".join(notes)

    @property
    def own_account_id(self) -> str:
        return self.page_id


def _graph_error(response) -> Dict[str, Any]:
    try:
        return (response.json() or {}).get("error") or {}
    except ValueError:
        return {"message": response.text[:200]}
