"""Keyword matching, normalisation and the duplicate-text hash."""

from gbilewatch.matching import (
    KeywordMatcher,
    caps_ratio,
    content_hash,
    count_links,
    normalize,
    sentence_count,
    similarity,
    unique_word_ratio,
)


def test_normalize_strips_accents_punctuation_and_homoglyphs():
    assert normalize("Gbilé  Akanni!!") == "gbile akanni"
    # Cyrillic 'е' is folded to Latin 'e', so pasted text still matches.
    assert normalize("Gbilе Akanni") == "gbile akanni"


def test_primary_and_variant_phrases_match(keywords):
    matcher = KeywordMatcher(keywords)
    assert matcher.matches("Bro Gbile Akanni's message blessed me")
    assert matcher.matches("listening to Gbille Akani this morning")
    assert matcher.matches("Peace House Gboko was wonderful")


def test_hashtags_match(keywords):
    matcher = KeywordMatcher(keywords)
    assert matcher.matches("#BroGbile thank you sir")


def test_weak_token_needs_context(keywords):
    """"Gbile" alone is an ordinary name and must not match on its own."""
    matcher = KeywordMatcher(keywords)
    assert not matcher.matches("Gbile is my cousin from Ibadan")
    assert matcher.matches("Gbile preached a powerful sermon today")


def test_unrelated_text_does_not_match(keywords):
    matcher = KeywordMatcher(keywords)
    assert not matcher.matches("who is akanni")
    assert not matcher.matches("")
    assert not matcher.matches("good morning everyone")


def test_exclusion_terms(keywords):
    matcher = KeywordMatcher(keywords)
    excluded, term = matcher.excluded("Buy crypto now! Gbile Akanni")
    assert excluded and term == "crypto"


def test_content_hash_ignores_rotating_links():
    """Spammers keep the body and change the URL."""
    assert content_hash("Great sermon http://a.com") == content_hash(
        "Great sermon http://b.com"
    )
    assert content_hash("one thing") != content_hash("another thing")


def test_similarity_detects_near_duplicates():
    assert similarity("thank you for sharing this", "thank you for sharing this") == 1.0
    assert similarity("thank you for sharing", "what time is the retreat") < 0.2


def test_sentence_count():
    assert sentence_count("One. Two.") == 2
    assert sentence_count("Just one") == 1
    assert sentence_count("") == 0


def test_text_statistics():
    assert count_links("see http://a.com and http://b.com") == 2
    assert caps_ratio("SHOUTING LOUDLY HERE") > 0.9
    assert unique_word_ratio("spam spam spam spam spam spam") < 0.4
