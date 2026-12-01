"""Standalone sample: connect to Claude the same way the agent does, and test it.

Run it on its own, no other part of GbileWatch needs to be running:

    python scripts/test_claude_connection.py

It does three checks, each one a little more realistic than the last:

  1. Basic connectivity  - the smallest possible request, proves the
     endpoint/key/deployment are reachable at all.
  2. A plain-text reply  - one ordinary message, no special features.
  3. A structured-output call - the actual shape the agent relies on for
     classification and drafting (a typed, validated JSON response). If this
     step fails but 1 and 2 pass, the connection is fine but the model or
     platform does not support structured outputs the way the agent needs.

It reuses `gbilewatch.config` and `gbilewatch.claude_client` directly, so a
pass here means the real agent can reach Claude too - this is not a separate
code path that could drift from what production uses.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import BaseModel, Field  # noqa: E402

from gbilewatch.claude_client import ClaudeClient, ClaudeError, ClaudeRefusal  # noqa: E402
from gbilewatch.config import load_config  # noqa: E402


class SentimentCheck(BaseModel):
    """A tiny schema, just to prove structured output works end to end."""

    sentiment: str = Field(description='One of: "positive", "neutral", "negative".')
    one_word_summary: str = Field(description="A single word summarising the text.")


def line(ok: bool, label: str, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print("  [%s] %s%s" % (mark, label, (" - " + detail) if detail else ""))


def main() -> int:
    config = load_config()

    print("GbileWatch - Claude connection test")
    print("=" * 60)
    print("Provider : %s" % config.llm.describe())
    print("Classify : model=%s effort=%s" % (
        config.model_for("classify"), config.effort_for("classify") or "(not sent)"
    ))
    print("Draft    : model=%s effort=%s" % (
        config.model_for("draft"), config.effort_for("draft") or "(not sent)"
    ))
    print()

    if not config.llm.configured:
        line(False, "credentials", "incomplete - check .env (see .env.example)")
        return 1

    try:
        client = ClaudeClient(llm=config.llm)
    except ClaudeError as exc:
        line(False, "build client", str(exc))
        return 1

    model = config.model_for("classify")
    all_ok = True

    # ---- 1. basic connectivity -------------------------------------------
    try:
        result = client.ping(model)
        line(True, "1. basic connectivity", result)
    except ClaudeError as exc:
        line(False, "1. basic connectivity", str(exc))
        all_ok = False
    except Exception as exc:  # the SDK's own exception types, surfaced raw
        line(False, "1. basic connectivity", "%s: %s" % (type(exc).__name__, exc))
        all_ok = False

    # ---- 2. a plain text reply --------------------------------------------
    try:
        response = client._client.messages.create(
            model=model,
            max_tokens=64,
            messages=[{
                "role": "user",
                "content": "In exactly five words, describe a sunrise.",
            }],
        )
        text = next((b.text for b in response.content if b.type == "text"), "")
        line(True, "2. plain text reply", repr(text.strip()))
    except Exception as exc:
        line(False, "2. plain text reply", "%s: %s" % (type(exc).__name__, exc))
        all_ok = False

    # ---- 3. structured output, the shape the agent actually relies on ----
    try:
        parsed = client.structured(
            schema=SentimentCheck,
            system="Classify the sentiment of the text you are given.",
            user="Bro Gbile Akanni's message on brokenness really blessed me, thank you sir.",
            model=model,
            effort=config.effort_for("classify"),
            max_tokens=512,
        )
        line(True, "3. structured output",
             "sentiment=%r summary=%r" % (parsed.sentiment, parsed.one_word_summary))
    except ClaudeRefusal as exc:
        line(False, "3. structured output", "model refused: %s" % exc)
        all_ok = False
    except ClaudeError as exc:
        line(False, "3. structured output", str(exc))
        all_ok = False
    except Exception as exc:
        line(False, "3. structured output", "%s: %s" % (type(exc).__name__, exc))
        all_ok = False

    print()
    if all_ok:
        print("All checks passed. Claude is reachable and ready for the agent to use.")
        return 0

    print("At least one check failed - see above. Common causes:")
    print("  - the Azure deployment name in AZURE_CLAUDE_DEPLOYMENT no longer exists")
    print("    (claude-sonnet-4-5 reached end-of-life on 2026-11-30)")
    print("  - the API key was rotated or revoked")
    print("  - the resource/endpoint URL is wrong")
    print("Run `python -m gbilewatch doctor` for the full configuration check.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
