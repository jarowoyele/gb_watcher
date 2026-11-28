"""The connector interface every platform implements.

Two responsibilities only: hand the pipeline a list of Posts, and post one
reply. Everything else - filtering, classification, limits, logging - is
platform independent and lives outside these classes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from ..config import Config
from ..models import Post


class PlatformError(RuntimeError):
    """A platform API call failed.

    `status` carries the HTTP status where there was one, so the circuit
    breaker can tell a 429 from a transient network blip. `hard` marks an
    error that must stop the platform until a human intervenes - a revoked
    token, a permissions change, a spam warning.
    """

    def __init__(self, message: str, status: Optional[int] = None, hard: bool = False):
        super().__init__(message)
        self.status = status
        self.hard = hard


class NotConfigured(PlatformError):
    """Credentials for this platform are missing or incomplete."""

    def __init__(self, message: str):
        super().__init__(message, hard=True)


@dataclass
class ReplyResult:
    """What came back from a successful reply."""

    reply_platform_id: str
    reply_url: str = ""


class Connector:
    name = "base"

    def __init__(self, config: Config):
        self.config = config
        self.settings = config.platform_settings(self.name)

    # ------------------------------------------------------------ discovery
    def collect(self, since_iso: Optional[str]) -> List[Post]:
        """Return candidate posts published since `since_iso`.

        Implementations should return everything they found without filtering
        on keywords - the shared filter stage does that, so that one place
        decides what counts as a match on every platform.
        """
        raise NotImplementedError

    # ---------------------------------------------------------------- write
    def reply(self, post_row, text: str) -> ReplyResult:
        """Post `text` as a reply to the stored post row. Must raise
        PlatformError on failure rather than returning a sentinel."""
        raise NotImplementedError

    # --------------------------------------------------------------- health
    def self_check(self) -> str:
        """Verify credentials and return a one-line human-readable status.

        Called by `gbilewatch doctor`. Should raise NotConfigured when
        credentials are absent, and PlatformError when they are present but
        rejected.
        """
        raise NotImplementedError

    # --------------------------------------------------------------- shared
    @property
    def own_account_id(self) -> str:
        """The ministry's own account id on this platform, so the agent never
        replies to itself."""
        return ""
