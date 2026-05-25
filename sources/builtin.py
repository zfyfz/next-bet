"""BuiltIn (LA + national remote) job source.

Two-phase discovery:
  1. Listing scrape via httpx — gets card metadata (title/company/location/posted).
  2. Detail fetch via Playwright — loads each detail page so JS injects the JD body
     into `#job-post-body-{id}`, then extracts inner text.

Hard requirement: every returned item has a full JD. Items whose detail page fails
to load or whose JD body never renders are dropped. Haiku scoring depends on JD
content to write meaningful fit_reasoning; postings without JD cannot be scored
fairly and would otherwise sit in the DB as zombies that fail every batch run.
"""
from __future__ import annotations

import re
import sqlite3
import time
import httpx
from bs4 import BeautifulSoup
from datetime import datetime, timezone, timedelta
from pathlib import Path

# Reuse the operator-track title whitelist already maintained for ATS.
from .ats_aggregator import title_passes

NAME = "builtin"

UA = "next-bet pipeline (personal job pipeline; contact: zfy@stairvoid.com)"
TIMEOUT = 30
MAX_PAGES_PER_URL = 5     # 25 listings/page * 5 = 125 max per source URL
PAGE_SLEEP = 1.5          # polite delay between listing-page fetches
DETAIL_GOTO_TIMEOUT_MS = 25000  # per-page nav timeout
DETAIL_WAIT_MS = 8000     # max time waiting for ${desc} to be replaced with real JD
DETAIL_SLEEP = 0.4        # polite delay between detail-page fetches
MIN_JD_LEN = 300          # postings whose JD body is shorter than this are dropped

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "next-bet.db"

SOURCE_URLS: list[tuple[str, str]] = [
    # LA-region — primary geo gap (7 thesis-matching categories)
    ("la_ops", "https://www.builtinla.com/jobs/operations"),
    ("la_sales", "https://www.builtinla.com/jobs/sales"),
    ("la_pm", "https://www.builtinla.com/jobs/project-management"),
    ("la_dev", "https://www.builtinla.com/jobs/dev-engineer"),
    ("la_marketing", "https://www.builtinla.com/jobs/marketing"),       # growth / GTM lead
    ("la_cs", "https://www.builtinla.com/jobs/customer-success"),       # FDE / customer engineer
    ("la_finance", "https://www.builtinla.com/jobs/finance"),           # BizOps / RevOps / FP&A operator
    # Skipped per operator thesis: data (IC-analyst), design/HR/legal (non-operator).
    # Edit this list if your target role-type is different.
    # National remote — captures mid-size + healthcare-ops + non-CA-but-remote
    ("remote_ops", "https://builtin.com/jobs/remote/operations"),
    ("remote_pm", "https://builtin.com/jobs/remote/project-management"),
    ("remote_sales", "https://builtin.com/jobs/remote/sales"),
    ("remote_marketing", "https://builtin.com/jobs/remote/marketing"),
    ("remote_cs", "https://builtin.com/jobs/remote/customer-success"),
]

_RELATIVE_DATE_RE = re.compile(
    r"(Posted|Reposted)\s+(Yesterday|Today|(\d+)\+?\s+(Day|Days|Week|Weeks|Month|Months)\s+Ago)",
    re.IGNORECASE,
)

# job_id is the numeric suffix in /job/<slug>/<id>. Listing anchors come in two
# flavors: with id (linkable) and without (slug-only, 404s). We only keep ones
# with a numeric id since the detail-page JD selector is `#job-post-body-{id}`.
_NUMERIC_ID_RE = re.compile(r"^\d+$")


def _parse_relative_posted(text: str) -> int | None:
    """Convert 'Reposted 2 Days Ago' style -> unix timestamp."""
    m = _RELATIVE_DATE_RE.search(text or "")
    if not m:
        return None
    now = datetime.now(timezone.utc)
    phrase = (m.group(2) or "").lower()
    if "today" in phrase:
        dt = now
    elif "yesterday" in phrase:
        dt = now - timedelta(days=1)
    else:
        n = int(m.group(3) or 0)
        unit = (m.group(4) or "").lower()
        if "day" in unit:
            dt = now - timedelta(days=n)
        elif "week" in unit:
            dt = now - timedelta(weeks=n)
        elif "month" in unit:
            dt = now - timedelta(days=n * 30)
        else:
            return None
    return int(dt.timestamp())


