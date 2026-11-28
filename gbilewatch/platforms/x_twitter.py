"""X (Twitter) API v2 connector.

Reads  : GET /2/tweets/search/recent   - app-only bearer token
Writes : POST /2/tweets with a reply   - OAuth 1.0a user context

OAuth 1.0a is used for writes rather than OAuth 2.0 PKCE because this agent
posts as one fixed account that never changes. 1.0a credentials are issued once
in the developer portal and do not need a refresh loop.

Access note: recent search is only available on paid API tiers, and the volume
cap belongs to the tier, not to this code. The connector stays inside whatever
it is given by honouring `x-rate-limit-*` response headers and backing off on
429 rather than retrying.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import requests

from ..config import env
from ..db import Database
from ..models import Post, parse_iso
from .base import Connector, NotConfigured, PlatformError, ReplyResult

log = logging.getLogger(__name__)

API = "https://api.twitter.com/2"
TIMEOUT = 30


class XConnector(Connector):
    name = "x"

    def __init__(self, config, db: Database):
        super().__init__(config)
        self.db = db
        self.bearer = env("X_BEARER_TOKEN")
        self.api_key = env("X_API_KEY")
        self.api_secret = env("X_API_SECRET")
        self.access_token = env("X_ACCESS_TOKEN")
        self.access_secret = env("X_ACCESS_TOKEN_SECRET")
        self.user_id = env("X_MINISTRY_USER_ID")
        self._session = requests.Session()

    # ------------------------------------------------------------------ auth
    def _read_headers(self) -> Dict[str, str]:
        if not self.bearer:
            raise NotConfigured("X_BEARER_TOKEN is not set in .env")
        return {
            "Authorization": "Bearer %s" % self.bearer,
            "User-Agent": "GbileWatch/0.1",
        }

    def _oauth1(self):
        missing = [
            name
            for name, value in (
                ("X_API_KEY", self.api_key),
                ("X_API_SECRET", self.api_secret),
                ("X_ACCESS_TOKEN", self.access_token),
                ("X_ACCESS_TOKEN_SECRET", self.access_secret),
            )
            if not value
        ]
        if missing:
            raise NotConfigured("missing X write credentials: %s" % ", ".join(missing))
        try:
            from requests_oauthlib import OAuth1
        except ImportError as exc:  # pragma: no cover
            raise NotConfigured("requests-oauthlib is not installed") from exc
        return OAuth1(
            self.api_key,
            client_secret=self.api_secret,
            resource_owner_key=self.access_token,
            resource_owner_secret=self.access_secret,
        )

    # ----------------------------------------------------------- http helper
    def _request(self, method: str, path: str, **kwargs) -> Dict[str, Any]:
        url = API + path
        try:
            response = self._session.request(
                method, url, timeout=TIMEOUT, **kwargs
            )
        except requests.RequestException as exc:
            raise PlatformError("X request failed: %s" % exc) from exc

        if response.status_code == 429:
            reset = response.headers.get("x-rate-limit-reset", "")
            raise PlatformError(
                "X rate limit hit (resets at %s)" % reset, status=429, hard=True
            )
        if response.status_code in (401, 403):
            raise PlatformError(
                "X rejected the credentials: %s %s"
                % (response.status_code, response.text[:200]),
                status=response.status_code,
                hard=True,
            )
        if response.status_code >= 400:
            raise PlatformError(
                "X API %s: %s" % (response.status_code, response.text[:300]),
                status=response.status_code,
            )
        try:
            return response.json()
        except ValueError as exc:
            raise PlatformError("X returned non-JSON response") from exc

    # ------------------------------------------------------------- discovery
    def collect(self, since_iso: Optional[str]) -> List[Post]:
        posts: List[Post] = []
        seen = set()
        for query in self.config.keywords.get("x_search_queries") or []:
            for post in self._search(query, since_iso):
                if post.platform_post_id not in seen:
                    seen.add(post.platform_post_id)
                    posts.append(post)
        for post in self._collect_targets():
            if post.platform_post_id not in seen:
                seen.add(post.platform_post_id)
                posts.append(post)
        return posts

    def _search(self, query: str, since_iso: Optional[str]) -> List[Post]:
        params: Dict[str, Any] = {
            "query": query,
            "max_results": min(int(self.settings.get("max_results_per_query", 50)), 100),
            "tweet.fields": "created_at,author_id,public_metrics,lang,conversation_id,in_reply_to_user_id",
            "expansions": "author_id",
            "user.fields": "username,name,public_metrics,description,created_at",
        }
        if since_iso:
            # start_time must be RFC3339 and no more than 7 days back.
            params["start_time"] = since_iso

        data = self._request("GET", "/tweets/search/recent",
                             headers=self._read_headers(), params=params)
        users = {
            u["id"]: u for u in ((data.get("includes") or {}).get("users") or [])
        }
        out: List[Post] = []
        for tweet in data.get("data") or []:
            out.append(self._tweet_to_post(tweet, users))
        return out

    def _tweet_to_post(self, tweet: Dict[str, Any],
                       users: Dict[str, Dict[str, Any]]) -> Post:
        author_id = tweet.get("author_id") or ""
        user = users.get(author_id) or {}
        username = user.get("username") or ""
        followers = (user.get("public_metrics") or {}).get("followers_count")
        # The author's bio is useful to the minor heuristic, so it travels with
        # the post rather than being refetched later.
        return Post(
            platform=self.name,
            platform_post_id=tweet.get("id") or "",
            kind="tweet",
            text=tweet.get("text") or "",
            url=(
                "https://x.com/%s/status/%s" % (username, tweet.get("id"))
                if username
                else "https://x.com/i/status/%s" % tweet.get("id")
            ),
            published_at=parse_iso(tweet.get("created_at")),
            author_id=author_id,
            author_name=("%s (@%s)" % (user.get("name") or "", username)).strip(),
            author_followers=followers,
            raw={"bio": user.get("description") or "",
                 "conversation_id": tweet.get("conversation_id") or ""},
        )

    def _collect_targets(self) -> List[Post]:
        out: List[Post] = []
        ids = [t.id for t in self.config.targets_for(self.name)
               if t.kind in ("tweet", "post") and t.id]
        if not ids:
            return out
        # /2/tweets takes up to 100 ids in one call.
        for chunk_start in range(0, len(ids), 100):
            chunk = ids[chunk_start:chunk_start + 100]
            data = self._request(
                "GET", "/tweets",
                headers=self._read_headers(),
                params={
                    "ids": ",".join(chunk),
                    "tweet.fields": "created_at,author_id,public_metrics,conversation_id",
                    "expansions": "author_id",
                    "user.fields": "username,name,public_metrics,description",
                },
            )
            users = {u["id"]: u for u in ((data.get("includes") or {}).get("users") or [])}
            for tweet in data.get("data") or []:
                post = self._tweet_to_post(tweet, users)
                post.from_target = True
                out.append(post)
        return out

    # ---------------------------------------------------------------- write
    def reply(self, post_row, text: str) -> ReplyResult:
        tweet_id = post_row["platform_post_id"]
        payload = {"text": text, "reply": {"in_reply_to_tweet_id": tweet_id}}
        data = self._request(
            "POST", "/tweets",
            auth=self._oauth1(),
            json=payload,
            headers={"User-Agent": "GbileWatch/0.1"},
        )
        reply_id = ((data.get("data") or {}).get("id")) or ""
        if not reply_id:
            raise PlatformError("X accepted the request but returned no tweet id")
        return ReplyResult(
            reply_platform_id=reply_id,
            reply_url="https://x.com/i/status/%s" % reply_id,
        )

    # --------------------------------------------------------------- health
    def self_check(self) -> str:
        notes = []
        if not self.bearer:
            raise NotConfigured("X_BEARER_TOKEN is not set")
        data = self._request(
            "GET", "/tweets/search/recent",
            headers=self._read_headers(),
            params={"query": "\"Gbile Akanni\" -is:retweet", "max_results": 10},
        )
        found = len(data.get("data") or [])
        notes.append("recent search ok (%d results in the sample)" % found)

        try:
            self._oauth1()
            notes.append("write credentials present")
        except NotConfigured as exc:
            notes.append("write NOT configured (%s)" % exc)
        return "; ".join(notes)

    @property
    def own_account_id(self) -> str:
        return self.user_id
