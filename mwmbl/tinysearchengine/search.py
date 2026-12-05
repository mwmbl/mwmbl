import dataclasses
import time
from datetime import datetime
from logging import getLogger
from pathlib import Path
from typing import Annotated, Literal, Optional

from django.conf import settings
from django.http import HttpResponse
from ninja import Field, NinjaAPI, Router, Schema
from ninja.errors import HttpError

from mwmbl import pricing
from mwmbl.format import format_result, format_result_v2
from mwmbl.imagesearch.display import ImageResult, build_image_strip
from mwmbl.indexer.dump import PAGES_PER_REQUEST, get_cached_dumps
from mwmbl.indexer.index_client import IndexServerUnavailable, client_for
from mwmbl.models import MwmblUser
from mwmbl.quota import (
    check_rate_limit,
    get_monthly_combined_search_api_count,
    get_monthly_count,
    increment_monthly,
)
from mwmbl.search_auth import DumpTokenAuth, SearchApiKeyAuth
from mwmbl.tinysearchengine.indexer import Document, TinyIndex
from mwmbl.tinysearchengine.rank import HeuristicRanker
from mwmbl.widgets.arithmetic import calculate
from mwmbl.widgets.lookup import WidgetStub, default_finder

logger = getLogger(__name__)


SCORE_THRESHOLD = 0.25

# "164*8" has no terms worth searching for, so an arithmetic query shows the results for this instead.
CALCULATOR_QUERY = "calculator"
CALCULATOR_RESULTS_TTL_SECONDS = 3600

# Module-level routers
router = Router(tags=["Search"])  # v1
v2_router = Router(tags=["Search"])  # v2


# ---------------------------------------------------------------------------
# Response schemas
# ---------------------------------------------------------------------------


class TextSegment(Schema):
    """A fragment of a title or extract, optionally highlighted."""

    value: str
    is_bold: bool

    class Config:
        json_schema_extra = {
            "examples": [
                {"value": "The ", "is_bold": False},
                {"value": "Python", "is_bold": True},
                {"value": " Tutorial", "is_bold": False},
            ]
        }


class SearchResult(Schema):
    """A single formatted search result returned by the main search endpoint."""

    url: str
    title: list[TextSegment]
    extract: list[TextSegment]
    source: str

    class Config:
        json_schema_extra = {
            "examples": [
                {
                    "url": "https://docs.python.org/3/tutorial/",
                    "title": [
                        {"value": "The ", "is_bold": False},
                        {"value": "Python", "is_bold": True},
                        {"value": " Tutorial — Python 3 documentation", "is_bold": False},
                    ],
                    "extract": [
                        {"value": "Python", "is_bold": True},
                        {"value": " is an easy to learn, powerful programming language.", "is_bold": False},
                    ],
                    "source": "mwmbl",
                }
            ]
        }


class SearchHit(Schema):
    url: str
    title: str
    title_highlights: list[str]
    content: str
    content_highlights: list[str]
    engine: str
    score: float


class CalculationWidget(Schema):
    """An answer computed by Mwmbl itself from arithmetic in the query. It makes no outbound call."""

    type: Literal["calculation"] = "calculation"
    expression: str = Field(description="The query's arithmetic as typed, with surrounding space removed.")
    result: str = Field(
        description="The exact result, rounded to 12 significant digits, in scientific notation when very large "
        "or small. Plain text: escape it."
    )


class SearchResponse(Schema):
    """Search response with optional Mwmbl usage metadata."""

    query: str
    number_of_results: int
    results: list[SearchHit]
    images: list[ImageResult] = Field(
        default=[],
        description="Wikimedia Commons images to show as a strip above the web results, in rank order, with the "
        "files they came from left out of `results`. Lay it out as the thumbnails load. Empty when there are none.",
    )
    widgets: list[Annotated[CalculationWidget | WidgetStub, Field(discriminator="type")]] = Field(
        default=[],
        description="Answers to show above the results. Clients may ignore them, or any `type` they do not know. "
        "`calculation` is the answer to a query that is arithmetic such as `164*8`; `results` are then those "
        f"for `{CALCULATOR_QUERY}`, because the query itself has nothing to search for. `widget` is a stub for a "
        "service on another site that applies to the query, such as the weather somewhere: it has no values, "
        "and a client that wants them fills it from `/api/v2/widgets/` with its `url`.",
    )
    monthly_usage: int | None = None
    monthly_limit: int | None = None


