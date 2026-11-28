"""Keyword matching and text normalisation.

Matching is deliberately conservative: a post has to clear one of three bars.

  1. a `primary` phrase or a `variants` misspelling appears, or
  2. a configured hashtag appears, or
  3. a `weak` token appears together with a `weak_context` word.

Rule 3 exists because "Gbile" and "Akanni" are ordinary Nigerian names and
"Peace House" is a very common building name - on their own they pull in a lot
of posts that have nothing to do with the ministry.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Dict, Iterable, List, Sequence, Tuple

# Homoglyphs seen in copy-pasted text (Cyrillic lookalikes, fullwidth forms).
_HOMOGLYPHS = {
    "а": "a",  # CYRILLIC SMALL LETTER A
    "е": "e",  # CYRILLIC SMALL LETTER IE
    "о": "o",  # CYRILLIC SMALL LETTER O
    "р": "p",  # CYRILLIC SMALL LETTER ER
    "с": "c",  # CYRILLIC SMALL LETTER ES
    "у": "y",  # CYRILLIC SMALL LETTER U
    "і": "i",  # CYRILLIC SMALL LETTER BYELORUSSIAN-UKRAINIAN I
    "һ": "h",  # CYRILLIC SMALL LETTER SHHA
    "’": "'",
    "‘": "'",
    "“": '"',
    "”": '"',
    "–": "-",
    "—": "-",
}

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
_MENTION_RE = re.compile(r"[@](\w{1,30})")
_HASHTAG_RE = re.compile(r"#(\w{1,60})", re.U)
_NON_WORD_RE = re.compile(r"[^a-z0-9#@\s]+")
_WS_RE = re.compile(r"\s+")


def normalize(text: str) -> str:
    """Lowercase, strip accents and homoglyphs, collapse punctuation.

    The result is what all keyword comparisons run against, so "Gbilé  Akanni!"
    and "gbile akanni" both reduce to the same string.
    """
    if not text:
        return ""
    out = unicodedata.normalize("NFKC", text)
    out = "".join(_HOMOGLYPHS.get(ch, ch) for ch in out)
    out = unicodedata.normalize("NFKD", out)
    out = "".join(ch for ch in out if not unicodedata.combining(ch))
    out = out.lower()
    out = _NON_WORD_RE.sub(" ", out)
    return _WS_RE.sub(" ", out).strip()


def content_hash(text: str) -> str:
    """Stable hash of normalised text, with URLs removed.

    Spammers rotate the link but keep the body, so stripping URLs first makes
    the hash catch more repeats.
    """
    stripped = _URL_RE.sub(" ", text or "")
    return hashlib.sha256(normalize(stripped).encode("utf-8")).hexdigest()


def _phrase_present(needle: str, haystack: str) -> bool:
    """Whole-word phrase containment on already-normalised strings."""
    needle = normalize(needle)
    if not needle:
        return False
    pattern = r"(?<![a-z0-9])" + re.escape(needle).replace(r"\ ", r"\s+") + r"(?![a-z0-9])"
    return re.search(pattern, haystack) is not None


def _as_list(value) -> List[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value]


class KeywordMatcher:
    """Built fresh from config each cycle, so edits to keywords.yaml apply at once."""

    def __init__(self, keywords: Dict[str, object]):
        self.primary = _as_list(keywords.get("primary"))
        self.variants = _as_list(keywords.get("variants"))
        self.hashtags = [h.lstrip("#") for h in _as_list(keywords.get("hashtags"))]
        self.weak = _as_list(keywords.get("weak"))
        self.weak_context = _as_list(keywords.get("weak_context"))
        self.exclude = _as_list(keywords.get("exclude"))

    # ------------------------------------------------------------------ api
    def excluded(self, text: str) -> Tuple[bool, str]:
        """True if the text hits a hard exclusion term."""
        norm = normalize(text)
        for term in self.exclude:
            if _phrase_present(term, norm):
                return True, term
        return False, ""

    def match(self, text: str) -> List[str]:
        """Return the keywords that matched, or [] if the post is not about us."""
        norm = normalize(text)
        if not norm:
            return []

        hits: List[str] = []

        for term in self.primary + self.variants:
            if _phrase_present(term, norm):
                hits.append(term)

        found_tags = {t.lower() for t in _HASHTAG_RE.findall(normalize(text))}
        for tag in self.hashtags:
            if normalize(tag).replace(" ", "") in {t.replace("_", "") for t in found_tags}:
                hits.append("#" + tag)

        if hits:
            return _dedupe(hits)

        # Weak token + context word.
        weak_hits = [t for t in self.weak if _phrase_present(t, norm)]
        if weak_hits:
            context_hits = [c for c in self.weak_context if _phrase_present(c, norm)]
            if context_hits:
                return _dedupe(weak_hits + ["ctx:" + context_hits[0]])

        return []

    def matches(self, text: str) -> bool:
        return bool(self.match(text))


def _dedupe(items: Iterable[str]) -> List[str]:
    seen = set()
    out = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


# ---------------------------------------------------------------- text stats
def count_links(text: str) -> int:
    return len(_URL_RE.findall(text or ""))


def count_mentions(text: str) -> int:
    return len(_MENTION_RE.findall(text or ""))


def count_hashtags(text: str) -> int:
    return len(_HASHTAG_RE.findall(text or ""))


def emoji_ratio(text: str) -> float:
    """Share of non-space characters that are emoji or symbols."""
    chars = [ch for ch in (text or "") if not ch.isspace()]
    if not chars:
        return 0.0
    symbols = sum(1 for ch in chars if unicodedata.category(ch) in ("So", "Sk", "Cs"))
    return symbols / float(len(chars))


def caps_ratio(text: str) -> float:
    letters = [ch for ch in (text or "") if ch.isalpha()]
    if len(letters) < 8:
        return 0.0
    return sum(1 for ch in letters if ch.isupper()) / float(len(letters))


def unique_word_ratio(text: str) -> float:
    """Low values mean a word is being repeated - typical of spam padding."""
    words = normalize(text).split()
    if len(words) < 5:
        return 1.0
    return len(set(words)) / float(len(words))


def similarity(a: str, b: str) -> float:
    """Jaccard overlap of word sets on normalised text, 0.0 - 1.0.

    Used to stop the agent sending near-identical replies. Word-set overlap
    beats a character ratio here because reordered boilerplate should still
    read as a duplicate.
    """
    wa = set(normalize(a).split())
    wb = set(normalize(b).split())
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / float(len(wa | wb))


def max_similarity(candidate: str, existing: Sequence[str]) -> Tuple[float, str]:
    """Highest similarity between candidate and any previous text."""
    best, best_text = 0.0, ""
    for other in existing:
        score = similarity(candidate, other)
        if score > best:
            best, best_text = score, other
    return best, best_text


def sentence_count(text: str) -> int:
    parts = [p for p in re.split(r"[.!?]+(?:\s|$)", (text or "").strip()) if p.strip()]
    return len(parts) or (1 if (text or "").strip() else 0)
