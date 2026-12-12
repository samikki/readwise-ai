"""Full-text pipeline: HTML extraction, article selection and its fallbacks. No real API calls."""

from unittest.mock import MagicMock

import pytest

import build
from readwise_ai import readwise, summariser, taste_profile


@pytest.fixture(autouse=True)
def _no_personal_files(monkeypatch):
    """Tests never read the real (gitignored) profiles; CI has none."""
    monkeypatch.setattr(taste_profile, "load_profile", lambda: "PROFILE")
    monkeypatch.setattr(taste_profile, "load_local_profile", lambda: "")


def _doc(i: int, text: str | None = "body") -> dict:
    return {"id": f"d{i}", "title": f"Title {i}", "summary": "s", "tags": [], "text": text}


# --- HTML to text ---

def test_html_to_text_strips_tags_scripts_and_styles():
    html = "<h1>Head</h1><p>One &amp; two</p><script>alert(1)</script><style>p{}</style><p>Three</p>"
    assert summariser.html_to_text(html) == "Head\nOne & two\nThree"


def test_html_to_text_truncates_at_word_boundary():
    text = summariser.html_to_text("<p>" + "word " * 100 + "</p>", max_chars=30)
    assert len(text) <= 34 and text.endswith(" […]")


@pytest.mark.parametrize("html", [None, "", "<p>   </p>"])
def test_html_to_text_empty_returns_none(html):
    assert summariser.html_to_text(html) is None


def test_filter_and_prioritise_adds_text_from_html_content():
    raw = [{"id": "a", "title": "T", "tags": {}, "html_content": "<p>Hello</p>"}]
    assert summariser.filter_and_prioritise(raw, ignore_tags=[])[0]["text"] == "Hello"


# --- Parsing the selection reply ---

def test_parse_selection_accepts_json_with_surrounding_text():
    reply = 'Here you go:\n{"feature": ["d1", "d2"], "mention": ["d3"]}'
    assert summariser._parse_selection(reply, {"d1", "d2", "d3"}) == (["d1", "d2"], ["d3"])


def test_parse_selection_drops_unknown_and_duplicate_ids():
    reply = '{"feature": ["d1", "x", "d1"], "mention": ["d1", "d2", 5]}'
    assert summariser._parse_selection(reply, {"d1", "d2"}) == (["d1"], ["d2"])


@pytest.mark.parametrize("reply", [None, "", "no json", "{bad json}", '{"feature": []}', '["d1"]'])
def test_parse_selection_unusable_returns_none(reply):
    assert summariser._parse_selection(reply, {"d1"}) is None


# --- Preparing articles for the writing call ---

def test_few_articles_are_sent_with_text_without_selection(monkeypatch):
    monkeypatch.setattr(summariser, "select_articles", MagicMock(side_effect=AssertionError("no call")))
    docs = [_doc(i) for i in range(3)]
    assert summariser.prepare_articles(docs, 2, 2) == docs


def test_many_articles_keep_text_only_on_features(monkeypatch):
    monkeypatch.setattr(summariser, "DIRECT_FULL_TEXT_MAX", 2)
    monkeypatch.setattr(summariser, "select_articles", lambda docs, f, m: (["d3", "d1"], ["d2"]))
    prepared = summariser.prepare_articles([_doc(i) for i in range(5)], 2, 1)
    assert [d["id"] for d in prepared] == ["d3", "d1", "d2"]
    assert [("text" in d) for d in prepared] == [True, True, False]


def test_failed_selection_falls_back_to_all_articles_without_text(monkeypatch):
    monkeypatch.setattr(summariser, "DIRECT_FULL_TEXT_MAX", 2)
    monkeypatch.setattr(summariser, "select_articles", lambda docs, f, m: None)
    prepared = summariser.prepare_articles([_doc(i) for i in range(5)], 2, 1)
    assert len(prepared) == 5 and all("text" not in d for d in prepared)


def test_select_articles_api_error_returns_none(monkeypatch):
    create = MagicMock(side_effect=RuntimeError("API down"))
    monkeypatch.setattr(summariser.client.chat.completions, "create", create)
    assert summariser.select_articles([_doc(i) for i in range(3)], 2, 1) is None


def test_select_articles_sends_metadata_only(monkeypatch):
    sent = {}

    def create(model, messages):
        sent["prompt"] = messages[0]["content"]
        reply = MagicMock()
        reply.choices = [MagicMock(message=MagicMock(content='{"feature": ["d0"], "mention": []}'))]
        return reply

    monkeypatch.setattr(summariser.client.chat.completions, "create", create)
    result = summariser.select_articles([_doc(0, text="SECRET BODY TEXT")], 1, 0)
    assert result == (["d0"], [])
    assert "SECRET BODY TEXT" not in sent["prompt"]


