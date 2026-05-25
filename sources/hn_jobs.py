"""HN Jobs page (news.ycombinator.com/jobs) — paid YC company hiring posts.

Each post is a story with tag=job. Title pattern: 'Company X Is Hiring Y (Location)'.
We pull recent jobs via Algolia search_by_date.
"""
from __future__ import annotations

import re
import httpx
from bs4 import BeautifulSoup

NAME = "hn_jobs"

ALGOLIA_SEARCH = "https://hn.algolia.com/api/v1/search_by_date"
HN_ITEM_URL = "https://news.ycombinator.com/item?id={}"

UA = "next-bet pipeline (personal job pipeline; contact: zfy@stairvoid.com)"


def discover(max_pages: int = 3) -> list[dict]:
    """Fetch recent HN job postings (each post = one opportunity)."""
    items: list[dict] = []
    with httpx.Client() as client:
        for page in range(max_pages):
            params = {
                "tags": "job",
                "hitsPerPage": 100,
                "page": page,
            }
            r = client.get(ALGOLIA_SEARCH, params=params, timeout=30, headers={"User-Agent": UA})
            r.raise_for_status()
            hits = r.json().get("hits", [])
            if not hits:
                break
            for h in hits:
                title = h.get("title") or ""
                story_text_html = h.get("story_text") or ""
                url = h.get("url") or HN_ITEM_URL.format(h["objectID"])
                plain_body = ""
                if story_text_html:
                    plain_body = BeautifulSoup(story_text_html, "html.parser").get_text("\n", strip=True)
                # Compose raw_text from title + body + url
                raw = f"{title}\n\nURL: {url}\n\n{plain_body}".strip()
                if len(raw) < 30:
                    continue
                items.append({
                    "source": NAME,
                    "source_id": str(h["objectID"]),
                    "source_url": HN_ITEM_URL.format(h["objectID"]),
                    "raw_text": raw[:8000],
                    "posted_at": h.get("created_at_i"),
                    "by": h.get("author"),
                })
    return items


if __name__ == "__main__":
    items = discover(max_pages=1)
    print(f"discovered {len(items)} items")
    for it in items[:3]:
        print("---", it["source_url"])
        print(it["raw_text"][:300])
