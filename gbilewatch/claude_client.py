"""Thin wrapper around the Anthropic SDK.

Supports two providers, chosen in .env:

  foundry   - Claude on Microsoft Foundry (Azure AI Foundry). `model` is the
              Azure deployment name.
  anthropic - the first-party Claude API.

The wrapper also handles a model-capability wrinkle: `output_config.effort`
is rejected with a 400 on Claude Sonnet 4.5 and other pre-4.6 models
("This model does not support the effort parameter"). The effort level is
therefore resolved per model, and a 400 naming the parameter is retried once
without it so a deployment change cannot take the agent down.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional, Type, TypeVar

import anthropic
from pydantic import BaseModel, ValidationError

from .config import LLMSettings

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


class ClaudeError(RuntimeError):
    """A structured call could not be completed."""


class ClaudeRefusal(ClaudeError):
    """The model declined to answer. Treated as "skip this post"."""


def build_sdk_client(llm: LLMSettings, timeout: float = 120.0,
                     max_retries: int = 3):
    """Construct the right SDK client for the configured provider."""
    if llm.provider == "foundry":
        kwargs: Dict[str, Any] = {
            "api_key": llm.api_key,
            "timeout": timeout,
            "max_retries": max_retries,
        }
        # `resource` and `base_url` are mutually exclusive in the SDK.
        if llm.resource:
            kwargs["resource"] = llm.resource
        elif llm.base_url:
            kwargs["base_url"] = llm.base_url
        else:
            raise ClaudeError(
                "Foundry provider needs AZURE_CLAUDE_ENDPOINT or "
                "AZURE_CLAUDE_RESOURCE in .env"
            )
        if not llm.api_key:
            raise ClaudeError("AZURE_CLAUDE_API_KEY is not set in .env")
        return anthropic.AnthropicFoundry(**kwargs)

    kwargs = {"timeout": timeout, "max_retries": max_retries}
    if llm.api_key:
        kwargs["api_key"] = llm.api_key
    return anthropic.Anthropic(**kwargs)


class ClaudeClient:
    def __init__(self, llm: Optional[LLMSettings] = None, api_key: str = "",
                 timeout: float = 120.0, max_retries: int = 3):
        self.llm = llm or LLMSettings(provider="anthropic", api_key=api_key)
        self._client = build_sdk_client(self.llm, timeout, max_retries)

    @property
    def provider(self) -> str:
        return self.llm.provider

    # ------------------------------------------------------------------ api
    def structured(
        self,
        schema: Type[T],
        system: str,
        user: str,
        model: str = "claude-opus-5",
        effort: Optional[str] = "high",
        max_tokens: int = 4096,
    ) -> T:
        """Ask Claude for a response matching `schema` and return it validated.

        `effort` may be None, for models that reject the parameter.
        """
        try:
            return self._parse(schema, system, user, model, effort, max_tokens)
        except anthropic.BadRequestError as exc:
            message = str(exc)
            if effort is not None and "effort" in message.lower():
                # The deployment does not accept effort after all. Retry once
                # without it, and say so loudly enough to get the config fixed.
                log.warning(
                    "model %r rejected the effort parameter; retrying without it. "
                    "Set effort to \"\" for this stage in config/settings.yaml.",
                    model,
                )
                return self._parse(schema, system, user, model, None, max_tokens)
            raise ClaudeError("bad request: %s" % message[:300]) from exc

    def _parse(
        self,
        schema: Type[T],
        system: str,
        user: str,
        model: str,
        effort: Optional[str],
        max_tokens: int,
    ) -> T:
        kwargs: Dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "output_format": schema,
        }
        if effort:
            kwargs["output_config"] = {"effort": effort}

        try:
            response = self._client.messages.parse(**kwargs)
        except anthropic.BadRequestError:
            raise
        except anthropic.AuthenticationError as exc:
            raise ClaudeError(
                "the API key was rejected (%s)" % self.llm.describe()
            ) from exc
        except anthropic.NotFoundError as exc:
            raise ClaudeError(
                "model/deployment %r was not found on %s" % (model, self.llm.describe())
            ) from exc
        except anthropic.RateLimitError as exc:
            raise ClaudeError("rate limited by the Claude API") from exc
        except anthropic.APIStatusError as exc:
            raise ClaudeError("Claude API error %s" % exc.status_code) from exc
        except anthropic.APIConnectionError as exc:
            raise ClaudeError("could not reach %s" % self.llm.describe()) from exc
        except TypeError:
            # An SDK without this `parse` signature: fall back to a raw
            # structured-output request and validate by hand.
            return self._structured_fallback(
                schema, system, user, model, effort, max_tokens
            )

        if getattr(response, "stop_reason", None) == "refusal":
            details = getattr(response, "stop_details", None)
            raise ClaudeRefusal(
                "model declined (%s)" % getattr(details, "category", "unspecified")
            )
        if getattr(response, "stop_reason", None) == "max_tokens":
            raise ClaudeError(
                "response hit max_tokens (%d) before finishing - raise "
                "max_tokens for this stage in config/settings.yaml" % max_tokens
            )

        parsed = getattr(response, "parsed_output", None)
        if parsed is None:
            raise ClaudeError("no parsed output in the response")
        return parsed

    # ------------------------------------------------------------- fallback
    def _structured_fallback(
        self,
        schema: Type[T],
        system: str,
        user: str,
        model: str,
        effort: Optional[str],
        max_tokens: int,
    ) -> T:
        output_config: Dict[str, Any] = {
            "format": {"type": "json_schema", "schema": _strict_schema(schema)}
        }
        if effort:
            output_config["effort"] = effort

        response = self._client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            output_config=output_config,
            messages=[{"role": "user", "content": user}],
        )
        if getattr(response, "stop_reason", None) == "refusal":
            raise ClaudeRefusal("model declined")

        text = ""
        for block in response.content:
            if block.type == "text":
                text = block.text
                break
        if not text:
            raise ClaudeError("empty response")
        try:
            return schema.model_validate(json.loads(text))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise ClaudeError("could not parse model output: %s" % exc) from exc

    # --------------------------------------------------------------- health
    def ping(self, model: str) -> str:
        """Smallest possible real call, for `gbilewatch doctor`."""
        response = self._client.messages.create(
            model=model,
            max_tokens=16,
            messages=[{"role": "user", "content": "Reply with exactly: OK"}],
        )
        served = getattr(response, "model", model)
        return "reachable (%s, served by %s)" % (self.llm.describe(), served)


def _strict_schema(schema: Type[BaseModel]) -> Dict[str, Any]:
    """Pydantic JSON schema, tightened for structured outputs."""
    raw = schema.model_json_schema()
    raw["additionalProperties"] = False
    if "required" not in raw:
        raw["required"] = sorted((raw.get("properties") or {}).keys())
    return raw
