"""Platform connectors."""

from typing import Dict

from ..config import Config
from ..db import Database
from .base import Connector, NotConfigured, PlatformError, ReplyResult

__all__ = [
    "Connector",
    "NotConfigured",
    "PlatformError",
    "ReplyResult",
    "build_connector",
    "build_enabled_connectors",
    "ALL_PLATFORMS",
]

ALL_PLATFORMS = ("youtube", "x", "facebook")


def build_connector(name: str, config: Config, db: Database) -> Connector:
    """Import lazily so a missing optional dependency only breaks its own platform."""
    if name == "youtube":
        from .youtube import YouTubeConnector

        return YouTubeConnector(config, db)
    if name == "x":
        from .x_twitter import XConnector

        return XConnector(config, db)
    if name == "facebook":
        from .facebook import FacebookConnector

        return FacebookConnector(config, db)
    raise ValueError("unknown platform %r" % name)


def build_enabled_connectors(config: Config, db: Database) -> Dict[str, Connector]:
    out = {}
    for name in config.enabled_platforms:
        out[name] = build_connector(name, config, db)
    return out
