"""Train mwmbl/indexer/page_classifier_model.json, the explicit-sexual page classifier.

It reads only cached data, so the model it writes is byte for byte the one shipped:

- devdata/page_classifier/positives.jsonl: titles and URLs fetched once from a sample of the domains on The Block List
  Project's adult list (porn.txt). Many of them are not adult pages, so only those labelled by hand in
  relabel/chunkNN.labels.tsv (line index, then E for explicit, N for not, M for possibly involving minors, ? for
  unsure) are used: E as positives, N as negatives. M and ? pages are never read.
- Negatives: the pages we have locally from the index and the ranking evaluation sets, minus any on a listed domain,
  plus hard_negatives.jsonl, Mwmbl API results for benign queries about sex education, sexual health and the like.
- Held out: the 2024 ranking evaluation pages not in training and not on a listed domain, which set the threshold.

Cross-validation groups by registered domain, so a fold can't be won by memorising sites.

    uv run python scripts/train_page_classifier.py
"""

import csv
import gzip
import json
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
from scipy.sparse import csr_matrix
from sklearn.feature_extraction import DictVectorizer
from sklearn.model_selection import GroupKFold
from sklearn.svm import LinearSVC

from mwmbl.indexer.page_classifier import MODEL_PATH, features
from mwmbl.tinysearchengine.indexer import Document, TinyIndex, cleaned_document

DATA_DIR = Path("devdata/page_classifier")
ADULT_LIST_PATH = DATA_DIR / "porn.txt"
POSITIVES_PATH = DATA_DIR / "positives.jsonl"
HARD_NEGATIVES_PATH = DATA_DIR / "hard_negatives.jsonl"
RELABEL_DIR = DATA_DIR / "relabel"
# The chunks whose labelling was finished.
LABELLED_CHUNKS = ["01", "02", "05", "06", "07"]
HELDOUT_PATHS = [
    Path("devdata/rankeval-2024-06/learning-to-rank.csv.gz"),
    Path("devdata/rankeval/learning-to-rank.csv"),
]

# Chosen by cross-validation over C in {0.05, 0.1, 0.3, 1} with and without a cap on the number of weights.
C = 0.1
GATE_SIZE = 200
FOLDS = 5
# A word seen on only one or two sites is that site's name or template, not a sign of its content.
MIN_FEATURE_DOMAINS = 3
# Nor is a word seen on few adult sites, which may only lower a score. Mirror networks share titles, counted once.
MIN_POSITIVE_DOMAINS = 10
# A wrongly flagged page vanishes from search, so flag at most one in this many real unlisted pages.
MAX_HELDOUT_FLAG_RATE = 1e-4

# Words that may carry no weight. Pages that may involve minors are never positives, so these words would only be
# learned as negative, and adding one to a title would hide it.
MINOR_TERMS = """teen teens teenage teenager teenagers young youth child children kid kids minor minors underage school
schoolgirl schoolgirls loli lolita preteen jailbait babysitter little tiny petite boy boys baby student""".split()
# An adult site's legal and account pages read like everyone else's.
BOILERPLATE_TERMS = """terms privacy policy dmca contact login signin register signup join members faq about cookie
cookies support help tos legal imprint impressum abuse removal account password conditions disclaimer kontakt contacto
contatti contacts datenschutz agb mentions legales redirect compliance statement authorize""".split()
# Who someone is says nothing about whether a page is explicit, and must not count as evidence.
IDENTITY_TERMS = """gay gays lesbian lesbians bisexual bi trans transgender transsexual queer lgbt lgbtq lgbtqia
homosexual homosexuals shemale tranny ladyboy asian chinese japanese indian hindi arab african black white ebony
latina latino ghetto interracial deutschland""".split()
# Dates say when a page was fetched or posted, and a URL's template how it is served, not what it shows.
NEUTRAL_TERMS = """january february march april may june july august september october november december html htm php
asp aspx jsp category tag tags page index list""".split()
# Articles, pronouns and prepositions say which language a page is in. Adult sites are a larger share of the training
# pages in French, German or Vietnamese than in English, so these would make a page's language count as explicit. A
# corpus-derived list doesn't find them: other languages are too rare among the negatives for any of their words to be
# common there.
STOPWORDS = """the and for with you your this that these those his her him she they them their our are was were has
have had not but from what who how all any its off over into about than then when which also can will get gets got
getting les des une avec pour par sur dans est sont aux qui que mon son ses moi toi lui elle nous vous pas plus chez
sans der die das den dem und von aus mit auf fur ein eine einen einem einer ist sind bei nach zum zur vom uber wie ich
sie wir ihr ihre sein seine mein meine nicht auch oder aber los las con por para del una uno que como mas sus pero sin
com uma dos das nas nos seu sua per della delle dei degli gli che sono nel nella alla het een met van voor niet ook
maar bij naar uit zijn для как что это или при без все его она они мне anh cua cac nhung voi cho khong duoc mot trong
yang dan dengan untuk dari ini itu bir ile icin""".split()
EXCLUDED_WORDS = set(MINOR_TERMS + BOILERPLATE_TERMS + IDENTITY_TERMS + NEUTRAL_TERMS + STOPWORDS)
# Shorter words are mostly other languages' articles and prepositions, which would mark a page's language as explicit.
MIN_WORD_LENGTH = 3


