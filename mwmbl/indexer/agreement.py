"""
How closely two crawlers' copies of the same URL agree.

Every submission is written to the pages of each of its terms, and a page already holding
the URL holds another crawler's copy of it. The index server compares the two as it writes
(see rust/mwmbl_core), and a crawler whose copies disagree with many different crawlers is
one whose submissions are worth a closer look.
"""

from typing import NamedTuple, Optional


class Agreement(NamedTuple):
    url: str
    existing_user_id: int
    title_similarity: float
    extract_similarity: float
    extract_empty: bool
    """Whether the incoming copy's extract is empty. A copy with an empty extract scores zero
    against any other, and a quarter of the agreements replayed from a real crawl had one, so
    these need telling apart from copies that disagree."""
    existing_extract_empty: bool
    last_crawled_delta: Optional[int]
    """Seconds from the stored copy's crawl to the incoming one's: pages change, so a large
    gap explains a low similarity that a small one does not. The stored crawl time is the
    latest of the copies merged into it, not necessarily that of its text."""
    title: str
    extract: str
    existing_title: str
    existing_extract: str
