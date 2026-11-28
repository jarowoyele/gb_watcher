"""Post-generation checks on a drafted reply.

Claude is instructed not to write these things, but instruction is not
enforcement: every draft is also mechanically checked here before a human ever
sees it. A banned-claim hit discards the draft outright and logs the attempt.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Pattern, Sequence

from .config import Config
from .matching import max_similarity, sentence_count

_URL_RE = re.compile(r"https?://\S+", re.I)


@dataclass
class SafetyVerdict:
    ok: bool
    # Hard failures - the draft is discarded.
    failures: List[str] = field(default_factory=list)
    # Soft flags - the draft goes through but the reviewer sees these.
    warnings: List[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        if self.ok:
            return "; ".join(self.warnings) if self.warnings else "clean"
        return "; ".join(self.failures)


def _compile(patterns: Sequence[str]) -> List[Pattern]:
    out = []
    for raw in patterns or []:
        try:
            out.append((raw, re.compile(raw)))
        except re.error:
            continue
    return out


class SafetyChecker:
    def __init__(self, config: Config):
        self.config = config
        claims = config.section("claims", default={}) or {}
        self.banned = _compile(claims.get("banned_patterns") or [])
        self.warn = _compile(claims.get("warn_patterns") or [])

        draft_cfg = config.section("draft", default={}) or {}
        self.max_sentences = int(draft_cfg.get("max_sentences", 2))
        self.max_chars = int(draft_cfg.get("max_chars", 400))
        self.max_similarity = float(draft_cfg.get("max_similarity", 0.72))

        self.allowed_urls = {r.url.strip() for r in config.usable_resources()}
        self.signature = str(
            config.section("identity", "signature", default="") or ""
        ).strip()

    def _core(self, body: str) -> str:
        """The reply without the parts the agent appends itself.

        The signature and any official link are added after drafting, so they
        must not count toward the sentence limit - otherwise a correct
        two-sentence reply is rejected for being three.
        """
        text = body.strip()
        if self.signature and text.endswith(self.signature):
            text = text[: -len(self.signature)].strip()
        text = _URL_RE.sub(" ", text)
        return text.strip().rstrip("-–— ").strip()

    def check(
        self,
        text: str,
        previous_texts: Optional[Sequence[str]] = None,
        allowed_url: str = "",
    ) -> SafetyVerdict:
        """Validate one drafted reply.

        `previous_texts` are recent replies and queued drafts - the draft must
        not be a near-copy of any of them. `allowed_url` is the single official
        link this draft is permitted to contain, if any.
        """
        verdict = SafetyVerdict(ok=True)
        body = (text or "").strip()

        if not body:
            verdict.failures.append("empty draft")
            verdict.ok = False
            return verdict

        # --- length (sentence count ignores the appended signature/link) ---
        if len(body) > self.max_chars:
            verdict.failures.append("too long (%d > %d chars)" % (len(body), self.max_chars))
        sentences = sentence_count(self._core(body))
        if sentences > self.max_sentences:
            verdict.failures.append(
                "too many sentences (%d > %d)" % (sentences, self.max_sentences)
            )

        # --- banned claims ---
        for raw, pattern in self.banned:
            match = pattern.search(body)
            if match:
                verdict.failures.append("banned claim %r" % match.group(0))

        # --- links: only a configured, ready official URL, and only one ---
        urls = _URL_RE.findall(body)
        permitted = {allowed_url.strip()} if allowed_url.strip() else set()
        permitted |= self.allowed_urls
        for url in urls:
            cleaned = url.rstrip(").,;!?”\"'")
            if cleaned not in permitted:
                verdict.failures.append("unapproved link %s" % cleaned)
        if len(urls) > 1:
            verdict.failures.append("more than one link")

        # --- first person as Bro Gbile ---
        if re.search(r"(?i)\bi,?\s+gbile\b", body) or re.search(
            r"(?i)\bas gbile akanni,? i\b", body
        ):
            verdict.failures.append("writes in Bro Gbile's own voice")

        # --- near-duplicate of something we already said ---
        if previous_texts:
            score, closest = max_similarity(body, previous_texts)
            if score >= self.max_similarity:
                verdict.failures.append(
                    "too similar to a previous reply (%.2f): %r"
                    % (score, closest[:60])
                )

        # --- soft warnings ---
        for raw, pattern in self.warn:
            match = pattern.search(body)
            if match:
                verdict.warnings.append("mentions %r" % match.group(0))

        verdict.ok = not verdict.failures
        return verdict
