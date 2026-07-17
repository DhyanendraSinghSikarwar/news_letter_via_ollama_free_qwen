"""Scout agent: discover candidate articles from feeds, pinned pages, search.

Three sources, all funnelled into a de-duplicated ``list[Article]``:
1. RSS/Atom feeds (feedparser), filtered to the lookback window.
2. Pinned HTML pages: collect same-domain links, then ONE LLM call classifies
   which links are individual articles.
3. Auto-discovery via DuckDuckGo (ddgs), plus ONE LLM call that proposes
   follow-up queries covering gaps.

Constraint #5 is enforced everywhere the LLM returns URLs: any URL the model
emits that was not in the candidate set we supplied is discarded.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import feedparser
from bs4 import BeautifulSoup

from agents.reader import (
    SEARCH_SLEEP,
    domain_of,
    fetch_html,
    is_blocked,
)
from core import llm
from core.state import Article

try:
    from ddgs import DDGS
except ImportError:  # pragma: no cover
    try:
        from duckduckgo_search import DDGS  # older package name
    except ImportError:
        DDGS = None


def _entry_within_window(entry, cutoff: datetime) -> bool:
    """Keep feed entries published on/after cutoff. Undated entries are kept."""
    for attr in ("published_parsed", "updated_parsed"):
        parsed = getattr(entry, attr, None)
        if parsed:
            published = datetime(*parsed[:6], tzinfo=timezone.utc)
            return published >= cutoff
    return True  # no date => don't discard, let the analyst decide


def from_feeds(feeds: list[str], lookback_days: int) -> list[Article]:
    """Parse each pinned feed and return in-window entries as pinned Articles."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    articles: list[Article] = []
    for feed_url in feeds:
        parsed = feedparser.parse(feed_url)
        source = parsed.feed.get("title", domain_of(feed_url)) if parsed.feed else domain_of(feed_url)
        for entry in parsed.entries:
            link = entry.get("link")
            if not link or is_blocked(link):
                continue
            if not _entry_within_window(entry, cutoff):
                continue
            published = None
            if getattr(entry, "published_parsed", None):
                published = datetime(*entry.published_parsed[:6]).date().isoformat()
            articles.append(
                Article(
                    title=(entry.get("title") or "").strip(),
                    url=link,
                    source=source,
                    origin="pinned",
                    published=published,
                    snippet=(entry.get("summary", "") or "")[:300],
                )
            )
    return articles


def _collect_page_links(page_url: str) -> list[dict]:
    """Fetch a pinned page and return same-domain {text, url} link dicts."""
    html = fetch_html(page_url)
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    page_domain = domain_of(page_url)
    seen: set[str] = set()
    links: list[dict] = []
    for a in soup.find_all("a", href=True):
        absolute = urljoin(page_url, a["href"].split("#")[0])
        if not absolute.startswith("http"):
            continue
        if domain_of(absolute) != page_domain:
            continue
        if absolute in seen or is_blocked(absolute):
            continue
        seen.add(absolute)
        text = a.get_text(strip=True)
        if text:
            links.append({"text": text[:160], "url": absolute})
    return links


def from_pinned_pages(pages: list[str], cfg: dict) -> list[Article]:
    """For each pinned page, ask the LLM which links are individual articles."""
    model = cfg["models"]["worker"]
    num_ctx = cfg["models"]["num_ctx"]
    articles: list[Article] = []

    for page_url in pages:
        links = _collect_page_links(page_url)
        if not links:
            continue

        allowed_urls = {ln["url"] for ln in links}
        # Cap the list handed to the LLM to keep the prompt bounded.
        sample = links[:60]
        listing = "\n".join(f"- {ln['text']} => {ln['url']}" for ln in sample)

        prompt = (
            "You are curating an AI newsletter. Below is a list of links scraped "
            "from a company's news/blog index page, as 'anchor text => URL'.\n"
            "Return ONLY the URLs that point to an INDIVIDUAL AI-related article "
            "or announcement (not category pages, tag pages, navigation, login, "
            "or the index itself).\n"
            'Respond as JSON: {"urls": ["...", "..."]}. Use ONLY URLs from the '
            "list; do not invent or modify any URL.\n\n"
            f"LINKS:\n{listing}"
        )

        def validate(parsed, allowed=allowed_urls):
            if not isinstance(parsed, dict) or "urls" not in parsed:
                raise ValueError('JSON must be an object with a "urls" array.')
            urls = parsed["urls"]
            if not isinstance(urls, list):
                raise ValueError('"urls" must be an array of strings.')
            # Constraint #5: keep only URLs we actually supplied.
            return [u for u in urls if isinstance(u, str) and u in allowed]

        try:
            chosen = llm.json_call(
                model=model, prompt=prompt, validate=validate,
                kind="scout_classify", num_ctx=num_ctx,
            )
        except llm.LLMValidationError:
            chosen = []  # deterministic fallback: skip this page's discovery

        text_by_url = {ln["url"]: ln["text"] for ln in links}
        source = domain_of(page_url)
        for url in chosen:
            articles.append(
                Article(
                    title=text_by_url.get(url, url),
                    url=url,
                    source=source,
                    origin="pinned",
                    snippet="",
                )
            )
    return articles


