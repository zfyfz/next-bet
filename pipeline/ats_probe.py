"""ATS probe — test if a company has an active Greenhouse / Lever / Ashby
careers board, find its slug. Used to grow ats_expanded.json from observed
company names (BuiltInLA directory, discovered_at items in DB, etc.).

Generates slug variants from a company name, tries each against the 3
providers' public job-board APIs. First hit wins.

Pure HTTP. No LLM. Polite rate limiting per provider.
"""
from __future__ import annotations

import json
import re
import time
import httpx
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Per-provider endpoint templates (GET, JSON response)
GREENHOUSE_URL = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
LEVER_URL = "https://api.lever.co/v0/postings/{slug}?mode=json"
ASHBY_URL = "https://api.ashbyhq.com/posting-api/job-board/{slug}"

REQUEST_TIMEOUT = 8
PARALLEL_DEFAULT = 8     # 3 providers × 8 workers = 24 concurrent connections max
PER_PROBE_SLEEP = 0.05   # tiny pause between variant attempts
USER_AGENT = "next-bet ATS probe (personal job pipeline; contact: zfy@stairvoid.com)"


def slug_variants(name: str) -> list[str]:
    """Generate likely slug candidates for a company name.

    ATS providers (Greenhouse/Lever/Ashby) use lowercase kebab- or no-separator
    slugs. Most common patterns: full kebab, no-separator, first-word-only.
    """
    if not name:
        return []
    # Canonical: lowercase, '&' -> 'and', strip punctuation, kebab
    n = name.strip().lower()
    # Strip BuiltInLA disambiguation suffix (e.g. "spectrum-0", "people-inc-5")
    n = re.sub(r"-\d+$", "", n)
    n = n.replace("&", "and")
    n = re.sub(r"[^a-z0-9]+", "-", n).strip("-")
    if not n:
        return []
    out = [n]                                       # 'hims-and-hers'
    no_sep = n.replace("-", "")
    if no_sep != n:
        out.append(no_sep)                          # 'himsandhers'
    # First "core" word — drop trailing 'inc', 'co', 'corp', 'llc', 'group',
    # 'company', 'health', 'capital', 'ventures', etc.
    STOP = {"inc", "co", "corp", "llc", "group", "company", "labs", "technologies",
            "tech", "ventures", "capital", "studios", "ai", "io"}
    parts = [p for p in n.split("-") if p not in STOP]
    if parts and parts[0] != n and len(parts[0]) >= 4:
        out.append(parts[0])                        # 'hims' for 'hims-and-hers-inc'
    # Dedup preserving order
    seen = set()
    return [s for s in out if not (s in seen or seen.add(s))]


def _try_provider(client: httpx.Client, provider: str, slug: str) -> tuple[bool, int]:
    """Returns (is_active_board, job_count). Active = 200 OK and not empty."""
    if provider == "greenhouse":
        url = GREENHOUSE_URL.format(slug=slug)
    elif provider == "lever":
        url = LEVER_URL.format(slug=slug)
    elif provider == "ashby":
        url = ASHBY_URL.format(slug=slug)
    else:
        return False, 0
    try:
        r = client.get(url, timeout=REQUEST_TIMEOUT)
        if r.status_code != 200:
            return False, 0
        try:
            data = r.json()
        except Exception:
            return False, 0
        # Provider-specific shape
        if provider == "greenhouse":
            jobs = data.get("jobs", [])
        elif provider == "lever":
            # Lever returns a flat list
            jobs = data if isinstance(data, list) else []
        elif provider == "ashby":
            jobs = (data or {}).get("jobs", [])
        else:
            jobs = []
        return True, len(jobs)
    except Exception:
        return False, 0


def probe_company(name: str, client: httpx.Client | None = None) -> dict | None:
    """Probe one company. Returns {provider, slug, job_count, tried_slug_count}
    on first hit, or None if no provider found across all variants."""
    variants = slug_variants(name)
    if not variants:
        return None
    own_client = client is None
    if own_client:
        client = httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT)
    tried = 0
    try:
        for slug in variants:
            for provider in ("greenhouse", "lever", "ashby"):
                tried += 1
                ok, n = _try_provider(client, provider, slug)
                if ok:
                    return {
                        "name": name,
                        "provider": provider,
                        "slug": slug,
                        "job_count": n,
                        "tried_slug_count": tried,
                    }
                time.sleep(PER_PROBE_SLEEP)
    finally:
        if own_client:
            client.close()
    return None