def _card_for_anchor(anchor) -> dict | None:
    """Walk up from a /job/ anchor to its card container, extract pipe-joined text."""
    parent = anchor
    for _ in range(6):
        parent = parent.parent
        if parent is None:
            return None
        text = parent.get_text(" | ", strip=True)
        if len(text) > 80:
            break
    if parent is None:
        return None
    href = anchor.get("href", "")
    if not href.startswith("/job/"):
        return None
    full_text = parent.get_text(" | ", strip=True)
    parts = [p.strip() for p in full_text.split("|") if p.strip()]
    parts = [p for p in parts if p.lower() != "saved"]
    if len(parts) < 3:
        return None
    return {"href": href, "text": full_text, "parts": parts}


def _item_from_card(host: str, url_label: str, card: dict) -> dict | None:
    """Build item shell from listing card. JD will be filled in enrich phase."""
    href = card["href"]
    parts = card["parts"]
    text = card["text"]
    posted_at = _parse_relative_posted(text)
    job_id = href.rstrip("/").split("/")[-1]
    # Only keep numeric-id URLs — slug-only anchors 404 on detail fetch.
    if not _NUMERIC_ID_RE.match(job_id):
        return None
    source_url = f"{host}{href}"
    company = parts[0] if parts else ""
    title = parts[1] if len(parts) > 1 else ""
    if not title_passes(title):
        return None
    listing_text = f"{company} - {title}\n\nSource: BuiltIn ({url_label})\nURL: {source_url}\n\n{text}"
    return {
        "source": NAME,
        "source_id": f"{url_label}:{job_id}",
        "source_url": source_url,
        "_listing_text": listing_text,
        "_job_id": job_id,
        "posted_at": posted_at,
    }


def _scrape_url(client: httpx.Client, url_label: str, base_url: str) -> list[dict]:
    """Listing scrape — returns card shells without JD."""
    items: list[dict] = []
    seen_ids: set[str] = set()
    host = "https://www.builtinla.com" if "builtinla.com" in base_url else "https://builtin.com"
    for page in range(1, MAX_PAGES_PER_URL + 1):
        url = base_url if page == 1 else f"{base_url}?page={page}"
        try:
            r = client.get(url, timeout=TIMEOUT, follow_redirects=True, headers={"User-Agent": UA})
        except Exception:
            break
        if r.status_code >= 400:
            break
        soup = BeautifulSoup(r.text, "html.parser")
        anchors = soup.select('a[href^="/job/"]')
        if not anchors:
            break
        new_this_page = 0
        for a in anchors:
            card = _card_for_anchor(a)
            if not card:
                continue
            item = _item_from_card(host, url_label, card)
            if not item:
                continue
            if item["source_id"] in seen_ids:
                continue
            seen_ids.add(item["source_id"])
            items.append(item)
            new_this_page += 1
        if new_this_page == 0:
            break
        time.sleep(PAGE_SLEEP)
    return items


def _purge_zombies_and_get_existing() -> set[str]:
    """Delete BuiltIn rows with insufficient JD (legacy listing-only inserts),
    then return source_ids of remaining rows so we can skip refetch. Wiping
    zombies first means rows still listed get re-INSERTed fresh with full JD,
    and rows whose postings have expired (no longer listed) leave the DB
    entirely instead of sitting forever as un-scorable noise.
    """
    if not DB_PATH.exists():
        return set()
    try:
        conn = sqlite3.connect(str(DB_PATH))
        cur = conn.execute(
            "DELETE FROM opportunities "
            "WHERE source = ? "
            "AND status = 'discovered' "
            "AND (role_description IS NULL OR length(role_description) < ?)",
            (NAME, MIN_JD_LEN),
        )
        deleted = cur.rowcount
        conn.commit()
        rows = conn.execute(
            "SELECT source_id FROM opportunities WHERE source = ?",
            (NAME,),
        ).fetchall()
        conn.close()
        if deleted > 0:
            print(f"  [builtin] purged {deleted} zombie rows (no/thin JD, status='discovered')")
        return {r[0] for r in rows}
    except Exception as e:
        print(f"  [builtin] WARN: zombie purge / id lookup failed: {type(e).__name__}: {e}")
        return set()


