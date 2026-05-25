"""YC company directory — pulls yc-oss community-maintained mirror of all
Y Combinator companies. We filter for active CA-based companies that are
currently hiring; each becomes a discovery candidate. The score LLM evaluates
whether the company fits the thesis based on description + sector tags."""
from __future__ import annotations

import re
import httpx

NAME = "yc_companies"

YC_OSS_ALL = "https://yc-oss.github.io/api/companies/all.json"
YC_PROFILE_URL = "https://www.ycombinator.com/companies/{slug}"

UA = "next-bet pipeline (personal job pipeline; contact: zfy@stairvoid.com)"

# California city / region patterns — used to filter at source level.
CA_TOKENS = [
    "san francisco", "sf", "bay area", "south san francisco",
    "palo alto", "mountain view", "menlo park", "redwood city",
    "san jose", "san mateo", "sunnyvale", "santa clara", "cupertino",
    "berkeley", "oakland", "emeryville", "alameda",
    "los angeles", "la,", " la ", "santa monica", "venice", "culver city",
    "pasadena", "burbank", "long beach", "hollywood",
    "san diego", "irvine", "newport beach", "anaheim", "santa ana",
    "sacramento", "san luis obispo",
    "california", "ca,", " ca ", "ca/", "/ca",
]


def is_california(loc: str | None) -> bool:
    if not loc:
        return False
    s = loc.lower()
    return any(t in s for t in CA_TOKENS)


def discover(min_size: int = 0, max_size: int = 100000) -> list[dict]:
    """Each active CA-based YC company that's hiring becomes one item."""
    with httpx.Client() as client:
        r = client.get(YC_OSS_ALL, timeout=120, headers={"User-Agent": UA})
        r.raise_for_status()
        all_companies = r.json()

    items: list[dict] = []
    for c in all_companies:
        if c.get("status") != "Active":
            continue
        if not c.get("isHiring"):
            continue
        loc = c.get("all_locations") or ""
        if not is_california(loc):
            continue
        size = c.get("team_size") or 0
        if size and (size < min_size or size > max_size):
            continue

        slug = c.get("slug") or ""
        url = YC_PROFILE_URL.format(slug=slug) if slug else ""
        name = c.get("name") or "?"
        one_liner = c.get("one_liner") or ""
        long_desc = c.get("long_description") or ""
        industries = ", ".join(c.get("industries") or [])
        tags = ", ".join(c.get("tags") or [])
        batch = c.get("batch") or ""
        stage = c.get("stage") or ""
        website = c.get("website") or ""

        raw = (
            f"YC Company: {name}\n"
            f"Batch: {batch}\n"
            f"Stage: {stage}\n"
            f"Team size: {size}\n"
            f"Location: {loc}\n"
            f"Website: {website}\n"
            f"YC profile: {url}\n"
            f"Industries: {industries}\n"
            f"Tags: {tags}\n\n"
            f"One-liner: {one_liner}\n\n"
            f"Description:\n{long_desc}\n\n"
            f"NOTE: This is a YC company that is currently hiring. Find roles at: {website}/careers OR {url}/jobs"
        )

        items.append({
            "source": NAME,
            "source_id": f"yc-{c.get('id')}-{slug}",
            "source_url": url or website,
            "raw_text": raw[:8000],
            "posted_at": None,
            "by": "yc-oss",
        })
    return items


if __name__ == "__main__":
    items = discover()
    print(f"discovered {len(items)} CA YC companies hiring")
    for it in items[:3]:
        print("---", it["source_url"])
        print(it["raw_text"][:500])
