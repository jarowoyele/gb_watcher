"""Configuration loading: .env for secrets, YAML for behaviour.

Secrets only ever come from the environment. The YAML files hold behaviour and
are re-read at the start of every poll cycle, so edits take effect without a
restart.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"

_ENV_LOADED = False


def load_env() -> None:
    global _ENV_LOADED
    if not _ENV_LOADED:
        load_dotenv(PROJECT_ROOT / ".env")
        _ENV_LOADED = True


def env(name: str, default: str = "") -> str:
    load_env()
    return (os.environ.get(name) or default).strip()


def env_bool(name: str, default: bool = False) -> bool:
    raw = env(name, "")
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


def env_list(name: str) -> List[str]:
    raw = env(name, "")
    return [part.strip() for part in raw.split(",") if part.strip()]


def _read_yaml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError("Missing config file: %s" % path)
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError("%s must contain a YAML mapping at the top level" % path)
    return data


@dataclass
class Resource:
    """An official link a reply may include."""

    id: str
    title: str
    url: str
    use_when: str
    ready: bool = False

    @property
    def usable(self) -> bool:
        """A resource is only usable once a human has filled in a real URL."""
        url = (self.url or "").strip()
        return (
            self.ready
            and bool(url)
            and not url.upper().startswith("TODO")
            and url.startswith(("http://", "https://"))
        )


@dataclass
class Target:
    """A specific post handed to the agent by a human."""

    platform: str
    kind: str
    id: str
    note: str = ""


@dataclass
class LLMSettings:
    """Where the Claude calls go.

    Two providers are supported:

      "foundry"   - Claude hosted on Microsoft Foundry (Azure AI Foundry).
                    Needs the resource name and an API key. The `model` sent
                    on each request is the Azure *deployment* name.
      "anthropic" - the first-party Claude API, needs ANTHROPIC_API_KEY.

    Switching between them is a one-line change in .env, which matters here
    because the deployment currently in use is near end-of-life.
    """

    provider: str = "anthropic"
    api_key: str = ""
    # Foundry only.
    resource: str = ""
    base_url: str = ""
    deployment: str = ""

    @property
    def configured(self) -> bool:
        if self.provider == "foundry":
            return bool(self.api_key and (self.resource or self.base_url))
        return True  # the SDK can resolve first-party credentials itself

    def describe(self) -> str:
        if self.provider == "foundry":
            return "Microsoft Foundry resource %r, deployment %r" % (
                self.resource or self.base_url, self.deployment,
            )
        return "first-party Claude API"


# Models that reject `output_config.effort` with a 400. Everything from
# Claude 4.6 onward accepts it; Sonnet 4.5, Haiku 4.5 and older do not.
# Verified against the live Foundry deployment:
#   "This model does not support the effort parameter."
_NO_EFFORT_SUBSTRINGS = (
    "sonnet-4-5", "haiku-4-5", "opus-4-1", "sonnet-3", "haiku-3", "opus-3",
    "sonnet-4-20", "opus-4-20",
)


def model_supports_effort(model: str) -> bool:
    """Whether `output_config.effort` may be sent for this model.

    Matched on the model string because a Foundry deployment name usually
    contains the underlying model name. A deployment named something opaque
    falls through to True, and a 400 from the API is handled at the call site.
    """
    name = (model or "").lower()
    return not any(token in name for token in _NO_EFFORT_SUBSTRINGS)


@dataclass
class Config:
    """The whole runtime configuration."""

    settings: Dict[str, Any]
    keywords: Dict[str, Any]
    resources: List[Resource]
    targets: List[Target]

    # ---- secrets / runtime flags (from the environment) ----
    anthropic_api_key: str = ""
    llm: LLMSettings = field(default_factory=LLMSettings)
    dry_run: bool = True
    db_path: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "gbilewatch.sqlite3")
    log_level: str = "INFO"

    # ---- convenience accessors ----
    def model_for(self, stage: str) -> str:
        """The model to use for "classify" or "draft".

        `model: auto` in settings.yaml - the shipped default - means "use the
        deployment named in .env", so the model lives in exactly one place.
        """
        configured = str(self.section(stage, "model", default="auto") or "auto").strip()
        if configured.lower() in ("", "auto", "default"):
            if self.llm.provider == "foundry":
                return self.llm.deployment or "claude-sonnet-4-5"
            return "claude-opus-5"
        return configured

    def effort_for(self, stage: str) -> Optional[str]:
        """The effort level for a stage, or None if the model rejects effort."""
        model = self.model_for(stage)
        if not model_supports_effort(model):
            return None
        value = self.section(stage, "effort", default="high")
        return str(value) if value else None

    def section(self, *keys: str, default: Any = None) -> Any:
        node: Any = self.settings
        for key in keys:
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        return node

    def platform_settings(self, platform: str) -> Dict[str, Any]:
        return self.section("platforms", platform, default={}) or {}

    def platform_enabled(self, platform: str) -> bool:
        return bool(self.platform_settings(platform).get("enabled"))

    @property
    def enabled_platforms(self) -> List[str]:
        return [
            name
            for name in ("youtube", "x", "facebook")
            if self.platform_enabled(name)
        ]

    def usable_resources(self) -> List[Resource]:
        return [r for r in self.resources if r.usable]

    def targets_for(self, platform: str) -> List[Target]:
        return [t for t in self.targets if t.platform == platform]


def load_config(config_dir: Optional[Path] = None) -> Config:
    """Read .env plus every YAML config file and return a Config."""
    load_env()
    directory = config_dir or CONFIG_DIR

    settings = _read_yaml(directory / "settings.yaml")
    keywords = _read_yaml(directory / "keywords.yaml")

    resources: List[Resource] = []
    resources_path = directory / "resources.yaml"
    if resources_path.exists():
        for entry in _read_yaml(resources_path).get("resources") or []:
            resources.append(
                Resource(
                    id=str(entry.get("id", "")),
                    title=str(entry.get("title", "")),
                    url=str(entry.get("url", "")),
                    use_when=str(entry.get("use_when", "")).strip(),
                    ready=bool(entry.get("ready")),
                )
            )

    targets: List[Target] = []
    targets_path = directory / "targets.yaml"
    if targets_path.exists():
        for entry in _read_yaml(targets_path).get("targets") or []:
            if not isinstance(entry, dict):
                continue
            targets.append(
                Target(
                    platform=str(entry.get("platform", "")).lower(),
                    kind=str(entry.get("kind", "")).lower(),
                    id=str(entry.get("id", "")),
                    note=str(entry.get("note", "")),
                )
            )

    db_path = _resolve_db_target()

    return Config(
        settings=settings,
        keywords=keywords,
        resources=resources,
        targets=targets,
        anthropic_api_key=env("ANTHROPIC_API_KEY"),
        llm=load_llm_settings(),
        dry_run=env_bool("GBILEWATCH_DRY_RUN", True),
        db_path=db_path,
        log_level=env("GBILEWATCH_LOG_LEVEL", "INFO").upper(),
    )


def _resolve_db_target():
    """Where state lives: a Postgres URL in production, a SQLite file locally.

    Checked in order, because each host names it differently: Neon and most
    others use DATABASE_URL, Vercel Postgres injects POSTGRES_URL, and the
    `_NON_POOLING` variants are what you want for schema work.
    """
    from .store import is_postgres_url

    for name in ("GBILEWATCH_DATABASE_URL", "DATABASE_URL", "POSTGRES_URL",
                 "POSTGRES_PRISMA_URL", "POSTGRES_URL_NON_POOLING"):
        value = env(name)
        if is_postgres_url(value):
            return value

    raw = env("GBILEWATCH_DB_PATH", "data/gbilewatch.sqlite3")
    if is_postgres_url(raw):
        return raw
    path = Path(raw)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path


def _resource_from_endpoint(endpoint: str) -> str:
    """Pull the resource name out of a Foundry endpoint URL.

    https://my-resource.services.ai.azure.com/anthropic/  ->  my-resource
    """
    text = (endpoint or "").strip()
    if not text:
        return ""
    from urllib.parse import urlparse

    host = urlparse(text if "//" in text else "https://" + text).netloc
    suffix = ".services.ai.azure.com"
    if host.endswith(suffix):
        return host[: -len(suffix)]
    return ""


def load_llm_settings() -> LLMSettings:
    """Work out which provider to call, from the environment.

    Azure is detected from the credentials being present, so the common case
    needs no extra switch. GBILEWATCH_LLM_PROVIDER overrides the detection.
    """
    load_env()

    azure_key = env("AZURE_CLAUDE_API_KEY") or env("ANTHROPIC_FOUNDRY_API_KEY")
    azure_endpoint = env("AZURE_CLAUDE_ENDPOINT") or env("ANTHROPIC_FOUNDRY_BASE_URL")
    azure_resource = env("AZURE_CLAUDE_RESOURCE") or env("ANTHROPIC_FOUNDRY_RESOURCE")
    azure_deployment = env("AZURE_CLAUDE_DEPLOYMENT")

    explicit = env("GBILEWATCH_LLM_PROVIDER").lower()
    if explicit in ("foundry", "azure"):
        provider = "foundry"
    elif explicit in ("anthropic", "first-party", "firstparty"):
        provider = "anthropic"
    elif azure_key and (azure_endpoint or azure_resource):
        provider = "foundry"
    else:
        provider = "anthropic"

    if provider == "foundry":
        resource = azure_resource or _resource_from_endpoint(azure_endpoint)
        # Pass base_url only when the resource name could not be derived -
        # the SDK rejects both together.
        return LLMSettings(
            provider="foundry",
            api_key=azure_key,
            resource=resource,
            base_url="" if resource else azure_endpoint,
            deployment=azure_deployment or "claude-sonnet-4-5",
        )

    return LLMSettings(provider="anthropic", api_key=env("ANTHROPIC_API_KEY"))