class RawDocument(Schema):
    """A raw, unformatted document as stored in the index."""

    title: str
    url: str
    extract: str
    score: Optional[float] = None
    term: Optional[str] = None
    state: Optional[int] = None
    user_ids: Optional[list[int]] = None
    last_crawled: Optional[int] = None

    class Config:
        json_schema_extra = {
            "examples": [
                {
                    "title": "The Python Tutorial",
                    "url": "https://docs.python.org/3/tutorial/",
                    "extract": "Python is an easy to learn, powerful programming language.",
                    "score": 0.92,
                    "term": "python tutorial",
                    "state": None,
                }
            ]
        }


class IndexDump(Schema):
    """A full dump of the index, as written by `manage.py dump_index`."""

    key: str
    url: str = Field(description="Where to download the zstd-compressed index file.")
    manifest_url: str
    index_name: str
    page_size: int
    num_pages: int
    size: int = Field(description="Size of the index once decompressed, in bytes.")
    compressed_size: int
    sha256: str = Field(description="SHA-256 of the decompressed index.")
    started: datetime
    finished: datetime
    license: str = Field(description="SPDX identifier of the dump's licence: CC-BY-NC-SA-4.0.")
    license_url: str


class RawSearchResponse(Schema):
    """Response from the raw search endpoint."""

    query: str
    results: list[RawDocument]

    class Config:
        json_schema_extra = {
            "examples": [
                {
                    "query": "python tutorial",
                    "results": [
                        {
                            "title": "The Python Tutorial",
                            "url": "https://docs.python.org/3/tutorial/",
                            "extract": "Python is an easy to learn, powerful programming language.",
                            "score": 0.92,
                            "term": "python tutorial",
                            "state": None,
                        }
                    ],
                }
            ]
        }


# The complete endpoint returns a two-element list: [query_string, list[str]].
# Ninja cannot express this as a typed Schema, so we describe it via openapi_extra.
_COMPLETE_RESPONSE_SCHEMA = {
    "type": "array",
    "minItems": 2,
    "maxItems": 2,
    "prefixItems": [
        {
            "type": "string",
            "description": "The original partial query string, echoed back.",
            "example": "pyth",
        },
        {
            "type": "array",
            "description": (
                "List of suggestion strings. Each entry is one of:\n"
                '- A completed query term, e.g. `"python tutorial"`.\n'
                '- A direct-navigation URL prefixed with `"go: "`, '
                'e.g. `"go: docs.python.org/3/tutorial"`.\n'
                '- A Google fallback prefixed with `"search: google.com "` '
                "when no index results exist."
            ),
            "items": {"type": "string"},
            "example": [
                "go: docs.python.org/3/tutorial",
                "python",
                "python tutorial",
                "python documentation",
            ],
        },
    ],
    "examples": [
        [
            "pyth",
            [
                "go: docs.python.org/3/tutorial",
                "python",
                "python tutorial",
                "python documentation",
            ],
        ],
        [
            "xyzzy lang",
            [
                "search: google.com xyzzy lang",
                "search: google.com xyzzy language",
            ],
        ],
    ],
}


# ---------------------------------------------------------------------------
# Upgrade message helper
# ---------------------------------------------------------------------------


def _upgrade_message(max_monthly_spend_cents: int) -> str:
    if max_monthly_spend_cents <= 0:
        return (
            "Increase your monthly spend limit at https://mwmbl.org/pricing to continue "
            "past the free 2,000 requests/month (billed at $5.00 per 1,000 additional queries)."
        )
    return "Increase your monthly spend limit at https://mwmbl.org/pricing to allow more requests this month."


# ---------------------------------------------------------------------------
# Route registration helpers
# ---------------------------------------------------------------------------


class CalculatorResults:
    """The ranked results for the calculator query, kept for an hour so that arithmetic queries, which are all
    answered with the same results, share one ranking pass."""

    def __init__(self, ranker: HeuristicRanker):
        self.ranker = ranker
        self.results = None
        self.expires_at = 0.0

    def get(self):
        now = time.monotonic()
        if self.results is None or now >= self.expires_at:
            self.results = self.ranker.search(CALCULATOR_QUERY, [])
            self.expires_at = now + CALCULATOR_RESULTS_TTL_SECONDS
        return self.results


