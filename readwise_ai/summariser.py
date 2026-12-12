import html
import json
import logging
import re
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

from .config import (
    DEFAULT_MAX_ARTICLES,
    DIRECT_FULL_TEXT_MAX,
    FULL_TEXT_ARTICLES,
    FULL_TEXT_CHARS,
    IGNORE_TAGS,
    MENTION_ARTICLES,
    OPENAI_MODEL,
    OUTPUT_LANGUAGE,
    READER_NAME,
    SUMMARY_URL_PREFIX,
    WATCH_FULL_TEXT_ARTICLES,
    WATCH_MAX_WORDS,
    WATCH_TAG,
    WATCH_URL_PREFIX,
)
from .openai_client import client
from .sanitise import sanitise_html

logger = logging.getLogger(__name__)


def _normalise_tags(raw_tags: dict | list) -> list[str]:
    if isinstance(raw_tags, dict):
        return [v["name"] for v in raw_tags.values()]
    return list(raw_tags)


def _sanitise_text(value: str | None) -> str | None:
    """Remove lone Unicode surrogates that produce invalid UTF-8 / broken JSON.

    Python's json.dumps(ensure_ascii=False) passes lone surrogates through
    as-is, but they are not valid UTF-8. When included in an HTTP request body
    this causes OpenAI to return 400 "could not parse JSON body".
    """
    if value is None:
        return None
    # encode with 'surrogatepass' to accept surrogates, then decode with
    # 'replace' to substitute them with the Unicode replacement character U+FFFD.
    return value.encode("utf-8", errors="surrogatepass").decode("utf-8", errors="replace")


_BLOCK_TAGS = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "tr", "section", "article"}
_SKIP_TAGS = {"script", "style", "noscript", "svg", "iframe"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str | None, max_chars: int = FULL_TEXT_CHARS) -> str | None:
    """Plain text of an article's HTML, whitespace collapsed, cut at max_chars."""
    if not html:
        return None
    parser = _TextExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # malformed HTML must never break a run
        logger.debug("Could not parse article HTML", exc_info=True)
        return None
    text = "".join(parser.parts)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    if not text:
        return None
    if len(text) > max_chars:
        text = text[:max_chars].rsplit(" ", 1)[0] + " […]"
    return _sanitise_text(text)


def filter_and_prioritise(
    raw_docs: list[dict],
    ignore_tags: list[str] = IGNORE_TAGS,
    max_articles: int = DEFAULT_MAX_ARTICLES,
) -> list[dict]:
    """Filter ignored tags and cap at max_articles.

    All articles from the timeframe are included regardless of read status.
    Ordering and priority is fully delegated to the AI model via the
    taste profile and local profile.
    """
    processed: list[dict] = []
    for doc in raw_docs:
        tags = _normalise_tags(doc.get("tags", {}))
        if any(t in ignore_tags for t in tags):
            continue
        doc_id = doc.get("id", "")
        processed.append(
            {
                "id": doc_id,
                "readwise_url": f"https://read.readwise.io/read/{doc_id}" if doc_id else None,
                "title": _sanitise_text(doc.get("title")),
                "author": _sanitise_text(doc.get("author")),
                "tags": tags,
                "summary": _sanitise_text(doc.get("summary")),
                "site_name": _sanitise_text(doc.get("site_name")),
                # Only web links; Reader's internal mailto: URLs for newsletters are
                # dropped so the model links those through readwise_url instead.
                "source_url": src if (src := doc.get("source_url") or "").startswith(("https://", "http://")) else None,
                "published_date": doc.get("published_date"),
                "text": html_to_text(doc.get("html_content")),
            }
        )

    if len(processed) > max_articles:
        logger.warning(
            "Capping articles at %d (have %d). Increase --max-articles to include more.",
            max_articles,
            len(processed),
        )
        processed = processed[:max_articles]

    logger.info("%d articles selected for summary", len(processed))
    return processed


def _log_usage(label: str, response: object) -> None:
    """Log token usage so the daily free-token budget can be watched in the logs."""
    usage = getattr(response, "usage", None)
    if usage is not None:
        logger.info("%s tokens: %s in, %s out", label, getattr(usage, "prompt_tokens", "?"), getattr(usage, "completion_tokens", "?"))


_SELECT_TEMPLATE_PATH = Path(__file__).parent.parent / "templates" / "select_prompt_template.md"


def _without_text(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if k != "text"}


