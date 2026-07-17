"""Acceptance tests that run WITHOUT Ollama or network access.

Covers spec acceptance tests #3 (mock render), #4 (JSON retry -> fallback),
and #5 (no out-of-set URL survives). Run:

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

# Make the project root importable when run from anywhere.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from html.parser import HTMLParser

from core import llm, render
from core.state import Article, IssueState

CATEGORIES = ["Research", "Product Launch", "Industry", "Tools", "Policy"]


class _WellFormedChecker(HTMLParser):
    """Tiny well-formedness check: every start tag gets a matching end tag.

    Void elements (meta, br, ...) are ignored. This is enough to catch grossly
    malformed template output without pulling in a heavy dependency.
    """

    VOID = {"meta", "br", "img", "hr", "input", "link", "!doctype"}

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[str] = []
        self.ok = True

    def handle_starttag(self, tag, attrs):
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()
        elif tag in self.stack:
            # unwind to the matching tag (tolerate optional-close quirks)
            while self.stack and self.stack.pop() != tag:
                pass
        else:
            self.ok = False


def _fixture_state() -> IssueState:
    """Deterministic issue with a top pick and one item in three categories."""
    state = IssueState()
    state.issue_title = "Weekly Signal in Machine Intelligence"
    state.intro = "Three themes shaped the week."
    state.closing = "Until next week."
    state.top_pick_title = "Frontier Model Sets New Benchmark"

    state.selected = [
        Article(title="Frontier Model Sets New Benchmark",
                url="https://example.com/frontier", source="Example Research",
                origin="pinned", score=9, summary="A new model tops evals.",
                category="Research"),
        Article(title="Startup Ships Agent Platform",
                url="https://example.com/agent", source="Example Co",
                origin="discovered", score=7, summary="An agent SDK launched.",
                category="Product Launch"),
        Article(title="New Open Toolkit Released",
                url="https://example.com/toolkit", source="Example Labs",
                origin="discovered", score=6, summary="A toolkit is now open source.",
                category="Tools"),
    ]
    return state


class TestRenderFixture(unittest.TestCase):
    """Acceptance test #3: render produces valid HTML with expected content."""

    def test_render_contains_top_story_and_categories(self):
        state = _fixture_state()
        html, markdown = render.render_issue(state, CATEGORIES)

        # Well-formed enough.
        checker = _WellFormedChecker()
        checker.feed(html)
        self.assertTrue(checker.ok, "HTML is not well-formed")
        self.assertIn("<!DOCTYPE html>", html)

        # Top story present (and NOT duplicated into the category list).
        self.assertIn("Frontier Model Sets New Benchmark", html)
        self.assertIn("Top Story", html)

        # One item per populated category: headers + titles + summaries.
        for category in ("Research", "Product Launch", "Tools"):
            self.assertIn(category, html)
        self.assertIn("Startup Ships Agent Platform", html)
        self.assertIn("New Open Toolkit Released", html)

        # A category with no items should not appear as a section header link.
        # (Policy has no stories in the fixture.)
        self.assertNotIn(">Policy<", html)

        # Markdown mirror includes the top story title.
        self.assertIn("Frontier Model Sets New Benchmark", markdown)


class _FakeClient:
    """Fake Ollama client returning a scripted sequence of raw responses."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0

    def generate(self, **kwargs):
        self.calls += 1
        raw = self._responses[min(self.calls - 1, len(self._responses) - 1)]
        return {"response": raw, "eval_count": 1, "prompt_eval_count": 1}


class TestJsonRetryFallback(unittest.TestCase):
    """Acceptance test #4: malformed response -> retry -> fallback path."""

    def _patch_client(self, client):
        self._orig = llm._client
        llm._client = lambda host: client  # type: ignore[assignment]

    def tearDown(self):
        if hasattr(self, "_orig"):
            llm._client = self._orig  # type: ignore[assignment]

    def test_retries_once_then_raises(self):
        # Two malformed responses -> LLMValidationError, and generate called 2x.
        client = _FakeClient(["not json at all", '{"nope": 1}'])
        self._patch_client(client)

        def validate(parsed):
            if "score" not in parsed:
                raise ValueError('missing "score"')
            return parsed

        with self.assertRaises(llm.LLMValidationError):
            llm.json_call(model="m", prompt="p", validate=validate)
        self.assertEqual(client.calls, 2, "should attempt exactly twice")

    def test_recovers_on_retry(self):
        # First malformed, second valid -> returns validated value, no raise.
        client = _FakeClient(["garbage", '{"score": 8}'])
        self._patch_client(client)

        def validate(parsed):
            if "score" not in parsed:
                raise ValueError('missing "score"')
            return parsed

        result = llm.json_call(model="m", prompt="p", validate=validate)
        self.assertEqual(result["score"], 8)
        self.assertEqual(client.calls, 2)

    def test_analyst_summarize_deterministic_fallback(self):
        # When json_call always fails, analyst must fall back to 250-char summary
        # and category "News" (constraint #3) rather than crash.
        from agents import analyst

        orig = llm.json_call

        def always_fail(**kwargs):
            raise llm.LLMValidationError("forced")

        llm.json_call = always_fail  # type: ignore[assignment]
        try:
            body = "X" * 500
            art = Article(title="T", url="https://ex.com/a", source="s", text=body)
            cfg = {"models": {"worker": "m", "num_ctx": 8192},
                   "issue": {"categories": CATEGORIES, "tone": "t"}}
            analyst.summarize([art], cfg)
        finally:
            llm.json_call = orig  # type: ignore[assignment]

        self.assertEqual(art.category, "News")
        self.assertEqual(art.summary, "X" * 250)


class TestUrlEnforcement(unittest.TestCase):
    """Acceptance test #5: an LLM-invented URL never survives (constraint #5)."""

    def test_spoofed_url_discarded(self):
        from agents import scout

        page_url = "https://news.example.com/index"
        real_article = "https://news.example.com/story-one"
        html = f"""
        <html><body>
          <a href="/story-one">Real AI Story One</a>
          <a href="/about">About</a>
        </body></html>
        """

        orig_fetch = scout.fetch_html
        orig_json = llm.json_call
        scout.fetch_html = lambda url, timeout=20: html  # type: ignore[assignment]

        # Fake json_call runs the REAL validate closure on a spoofed payload
        # that includes a fabricated URL not present on the page.
        spoof = {
            "urls": [
                real_article,                          # legitimate, in-set
                "https://evil.example.com/injected",   # fabricated, out-of-set
            ]
        }

        def fake_json_call(*, model, prompt, validate, **kwargs):
            return validate(spoof)

        llm.json_call = fake_json_call  # type: ignore[assignment]
        scout_json = getattr(scout.llm, "json_call")
        scout.llm.json_call = fake_json_call  # scout calls via its own import
        try:
            cfg = {"models": {"worker": "m", "num_ctx": 8192}}
            articles = scout.from_pinned_pages([page_url], cfg)
        finally:
            scout.fetch_html = orig_fetch  # type: ignore[assignment]
            llm.json_call = orig_json  # type: ignore[assignment]
            scout.llm.json_call = scout_json

        urls = {a.url for a in articles}
        self.assertIn(real_article, urls)
        self.assertNotIn("https://evil.example.com/injected", urls)


if __name__ == "__main__":
    unittest.main()