def _register_search_v1(r: Router | NinjaAPI, ranker: HeuristicRanker):
    """Register the v1 search endpoint: returns a plain list of SearchResult."""

    @r.get(
        "",
        response=list[SearchResult],
        auth=None,
        summary="Search",
        description=(
            "Search the Mwmbl index and return formatted results.\n\n"
            "Results are ranked using a heuristic ranker that considers title, extract, "
            "domain authority, and query-term match quality. "
            "Each result's `title` and `extract` are returned as a list of text segments "
            "where matching query terms are flagged with `is_bold: true` for easy "
            "client-side highlighting.\n\n"
            "The `source` field indicates where the result originated:\n"
            "- `mwmbl` — organically crawled by the Mwmbl crawler\n"
            "- `wikipedia` — sourced from Wikipedia\n"
            "- `google` — originally suggested via Google\n"
            "- `user` — submitted directly by a user\n\n"
            "**Query parameter:** `s` — the search query string (required)."
        ),
        openapi_extra={
            "parameters": [
                {
                    "name": "s",
                    "in": "query",
                    "required": True,
                    "schema": {"type": "string", "example": "python tutorial"},
                }
            ]
        },
    )
    def search(request, s: str):
        results = ranker.search(s, [])
        return [format_result(result, s) for result in results]


def _register_search_v2(r: Router | NinjaAPI, ranker: HeuristicRanker, tiny_index: TinyIndex):
    """Register the v2 search endpoint: returns SearchResponse with optional quota info."""
    calculator_results = CalculatorResults(ranker)
    # Read the specs now, so that a broken one stops the app starting rather than failing the first search.
    widget_finder = default_finder()

    @r.get(
        "",
        response=SearchResponse,
        auth=None,
        summary="Search",
        description=(
            "Search the Mwmbl index and return results in SearXNG-compatible format.\n\n"
            "Unauthenticated requests are accepted but return `monthly_usage` and "
            "`monthly_limit` as `null`. To track usage against a quota, pass a valid "
            "search-scoped API key in the `X-API-Key` header. "
            "Obtain a key via `POST /api/v1/platform/api-keys/`.\n\n"
            "Results are ranked using a heuristic ranker that considers title, content, "
            "domain authority, and query-term match quality. "
            "The response follows the SearXNG JSON format: each result has a plain-text "
            "`title` and `content`, an `engine` field indicating the result source, "
            "a `score` (1/position), and SearXNG standard fields.\n\n"
            "The `engine` field indicates where the result originated:\n"
            "- `mwmbl` — organically crawled by the Mwmbl crawler\n"
            "- `wikipedia` — sourced from Wikipedia\n"
            "- `google` — originally suggested via Google\n"
            "- `user` — submitted directly by a user\n"
            "- `commons` — a file from Wikimedia Commons\n\n"
            f"Commons files that rank in the top 10 (at most {settings.IMAGES_DISPLAY_COUNT}) are returned in `images` instead of `results`, "
            "so that a strip can be shown above the web results. The only safety check on them is an LLM reading "
            "the file's text; nobody looks at the pixels. Load `thumbnail_url` with "
            '`referrerpolicy="no-referrer"` and hide the image if it fails to load. Show `license_name` with each '
            "image and link the image to `page_url`, the file's page, which names the author and is its credit. "
            "Escape all text before putting it in HTML, and link `license_url` with "
            '`rel="noopener noreferrer nofollow"`.\n\n'
            "The response includes `monthly_usage` (requests used this month) and "
            "`monthly_limit` (your plan's monthly cap); both are `null` for "
            "unauthenticated requests.\n\n"
            "**Query parameter:** `q` — the search query string (required)."
        ),
        openapi_extra={
            "parameters": [
                {
                    "name": "q",
                    "in": "query",
                    "required": True,
                    "schema": {"type": "string", "example": "python tutorial"},
                }
            ]
        },
    )
    def search(request, q: str):
        raw_key = request.headers.get("X-API-Key")
        api_key = None
        if raw_key:
            api_key = SearchApiKeyAuth().authenticate(request, raw_key)
            if api_key is None:
                raise HttpError(401, "Invalid API key.")

        if api_key is not None:
            user: MwmblUser = api_key.user
            billing = getattr(user, "billing", None)
            spend_cents = billing.max_monthly_spend_cents if billing else 0
            monthly_limit = pricing.effective_monthly_request_cap(
                spend_cents, get_monthly_combined_search_api_count(user.id)
            )

            if not check_rate_limit(user.id):
                raise HttpError(
                    429,
                    "Rate limit exceeded: maximum 5 requests per second. Please slow down.",
                )

            current_count = get_monthly_count(user.id)
            if current_count >= monthly_limit:
                msg = (
                    f"Monthly quota exceeded: your account allows {monthly_limit:,} requests "
                    f"per month at your current spend limit and you have used {current_count:,}. "
                    f"{_upgrade_message(spend_cents)}"
                )
                raise HttpError(429, msg)

            monthly_usage = increment_monthly(user.id)
        else:
            monthly_limit = None
            monthly_usage = None

        arithmetic_result = calculate(q)
        if arithmetic_result is None:
            widgets = widget_finder.find(q, tiny_index)
            result_query = q
            raw_results = ranker.search(q, [])
        else:
            widgets = [CalculationWidget(expression=q.strip(), result=arithmetic_result)]
            result_query = CALCULATOR_QUERY
            raw_results = calculator_results.get()
        images, web_results = build_image_strip(raw_results)
        formatted = [format_result_v2(r, i + 1, result_query) for i, r in enumerate(web_results)]
        return SearchResponse(
            query=q,
            number_of_results=len(formatted),
            results=formatted,
            images=images,
            widgets=widgets,
            monthly_usage=monthly_usage,
            monthly_limit=monthly_limit,
        )