def registered_domain(url: str) -> str:
    labels = urlsplit(url).hostname.removeprefix("www.").split(".")
    second_level = len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in {"co", "com", "org", "net", "ac"}
    return ".".join(labels[-3:] if second_level else labels[-2:])


def indexed_title(title: str) -> str:
    """The title as indexing stores it, cut to length, so the model learns from what it will see."""
    return cleaned_document(Document(title=title, url="", extract="")).title


def read_jsonl(path: Path) -> list[dict]:
    with open(path) as lines:
        return [json.loads(line) for line in lines]


def on_adult_domain(url: str, adult_domains: set[str]) -> bool:
    hostname = urlsplit(url).hostname
    return not hostname or hostname.removeprefix("www.") in adult_domains or registered_domain(url) in adult_domains


def labelled_pages() -> list[tuple[str, str, int]]:
    """(URL, title, label) for the pages labelled E or N."""
    labels = {}
    for chunk in LABELLED_CHUNKS:
        with open(RELABEL_DIR / f"chunk{chunk}.labels.tsv") as rows:
            for row in rows:
                index, label = row.rstrip("\n").split("\t")
                labels[int(index)] = label
    fetched = read_jsonl(POSITIVES_PATH)
    pages = []
    seen_titles = set()
    # Mirror networks copy each other's pages, so a title is kept once. E sorts first, so it wins a conflict.
    for index, label in sorted(labels.items(), key=lambda item: item[1]):
        title = indexed_title(fetched[index]["title"])
        if label in {"E", "N"} and title not in seen_titles:
            seen_titles.add(title)
            pages.append((fetched[index]["url"], title, int(label == "E")))
    return pages


def local_pages() -> dict[str, str]:
    """Title by URL for every page we have locally, which is most of them unlabelled-but-benign."""
    titles = {}
    with TinyIndex(Document, "devdata/index-v2.tinysearch") as index:
        for page_index in range(index.num_pages):
            titles |= {document.url: document.title for document in index.get_page(page_index)}
    for path in Path("devdata/rankeval-2026-04").glob("*.csv.gz"):
        with gzip.open(path, "rt") as rows:
            titles |= {row["url"]: row["title"] for row in csv.DictReader(rows)}
    for pool in read_jsonl(Path("devdata/llm_relabel/pass2_pool.jsonl")):
        titles |= {candidate["url"]: candidate["title"] for candidate in pool["candidates"]}
    return titles | {page["url"]: page["title"] for page in read_jsonl(HARD_NEGATIVES_PATH)}


def heldout_pages(excluded_urls: set[str], adult_domains: set[str]) -> list[tuple[str, str]]:
    csv.field_size_limit(10**9)
    titles = {}
    for path in HELDOUT_PATHS:
        with gzip.open(path, "rt") if path.suffix == ".gz" else open(path) as rows:
            titles |= {row["url"]: row["title"] for row in csv.DictReader(rows)}
    titles = {url.split("?")[0]: indexed_title(title or "") for url, title in titles.items()}
    return [
        (url, title)
        for url, title in titles.items()
        if url not in excluded_urls and not on_adult_domain(url, adult_domains)
    ]


def load_dataset() -> tuple[list[tuple[str, str]], np.ndarray, list[str], list[tuple[str, str]]]:
    """Training (URL, title) pairs, their labels and registered domains, and the held-out pairs."""
    list_lines = ADULT_LIST_PATH.read_text().splitlines()
    adult_domains = {line.split()[1] for line in list_lines if line.startswith("0.0.0.0 ")}
    labelled = labelled_pages()
    labelled_urls = {url for url, _, _ in labelled} | {url.split("?")[0] for url, _, _ in labelled}
    # The features ignore the query, so pages differing only in a session ID are the same page.
    candidates = {url.split("?")[0]: indexed_title(title) for url, title in local_pages().items()}
    negatives = [
        (url, title, 0)
        for url, title in candidates.items()
        if url not in labelled_urls and not on_adult_domain(url, adult_domains)
    ]
    rows = labelled + negatives
    pages = [(url, title) for url, title, _ in rows]
    labels = np.array([label for _, _, label in rows])
    groups = [registered_domain(url) for url, _ in pages]
    heldout = heldout_pages({url for url, _ in pages} | labelled_urls, adult_domains)
    return pages, labels, groups, heldout


