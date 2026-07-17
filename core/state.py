"""Shared data structures and the seen-articles store.

Everything the pipeline passes around lives here so the agents stay decoupled:
they read/write fields on ``Article`` and ``IssueState`` and never import each
other.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Optional


# Maximum number of article uids kept in seen_articles.json (FIFO trimmed).
MAX_SEEN = 2000


def make_uid(url: str) -> str:
    """Stable short id for an article, derived from its URL.

    URLs are the only globally unique handle we have, so we hash the URL
    rather than the (mutable, sometimes missing) title.
    """
    return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:16]


def normalize_title(title: str) -> str:
    """Normalized title key used for fuzzy dedupe.

    Lowercase, strip non-alphanumerics, keep the first 60 chars. Two articles
    that collapse to the same key are treated as duplicates.
    """
    cleaned = re.sub(r"[^a-z0-9]+", "", (title or "").lower())
    return cleaned[:60]


@dataclass
class Article:
    """A single candidate story as it flows through the pipeline.

    Fields are progressively populated: scout sets identity + snippet, reader
    fills ``text``, analyst fills ``score``/``summary``/``category``.
    """

    title: str
    url: str
    source: str                       # human-readable origin (feed/site/query)
    origin: str = "discovered"        # "pinned" or "discovered" (dedupe/guarantee logic)
    published: Optional[str] = None   # ISO date string if known
    snippet: str = ""                 # short teaser from feed/search

    # Filled by the reader.
    text: str = ""
    image_url: str = ""               # scraped og:image / lead image (absolute URL)
    fetch_failed: bool = False

    # Filled by the analyst.
    score: int = 0
    score_reason: str = ""
    summary: str = ""
    category: str = ""

    @property
    def uid(self) -> str:
        return make_uid(self.url)

    @property
    def title_key(self) -> str:
        return normalize_title(self.title)


@dataclass
class IssueState:
    """Mutable bag shared across the pipeline for a single run."""

    generated_at: datetime = field(default_factory=datetime.now)
    lookback_days: int = 7
    max_articles: int = 12

    candidates: list[Article] = field(default_factory=list)   # scout output
    selected: list[Article] = field(default_factory=list)     # analyst output

    # Editor output.
    issue_title: str = ""
    intro: str = ""
    top_pick_title: str = ""
    closing: str = ""

    @property
    def date_str(self) -> str:
        return self.generated_at.strftime("%Y-%m-%d")


class SeenStore:
    """Load/save the set of already-published article uids.

    Kept deliberately tiny (a JSON list) so it is trivially inspectable and
    portable. Trimmed to the most recent ``MAX_SEEN`` entries on save.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.uids: list[str] = self._load()

    def _load(self) -> list[str]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [str(u) for u in data]
        except (json.JSONDecodeError, OSError):
            pass
        return []

    def contains(self, uid: str) -> bool:
        return uid in set(self.uids)

    def add_many(self, uids: list[str]) -> None:
        existing = set(self.uids)
        for uid in uids:
            if uid not in existing:
                self.uids.append(uid)
                existing.add(uid)

    def save(self) -> None:
        trimmed = self.uids[-MAX_SEEN:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(trimmed, indent=2), encoding="utf-8")


def article_to_dict(article: Article) -> dict:
    """Serialize an Article (used by the mock/render fixtures and tests)."""
    return asdict(article)