def _register_common_routes(r: Router | NinjaAPI, ranker: HeuristicRanker):
    """Register the /complete and /raw endpoints (shared between v1 and v2)."""

    @r.get(
        "/complete",
        summary="Autocomplete",
        description=(
            "Return autocomplete suggestions for a partial query string.\n\n"
            "Useful for powering search-as-you-type interfaces. "
            "The response is a two-element list:\n"
            "1. The original query string (echoed back).\n"
            "2. A list of suggestion strings. Each suggestion is either:\n"
            '   - A completed query term (e.g. `"python tutorial"`).\n'
            '   - A direct URL prefixed with `"go: "` when the partial query '
            'matches a URL in the index (e.g. `"go: docs.python.org/3/tutorial"`).\n'
            '   - A Google search suggestion prefixed with `"search: google.com "` '
            "when no index results are found.\n\n"
            "**Query parameter:** `q` — the partial query string (required)."
        ),
        openapi_extra={
            "parameters": [
                {
                    "name": "q",
                    "in": "query",
                    "required": True,
                    "schema": {"type": "string", "example": "pyth"},
                }
            ],
            "responses": {
                "200": {
                    "description": ("A two-element list: the echoed query string and a list of suggestions."),
                    "content": {
                        "application/json": {
                            "schema": _COMPLETE_RESPONSE_SCHEMA,
                            "examples": {
                                "with_index_results": {
                                    "summary": "Suggestions when index results exist",
                                    "value": [
                                        "pyth",
                                        [
                                            "go: docs.python.org/3/tutorial",
                                            "python",
                                            "python tutorial",
                                            "python documentation",
                                        ],
                                    ],
                                },
                                "no_index_results": {
                                    "summary": "Fallback to Google suggestions when no index results",
                                    "value": [
                                        "xyzzy lang",
                                        [
                                            "search: google.com xyzzy lang",
                                            "search: google.com xyzzy language",
                                        ],
                                    ],
                                },
                            },
                        }
                    },
                }
            },
        },
    )
    def complete(request, q: str):
        return ranker.complete(q)

    @r.get(
        "/raw",
        response=RawSearchResponse,
        summary="Raw search results",
        description=(
            "Return raw, unformatted search results directly from the index.\n\n"
            "Unlike the main `/search/` endpoint, results are **not** re-ranked or "
            "formatted for display. The response includes internal scoring fields "
            "that are useful for debugging, evaluation, and building custom ranking "
            "pipelines.\n\n"
            "Field descriptions for each result:\n"
            "- `title` — page title as stored in the index.\n"
            "- `url` — canonical URL of the page.\n"
            "- `extract` — short text snippet from the page body.\n"
            "- `score` — raw relevance score assigned during indexing (may be `null`).\n"
            "- `term` — the index term under which this document was stored (may be `null`).\n"
            "- `state` — integer representing the document's curation state "
            "(see `DocumentState` enum; `null` means a standard organic result).\n\n"
            "**Query parameter:** `s` — the search query string (required)."
        ),
        openapi_extra={
            "parameters": [
                {
                    "name": "s",
                    "in": "query",
                    "required": True,
                    "schema": {"type": "string", "example": "python tutorial"},
                }
            ]
        },
    )
    def raw(request, s: str):
        results = ranker.get_raw_results(s)
        return {"query": s, "results": [dataclasses.asdict(result) for result in results]}


