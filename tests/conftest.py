"""Shared test fixtures.

Nothing here touches a network. The Claude client and the platform connectors
are both stubbed, so the full pipeline can be exercised offline.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gbilewatch.config import Config, Resource, Target, load_config  # noqa: E402
from gbilewatch.db import Database  # noqa: E402
from gbilewatch.models import Post, utcnow  # noqa: E402
from gbilewatch.platforms.base import Connector, ReplyResult  # noqa: E402


@pytest.fixture
def settings() -> Dict[str, Any]:
    return yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))


@pytest.fixture
def keywords() -> Dict[str, Any]:
    return yaml.safe_load((ROOT / "config" / "keywords.yaml").read_text(encoding="utf-8"))


@pytest.fixture
def config(tmp_path, settings, keywords) -> Config:
    """The real shipped config, pointed at a temporary database."""
    return Config(
        settings=settings,
        keywords=keywords,
        resources=[],
        targets=[],
        anthropic_api_key="test-key",
        dry_run=True,
        db_path=tmp_path / "test.sqlite3",
    )


@pytest.fixture
def db(config) -> Database:
    database = Database(config.db_path)
    yield database
    database.close()


def make_post(**kwargs) -> Post:
    defaults = dict(
        platform="youtube",
        platform_post_id="c1",
        kind="comment",
        text="Bro Gbile Akanni's message on discipleship really blessed me today.",
        url="https://www.youtube.com/watch?v=abc&lc=c1",
        published_at=utcnow(),
        author_id="UC_viewer",
        author_name="A Viewer",
    )
    defaults.update(kwargs)
    return Post(**defaults)


class FakeClaude:
    """Stands in for ClaudeClient.

    Returns a canned classification and draft. `draft_text` can be set to
    something that fails safety checks, to exercise the retry path.
    """

    def __init__(self, category="testimony_or_praise", confidence=0.93,
                 draft_text="Thank you for sharing that - we are glad the teaching on discipleship spoke to you.",
                 resource_id="", asks_to_stop=False, looks_like_minor=False,
                 is_about=True, resource_fits=False):
        self.category = category
        self.confidence = confidence
        self.draft_text = draft_text
        self.resource_id = resource_id
        self.asks_to_stop = asks_to_stop
        self.looks_like_minor = looks_like_minor
        self.is_about = is_about
        self.resource_fits = resource_fits
        self.calls: List[str] = []
        # Successive draft texts, for testing the retry-after-rejection path.
        self.draft_queue: List[str] = []

    def structured(self, schema, system, user, model="claude-opus-5",
                   effort="high", max_tokens=4096):
        name = schema.__name__
        self.calls.append(name)
        if name == "ClassificationOut":
            return schema(
                category=self.category,
                confidence=self.confidence,
                reason="stubbed classification",
                is_about_gbile_akanni=self.is_about,
                resource_fits=self.resource_fits,
                suggested_resource_id=self.resource_id,
                looks_like_minor=self.looks_like_minor,
                asks_to_stop=self.asks_to_stop,
            )
        if name == "DraftOut":
            text = self.draft_queue.pop(0) if self.draft_queue else self.draft_text
            return schema(
                reply=text,
                resource_id=self.resource_id,
                reasoning_note="stubbed draft",
            )
        raise AssertionError("unexpected schema %s" % name)


class FakeConnector(Connector):
    """A connector that returns a fixed list of posts and records replies."""

    name = "youtube"

    def __init__(self, config, posts: Optional[List[Post]] = None,
                 fail_reply: Optional[Exception] = None):
        super().__init__(config)
        self._posts = posts or []
        self.replies: List[tuple] = []
        self.fail_reply = fail_reply

    def collect(self, since_iso=None) -> List[Post]:
        return list(self._posts)

    def reply(self, post_row, text: str) -> ReplyResult:
        if self.fail_reply is not None:
            raise self.fail_reply
        self.replies.append((post_row["platform_post_id"], text))
        return ReplyResult(
            reply_platform_id="reply-%d" % len(self.replies),
            reply_url="https://youtube.test/reply-%d" % len(self.replies),
        )

    def self_check(self) -> str:
        return "stub ok"

    @property
    def own_account_id(self) -> str:
        return "UC_ministry"


@pytest.fixture
def fake_claude() -> FakeClaude:
    return FakeClaude()


@pytest.fixture
def pipeline(config, db, fake_claude):
    from gbilewatch.pipeline import Pipeline

    pipe = Pipeline(config, db, claude=fake_claude)
    return pipe
