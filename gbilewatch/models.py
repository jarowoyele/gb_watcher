"""Plain data objects passed between pipeline stages."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional

# Classification categories. Kept as module constants so the classifier
# prompt, the config validation and the dashboard all agree on the spelling.
CAT_TESTIMONY = "testimony_or_praise"
CAT_QUESTION = "sincere_question"
CAT_SERMON_SHARE = "sermon_clip_or_share"
CAT_CRITICISM = "criticism_or_debate"
CAT_HATE = "hate_or_troll"
CAT_POLITICAL = "political_bait"
CAT_UNRELATED = "unrelated"

ALL_CATEGORIES = (
    CAT_TESTIMONY,
    CAT_QUESTION,
    CAT_SERMON_SHARE,
    CAT_CRITICISM,
    CAT_HATE,
    CAT_POLITICAL,
    CAT_UNRELATED,
)

# Categories that must never auto-post, regardless of configuration.
# A human decision is always required for these.
NEVER_AUTOPOST = (CAT_CRITICISM, CAT_QUESTION, CAT_HATE, CAT_POLITICAL, CAT_UNRELATED)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass
class Post:
    """A public post, video or comment we found that mentions the ministry."""

    platform: str                     # youtube | x | facebook
    platform_post_id: str             # the platform's own id
    kind: str                         # video | comment | tweet | post
    text: str
    url: str
    published_at: Optional[datetime]
    author_id: str = ""
    author_name: str = ""
    author_followers: Optional[int] = None
    # For a comment: the id of the video / post it sits under. Needed to build
    # the right reply call and to show the reviewer where it lives.
    parent_id: str = ""
    parent_title: str = ""
    # Set when the post came from config/targets.yaml rather than a search.
    from_target: bool = False
    matched_keywords: List[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    # Filled in once stored.
    db_id: Optional[int] = None

    @property
    def age_hours(self) -> Optional[float]:
        if self.published_at is None:
            return None
        return (utcnow() - self.published_at).total_seconds() / 3600.0

    def short(self, limit: int = 160) -> str:
        flat = " ".join(self.text.split())
        return flat if len(flat) <= limit else flat[: limit - 1] + "\u2026"


@dataclass
class Classification:
    category: str
    confidence: float
    reason: str
    # Whether an official link would genuinely help this person.
    resource_fits: bool = False
    suggested_resource_id: str = ""
    # Set by the classifier when the author appears to be a minor or the post
    # asks us to stop - belt and braces alongside the regex filters.
    looks_like_minor: bool = False
    asks_to_stop: bool = False
    model: str = ""

    @property
    def actionable(self) -> bool:
        return self.category not in (CAT_HATE, CAT_POLITICAL, CAT_UNRELATED)


@dataclass
class Draft:
    text: str
    resource_id: str = ""
    resource_url: str = ""
    model: str = ""
    # Soft warnings from the claim checker, shown to the reviewer.
    warnings: List[str] = field(default_factory=list)
    db_id: Optional[int] = None


@dataclass
class Decision:
    """The outcome of the decide stage for one post."""

    act: bool
    reason: str
    category: str = ""
    requires_human: bool = True