def _register_page_route(r: Router | NinjaAPI, tiny_index: TinyIndex):
    """Register the /page/{n} endpoint that exposes the index one page at a time."""

    @r.get(
        "/page/{n}",
        response=list[list],
        auth=None,
        summary="Raw index page",
        description=(
            "Return the decompressed contents of page `n` of the index.\n\n"
            "Each page is a list of documents, and each document is the tuple it is stored "
            "as: `[title, url, extract, score, term, state, ...]`. Pages are numbered from 0; "
            "`GET /page/{n}` for every `n` below the index's page count retrieves the whole "
            "index. Useful for analysing how well the index is packed, or for taking a copy."
        ),
    )
    def page(request, n: int):
        if not 0 <= n < tiny_index.num_pages:
            raise HttpError(404, f"Page {n} is not in an index of {tiny_index.num_pages} pages")
        return tiny_index._get_page_tuples(n)


def _register_dumps_route(r: Router | NinjaAPI):
    @r.get(
        "/dumps",
        response=list[IndexDump],
        auth=None,
        summary="Index dumps",
        description=(
            "List the full dumps of the index available for download, newest first. A dump "
            "is the index file as `/page/{n}` serves it, compressed with zstd, and is released "
            "under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/). The "
            "list is refreshed hourly."
        ),
    )
    def dumps(request):
        return get_cached_dumps()

    @r.get("/dumps/pages", auth=DumpTokenAuth(), include_in_schema=False)
    def dump_pages(request, start: int, count: int):
        """The bytes of `count` pages from `start` on, for the dump (see mwmbl.indexer.dump)."""
        index_path = Path(settings.DATA_PATH) / settings.INDEX_NAME
        with TinyIndex(Document, index_path) as index:
            num_pages = index.num_pages
        if start < 0 or not 0 < count <= PAGES_PER_REQUEST or start + count > num_pages:
            raise HttpError(404, f"Ask for 1 to {PAGES_PER_REQUEST} pages, all in an index of {num_pages} pages")
        try:
            pages = client_for(index_path).read_pages(start, count)
        except IndexServerUnavailable as e:
            raise HttpError(503, "The index server is unavailable") from e
        response = HttpResponse(pages, content_type="application/octet-stream")
        # Never cached by anything between the dump and the app, which would key on the
        # query string alone.
        response["Cache-Control"] = "no-store"
        return response


def create_router(ranker: HeuristicRanker, version: str) -> NinjaAPI:
    """Create a standalone NinjaAPI for a specific version (used for legacy routes)."""
    api = NinjaAPI(urls_namespace=f"search-{version}")
    _register_search_v1(api, ranker)
    _register_common_routes(api, ranker)
    return api


def init_router(ranker: HeuristicRanker, tiny_index: TinyIndex):
    """Initialise the v1 module-level router (called from urls.py)."""
    _register_search_v1(router, ranker)
    _register_common_routes(router, ranker)
    _register_page_route(router, tiny_index)
    _register_dumps_route(router)


def init_v2_router(ranker: HeuristicRanker, tiny_index: TinyIndex):
    """Initialise the v2 module-level router (called from urls.py)."""
    _register_search_v2(v2_router, ranker, tiny_index)
    _register_common_routes(v2_router, ranker)
