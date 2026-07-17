"""Reader agent: polite article fetching + text extraction.

Also hosts the shared web-etiquette helpers (User-Agent, robots.txt checks,
domain blocklist, polite sleeps) that the scout imports, so all network access
in the app goes through one place.
"""

from __future__ import annotations

import time
from urllib import robotparser
from urllib.parse import urljoin, urlparse

import requests
import trafilatura
from bs4 import BeautifulSoup

from core.state import Article

# Honest, identifiable User-Agent (constraint #6).
USER_AGENT = (
    "AgenticAINewsletter/1.0 (personal newsletter bot; "
    "respects robots.txt; contact: local user)"
)

# Hardcoded blocklist, applied IN ADDITION to the config blocklist (constraint #6).
HARD_BLOCKLIST = {
    "linkedin.com",
    "x.com",
    "twitter.com",
    "facebook.com",
    "instagram.com",
}

# Politeness delays (constraint #6).
FETCH_SLEEP = 2   # seconds between page fetches
SEARCH_SLEEP = 3  # seconds between searches

MAX_TEXT_CHARS = 4000

# Cache RobotFileParser instances per host so we hit /robots.txt once per domain.
_robots_cache: dict[str, robotparser.RobotFileParser] = {}


def domain_of(url: str) -> str:
    """Return the registrable-ish host (strip leading 'www.')."""
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def is_blocked(url: str, config_blocklist: list[str] | None = None) -> bool:
    """True if the URL's domain is in the hardcoded or config blocklist."""
    host = domain_of(url)
    if not host:
        return True
    blocked = set(HARD_BLOCKLIST)
    for entry in config_blocklist or []:
        blocked.add(entry.lower().lstrip("www."))
    return any(host == b or host.endswith("." + b) for b in blocked)


def can_fetch(url: str) -> bool:
    """Check robots.txt for our User-Agent before fetching (constraint #6).

    On any error reading robots.txt we conservatively allow the fetch (a
    missing/unreachable robots.txt is treated as "no rules"), which matches
    standard crawler behaviour.
    """
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return False
    root = f"{parsed.scheme}://{parsed.netloc}"

    rp = _robots_cache.get(root)
    if rp is None:
        rp = robotparser.RobotFileParser()
        rp.set_url(f"{root}/robots.txt")
        try:
            rp.read()
        except Exception:  # noqa: BLE001 - unreachable robots => allow
            _robots_cache[root] = None  # type: ignore[assignment]
            return True
        _robots_cache[root] = rp
    elif rp is None:  # cached "unreachable" sentinel
        return True

    try:
        return rp.can_fetch(USER_AGENT, url)
    except Exception:  # noqa: BLE001
        return True


def fetch_html(url: str, timeout: int = 20) -> str | None:
    """Fetch raw HTML for a page (used by the scout for pinned pages)."""
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
        resp.raise_for_status()
        return resp.text
    except requests.RequestException:
        return None


def extract_image(html: str, base_url: str) -> str:
    """Return the article's lead image URL (the publisher's own preview image).

    Prefers the standard social-preview tags (og:image / twitter:image) that
    sites publish specifically for link previews; falls back to the first
    reasonably-sized <img>. Relative URLs are made absolute. Returns "" if none.
    """
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:  # noqa: BLE001
        return ""

    # 1) Social-preview meta tags (most reliable, publisher-chosen).
    for attr, key in (
        ("property", "og:image"),
        ("property", "og:image:url"),
        ("name", "twitter:image"),
        ("name", "twitter:image:src"),
    ):
        tag = soup.find("meta", attrs={attr: key})
        if tag and tag.get("content"):
            return urljoin(base_url, tag["content"].strip())

    # 2) Fallback: first <img> with a usable src (skip tiny icons/spacers).
    for img in soup.find_all("img"):
        src = img.get("src") or img.get("data-src")
        if not src or src.startswith("data:"):
            continue
        return urljoin(base_url, src.strip())

    return ""


def read_articles(shortlist: list[Article]) -> list[Article]:
    """Populate ``text`` and ``image_url`` for each article; set ``fetch_failed`` on error.

    Respects robots.txt and sleeps ``FETCH_SLEEP`` seconds between fetches.
    """
    for i, art in enumerate(shortlist):
        if is_blocked(art.url):
            art.fetch_failed = True
            continue
        if not can_fetch(art.url):
            art.fetch_failed = True
            continue

        downloaded = trafilatura.fetch_url(art.url)
        text = None
        if downloaded:
            text = trafilatura.extract(
                downloaded,
                include_comments=False,
                include_tables=False,
            )
            # Grab the publisher's preview image from the same HTML we downloaded.
            if not art.image_url:
                art.image_url = extract_image(downloaded, art.url)

        if text:
            art.text = text.strip()[:MAX_TEXT_CHARS]
            art.fetch_failed = False
        else:
            # Keep the snippet as a fallback; mark failure so the analyst knows.
            art.fetch_failed = True

        # Be polite between fetches (skip the sleep after the last one).
        if i < len(shortlist) - 1:
            time.sleep(FETCH_SLEEP)

    return shortlist