def probe_batch(names: list[str], parallel: int = PARALLEL_DEFAULT,
                on_progress=None) -> tuple[list[dict], list[str]]:
    """Probe many names in parallel. Returns (hits, misses)."""
    hits: list[dict] = []
    misses: list[str] = []
    headers = {"User-Agent": USER_AGENT}
    with httpx.Client(headers=headers, timeout=REQUEST_TIMEOUT) as client:
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            futs = {pool.submit(probe_company, name, client): name for name in names}
            done = 0
            for f in as_completed(futs):
                name = futs[f]
                try:
                    res = f.result()
                except Exception:
                    res = None
                if res:
                    hits.append(res)
                else:
                    misses.append(name)
                done += 1
                if on_progress and done % 25 == 0:
                    on_progress(done, len(names), len(hits))
    return hits, misses


# ---------- probed-companies state file ----------

PROBED_FILE = ROOT / "data" / "probed_companies.json"


def load_probed() -> dict:
    if not PROBED_FILE.exists():
        return {"_schema": "Companies we've ATS-probed. status: hit (provider/slug) or miss.",
                "companies": {}}
    try:
        return json.loads(PROBED_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"_schema": "...", "companies": {}}


def save_probed(state: dict):
    PROBED_FILE.parent.mkdir(parents=True, exist_ok=True)
    PROBED_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def filter_unprobed(state: dict, names: list[str]) -> list[str]:
    """Return names that haven't been probed yet (case-insensitive match)."""
    probed_set = {k.lower() for k in (state.get("companies") or {})}
    seen = set()
    out: list[str] = []
    for n in names:
        if not n:
            continue
        key = n.lower().strip()
        if key in probed_set or key in seen:
            continue
        seen.add(key)
        out.append(n)
    return out


def record_results(state: dict, hits: list[dict], misses: list[str], today: str):
    """Update state file with new hits/misses. Persists."""
    companies = state.setdefault("companies", {})
    for h in hits:
        companies[h["name"]] = {
            "status": "hit",
            "provider": h["provider"],
            "slug": h["slug"],
            "job_count": h["job_count"],
            "found_at": today,
        }
    for name in misses:
        # Don't overwrite existing hits
        if name in companies and companies[name].get("status") == "hit":
            continue
        companies[name] = {"status": "miss", "last_tried": today}


# ---------- ats_expanded.json merge ----------

ATS_EXPANDED_FILE = ROOT / "config" / "ats_expanded.json"


def merge_into_ats_expanded(hits: list[dict]) -> int:
    """Append new (provider, slug) hits to ats_expanded.json. Dedupes by
    (provider, slug.lower()) so re-running is idempotent. Returns # added."""
    if not ATS_EXPANDED_FILE.exists():
        return 0
    data = json.loads(ATS_EXPANDED_FILE.read_text(encoding="utf-8"))
    added = 0
    for h in hits:
        prov = h["provider"]
        slug = h["slug"]
        if prov not in data:
            data[prov] = []
        existing = {e.get("slug", "").lower() for e in data[prov] if isinstance(e, dict)}
        if slug.lower() in existing:
            continue
        data[prov].append({"name": h["name"], "slug": slug})
        added += 1
    if added:
        # Sort each provider's list by slug for stable diffs
        for prov in data:
            if isinstance(data[prov], list) and data[prov] and isinstance(data[prov][0], dict):
                data[prov].sort(key=lambda e: e.get("slug", "").lower())
        ATS_EXPANDED_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return added


if __name__ == "__main__":
    # Smoke test
    test_names = ["Whatnot", "Cameo", "Hims & Hers", "Carbon Health", "ZapZap-NonexistentXYZ"]
    print("Smoke test on:", test_names)
    hits, misses = probe_batch(test_names, parallel=4)
    print(f"\nHits ({len(hits)}):")
    for h in hits: print(f"  {h}")
    print(f"\nMisses ({len(misses)}):", misses)
