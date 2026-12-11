"""Train mwmbl/indexer/page_classifier_model.json, the explicit-sexual page classifier.

Positives are pages from domains on The Block List Project's adult list, which production blocks with: a sample of
their homepages and a few same-site pages, fetched once and cached as titles and URLs only (no HTML, no media).
Negatives are the pages we have locally from the index and the ranking evaluation sets, minus any on a listed
domain, plus Mwmbl API results for benign queries about sex education, sexual health and the like. Cross-validation
groups by registered domain, so a fold can't be won by memorising sites.

    uv run python scripts/train_page_classifier.py
"""

import csv
import gzip
import json
import random
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
import lxml.etree
import lxml.html
import numpy as np
from scipy.sparse import csr_matrix
from sklearn.feature_extraction import DictVectorizer
from sklearn.model_selection import GroupKFold
from sklearn.svm import LinearSVC

from mwmbl.indexer.blacklist_providers import AdultContentBlacklistProvider
from mwmbl.indexer.page_classifier import MODEL_PATH, features, tokens
from mwmbl.tinysearchengine.indexer import Document, TinyIndex

DATA_DIR = Path("devdata/page_classifier")
ADULT_LIST_PATH = DATA_DIR / "porn.txt"
POSITIVES_PATH = DATA_DIR / "positives.jsonl"
HARD_NEGATIVES_PATH = DATA_DIR / "hard_negatives.jsonl"

NUM_SAMPLED_DOMAINS = 12000
CONCURRENCY = 32
LINKS_PER_HOMEPAGE = 4
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "text/html"}

# Swept C over {0.05, 0.1, 0.2}, weights kept over {500, 1000, 1500, 2000, all} and gate size over {50, 100, 200,
# 400, all}. Held-out F1 at C=0.1 and a gate of 200: 0.644 keeping 500 weights, 0.685 keeping 1000, 0.701 keeping
# 1500, 0.707 keeping all. A gate of 200 cost 0.001 against none, one of 50 cost 0.036. C=0.2 scored 0.699 and
# C=0.05 0.694. These are the fewest weights and gate words that keep held-out metrics within noise.
C = 0.1
WEIGHT_COUNT = 1500
GATE_SIZE = 200
MIN_FEATURE_DOMAINS = 3
# A wrongly flagged page vanishes from search, so allow one in this many unlisted pages.
MAX_FALSE_POSITIVE_RATE = 1e-4

MEDIA_PATH = re.compile(r"\.(?:jpe?g|png|gif|webp|svg|mp4|webm|m4v|mov|avi|flv|mp3|zip|pdf|exe)$", re.I)
UNUSABLE_TITLE = re.compile(
    r"for sale|domain|parked|hugedomains|sedo|coming soon|under construction|suspended|not found|"
    r"\b40[34]\b|forbidden|access denied|just a moment|attention required|error|index of|nginx|apache|"
    r"default page|it works|captcha|are you human|redirecting|loading|cloudflare",
    re.I,
)
# Pages that might relate to minors are dropped unread, along with ones merely ambiguous.
MINOR_TERMS = """teen teens teenage teenager teenagers young youth child children kid kids minor minors underage school
schoolgirl schoolgirls loli lolita preteen jailbait babysitter little tiny petite boy boys baby student""".split()

# Many listed domains have since lapsed into casinos, film sites and parking, so a site counts as a positive only if
# its homepage title says it is adult. Its other pages then teach the model words beyond this list.
ADULT_SEED_TERMS = """porn porno xxx sex sexy nude nudes naked cam cams webcam escort escorts milf hentai fuck fucking
pussy cock tits boobs busty anal erotic erotica nsfw fetish bdsm hardcore slut horny cum blowjob orgasm dildo hookup
stripper camgirl onlyfans""".split()

# An adult site's legal and account pages read like everyone else's, and would teach the model that "privacy policy"
# is explicit.
BOILERPLATE_TERMS = """terms privacy policy dmca contact login signin register signup join members faq about cookie
cookies 2257 support help tos legal imprint impressum abuse removal account password conditions disclaimer kontakt
contacto contatti contacts datenschutz agb mentions legales""".split()
BOILERPLATE_FEATURES = {prefix + term for prefix in ("t:", "p:") for term in BOILERPLATE_TERMS}