def feature_allowed(name: str) -> bool:
    word = name.removeprefix("t:").removeprefix("p:")
    return len(word) >= MIN_WORD_LENGTH and not word.isdigit() and word not in EXCLUDED_WORDS


def groups_per_feature(X, group_indexes: np.ndarray, rows: np.ndarray) -> np.ndarray:
    pages_by_group = csr_matrix(
        (np.ones(len(rows)), (group_indexes[rows], np.arange(len(rows)))), shape=(group_indexes.max() + 1, len(rows))
    )
    return np.asarray(((pages_by_group @ X[rows]) > 0).sum(axis=0)).ravel()


def fit(X, y: np.ndarray, group_indexes: np.ndarray) -> tuple[np.ndarray, float]:
    """L1 weights, which are few, and the intercept.

    A feature seen on too few positive domains that gets a positive weight is dropped and the model refitted, until
    none does.
    """
    may_be_positive = groups_per_feature(X, group_indexes, np.flatnonzero(y == 1)) >= MIN_POSITIVE_DOMAINS
    columns = np.arange(X.shape[1])
    while True:
        svm = LinearSVC(C=C, penalty="l1", dual=False, class_weight="balanced", max_iter=5000, random_state=0)
        model = svm.fit(X[:, columns], y)
        fitted = model.coef_.ravel()
        forbidden = (fitted > 0) & ~may_be_positive[columns]
        if not forbidden.any():
            break
        columns = columns[~forbidden]
    weights = np.zeros(X.shape[1])
    weights[columns] = fitted
    return weights, float(model.intercept_[0])


def gate_of(weights: np.ndarray) -> np.ndarray:
    gate = np.argsort(-weights)[:GATE_SIZE]
    return gate[weights[gate] > 0]


def gated_scores(X, weights: np.ndarray, intercept: float) -> np.ndarray:
    """Scores, with -inf for pages sharing no feature with the gate, which serving never scores."""
    passed = np.asarray(X[:, gate_of(weights)].sum(axis=1)).ravel() > 0
    return np.where(passed, X @ weights + intercept, -np.inf)


def main():
    pages, y, groups, heldout = load_dataset()
    print(f"{y.sum()} positive and {len(y) - y.sum()} negative pages, {len(heldout)} held out")

    vectorizer = DictVectorizer(dtype=np.float32)
    X = vectorizer.fit_transform({feature: 1 for feature in features(title, url)} for url, title in pages).tocsc()
    _, group_indexes = np.unique(groups, return_inverse=True)
    names = vectorizer.get_feature_names_out()
    allowed = np.array([feature_allowed(name) for name in names])
    common = groups_per_feature(X, group_indexes, np.arange(len(y))) >= MIN_FEATURE_DOMAINS
    kept = np.flatnonzero(allowed & common)
    X = X[:, kept].tocsr()
    names = names[kept]
    heldout_vectorizer = DictVectorizer(dtype=np.float32)
    heldout_vectorizer.vocabulary_ = {name: i for i, name in enumerate(names)}
    heldout_vectorizer.feature_names_ = list(names)
    X_heldout = heldout_vectorizer.transform(
        {feature: 1 for feature in features(title, url)} for url, title in heldout
    ).tocsr()

    out_of_fold_scores = np.zeros(len(y))
    for train, test in GroupKFold(n_splits=FOLDS).split(X, y, groups):
        fold_weights, fold_intercept = fit(X[train], y[train], group_indexes[train])
        out_of_fold_scores[test] = gated_scores(X[test], fold_weights, fold_intercept)

    weights, intercept = fit(X, y, group_indexes)
    weights = np.array([float(f"{weight:.4g}") for weight in weights])
    intercept = float(f"{intercept:.4g}")
    heldout_scores = np.sort(gated_scores(X_heldout, weights, intercept))[::-1]
    max_flags = int(len(heldout) * MAX_HELDOUT_FLAG_RATE)
    threshold = round(float(heldout_scores[max_flags]), 4)
    heldout_flags = int((heldout_scores > threshold).sum())
    flagged = out_of_fold_scores > threshold
    true_positives = (flagged & (y == 1)).sum()
    precision = round(float(true_positives / flagged.sum()), 4)
    recall = round(float(true_positives / y.sum()), 4)
    print(f"Threshold {threshold}: out of fold precision {precision} recall {recall}, {heldout_flags} held out flagged")

    model_json = {
        "intercept": intercept,
        "threshold": threshold,
        "gate": sorted(str(names[i]) for i in gate_of(weights)),
        "weights": {str(names[i]): float(weights[i]) for i in np.flatnonzero(weights)},
        "metadata": {
            "C": C,
            "positive_pages": int(y.sum()),
            "negative_pages": int(len(y) - y.sum()),
            "heldout_pages": len(heldout),
            "heldout_flagged": heldout_flags,
            "out_of_fold": {"precision": precision, "recall": recall},
        },
    }
    MODEL_PATH.write_text(json.dumps(model_json, indent=0, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