def _search(query: str, max_results: int) -> list[dict]:
    """Run one DuckDuckGo search limited to the past week."""
    if DDGS is None:
        return []
    try:
        with DDGS() as ddgs:
            return list(
                ddgs.text(query, timelimit="w", max_results=max_results)
            )
    except Exception:  # noqa: BLE001 - network/rate-limit; degrade gracefully
        return []


def _followup_queries(headlines: list[str], n: int, cfg: dict) -> list[str]:
    """One LLM call: propose ``n`` follow-up queries covering gaps."""
    if n <= 0 or not headlines:
        return []
    model = cfg["models"]["worker"]
    num_ctx = cfg["models"]["num_ctx"]
    joined = "\n".join(f"- {h}" for h in headlines[:40])
    prompt = (
        "Here are AI headlines already collected this week:\n"
        f"{joined}\n\n"
        f"Propose {n} additional web search queries that would surface IMPORTANT "
        "AI stories NOT already represented above (different companies, topics, "
        "or angles). Keep queries short and specific.\n"
        'Respond as JSON: {"queries": ["...", "..."]}.'
    )

    def validate(parsed):
        if not isinstance(parsed, dict) or "queries" not in parsed:
            raise ValueError('JSON must be an object with a "queries" array.')
        queries = parsed["queries"]
        if not isinstance(queries, list):
            raise ValueError('"queries" must be an array.')
        cleaned = [q.strip() for q in queries if isinstance(q, str) and q.strip()]
        return cleaned[:n]

    try:
        return llm.json_call(
            model=model, prompt=prompt, validate=validate,
            kind="scout_followup", num_ctx=num_ctx,
        )
    except llm.LLMValidationError:
        return []


def from_discovery(cfg: dict) -> list[Article]:
    """Run seed queries + LLM-proposed follow-ups through DuckDuckGo."""
    disc = cfg["auto_discovery"]
    if not disc.get("enabled", False):
        return []

    blocklist = disc.get("blocklist", [])
    max_per = disc.get("max_results_per_query", 8)
    max_articles = disc.get("max_discovered_articles", 10)

    collected: list[dict] = []
    seed_queries = list(disc.get("search_queries", []))

    for i, query in enumerate(seed_queries):
        collected.extend(_search(query, max_per))
        if i < len(seed_queries) - 1:
            time.sleep(SEARCH_SLEEP)

    headlines = [r.get("title", "") for r in collected if r.get("title")]
    followups = _followup_queries(headlines, disc.get("followup_queries", 0), cfg)
    for query in followups:
        time.sleep(SEARCH_SLEEP)
        collected.extend(_search(query, max_per))

    # Convert to Articles, applying blocklists and de-duplicating by URL.
    articles: list[Article] = []
    seen_urls: set[str] = set()
    for r in collected:
        url = r.get("href") or r.get("url")
        title = r.get("title", "")
        if not url or url in seen_urls:
            continue
        if is_blocked(url, blocklist):
            continue
        seen_urls.add(url)
        articles.append(
            Article(
                title=title.strip(),
                url=url,
                source=domain_of(url),
                origin="discovered",
                snippet=(r.get("body", "") or "")[:300],
            )
        )
        if len(articles) >= max_articles:
            break
    return articles


def discover(cfg: dict, *, use_discovery: bool = True) -> list[Article]:
    """Top-level entry: gather candidates from all enabled sources."""
    lookback = cfg["issue"]["lookback_days"]
    candidates: list[Article] = []
    candidates += from_feeds(cfg.get("pinned_feeds", []), lookback)
    candidates += from_pinned_pages(cfg.get("pinned_pages", []), cfg)
    if use_discovery:
        candidates += from_discovery(cfg)
    return candidates