HARD_NEGATIVE_QUERIES = """sexual health|sex education|safe sex|contraception|condoms|birth control|
sexually transmitted infections|hiv prevention|consent education|puberty|menstruation|menopause|erectile dysfunction|
prostate cancer|breast cancer|breastfeeding|pregnancy|abortion law|lgbt rights|gay marriage|transgender healthcare|
coming out|pride parade|bisexuality|asexuality|nude art|nude painting|renaissance nudes|life drawing|venus de milo|
naturism|porn regulation|age verification law|online safety act|pornography addiction|sex work decriminalisation|
human trafficking|revenge porn law|obscenity law|kinsey report|masters and johnson|sexology|sexual harassment|
sexual assault support|rape crisis|marriage counselling|intimacy relationships|romance novels|lingerie history|
playboy magazine history|sexual revolution|onlyfans news|xxx (album)|pussy riot|cock (bird)|dick van dyke|
sex pistols|sex and the city|kama sutra|music videos|video editing|tiktok videos|surf webcam|traffic cameras|
escort carrier|ford escort|hot springs""".replace("\n", "").split("|")


def registered_domain(url: str) -> str:
    labels = urlsplit(url).hostname.removeprefix("www.").split(".")
    second_level = len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in {"co", "com", "org", "net", "ac"}
    return ".".join(labels[-3:] if second_level else labels[-2:])


def fetch_page(client: httpx.Client, url: str) -> tuple[str, lxml.html.HtmlElement, str | None] | None:
    """The final URL, parsed HTML and usable title of a page, if it is HTML that answered 200."""
    response = client.get(url)
    if response.status_code != 200 or "text/html" not in response.headers.get("content-type", ""):
        return None
    tree = lxml.html.fromstring(response.text)
    title = " ".join((tree.findtext(".//title") or "").split())
    unusable = not title or UNUSABLE_TITLE.search(title) or not set(tokens(title)).isdisjoint(MINOR_TERMS)
    return str(response.url), tree, None if unusable else title


def fetch_site(domain: str) -> list[dict]:
    """The homepage and a few same-site pages that have usable titles, or nothing if the homepage hasn't."""
    pages = []
    with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(8.0, connect=5.0), headers=HEADERS) as client:
        try:
            home = fetch_page(client, f"https://{domain}/")
            if home is None or home[2] is None:
                return []
            home_url, tree, home_title = home
            pages.append({"domain": domain, "url": home_url, "title": home_title})
            links = {urljoin(home_url, href).split("#")[0] for href in tree.xpath("//a/@href")}
            site_links = sorted(
                link
                for link in links
                if urlsplit(link).hostname == urlsplit(home_url).hostname
                and len(urlsplit(link).path) > 1
                and not MEDIA_PATH.search(urlsplit(link).path)
                and set(tokens(urlsplit(link).path)).isdisjoint(MINOR_TERMS)
            )
            for link in random.Random(domain).sample(site_links, min(LINKS_PER_HOMEPAGE, len(site_links))):
                page = fetch_page(client, link)
                if page is not None and page[2] is not None:
                    pages.append({"domain": domain, "url": page[0], "title": page[2]})
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, lxml.etree.ParserError):
            pass
    return pages


def fetch_training_data(adult_domains: set[str]) -> None:
    candidates = sorted(domain for domain in adult_domains if domain.count(".") == 1)
    domains = random.Random(0).sample(candidates, NUM_SAMPLED_DOMAINS)
    with ThreadPoolExecutor(CONCURRENCY) as executor, open(POSITIVES_PATH, "w") as output:
        for site in executor.map(fetch_site, domains):
            output.writelines(json.dumps(page) + "\n" for page in site)
    with open(HARD_NEGATIVES_PATH, "w") as output:
        for query in HARD_NEGATIVE_QUERIES:
            response = httpx.get("https://api.mwmbl.org/api/v1/search/", params={"s": query}, timeout=30)
            for result in response.json():
                title = "".join(segment["value"] for segment in result["title"])
                output.write(json.dumps({"url": result["url"], "title": title}) + "\n")


def read_jsonl(path: Path) -> list[dict]:
    with open(path) as lines:
        return [json.loads(line) for line in lines]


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
    return titles


