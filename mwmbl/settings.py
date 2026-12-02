import os
import re
from pathlib import Path

DATA_DIR = Path(os.environ["HOME"]) / "data" / "tinysearch"
ALL_DOMAINS_PATH = DATA_DIR / "hn-top-domains.csv"
TOP_DOMAINS_PATH = "../hn_top_domains_filtered.py"

MIN_COUNT = 10
PROBABILITY_THRESHOLD = 0.8
DATABASE_URL = os.environ.get("DATABASE_URL", "postgres://username:password@localhost/dbname")

STORAGE_DRIVER = os.environ.get("MWMBL_STORAGE_DRIVER", "s3")
STORAGE_BASE_PATH = os.environ.get("MWMBL_STORAGE_BASE_PATH", "/public")
APPLICATION_KEY = os.environ.get("MWMBL_APPLICATION_KEY", "SECRETAPPLICATIONKEY")
KEY_ID = os.environ.get("MWMBL_KEY_ID", "SECRETKEYID")
ENDPOINT_URL = os.environ.get("MWMBL_ENDPOINT_URL", "https://s3.eu-central-003.backblazeb2.com")
BUCKET_NAME = os.environ.get("MWMBL_BUCKET_NAME", "mwmbl-eu-crawl")
USER_ID_LENGTH = 36
PUBLIC_USER_ID_LENGTH = 64
VERSION = "v1"
DATE_REGEX = re.compile(r"\d{4}-\d{2}-\d{2}")
PUBLIC_URL_PREFIX = os.environ.get("MWMBL_PUBLIC_URL_PREFIX", f"https://f003.backblazeb2.com/file/{BUCKET_NAME}/")
if PUBLIC_URL_PREFIX[-1] != "/":
    PUBLIC_URL_PREFIX += "/"
FILE_NAME_SUFFIX = ".json.gz"

NUM_TITLE_CHARS = 65
NUM_EXTRACT_CHARS = 155

SCORE_FOR_ROOT_PATH = 0.1
SCORE_FOR_DIFFERENT_DOMAIN = 1.0
SCORE_FOR_SAME_DOMAIN = 0.01
EXTRA_LINK_MULTIPLIER = 0.001
UNKNOWN_DOMAIN_MULTIPLIER = 0.001
EXCLUDED_DOMAINS = {
    "web.archive.org",
    "forums.giantitp.com",
    "www.crutchfield.com",
    "plus.google.com",
    "www.lukas-renggli.ch",
    # Adult content sites found ranking for suspicious Search Console queries (2026-08-14).
    "fineartteens.com",
    "milforia.com",
    "azgals.com",
    "kusowanka.com",
    # The site owner asked to be removed from the index (issue #559).
    "lain.ovh",
    # Crawling this domain can lead to abuse reports
    "www.inb.gov.br",
    # Shinhan Financial Group's CERT reported a single crawler fetch as an attack (2026-11-26).
    "shinhan.com",
    "shinhangroup.com",
    "shinhancard.com",
    "shinhansec.com",
    "shinhanlife.co.kr",
    # The site owner asked us to stop crawling it (2026-12-01).
    "schorn.ch",
}
# `booru.org` is a free hosting platform for imageboards; every subdomain we've found ranking
# (nyou/hypno/inflate/futaba/captions.booru.org) hosts adult/fetish content, so block the whole domain.
DOMAIN_BLACKLIST_REGEX = re.compile(
    r"porn|xxx|adult|hentai|\.booru\.org$|"
    r"jksu\.org|lwhyl\.org$|rgcd\.cn$|hzqwyou\.cn$|omgoat\.org$|pussyboy\.net$"
)
CORE_DOMAINS = {
    "github.com",
    "en.wikipedia.org",
    "stackoverflow.com",
    "docs.google.com",
    "programmers.stackexchange.com",
    "developer.mozilla.org",
    "arxiv.org",
    "www.python.org",
    "news.ycombinator.com",
}
