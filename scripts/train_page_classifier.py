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
from itertools import islice
from pathlib import Path
from typing import Iterable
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
from mwmbl.indexer.page_classifier import BOILERPLATE_TERMS, MINOR_TERMS, MODEL_PATH, features, tokens
from mwmbl.tinysearchengine.indexer import Document, TinyIndex, cleaned_document

DATA_DIR = Path("devdata/page_classifier")
ADULT_LIST_PATH = DATA_DIR / "porn.txt"
POSITIVES_PATH = DATA_DIR / "positives.jsonl"
HARD_NEGATIVES_PATH = DATA_DIR / "hard_negatives.jsonl"

NUM_SAMPLED_DOMAINS = 12000
CONCURRENCY = 32
LINKS_PER_HOMEPAGE = 4
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "text/html"}
# Enough for the <title> and the links of any page; a site streaming more is cut off.
MAX_PAGE_BYTES = 2_000_000
CHUNK_BYTES = 65_536

# Swept on held-out F1 with an earlier feature set: C=0.05 and 0.2 scored lower, keeping fewer weights cost 0.02 or
# more, and a gate of 200 cost 0.001 against none. These are the fewest weights and gate words within noise.
C = 0.1
WEIGHT_COUNT = 1500
GATE_SIZE = 200
# A word seen on only one or two sites is that site's name or template, not a sign of its content.
MIN_FEATURE_DOMAINS = 3
# Nor is a word seen on few adult sites, which may only lower a score: tanzania, from one site's mirrors, did not.
# Mirror networks share titles, which are counted once.
MIN_POSITIVE_DOMAINS = 10
# A wrongly flagged page vanishes from search, so allow one in this many unlisted pages.
MAX_FALSE_POSITIVE_RATE = 1e-4

MEDIA_PATH = re.compile(r"\.(?:jpe?g|png|gif|webp|svg|mp4|webm|m4v|mov|avi|flv|mp3|zip|pdf|exe)$", re.I)
UNUSABLE_TITLE = re.compile(
    r"for sale|domain|parked|hugedomains|sedo|coming soon|under construction|suspended|not found|"
    r"\b40[34]\b|forbidden|access denied|just a moment|attention required|error|index of|nginx|apache|"
    r"default page|it works|captcha|are you human|redirecting|loading|cloudflare",
    re.I,
)
# Many listed domains have since lapsed into casinos, film sites and parking, so a site counts as a positive only if
# its homepage title says it is adult. Its other pages then teach the model words beyond this list.
ADULT_SEED_TERMS = """porn porno xxx sex sexy nude nudes naked cam cams webcam escort escorts milf hentai fuck fucking
pussy cock tits boobs busty anal erotic erotica nsfw fetish bdsm hardcore slut horny cum blowjob orgasm dildo hookup
stripper camgirl onlyfans""".split()

# Benign pages whose words overlap adult sites', including video, photo and webcam sites and LGBT topics. Most local
# pages are English, so pages in other languages are fetched too, or their function words would mark adult sites.
HARD_NEGATIVE_QUERIES = """sexual health|sex education|safe sex|contraception|condoms|birth control|
sexually transmitted infections|hiv prevention|consent education|puberty|menstruation|menopause|erectile dysfunction|
prostate cancer|breast cancer|breastfeeding|pregnancy|abortion law|lgbt rights|gay marriage|transgender healthcare|
coming out|pride parade|bisexuality|asexuality|nude art|nude painting|life drawing|venus de milo|
naturism|porn regulation|age verification law|online safety act|pornography addiction|sex work decriminalisation|
human trafficking|revenge porn law|obscenity law|kinsey report|masters and johnson|sexology|sexual harassment|
sexual assault support|rape crisis|marriage counselling|intimacy relationships|romance novels|
playboy magazine history|sexual revolution|onlyfans news|xxx (album)|pussy riot|dick van dyke|
sex pistols|sex and the city|kama sutra|music videos|video editing|tiktok videos|surf webcam|traffic cameras|
escort carrier|ford escort|hot springs|cooking videos|yoga videos|workout videos|funny cat videos|
baby videos|wildlife videos|safari videos|travel videos|video editor|video hosting|free stock videos|stock footage|
stock photos|free photos|wedding photos|baby photos|photo gallery|photography portfolio|live webcam|city webcam|
beach webcam|bird nest cam|weather camera|live stream|peertube|vimeo|dailymotion|video tutorials|music video|
movie trailers|hd wallpapers|model agency|fashion models|swimwear|bikini fashion|lingerie shop|massage therapy|
dating advice|online dating|gay pride|lesbian history|gay bars|lgbt youth support|trans rights|queer cinema|
gay film festival|lesbian books|bisexual visibility|drag queens|same sex marriage|gay travel|hot yoga|
hot sauce|hot tub|hottest chili|sexy fish|nude beach|naked chef|adult education|adult coloring books|
xxl clothing|anal fissure|cock ring hardware|breast pump|nipple piercing|erotic literature|strip club ordinance|
cam belt|cam lock|webcam software|amateur radio|amateur astronomy|asian recipes|latina magazine|ebony wood|
mature trees|granny flat|dirty laundry|horny toad|beaver dam|great tit|blue tit|
ski webcams|mountain webcams|snow report webcams|harbour webcam|weather cams|traffic cams|onthesnow|bergfex|
onlyfans creators|adult industry news|porn star interview|fetish fashion|
hentai anime history|sex scene film criticism|sex education policy|
kostenlos herunterladen|nachrichten|wetter|rezepte|fußball|für windows|gratis download|notícias brasil|
receitas|futebol|vídeos em alta|recetas de cocina|noticias|películas gratis|videos de música|actualités|
recettes de cuisine|vidéos gratuites|notizie|ricette|video gratis|nieuws|recepten|haberler|yemek tarifleri|
ücretsiz indir|wiadomości|przepisy|новости|рецепты|видео|погода|nyheter|recept|tin tức|berita|resep|
zprávy|ニュース|新闻|뉴스|política|economia|esportes|deportes|saúde|salud|educação|cultura|música|cine|tecnologia|
politique|wirtschaft|kultur|sport|gezondheid|economia italiana""".replace("\n", "").split("|")


