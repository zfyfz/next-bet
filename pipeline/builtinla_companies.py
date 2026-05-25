"""Scrape BuiltInLA's Companies directory (vs jobs pages).

BuiltInLA lists ~6000+ LA tech companies at /companies. Each card links to
/company/{slug-with-disambiguation-suffix}. We harvest the display name +
strip the BuiltInLA-internal `-N` suffix so the name is clean for ATS probe.

One-time bulk run (`fetch_all`) walks pagination until 3 consecutive empty
pages or hard cap. Incremental run (`fetch_pages`) can be called weekly to
catch newly-listed companies (BuiltInLA orders roughly by recency).
"""
from __future__ import annotations

import re
import time
import httpx
from bs4 import BeautifulSoup

BASE_URL = "https://www.builtinla.com/companies"
USER_AGENT = "next-bet harvest (personal job pipeline; contact: zfy@stairvoid.com)"
REQUEST_TIMEOUT = 15
PAGE_SLEEP = 0.6        # polite delay between page fetches
MAX_PAGES_DEFAULT = 350 # ~7000 companies upper bound; their actual catalog is ~6k
CONSECUTIVE_EMPTY_STOP = 3


def _extract_companies_from_page(html: str) -> list[dict]:
    """Returns list of {slug, name} dicts for one page of BuiltInLA companies."""
    soup = BeautifulSoup(html, "html.parser")
    out: list[dict] = []
    seen_slugs = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if not href.startswith("/company/"):
            continue
        slug_with_suffix = href.split("/company/")[1].split("/")[0]
        if not slug_with_suffix or slug_with_suffix in seen_slugs:
            continue
        # Use display name if anchor has text; fallback to slug
        display = a.get_text(strip=True)
        if not display or len(display) > 80:
            # Probably a tile wrapper without text — derive name from slug
            display = re.sub(r"-\d+$", "", slug_with_suffix).replace("-", " ").title()
        # Reasonable display name range
        if len(display) < 2 or len(display) > 80:
            continue
        seen_slugs.add(slug_with_suffix)
        out.append({"slug": slug_with_suffix, "name": display})
    return out


def fetch_pages(page_start: int = 1, page_count: int = 50,
                consecutive_empty_stop: int = CONSECUTIVE_EMPTY_STOP) -> list[dict]:
    """Fetch a range of pages. Returns deduped companies (by display name)."""
    headers = {"User-Agent": USER_AGENT}
    items: dict[str, dict] = {}     # keyed by name.lower() for dedup
    empty_run = 0
    with httpx.Client(headers=headers, timeout=REQUEST_TIMEOUT, follow_redirects=True) as client:
        for offset in range(page_count):
            page = page_start + offset
            try:
                r = client.get(BASE_URL, params={"page": page})
            except Exception as e:
                print(f"  [builtinla.companies] page {page} ERR {type(e).__name__}: {e}")
                empty_run += 1
                if empty_run >= consecutive_empty_stop:
                    break
                continue
            if r.status_code != 200:
                print(f"  [builtinla.companies] page {page} HTTP {r.status_code}")
                empty_run += 1
                if empty_run >= consecutive_empty_stop:
                    break
                continue
            page_items = _extract_companies_from_page(r.text)
            if not page_items:
                empty_run += 1
                if empty_run >= consecutive_empty_stop:
                    break
                continue
            empty_run = 0
            new_on_page = 0
            for it in page_items:
                key = it["name"].lower()
                if key not in items:
                    items[key] = it
                    new_on_page += 1
            if (page % 20 == 0) or page < 3:
                print(f"  [builtinla.companies] page {page}: {len(page_items)} on page, {new_on_page} new (running total: {len(items)})")
            time.sleep(PAGE_SLEEP)
    return list(items.values())


def fetch_all(max_pages: int = MAX_PAGES_DEFAULT) -> list[dict]:
    """One-time bulk harvest. Stops on consecutive empty pages."""
    return fetch_pages(page_start=1, page_count=max_pages)


if __name__ == "__main__":
    items = fetch_pages(1, 5)
    print(f"\nGot {len(items)} unique companies from first 5 pages")
    for c in items[:8]:
        print(f"  {c['name']} -> {c['slug']}")
