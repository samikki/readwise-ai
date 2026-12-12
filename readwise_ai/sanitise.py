"""Allowlist sanitiser for model-written HTML.

The briefing prompt carries third-party article text, so the model's reply is
treated as untrusted: only simple formatting tags survive, every attribute is
dropped, and a link survives only if it points at one of the articles the model
was given. Anything else keeps its text and loses its markup.
"""

import html
from html.parser import HTMLParser

_ALLOWED_TAGS = {"h2", "h3", "h4", "p", "ul", "ol", "li", "strong", "em", "b", "i", "blockquote", "br"}
_VOID_TAGS = {"br"}
# Elements whose content is dropped along with the tag
_DROP_CONTENT_TAGS = {"script", "style", "iframe", "object", "embed", "svg", "math", "template", "noscript", "head", "title"}


def _norm(url: str) -> str:
    return url.strip().rstrip("/")


class _Sanitiser(HTMLParser):
    def __init__(self, allowed_urls: set[str]) -> None:
        super().__init__(convert_charrefs=True)
        self.allowed_urls = {_norm(u) for u in allowed_urls if u}
        self.out: list[str] = []
        self.open_links: list[bool] = []  # per <a>: did we emit an opening tag?
        self._drop = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _DROP_CONTENT_TAGS:
            self._drop += 1
            return
        if self._drop:
            return
        if tag == "a":
            href = dict(attrs).get("href") or ""
            ok = href.lower().startswith(("https://", "http://")) and _norm(href) in self.allowed_urls
            if ok:
                self.out.append(f'<a href="{html.escape(href.strip(), quote=True)}" rel="noopener noreferrer">')
            self.open_links.append(ok)
        elif tag in _ALLOWED_TAGS:
            self.out.append(f"<{tag}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self._drop and tag in _VOID_TAGS:
            self.out.append(f"<{tag}>")

    def handle_endtag(self, tag: str) -> None:
        if tag in _DROP_CONTENT_TAGS:
            if self._drop:
                self._drop -= 1
            return
        if self._drop:
            return
        if tag == "a":
            if self.open_links and self.open_links.pop():
                self.out.append("</a>")
        elif tag in _ALLOWED_TAGS and tag not in _VOID_TAGS:
            self.out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self._drop:
            self.out.append(html.escape(data, quote=False))


def sanitise_html(markup: str, allowed_urls: set[str]) -> str:
    """Return markup reduced to allowlisted tags and links to allowed_urls only."""
    parser = _Sanitiser(allowed_urls)
    parser.feed(markup or "")
    parser.close()
    # Close any link left open by truncated input
    parser.out.extend("</a>" for ok in parser.open_links if ok)
    return "".join(parser.out)