def _extract_jd(page, job_id: str) -> str | None:
    """Wait for #job-post-body-{job_id} to be populated by JS, then read inner text."""
    selector = f"#job-post-body-{job_id}"
    try:
        page.wait_for_selector(selector, timeout=DETAIL_WAIT_MS, state="attached")
    except Exception:
        return None
    # The template starts with literal "${desc}" then JS swaps it for real HTML.
    # Poll inner_text until it stops being the placeholder and exceeds MIN_JD_LEN.
    deadline = time.monotonic() + (DETAIL_WAIT_MS / 1000.0)
    last_txt = ""
    while time.monotonic() < deadline:
        try:
            txt = page.inner_text(selector) or ""
        except Exception:
            txt = ""
        if "${desc}" in txt:
            time.sleep(0.2)
            continue
        if len(txt) >= MIN_JD_LEN:
            return txt
        last_txt = txt
        time.sleep(0.2)
    # Final attempt — accept whatever's there if it cleared the placeholder.
    if last_txt and "${desc}" not in last_txt and len(last_txt) >= MIN_JD_LEN:
        return last_txt
    return None


def _enrich_with_jd(items: list[dict]) -> list[dict]:
    """Fetch detail JD for each item via Playwright. Items without JD are dropped."""
    if not items:
        return []
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("  [builtin] playwright not installed — cannot fetch detail JDs. Dropping all items.")
        return []

    out: list[dict] = []
    dropped_no_jd = 0
    nav_failed = 0
    t0 = time.time()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(user_agent=UA)
        page = ctx.new_page()
        for i, item in enumerate(items, 1):
            try:
                page.goto(item["source_url"], wait_until="domcontentloaded",
                          timeout=DETAIL_GOTO_TIMEOUT_MS)
            except Exception:
                nav_failed += 1
                continue
            jd = _extract_jd(page, item["_job_id"])
            if not jd:
                dropped_no_jd += 1
                continue
            raw = f"{item['_listing_text']}\n\n=== JD ===\n{jd}"
            item["raw_text"] = raw[:8000]
            del item["_listing_text"]
            del item["_job_id"]
            out.append(item)
            time.sleep(DETAIL_SLEEP)
            if i % 25 == 0:
                elapsed = time.time() - t0
                print(f"  [builtin:enrich] {i}/{len(items)} | kept={len(out)} no_jd={dropped_no_jd} nav_fail={nav_failed} | {elapsed:.0f}s elapsed")
        try:
            browser.close()
        except Exception:
            pass
    elapsed = time.time() - t0
    print(f"  [builtin:enrich] DONE: kept={len(out)} no_jd={dropped_no_jd} nav_fail={nav_failed} | {elapsed:.0f}s")
    return out


def discover() -> list[dict]:
    items: list[dict] = []
    with httpx.Client() as client:
        for url_label, base_url in SOURCE_URLS:
            try:
                u = _scrape_url(client, url_label, base_url)
                items.extend(u)
                print(f"  [builtin:{url_label}] {len(u)} listings")
            except Exception as e:
                print(f"  [builtin:{url_label}] error: {type(e).__name__}: {e}")
    # Purge legacy zombie rows (no JD), then dedup against what remains.
    # Rows still listed will pass dedup (we deleted their zombie row) and get
    # re-INSERTed with full JD; rows whose postings expired stay deleted.
    existing = _purge_zombies_and_get_existing()
    before = len(items)
    items = [it for it in items if it["source_id"] not in existing]
    print(f"  [builtin] {before} listings -> {len(items)} need JD fetch ({before - len(items)} already in DB)")
    return _enrich_with_jd(items)


if __name__ == "__main__":
    out = discover()
    print(f"\ndiscovered {len(out)} items with JD")
    for it in out[:3]:
        print("---", it["source_url"], "posted_at:", it["posted_at"])
        print(it["raw_text"][:300])
