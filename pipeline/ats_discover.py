"""Auto-detect which ATS each YC company uses by fetching their careers page
and grepping for ATS embed URLs (Greenhouse / Lever / Ashby / Workable).

Saves results to config/ats_detected.json so ats_aggregator can pull from
all detected companies in addition to the hand-curated seed list.
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from pathlib import Path
import httpx

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "next-bet.db"
OUTPUT_PATH = ROOT / "config" / "ats_detected.json"

UA = "Mozilla/5.0 (compatible; next-bet pipeline; contact: zfy@stairvoid.com)"

# ATS detection patterns (in order of specificity)
ATS_PATTERNS = [
    # Greenhouse — most common
    ("greenhouse", re.compile(r'boards-api\.greenhouse\.io/v\d+/boards/([a-zA-Z0-9_-]+)')),
    ("greenhouse", re.compile(r'job-boards\.greenhouse\.io/([a-zA-Z0-9_-]+)')),
    ("greenhouse", re.compile(r'boards\.greenhouse\.io/embed/job_board\?for=([a-zA-Z0-9_-]+)')),
    ("greenhouse", re.compile(r'boards\.greenhouse\.io/([a-zA-Z0-9_-]+)')),
    # Lever
    ("lever", re.compile(r'api\.lever\.co/v\d/postings/([a-zA-Z0-9_-]+)')),
    ("lever", re.compile(r'jobs\.lever\.co/([a-zA-Z0-9_-]+)')),
    # Ashby
    ("ashby", re.compile(r'api\.ashbyhq\.com/posting-api/job-board/([a-zA-Z0-9_-]+)')),
    ("ashby", re.compile(r'jobs\.ashbyhq\.com/([a-zA-Z0-9_-]+)')),
    # Workable
    ("workable", re.compile(r'apply\.workable\.com/api/v\d/(?:widget/)?accounts/([a-zA-Z0-9_-]+)/jobs')),
    ("workable", re.compile(r'apply\.workable\.com/([a-zA-Z0-9_-]+)/?$', re.MULTILINE)),
    ("workable", re.compile(r'apply\.workable\.com/([a-zA-Z0-9_-]+)/j/')),
]

# Sluggy false positives we want to exclude
SLUG_BLOCKLIST = {
    "v1", "v0", "v3", "boards", "postings", "embed", "job_board",
    "jobs", "careers", "api", "widget", "accounts", "iframe", "for",
    "job-boards", "demo", "test", "example",
}


def detect_ats_from_html(html: str) -> tuple[str, str] | None:
    """Find first ATS pattern match. Returns (ats_type, slug) or None."""
    if not html:
        return None
    for ats_type, pattern in ATS_PATTERNS:
        for m in pattern.finditer(html):
            slug = m.group(1)
            if not slug or slug.lower() in SLUG_BLOCKLIST:
                continue
            if len(slug) < 2 or len(slug) > 50:
                continue
            return (ats_type, slug)
    return None


def try_fetch(client: httpx.Client, url: str) -> str | None:
    try:
        r = client.get(url, timeout=12, follow_redirects=True, headers={"User-Agent": UA})
        if r.status_code < 400:
            return r.text
    except Exception:
        pass
    return None


def detect_company_ats(client: httpx.Client, website: str) -> tuple[str, str] | None:
    """Try common careers paths for a company's website. Returns (ats, slug) or None."""
    if not website:
        return None
    website = website.strip()
    if not website.startswith(("http://", "https://")):
        website = "https://" + website
    base = website.rstrip("/")

    candidates = [
        base + "/careers",
        base + "/jobs",
        base,
        base + "/about/careers",
        base + "/company/careers",
    ]
    for url in candidates:
        html = try_fetch(client, url)
        if html:
            result = detect_ats_from_html(html)
            if result:
                return result
    return None


def _parse_yc_entry(raw_text: str) -> tuple[str | None, str | None]:
    name_m = re.search(r"YC Company:\s*(.+)", raw_text or "")
    website_m = re.search(r"Website:\s*(.+)", raw_text or "")
    name = name_m.group(1).strip() if name_m else None
    website = website_m.group(1).strip() if website_m else None
    if website and website.lower() in ("none", "n/a", ""):
        website = None
    return name, website


def discover_yc_company_ats(skip_existing: bool = True) -> dict:
    """Walk yc_companies in DB, detect ATS for each, save merged result.

    skip_existing: if True, preserve already-detected companies and only check
    new ones (for incremental runs).
    """
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, role_description FROM opportunities WHERE source = 'yc_companies' ORDER BY id"
    ).fetchall()
    conn.close()

    detected: dict = {}
    if skip_existing and OUTPUT_PATH.exists():
        try:
            detected = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        except Exception:
            detected = {}

    new_count = 0
    fail_count = 0
    skip_count = 0
    total = len(rows)

    with httpx.Client() as client:
        for i, r in enumerate(rows, 1):
            name, website = _parse_yc_entry(r["role_description"])
            if not name or not website:
                continue
            if name in detected:
                skip_count += 1
                continue
            result = detect_company_ats(client, website)
            if result:
                ats_type, slug = result
                detected[name] = {"ats": ats_type, "slug": slug, "website": website}
                new_count += 1
                print(f"  [{i:>3}/{total}] OK  {name[:30]:30} -> {ats_type}:{slug}")
            else:
                fail_count += 1
            if i % 50 == 0:
                # Periodic save in case of interruption
                OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
                OUTPUT_PATH.write_text(
                    json.dumps(detected, indent=2, ensure_ascii=False), encoding="utf-8"
                )

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(
        json.dumps(detected, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\nTotal in file: {len(detected)}")
    print(f"  new this run: {new_count}")
    print(f"  no-ATS this run: {fail_count}")
    print(f"  skipped (already detected): {skip_count}")
    print(f"Saved -> {OUTPUT_PATH}")
    return detected


def load_detected() -> dict[str, list[tuple[str, str]]]:
    """Helper for ats_aggregator: returns ATS-keyed company list."""
    by_ats = {"greenhouse": [], "lever": [], "ashby": [], "workable": []}
    if not OUTPUT_PATH.exists():
        return by_ats
    try:
        data = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return by_ats
    for name, info in data.items():
        ats = info.get("ats")
        slug = info.get("slug")
        if ats in by_ats and slug:
            by_ats[ats].append((name, slug))
    return by_ats


if __name__ == "__main__":
    skip = "--rerun" not in sys.argv
    discover_yc_company_ats(skip_existing=skip)