def registered_domain(url: str) -> str:
    labels = urlsplit(url).hostname.removeprefix("www.").split(".")
    second_level = len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in {"co", "com", "org", "net", "ac"}
    return ".".join(labels[-3:] if second_level else labels[-2:])


def fetch_page(client: httpx.Client, url: str) -> tuple[str, lxml.html.HtmlElement, str | None] | None:
    """The final URL, parsed HTML and usable title of a page, if it is HTML that answered 200.

    Pages that might relate to minors are given no title, so they are never kept, along with ones merely ambiguous.
    """
    with client.stream("GET", url) as response:
        if response.status_code != 200 or "text/html" not in response.headers.get("content-type", ""):
            return None
        body = b"".join(islice(response.iter_bytes(CHUNK_BYTES), MAX_PAGE_BYTES // CHUNK_BYTES))
    html = body.decode(response.charset_encoding or "utf-8", errors="replace")
    tree = lxml.html.fromstring(html)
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


def write_jsonl_atomically(path: Path, rows: Iterable[dict]) -> None:
    """Write the rows to a temporary file first, so a crash leaves no partial file that later runs would trust."""
    temporary_path = path.with_suffix(".tmp")
    with open(temporary_path, "w") as output:
        output.writelines(json.dumps(row) + "\n" for row in rows)
    temporary_path.replace(path)


def fetch_positives(adult_domains: set[str]) -> None:
    candidates = sorted(domain for domain in adult_domains if domain.count(".") == 1)
    domains = random.Random(0).sample(candidates, NUM_SAMPLED_DOMAINS)
    with ThreadPoolExecutor(CONCURRENCY) as executor:
        write_jsonl_atomically(POSITIVES_PATH, (page for site in executor.map(fetch_site, domains) for page in site))


def search_results(query: str) -> Iterable[dict]:
    response = httpx.get("https://api.mwmbl.org/api/v1/search/", params={"s": query}, timeout=30)
    response.raise_for_status()
    for result in response.json():
        yield {"url": result["url"], "title": "".join(segment["value"] for segment in result["title"])}


def indexed_title(title: str) -> str:
    """The title as indexing stores it, cut to length, so the model learns from what it will see."""
    return cleaned_document(Document(title=title, url="", extract="")).title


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
        fetch_positives(adult_domains)
    if not HARD_NEGATIVES_PATH.exists():
        write_jsonl_atomically(
            HARD_NEGATIVES_PATH, (page for query in HARD_NEGATIVE_QUERIES for page in search_results(query))
        )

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
    # Mirror networks copy each other's pages, so a title is kept once, from the first site that has it.
    url_by_title = {}
    for page in fetched:
        page_words = set(tokens(page["title"])) | set(tokens(urlsplit(page["url"]).path))
        if page["domain"] in adult_sites and page_words.isdisjoint(BOILERPLATE_TERMS):
            url_by_title.setdefault(indexed_title(page["title"]), page["url"])
    positives = {url: title for title, url in url_by_title.items()}
    candidates = local_pages() | {page["url"]: page["title"] for page in read_jsonl(HARD_NEGATIVES_PATH)}
    # The features ignore the query, so pages differing only in a session ID are the same page.
    candidates = {url.split("?")[0]: indexed_title(title) for url, title in candidates.items()}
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


def fit(X, y: np.ndarray, may_be_positive: np.ndarray) -> tuple[np.ndarray, float, np.ndarray]:
    """The shipped weights, the intercept and the indexes of the gate features. L1 keeps the weights few.

    A feature that may not be positive and gets a positive weight is dropped and the model refitted, until none does.
    """
    columns = np.arange(X.shape[1])
    while True:
        svm = LinearSVC(C=C, penalty="l1", dual=False, class_weight="balanced", max_iter=5000, random_state=0)
        model = svm.fit(X[:, columns], y)
        fitted = model.coef_.ravel()
        forbidden = (fitted > 0) & ~may_be_positive[columns]
        if not forbidden.any():
            break
        columns = columns[~forbidden]
    coefficients = np.zeros(X.shape[1])
    coefficients[columns] = fitted
    kept = np.argsort(-np.abs(coefficients))[:WEIGHT_COUNT]
    weights = np.zeros(X.shape[1])
    weights[kept] = coefficients[kept]
    gate = np.argsort(-weights)[:GATE_SIZE]
    return weights, float(model.intercept_[0]), gate


def main():
    pages, y, groups = load_dataset()
    positive_domains = {group for group, label in zip(groups, y) if label == 1}
    print(f"{y.sum()} positive pages from {len(positive_domains)} domains, {len(y) - y.sum()} negative pages")

    vectorizer = DictVectorizer(dtype=np.float32)
    X = vectorizer.fit_transform({feature: 1 for feature in features(title, url)} for url, title in pages).tocsc()
    _, group_indexes = np.unique(groups, return_inverse=True)
    pages_by_group = csr_matrix((np.ones(len(groups)), (group_indexes, np.arange(len(groups)))))
    domains_per_feature = np.asarray(((pages_by_group @ X) > 0).sum(axis=0)).ravel()
    positive_pages_by_group = csr_matrix((y.astype(float), (group_indexes, np.arange(len(groups)))))
    positive_domains_per_feature = np.asarray(((positive_pages_by_group @ X) > 0).sum(axis=0)).ravel()
    common = np.flatnonzero(domains_per_feature >= MIN_FEATURE_DOMAINS)
    X = X[:, common].tocsr()
    names = vectorizer.get_feature_names_out()[common]
    may_be_positive = positive_domains_per_feature[common] >= MIN_POSITIVE_DOMAINS

    fold_scores = np.zeros(len(y))
    passed_gate = np.zeros(len(y), dtype=bool)
    for train, test in GroupKFold(n_splits=5).split(X, y, groups):
        weights, intercept, gate = fit(X[train], y[train], may_be_positive)
        fold_scores[test] = X[test] @ weights + intercept
        passed_gate[test] = np.asarray(X[test][:, gate].sum(axis=1)).ravel() > 0
    out_of_fold_threshold = np.quantile(fold_scores[y == 0], 1 - MAX_FALSE_POSITIVE_RATE)
    flagged = (fold_scores > out_of_fold_threshold) & passed_gate
    true_positives = (flagged & (y == 1)).sum()
    precision = true_positives / flagged.sum()
    recall = true_positives / y.sum()
    f1 = 2 * precision * recall / (precision + recall)
    print(f"Out of fold: precision {precision:.4f} recall {recall:.4f} F1 {f1:.4f} flagged {flagged.sum()}")

    weights, intercept, gate = fit(X, y, may_be_positive)
    refit_scores = X @ weights + intercept
    # The refit model's scores sit on a different scale from the folds', and its in-sample scores flatter it, so
    # take whichever threshold is stricter.
    refit_threshold = np.quantile(refit_scores[y == 0], 1 - MAX_FALSE_POSITIVE_RATE)
    threshold = float(max(out_of_fold_threshold, refit_threshold))
    print(f"Thresholds: out of fold {out_of_fold_threshold:.4f}, refit {refit_threshold:.4f}")
    model_json = {
        "intercept": float(f"{intercept:.4g}"),
        "threshold": float(f"{threshold:.4g}"),
        "gate": sorted(str(names[i]) for i in gate),
        "weights": {str(names[i]): float(f"{weights[i]:.4g}") for i in np.flatnonzero(weights)},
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