def _parse_selection(reply: str, valid_ids: set[str]) -> tuple[list[str], list[str]] | None:
    """Parse {"feature": [...], "mention": [...]} from a model reply; None if unusable."""
    match = re.search(r"\{.*\}", reply or "", re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None

    def ids(key: str) -> list[str]:
        raw = data.get(key) or []
        return [i for i in raw if isinstance(i, str) and i in valid_ids] if isinstance(raw, list) else []

    feature = list(dict.fromkeys(ids("feature")))
    mention = [i for i in dict.fromkeys(ids("mention")) if i not in feature]
    return (feature, mention) if feature else None


def select_articles(
    docs: list[dict], n_feature: int, n_mention: int, model: str = OPENAI_MODEL
) -> tuple[list[str], list[str]] | None:
    """First model call: choose which articles to feature and which to mention.

    Sends metadata only. Returns (feature_ids, mention_ids), or None if the
    call or its reply fails, so the caller can fall back to metadata only.
    """
    from .taste_profile import render_prompt

    rendered = render_prompt(
        n_articles=len(docs),
        articles_json=json.dumps([_without_text(d) for d in docs], ensure_ascii=False, indent=2),
        language=OUTPUT_LANGUAGE,
        template_path=_SELECT_TEMPLATE_PATH,
        extra={"n_feature": n_feature, "n_mention": n_mention},
    )
    logger.info("Selecting up to %d feature and %d mention articles from %d with %s", n_feature, n_mention, len(docs), model)
    try:
        response = client.chat.completions.create(model=model, messages=[{"role": "user", "content": rendered}])
        reply = response.choices[0].message.content
        _log_usage("Selection", response)
    except Exception:
        logger.warning("Article selection call failed — falling back to metadata only", exc_info=True)
        return None
    selection = _parse_selection(reply, {d["id"] for d in docs if d.get("id")})
    if selection is None:
        logger.warning("Article selection reply was unusable — falling back to metadata only")
        return None
    feature, mention = selection
    return feature[:n_feature], mention[:n_mention]


def prepare_articles(docs: list[dict], n_feature: int, n_mention: int) -> list[dict]:
    """Decide which articles reach the writing call, and which carry their text.

    Few articles: all are sent with their text. Many: a selection call picks
    features (sent with text) and mentions (metadata only); the rest are
    dropped. If selection fails, every article is sent as metadata only,
    exactly as before the full-text pipeline existed.
    """
    if len(docs) <= DIRECT_FULL_TEXT_MAX:
        return docs
    selection = select_articles(docs, n_feature, n_mention)
    if selection is None:
        return [_without_text(d) for d in docs]
    feature_ids, mention_ids = selection
    by_id = {d["id"]: d for d in docs if d.get("id")}
    prepared = [by_id[i] for i in feature_ids] + [_without_text(by_id[i]) for i in mention_ids]
    with_text = sum(1 for d in prepared if d.get("text"))
    logger.info("Writing from %d articles: %d featured (%d with text), %d mentions", len(prepared), len(feature_ids), with_text, len(mention_ids))
    return prepared


def generate_html_summary(docs: list[dict], model: str = OPENAI_MODEL) -> str:
    """Select articles, then one OpenAI call → complete HTML document."""
    from .taste_profile import render_prompt  # imported here so missing-file errors surface at call time

    docs = prepare_articles(docs, FULL_TEXT_ARTICLES, MENTION_ARTICLES)
    rendered = render_prompt(
        n_articles=len(docs),
        articles_json=json.dumps(docs, ensure_ascii=False, indent=2),
        language=OUTPUT_LANGUAGE,
    )

    logger.info("Sending %d articles to %s", len(docs), model)
    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": rendered}],
    )

    _log_usage("Briefing", response)
    body = response.choices[0].message.content
    if not body:
        raise RuntimeError("Model returned an empty briefing")
    allowed_urls = {u for d in docs for u in (d.get("source_url"), d.get("readwise_url")) if u}
    return f"<html><body>{sanitise_html(body, allowed_urls)}</body></html>"


def build_readwise_payload(html: str, source: str) -> dict:
    """Wrap generated HTML in the Readwise save API payload."""
    timestamp = datetime.now().isoformat()
    date_title = timestamp[:10].replace("-", ".")
    return {
        "url": f"{SUMMARY_URL_PREFIX}{timestamp}",
        "title": f"{READER_NAME}'s briefing on {date_title} from {source}",
        "should_clean_html": False,
        "html": html,
        "tags": ["Summary"],
        "published_date": timestamp,
        "location": "new",
        "saved_using": "AI summarizer",
        "author": "AI",
        "category": "article",
    }


# --- Watch summary (short, glanceable) ---

_WATCH_TEMPLATE_PATH = Path(__file__).parent.parent / "templates" / "watch_prompt_template.md"


def generate_watch_summary(docs: list[dict], model: str = OPENAI_MODEL) -> str:
    """Select articles if needed, then one OpenAI call → short plain-text watch briefing."""
    from .taste_profile import render_prompt

    docs = prepare_articles(docs, WATCH_FULL_TEXT_ARTICLES, 0)
    rendered = render_prompt(
        n_articles=len(docs),
        articles_json=json.dumps(docs, ensure_ascii=False, indent=2),
        language=OUTPUT_LANGUAGE,
        template_path=_WATCH_TEMPLATE_PATH,
        max_words=WATCH_MAX_WORDS,
    )

    logger.info("Sending %d articles to %s for watch summary", len(docs), model)
    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": rendered}],
    )

    _log_usage("Watch", response)
    text = response.choices[0].message.content
    if not text:
        raise RuntimeError("Model returned an empty watch briefing")
    return text


def build_watch_payload(text: str, source: str) -> dict:
    """Wrap plain-text watch summary in the Readwise save API payload."""
    timestamp = datetime.now().isoformat()
    date_title = timestamp[:10].replace("-", ".")
    # Wrap plain text in minimal HTML for Readwise (preserving line breaks)
    html_body = html.escape(text, quote=False).replace("\n", "<br>\n")
    return {
        "url": f"{WATCH_URL_PREFIX}{timestamp}",
        "title": f"{READER_NAME}'s watch briefing on {date_title}",
        "summary": text,  # Plain text in summary field — returned by list API
        "should_clean_html": False,
        "html": f"<html><body><p>{html_body}</p></body></html>",
        "tags": [WATCH_TAG],
        "published_date": timestamp,
        "location": "new",
        "saved_using": "AI summarizer",
        "author": "AI",
        "category": "article",
    }
