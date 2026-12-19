from typing import Literal, Optional

from ninja import Field, Schema

from mwmbl.tinysearchengine.search import RawDocument


class Link(Schema):
    """A hyperlink found on a crawled page."""

    url: str = Field(
        description="The absolute URL of the link target.",
        example="https://example.com/about",
    )
    link_type: str = Field(
        description=(
            "Classification of the link. `content` for links within the main body text, "
            "`nav` for navigation/header/footer links."
        ),
        example="content",
    )
    anchor_text: Optional[str] = Field(
        default=None,
        description="The visible anchor text of the link, if available.",
        example="About us",
    )


class ItemContent(Schema):
    """Extracted text content from a successfully crawled page."""

    title: str = Field(
        description="The page title, extracted from the `<title>` tag or main heading.",
        example="Python Tutorial – W3Schools",
    )
    extract: str = Field(
        description="A plain-text extract of the main body content of the page.",
        example="Python is a popular programming language. It was created by Guido van Rossum...",
    )
    link_details: Optional[list[Link]] = Field(
        default=None,
        description="Structured list of links found on the page, with type and anchor text.",
    )

    # Deprecated fields kept for backward compatibility
    links: Optional[list[str]] = Field(
        default=None,
        description="**Deprecated.** Plain list of content link URLs. Use `link_details` instead.",
    )
    extra_links: Optional[list[str]] = Field(
        default=None,
        description="**Deprecated.** Plain list of navigation link URLs. Use `link_details` instead.",
    )
    links_only: Optional[bool] = Field(
        default=None,
        description="**Deprecated.** Whether only links were extracted (no content).",
    )

    @property
    def all_links(self) -> list[Link]:
        links = []
        if self.link_details:
            links += self.link_details
        if self.links:
            links += [Link(url=link, link_type="content") for link in self.links]
        if self.extra_links:
            links += [Link(url=link, link_type="nav") for link in self.extra_links]
        return links


class ItemError(Schema):
    """An error that occurred while crawling a URL."""

    name: str = Field(
        description="The error type or class name.",
        example="ConnectionError",
    )
    message: Optional[str] = Field(
        default=None,
        description="A human-readable description of the error.",
        example="Failed to establish a new connection: [Errno -2] Name or service not known",
    )


class Item(Schema):
    """A single crawled URL and its result."""

    url: str = Field(
        description="The original URL that was crawled.",
        example="https://example.com/page",
    )
    resolved_url: Optional[str] = Field(
        default=None,
        description="The final URL after following any redirects.",
        example="https://www.example.com/page",
    )
    status: Optional[int] = Field(
        default=None,
        description="The HTTP status code returned by the server.",
        example=200,
    )
    timestamp: float = Field(
        description="Unix timestamp (seconds since epoch) when the URL was crawled.",
        example=1704672000.0,
    )
    content: Optional[ItemContent] = Field(
        default=None,
        description="Extracted page content. Present only when the crawl succeeded.",
    )
    error: Optional[ItemError] = Field(
        default=None,
        description="Error details. Present only when the crawl failed.",
    )

    @property
    def page(self) -> Optional[ItemContent]:
        """The page's content, or None if the item holds an error or a server's refusal.

        A 403, 429 or 5xx usually still has a body: a Cloudflare challenge ("Just a moment..."),
        a rate limit notice, an error page. Indexing that would put it in the index under the
        URL it stands in for, and following its links would crawl the block page's links.
        Items from crawlers that do not report a status are taken at their word.
        """
        if self.status is not None and not 200 <= self.status < 300:
            return None
        return self.content


class NewBatchRequest(Schema):
    """Request for a new batch of URLs to crawl."""

    user_id: str = Field(
        description=(
            "The crawler's private user ID (a 64-character hex string). Used to assign URLs to this specific crawler."
        ),
        example="a" * 64,
    )


class HashedBatch(Schema):
    """A batch as stored/returned by the server, with the user ID replaced by its hash."""

    user_id_hash: str = Field(
        description="SHA3-256 hash of the crawler's user ID.",
        example="b94f6f125c79e3a5ffaa826f584c10d52ada669e6762051b826b55776d05a15",
    )
    timestamp: float = Field(
        description="Unix timestamp when the batch was received by the server.",
        example=1704672000.0,
    )
    items: list[Item] = Field(
        description="The crawled items in this batch.",
    )


class Result(Schema):
    """A single search result to be indexed."""

    url: str = Field(
        description="The URL of the page.",
        example="https://docs.python.org/3/tutorial/",
    )
    title: str = Field(
        description="The page title.",
        example="The Python Tutorial",
    )
    extract: str = Field(
        description="A short plain-text extract from the page.",
        example="Python is an easy to learn, powerful programming language...",
    )
    score: Optional[float] = Field(
        default=None,
        description="Relevance score assigned by the crawler (optional).",
        example=0.85,
    )
    term: Optional[str] = Field(
        default=None,
        description="The search term this result is associated with (optional).",
        example="python tutorial",
    )
    state: Optional[int] = Field(
        default=None,
        description="Internal state flag (optional).",
        example=1,
    )
    last_crawled: Optional[int] = Field(
        default=None,
        ge=0,
        description="Unix timestamp (seconds since epoch) when the page was crawled.",
        example=1704672000,
    )


