"""HN Ask HN: Who is hiring? monthly thread scraper.

Uses Algolia HN API (no rate limits, single round-trip for the whole comment tree)
to avoid the 429s that hit news.ycombinator.com from CI IPs.
"""
from __future__ import annotations

import re
import httpx
from bs4 import BeautifulSoup

NAME = "hn_whos_hiring"

ALGOLIA_SEARCH_BY_DATE = "https://hn.algolia.com/api/v1/search_by_date"
ALGOLIA_ITEM = "https://hn.algolia.com/api/v1/items/{}"
HN_ITEM_URL = "https://news.ycombinator.com/item?id={}"

UA = "next-bet pipeline (personal job pipeline; contact: zfy@stairvoid.com)"


def find_latest_thread_id(client: httpx.Client) -> int | None:
    """Return the most recent 'Ask HN: Who is hiring?' thread id (sorted by date)."""
    params = {
        "tags": "story,author_whoishiring",
        "hitsPerPage": 30,
    }
    r = client.get(ALGOLIA_SEARCH_BY_DATE, params=params, timeout=30, headers={"User-Agent": UA})
    r.raise_for_status()
    hits = r.json().get("hits", [])
    for h in hits:
        title = (h.get("title") or "").lower()
        if "who is hiring" in title and "wants to be hired" not in title and "freelancer" not in title:
            return int(h["objectID"])
    return None


def fetch_thread(client: httpx.Client, thread_id: int) -> dict | None:
    r = client.get(ALGOLIA_ITEM.format(thread_id), timeout=60, headers={"User-Agent": UA})
    r.raise_for_status()
    return r.json()


def parse_comment(c: dict) -> dict | None:
    text_html = c.get("text") or ""
    if not text_html:
        return None
    soup = BeautifulSoup(text_html, "html.parser")
    plain = soup.get_text("\n", strip=True)
    plain = re.sub(r"\n{3,}", "\n\n", plain)
    if len(plain) < 60:
        return None
    return {
        "source": NAME,
        "source_id": str(c["id"]),
        "source_url": HN_ITEM_URL.format(c["id"]),
        "raw_text": plain[:8000],
        "posted_at": c.get("created_at_i"),
        "by": c.get("author"),
    }


def discover() -> list[dict]:
    """Return list of posting dicts from the latest Who's Hiring thread."""
    with httpx.Client() as client:
        thread_id = find_latest_thread_id(client)
        if not thread_id:
            return []
        thread = fetch_thread(client, thread_id)
        if not thread:
            return []

        out: list[dict] = []
        # children is a list of top-level comments — these are the actual job posts
        for c in (thread.get("children") or []):
            parsed = parse_comment(c)
            if parsed:
                out.append(parsed)
        return out


if __name__ == "__main__":
    items = discover()
    print(f"discovered {len(items)} comments")
    for it in items[:3]:
        print("---", it["source_url"])
        print(it["raw_text"][:300])
