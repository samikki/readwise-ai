import logging
import time
from typing import Optional

import requests

from .config import READWISE_TOKEN

logger = logging.getLogger(__name__)

_LIST_URL = "https://readwise.io/api/v3/list/"
_SAVE_URL = "https://readwise.io/api/v3/save/"
_DELETE_URL = "https://readwise.io/api/v3/delete/"
_MAX_RETRIES = 5
_TIMEOUT = 60  # seconds per HTTP request


def _retry_delay(response: requests.Response, attempt: int) -> int:
    """Seconds to wait after a 429: Retry-After if numeric, else exponential back-off."""
    try:
        return int(response.headers.get("Retry-After", ""))
    except (TypeError, ValueError):
        return 10 * (2 ** (attempt - 1))


def _get_with_retry(url: str, params: dict) -> Optional[requests.Response]:
    """GET with exponential back-off on 429."""
    for attempt in range(1, _MAX_RETRIES + 1):
        response = requests.get(
            url=url,
            params=params,
            headers={"Authorization": f"Token {READWISE_TOKEN}"},
            timeout=_TIMEOUT,
        )
        if response.status_code == 200:
            return response
        if response.status_code == 429:
            if attempt == _MAX_RETRIES:
                logger.error("Rate-limited: giving up after %d retries", _MAX_RETRIES)
                return None
            delay = _retry_delay(response, attempt)
            logger.warning(
                "Rate-limited (429). Waiting %ds (attempt %d/%d)", delay, attempt, _MAX_RETRIES
            )
            time.sleep(delay)
        else:
            logger.error("API error %d: %s", response.status_code, response.text)
            return None
    return None


def fetch_documents(
    updated_after: Optional[str] = None,
    location: Optional[str] = None,
    tag: Optional[str] = None,
    with_html: bool = False,
) -> list[dict]:
    """Fetch all documents from Readwise Reader, handling pagination.

    Args:
        tag: Only documents carrying this tag. Reader tag keys are the
            lower-cased tag names, so the name is lower-cased here.
        with_html: Include each document's full ``html_content``.
    """
    full_data: list[dict] = []
    next_page_cursor: Optional[str] = None

    while True:
        params: dict = {}
        if next_page_cursor:
            params["pageCursor"] = next_page_cursor
        if updated_after:
            params["updatedAfter"] = updated_after
        if location:
            params["location"] = location
        if tag:
            params["tag"] = tag.lower()
        if with_html:
            params["withHtmlContent"] = "true"

        response = _get_with_retry(_LIST_URL, params)
        if response is None:
            break

        data = response.json()
        full_data.extend(data["results"])
        next_page_cursor = data.get("nextPageCursor")
        if not next_page_cursor:
            break

    logger.info("Fetched %d documents total", len(full_data))
    return full_data


def save_document(content: dict) -> bool:
    """Post a document to Readwise. Returns True on success."""
    response = requests.post(
        url=_SAVE_URL,
        headers={"Authorization": f"Token {READWISE_TOKEN}"},
        timeout=_TIMEOUT,
        json=content,
    )
    if response.status_code == 201:
        logger.info("Saved document: %s", content.get("title"))
        return True
    logger.error("Failed to save: %d %s", response.status_code, response.text)
    return False


_BOOKS_URL = "https://readwise.io/api/v2/books/"


def fetch_highlighted_urls(url_prefix: str) -> Optional[set[str]]:
    """Return source_urls of documents matching url_prefix that have highlights.

    Uses the Readwise v2 export API which exposes num_highlights per book.
    Fails closed: returns None if any page cannot be fetched or parsed, so
    callers can skip cleanup instead of acting on a partial set.
    """
    highlighted: set[str] = set()
    page = 1
    while True:
        try:
            response = _get_with_retry(
                _BOOKS_URL, {"page_size": 100, "page": page, "category": "articles"}
            )
            if response is None:
                logger.error("v2 books API failed on page %d — highlight check unavailable", page)
                return None
            data = response.json()
            results = data["results"]
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            logger.error("v2 books API failed on page %d (%s) — highlight check unavailable", page, exc)
            return None
        for book in results:
            source_url = book.get("source_url") or ""
            if source_url.startswith(url_prefix) and book.get("num_highlights", 0) > 0:
                highlighted.add(source_url)
        if not data.get("next"):
            break
        page += 1
    logger.info("Found %d highlighted summaries matching %s", len(highlighted), url_prefix)
    return highlighted


def delete_document(doc_id: str) -> bool:
    """Delete a document from Readwise Reader by ID. Returns True on success."""
    for attempt in range(1, _MAX_RETRIES + 1):
        response = requests.delete(
            url=f"{_DELETE_URL}{doc_id}/",
            headers={"Authorization": f"Token {READWISE_TOKEN}"},
            timeout=_TIMEOUT,
        )
        if response.status_code != 429 or attempt == _MAX_RETRIES:
            break
        delay = _retry_delay(response, attempt)
        logger.warning("Delete rate-limited (429). Waiting %ds (attempt %d/%d)", delay, attempt, _MAX_RETRIES)
        time.sleep(delay)
    if response.status_code in (200, 204):
        logger.info("Deleted document: %s", doc_id)
        return True
    logger.error("Failed to delete %s: %d %s", doc_id, response.status_code, response.text)
    return False