# Far above what a crawler drops between two submissions, and the crawler sends any more with
# the next; it bounds what one submission can add to the counts.
MAX_DROPPED_PAGES = 1_000_000


class Results(Schema):
    """A set of search results submitted for indexing via the results API."""

    api_key: Optional[str] = Field(
        default=None,
        description=(
            "**Deprecated.** Pass your API key in the `X-API-Key` request header instead. "
            "Body-based key is still accepted for backward compatibility but will be removed in a future version."
        ),
        example=None,
    )
    results: list[Result] = Field(
        description="List of search results to index.",
    )
    crawler_version: Optional[str] = Field(
        default=None,
        description="Version string of the crawler that produced these results.",
        example="1.2.0",
    )
    device_name: Optional[str] = Field(
        default=None,
        description=(
            "A name identifying the crawler installation, used to list the user's devices. "
            "Truncated to 255 characters. Not the machine hostname - submissions are stored "
            "in public object storage, so the reference crawler reports MWMBL_DEVICE_NAME or "
            "a random id it generates on first run."
        ),
        example="crawler-3f7a1c9e",
    )
    include_new_items: Optional[bool] = Field(
        default=False,
        description=("A boolean indicating if the server should return the updated items in the response "),
        example=False,
    )
    dropped_pages: int = Field(
        default=0,
        ge=0,
        le=MAX_DROPPED_PAGES,
        description=(
            "Crawled pages the crawler dropped since its last submission without the server taking "
            "them, because too many were waiting to be submitted or a submission failed. Counted "
            "for the admins, to see whether crawlers are outrunning the server. Recorded before the "
            "results are indexed, so it is not to be sent again if this submission fails."
        ),
        example=0,
    )


class PostResultsResponse(Schema):
    """Response returned after successfully submitting results for indexing."""

    status: str = Field(
        description="`ok` when the results were indexed, `dry-run` when they were only validated.",
        example="ok",
    )
    url: Optional[str] = Field(
        default=None,
        description=(
            "Public URL of the uploaded results file in object storage. Null for a dry run, which uploads nothing."
        ),
        example="https://storage.mwmbl.org/1/v1/2024-01-01/results/username/00001__abcd1234.json.gz",
    )
    new_items: Optional[list[RawDocument]] = Field(
        default=None,
        description=("List of updated items, if `include_new_items` is False, this field is None"),
    )


# Every field of an error report ends up in Sentry, and anyone with a crawl key can send one,
# so each is bounded: well past anything a real report needs, short of a payload Sentry
# would drop. The tag-like fields stay inside Sentry's 200-character limit on tag values.
MAX_ERROR_MESSAGE_LENGTH = 8192
MAX_ERROR_FRAME_FIELD_LENGTH = 1024
MAX_ERROR_TAG_LENGTH = 200

# The crawler loop that caught an error.
ErrorContext = Literal["batch", "indexing"]


class ErrorFrame(Schema):
    """One frame of the traceback of an exception a crawler caught."""

    filename: str = Field(max_length=MAX_ERROR_FRAME_FIELD_LENGTH, example="mwmbl/crawl.py")
    lineno: Optional[int] = Field(example=312)
    function: str = Field(max_length=MAX_ERROR_FRAME_FIELD_LENGTH, example="run_indexing")
    line: Optional[str] = Field(
        default=None, max_length=MAX_ERROR_FRAME_FIELD_LENGTH, example="response.raise_for_status()"
    )


class CrawlerErrorReport(Schema):
    """An exception a crawler caught and recovered from, reported so it is not lost in local logs."""

    context: ErrorContext = Field(
        description="Which crawler loop caught the exception.",
        example="indexing",
    )
    exception_type: str = Field(max_length=MAX_ERROR_FRAME_FIELD_LENGTH, example="requests.exceptions.HTTPError")
    message: str = Field(max_length=MAX_ERROR_MESSAGE_LENGTH, example="502 Server Error: Bad Gateway")
    frames: list[ErrorFrame] = Field(
        description="The traceback, outermost frame first. File paths are relative to the Python path entry.",
        min_length=1,
        max_length=200,
    )
    crawler_version: str = Field(max_length=MAX_ERROR_TAG_LENGTH, example="1.2.0")
    device_name: str = Field(max_length=MAX_ERROR_TAG_LENGTH, example="crawler-3f7a1c9e")


class StatusResponse(Schema):
    status: str = Field(example="ok")


class DeviceResultsResponse(Schema):
    known: bool = Field(description="Whether this account has a device of that name.")
    results_total: int = Field(description="Results the device has submitted since it was first counted.")
    results_since: int = Field(description="Results it submitted at or after `since`; 0 when `since` is not given.")
    crawler_version: Optional[str] = Field(default=None, description="From the device's latest submission.")
    server_time: float = Field(description="The server's clock, as a Unix timestamp, for use as a later `since`.")


class Error(Schema):
    """A generic error response."""

    message: str = Field(
        description="Human-readable description of the error.",
        example="Invalid API key",
    )


