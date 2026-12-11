"""A linear classifier that flags explicit sexual pages from their title and URL path.

It catches adult pages on sites the domain blocklists don't know, so it never looks at the
hostname: tokens from it would only memorise the domains the lists already cover. Training
(scripts/train_page_classifier.py) and indexing both use `features`, so they can't disagree.

A wrongly flagged page silently disappears from search, so the threshold is set for precision
rather than recall.
"""

import json
import re
import unicodedata
from pathlib import Path
from urllib.parse import unquote, urlsplit

MODEL_PATH = Path(__file__).parent / "page_classifier_model.json"

# Combining marks and format characters (zero-width spaces and joiners, soft hyphens), which
# would otherwise let an accent or an invisible character split a word.
IGNORED_CATEGORIES = {"Mn", "Cf"}
# Unicode words, so Cyrillic or Greek titles are tokenised too. A run of CJK is one token.
NON_WORD_PATTERN = re.compile(r"[\W_]+")

# Training drops the pages that mention these, so they must not be features either: a word
# seen only on negatives gets a negative weight, and adding it to a title would then hide it.
MINOR_TERMS = frozenset(
    """teen teens teenage teenager teenagers young youth child children kid kids minor minors underage school
    schoolgirl schoolgirls loli lolita preteen jailbait babysitter little tiny petite boy boys baby student""".split()
)
# An adult site's legal and account pages read like everyone else's. Training drops them too.
BOILERPLATE_TERMS = frozenset(
    """terms privacy policy dmca contact login signin register signup join members faq about cookie cookies
    support help tos legal imprint impressum abuse removal account password conditions disclaimer kontakt contacto
    contatti contacts datenschutz agb mentions legales redirect""".split()
)
# Who someone is says nothing about whether a page is explicit, and must not count as evidence.
IDENTITY_TERMS = frozenset(
    """gay gays lesbian lesbians bisexual bi trans transgender transsexual queer lgbt lgbtq lgbtqia homosexual
    homosexuals shemale tranny ladyboy""".split()
)
# Dates say when a page was fetched or posted, and a URL's template how it is served, not what it shows.
NEUTRAL_TERMS = frozenset(
    """january february march april may june july august september october november december html htm php asp aspx
    jsp category tag tags page index""".split()
)
EXCLUDED_TERMS = MINOR_TERMS | BOILERPLATE_TERMS | IDENTITY_TERMS | NEUTRAL_TERMS
# Shorter words are mostly other languages' articles and prepositions, which would mark a page's language as explicit.
MIN_WORD_LENGTH = 3


def tokens(text: str) -> list[str]:
    decomposed = unicodedata.normalize("NFKD", text)
    visible = "".join(c for c in decomposed if unicodedata.category(c) not in IGNORED_CATEGORIES)
    return [token for token in NON_WORD_PATTERN.split(visible.casefold()) if token]


def feature_words(text: str) -> list[str]:
    """The tokens that may be evidence: no excluded or short terms, and no numbers, which are mostly dates and IDs."""
    return [
        token
        for token in tokens(text)
        if len(token) >= MIN_WORD_LENGTH and token not in EXCLUDED_TERMS and not token.isdigit()
    ]


def field_features(prefix: str, words: list[str]) -> set[str]:
    unigrams = {prefix + word for word in words}
    bigrams = {f"{prefix}{first}_{second}" for first, second in zip(words, words[1:])}
    return unigrams | bigrams


def features(title: str, url: str) -> set[str]:
    title_features = field_features("t:", feature_words(title))
    try:
        path = unquote(urlsplit(url).path)
    except ValueError:
        # Indexing keeps a document whose URL can't be parsed, so its title is still judged.
        return title_features
    return title_features | field_features("p:", feature_words(path))


with open(MODEL_PATH) as model_file:
    MODEL = json.load(model_file)

WEIGHTS: dict[str, float] = MODEL["weights"]
INTERCEPT: float = MODEL["intercept"]
THRESHOLD: float = MODEL["threshold"]
# Most pages share no word with the gate, and are let through without being scored.
GATE = frozenset(MODEL["gate"])


def is_explicit(title: str, url: str) -> bool:
    page_features = features(title, url)
    if GATE.isdisjoint(page_features):
        return False
    page_score = INTERCEPT + sum(WEIGHTS.get(feature, 0.0) for feature in page_features)
    return page_score > THRESHOLD
