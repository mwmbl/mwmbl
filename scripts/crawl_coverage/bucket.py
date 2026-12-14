"""Shared access to the crawl bucket for the crawl coverage analysis.

Reads with the read-only Backblaze key in BACKBLAZE_CRAWL_READONLY_KEY_ID and
BACKBLAZE_CRAWL_READONLY_KEY. Keys look like 1/v1/{date}/{object_type}/{folder}/{seconds}__{uid}.json.gz
(see mwmbl/crawler/bucket.py).
"""

import gzip
import json
import os
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, unquote, urlsplit

import boto3
import mmh3
from botocore.config import Config

BUCKET = "mwmbl-eu-crawl"
ENDPOINT = "https://s3.eu-central-003.backblazeb2.com"
# Out of 1000: the share of non-empty volunteer objects sampled. The sample is a hash of the
# key, so a rerun picks the same objects and any lower rate is a subset of it.
SAMPLE_RATE = 50
# A results object under this many bytes holds no results.
MIN_NON_EMPTY_SIZE = 200
FETCH_ATTEMPTS = 5


def client(max_connections: int):
    return boto3.client(
        "s3",
        endpoint_url=ENDPOINT,
        config=Config(max_pool_connections=max_connections, retries={"max_attempts": 8}),
        aws_access_key_id=os.environ["BACKBLAZE_CRAWL_READONLY_KEY_ID"],
        aws_secret_access_key=os.environ["BACKBLAZE_CRAWL_READONLY_KEY"],
    )


def list_dates(s3) -> list[str]:
    paginator = s3.get_paginator("list_objects_v2")
    pages = paginator.paginate(Bucket=BUCKET, Prefix="1/v1/", Delimiter="/")
    return [prefix["Prefix"].split("/")[2] for page in pages for prefix in page.get("CommonPrefixes", [])]


def list_objects(s3, prefix: str) -> list[tuple[str, int]]:
    paginator = s3.get_paginator("list_objects_v2")
    pages = paginator.paginate(Bucket=BUCKET, Prefix=prefix)
    return [(item["Key"], item["Size"]) for page in pages for item in page.get("Contents", [])]


def fetch_json(s3, key: str) -> dict:
    # Backblaze drops the odd connection under hundreds of parallel reads.
    for attempt in range(FETCH_ATTEMPTS):
        try:
            body = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
            return json.loads(gzip.decompress(body))
        except ConnectionError:
            if attempt == FETCH_ATTEMPTS - 1:
                raise
            time.sleep(2)
    raise AssertionError("unreachable")


def sample_bucket(key: str) -> int:
    return mmh3.hash(key, signed=False) % 1000


def key_timestamp(key: str) -> float:
    parts = key.split("/")
    day = datetime.strptime(parts[2], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    seconds = int(parts[5].split("__")[0])
    return day.timestamp() + seconds


def host(url: str) -> str:
    netloc = urlsplit(url).netloc.lower().split(":")[0]
    return netloc.replace(".m.wikipedia.org", ".wikipedia.org").replace("m.bbc.co.uk", "www.bbc.co.uk")


def normalise(url: str) -> str:
    """The URL with scheme, mobile host, percent-encoding, spaces and trailing slash made
    uniform, so that two crawls of one page match. Wikipedia titles are also made to start
    with a capital, and its parameters that don't change the page are dropped."""
    parts = urlsplit(url.strip())
    url_host = host(url)
    path = unquote(parts.path).replace(" ", "_").rstrip("/")
    query = parts.query
    if url_host.endswith(".wikipedia.org"):
        params = parse_qs(query)
        if path == "/w/index.php" and "title" in params:
            path = "/wiki/" + params["title"][0].replace(" ", "_")
            query = ""
        else:
            query = "curid=" + params["curid"][0] if "curid" in params else ""
        if path.startswith("/wiki/") and len(path) > len("/wiki/"):
            title = path[len("/wiki/") :]
            path = "/wiki/" + title[0].upper() + title[1:]
    return url_host + path + ("?" + query if query else "")