class QueryDatasetEntry(Schema):
    """A single query autocomplete interaction recorded by the Firefox extension."""

    query: str = Field(
        description="The search query typed by the user.",
        example="wikipedia",
    )
    suggestion: str = Field(
        description="The autocomplete suggestion that was shown.",
        example="wikipedia english",
    )
    source_term: str = Field(
        description="The source term used to generate the suggestion.",
        example="wikipedia",
    )
    timestamp: int = Field(
        description="Unix timestamp in milliseconds when the interaction occurred.",
        example=1704672000000,
    )


class SearchResultEntry(Schema):
    """A single search result shown to the user by the Firefox extension."""

    title: str = Field(
        description="The page title of the search result.",
        example="Wikipedia",
    )
    url: str = Field(
        description="The URL of the search result.",
        example="https://en.wikipedia.org/",
    )
    extract: str = Field(
        description="A short extract from the page.",
        example="Wikipedia is a free online encyclopedia...",
    )
    timestamp: int = Field(
        description="Unix timestamp in milliseconds when this result was shown.",
        example=1704672000000,
    )


class SearchResultSet(Schema):
    """A complete set of search results for a single query, as recorded by the Firefox extension."""

    query: str = Field(
        description="The search query.",
        example="wikipedia english",
    )
    results: list[SearchResultEntry] = Field(
        description="The search results shown to the user.",
    )
    timestamp: int = Field(
        description="Unix timestamp in milliseconds when the search was performed.",
        example=1704672000000,
    )
    duration: int = Field(
        description="Time taken to return results, in milliseconds.",
        example=1250,
    )
    success: bool = Field(
        description="Whether the search returned results successfully.",
        example=True,
    )
    resultCount: int = Field(
        description="Number of results returned.",
        example=8,
    )
    searchIndex: int = Field(
        description="Sequence number of this search among those made by the extension install, starting at 1.",
        example=1,
    )
    engine: str | None = Field(
        default=None,
        description="The SearXNG engine the results came from, such as `bing`. Absent before extension 0.10.",
        example="bing",
    )
    instance: str | None = Field(
        default=None,
        description="The SearXNG instance searched. Absent before extension 0.10.",
        example="https://searx.example/",
    )
    error_message: str | None = Field(
        default=None,
        description="Why the search failed, when `success` is false. Absent before extension 0.10.",
        example="Rate limited (HTTP 429)",
    )


class DatasetRequest(Schema):
    """
    A dataset of search interactions submitted by the Firefox extension.

    Example request body::

        {
            "user_id": "aaaa...aaaa",
            "date": "2025-01-07",
            "timestamp": 1704672000000,
            "extensionVersion": "0.6.1",
            "queryDataset": [
                {
                    "query": "wikipedia",
                    "suggestion": "wikipedia english",
                    "source_term": "wikipedia",
                    "timestamp": 1704672000000
                }
            ],
            "searchResults": [
                {
                    "query": "wikipedia english",
                    "results": [
                        {
                            "title": "Wikipedia",
                            "url": "https://en.wikipedia.org/",
                            "extract": "Wikipedia is a free online encyclopedia...",
                            "timestamp": 1704672000000
                        }
                    ],
                    "timestamp": 1704672000000,
                    "duration": 1250,
                    "success": true,
                    "resultCount": 8,
                    "searchIndex": 1
                }
            ]
        }
    """

    user_id: str = Field(
        description=(
            "The extension user's private user ID (a 64-character hex string). "
            "This is hashed server-side before storage."
        ),
        example="a" * 64,
    )
    date: str = Field(
        description="The date this dataset covers, in `YYYY-MM-DD` format.",
        example="2025-01-07",
    )
    timestamp: int = Field(
        description="Unix timestamp in milliseconds when the dataset was collected.",
        example=1704672000000,
    )
    extensionVersion: str = Field(
        description="Version of the Firefox extension that collected this data.",
        example="0.6.1",
    )
    queryDataset: list[QueryDatasetEntry] = Field(
        description="List of autocomplete interactions recorded during the session.",
    )
    searchResults: list[SearchResultSet] = Field(
        description="List of search result sets shown to the user during the session.",
    )


class HashedDataset(Schema):
    """A dataset as stored by the server, with the user ID replaced by its hash."""

    user_id_hash: str = Field(
        description="SHA3-256 hash of the extension user's user ID.",
        example="b94f6f125c79e3a5ffaa826f584c10d52ada669e6762051b826b55776d05a15",
    )
    date: str = Field(
        description="The date this dataset covers, in `YYYY-MM-DD` format.",
        example="2025-01-07",
    )
    timestamp: int = Field(
        description="Unix timestamp in milliseconds when the dataset was collected.",
        example=1704672000000,
    )
    extensionVersion: str = Field(
        description="Version of the Firefox extension that collected this data.",
        example="0.6.1",
    )
    queryDataset: list[QueryDatasetEntry] = Field(
        description="List of autocomplete interactions.",
    )
    searchResults: list[SearchResultSet] = Field(
        description="List of search result sets.",
    )