def test_empty_model_reply_raises_instead_of_posting(monkeypatch):
    reply = MagicMock()
    reply.choices = [MagicMock(message=MagicMock(content=None))]
    monkeypatch.setattr(summariser.client.chat.completions, "create", lambda **kw: reply)
    with pytest.raises(RuntimeError):
        summariser.generate_watch_summary([_doc(0)])


# --- Readwise requests ---

def test_fetch_documents_sends_tag_and_html_params(monkeypatch):
    seen = {}

    def get(url, params=None, headers=None, **kw):
        seen.update(params)
        r = MagicMock(status_code=200)
        r.json.return_value = {"results": [], "nextPageCursor": None}
        return r

    monkeypatch.setattr(readwise.requests, "get", get)
    readwise.fetch_documents(tag="WatchSummary", with_html=True)
    assert seen["tag"] == "watchsummary" and seen["withHtmlContent"] == "true"


def test_cleanup_asks_api_for_tagged_documents_only(monkeypatch):
    calls = []
    monkeypatch.setattr(build, "fetch_highlighted_urls", lambda prefix: set())
    monkeypatch.setattr(build, "fetch_documents", lambda **kw: calls.append(kw) or [])
    build._cleanup_old_summaries(1, url_prefix="https://example.com/s/")
    build._cleanup_keep_latest(url_prefix="https://example.com/w/", keep=1, tag="WatchSummary")
    assert [c["tag"] for c in calls] == ["Summary", "WatchSummary"]


def test_delete_retries_on_429(monkeypatch):
    statuses = iter([429, 429, 204])

    def delete(url, headers=None, **kw):
        return MagicMock(status_code=next(statuses), headers={"Retry-After": "0"}, text="")

    monkeypatch.setattr(readwise.requests, "delete", delete)
    monkeypatch.setattr(readwise.time, "sleep", lambda s: None)
    assert readwise.delete_document("abc") is True


# --- Output sanitising (prompt-injection guard) ---

from readwise_ai.sanitise import sanitise_html  # noqa: E402

ART = "https://news.example.org/story"


def test_sanitiser_keeps_formatting_and_known_links():
    out = sanitise_html(f'<h2>Hi</h2><p>A <strong>b</strong> <a href="{ART}/">story</a></p>', {ART})
    assert out == f'<h2>Hi</h2><p>A <strong>b</strong> <a href="{ART}/" rel="noopener noreferrer">story</a></p>'


@pytest.mark.parametrize("bad", [
    '<script>alert(1)</script>',
    '<img src="https://evil.example/x.png?d=profile">',
    '<iframe src="https://evil.example"></iframe>',
    '<style>body{background:url(https://evil.example)}</style>',
])
def test_sanitiser_removes_active_content(bad):
    out = sanitise_html(f"<p>ok</p>{bad}", {ART})
    assert "evil" not in out and "alert" not in out and "<script" not in out and out.startswith("<p>ok</p>")


def test_sanitiser_drops_unknown_and_javascript_links_but_keeps_text():
    out = sanitise_html('<a href="https://evil.example/?q=secret">click</a> <a href="javascript:alert(1)">x</a>', {ART})
    assert out == "click x"


def test_sanitiser_strips_event_handler_attributes():
    out = sanitise_html('<p onclick="steal()" style="x">t</p>', set())
    assert out == "<p>t</p>"


def test_html_summary_output_is_sanitised(monkeypatch):
    reply = MagicMock()
    reply.choices = [MagicMock(message=MagicMock(content='<p>Hi</p><script>x()</script><a href="https://evil.example">e</a>'))]
    monkeypatch.setattr(summariser.client.chat.completions, "create", lambda **kw: reply)
    out = summariser.generate_html_summary([{**_doc(0), "source_url": ART}])
    assert out == "<html><body><p>Hi</p>e</body></html>"


def test_watch_payload_escapes_model_text():
    payload = summariser.build_watch_payload('**Hi**\n<script>x()</script>', "feed")
    assert "<script>" not in payload["html"] and "&lt;script&gt;" in payload["html"]


def test_non_web_source_url_is_dropped_so_readwise_url_is_used():
    raw = [{"id": "e1", "title": "Newsletter", "tags": {}, "source_url": "mailto:reader-forwarded-email/abc"}]
    doc = summariser.filter_and_prioritise(raw, ignore_tags=[])[0]
    assert doc["source_url"] is None and doc["readwise_url"] == "https://read.readwise.io/read/e1"