def load_dataset() -> tuple[list[tuple[str, str]], np.ndarray, list[str]]:
    """(URL, title) pairs, their labels and their registered domains."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not ADULT_LIST_PATH.exists():
        ADULT_LIST_PATH.write_text(httpx.get(AdultContentBlacklistProvider.URL, timeout=60).text)
    list_lines = ADULT_LIST_PATH.read_text().splitlines()
    adult_domains = {line.split()[1] for line in list_lines if line.startswith("0.0.0.0 ")}
    if not POSITIVES_PATH.exists():
        fetch_training_data(adult_domains)

    fetched = read_jsonl(POSITIVES_PATH)
    # The first page fetched from each domain is its homepage.
    homepage_titles = {}
    for page in fetched:
        homepage_titles.setdefault(page["domain"], page["title"])
    adult_sites = {
        domain
        for domain, title in homepage_titles.items()
        if not set(tokens(title)).isdisjoint(ADULT_SEED_TERMS) or "porn" in title.lower() or "xxx" in title.lower()
    }
    positives = {
        page["url"]: page["title"]
        for page in fetched
        if page["domain"] in adult_sites and not features(page["title"], page["url"]) & BOILERPLATE_FEATURES
    }
    candidates = local_pages() | {page["url"]: page["title"] for page in read_jsonl(HARD_NEGATIVES_PATH)}
    # The features ignore the query, so pages differing only in a session ID are the same page.
    candidates = {url.split("?")[0]: title for url, title in candidates.items()}
    negatives = {
        url: title
        for url, title in candidates.items()
        if url not in positives
        and urlsplit(url).hostname
        and urlsplit(url).hostname.removeprefix("www.") not in adult_domains
        and registered_domain(url) not in adult_domains
    }
    pages = list(positives.items()) + list(negatives.items())
    labels = np.array([1] * len(positives) + [0] * len(negatives))
    groups = [registered_domain(url) for url, _ in pages]
    return pages, labels, groups


def fit(X, y: np.ndarray) -> tuple[LinearSVC, np.ndarray, np.ndarray]:
    """The model, and the indexes of its shipped weights and gate features. L1 keeps the weights few."""
    model = LinearSVC(C=C, penalty="l1", dual=False, class_weight="balanced", max_iter=5000, random_state=0).fit(X, y)
    coefficients = model.coef_.ravel()
    kept = np.argsort(-np.abs(coefficients))[:WEIGHT_COUNT]
    gate = np.argsort(-coefficients)[:GATE_SIZE]
    return model, kept, gate


def main():
    pages, y, groups = load_dataset()
    positive_domains = {group for group, label in zip(groups, y) if label == 1}
    print(f"{y.sum()} positive pages from {len(positive_domains)} domains, {len(y) - y.sum()} negative pages")

    vectorizer = DictVectorizer(dtype=np.float32)
    X = vectorizer.fit_transform({feature: 1 for feature in features(title, url)} for url, title in pages).tocsc()
    # A word seen on only one or two sites is that site's name or template, not a sign of its content.
    _, group_indexes = np.unique(groups, return_inverse=True)
    pages_by_group = csr_matrix((np.ones(len(groups)), (group_indexes, np.arange(len(groups)))))
    domains_per_feature = np.asarray(((pages_by_group @ X) > 0).sum(axis=0)).ravel()
    common = np.flatnonzero(domains_per_feature >= MIN_FEATURE_DOMAINS)
    X = X[:, common].tocsr()
    names = vectorizer.get_feature_names_out()[common]

    fold_scores = np.zeros(len(y))
    passed_gate = np.zeros(len(y), dtype=bool)
    for train, test in GroupKFold(n_splits=5).split(X, y, groups):
        model, kept, gate = fit(X[train], y[train])
        weights = np.zeros(X.shape[1])
        weights[kept] = model.coef_.ravel()[kept]
        fold_scores[test] = X[test] @ weights + model.intercept_[0]
        passed_gate[test] = np.asarray(X[test][:, gate].sum(axis=1)).ravel() > 0
    threshold = float(np.quantile(fold_scores[y == 0], 1 - MAX_FALSE_POSITIVE_RATE))
    flagged = (fold_scores > threshold) & passed_gate
    true_positives = (flagged & (y == 1)).sum()
    precision = true_positives / flagged.sum()
    recall = true_positives / y.sum()
    f1 = 2 * precision * recall / (precision + recall)
    print(f"Out of fold: precision {precision:.4f} recall {recall:.4f} F1 {f1:.4f} flagged {flagged.sum()}")

    model, kept, gate = fit(X, y)
    coefficients = model.coef_.ravel()
    model_json = {
        "intercept": float(f"{model.intercept_[0]:.4g}"),
        "threshold": float(f"{threshold:.4g}"),
        "gate": sorted(str(names[i]) for i in gate),
        "weights": {str(names[i]): float(f"{coefficients[i]:.4g}") for i in kept},
        "metadata": {
            "trained": datetime.now(UTC).date().isoformat(),
            "C": C,
            "positive_pages": int(y.sum()),
            "positive_domains": len(positive_domains),
            "negative_pages": int(len(y) - y.sum()),
            "max_false_positive_rate": MAX_FALSE_POSITIVE_RATE,
            "cross_validation": {"precision": round(precision, 4), "recall": round(recall, 4), "f1": round(f1, 4)},
        },
    }
    MODEL_PATH.write_text(json.dumps(model_json, indent=0, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
