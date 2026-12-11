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
NON_WORD_PATTERN = re.compile(r"[^a-z0-9]+")


def tokens(text: str) -> list[str]:
    decomposed = unicodedata.normalize("NFKD", text)
    visible = "".join(c for c in decomposed if unicodedata.category(c) not in IGNORED_CATEGORIES)
    return [token for token in NON_WORD_PATTERN.split(visible.lower()) if token]


def field_features(prefix: str, words: list[str]) -> set[str]:
    unigrams = {prefix + word for word in words}
    bigrams = {f"{prefix}{first}_{second}" for first, second in zip(words, words[1:])}
    return unigrams | bigrams


def features(title: str, url: str) -> set[str]:
    title_features = field_features("t:", tokens(title))
    try:
        path = unquote(urlsplit(url).path)
    except ValueError:
        # Indexing keeps a document whose URL can't be parsed, so its title is still judged.
        return title_features
    return title_features | field_features("p:", tokens(path))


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
