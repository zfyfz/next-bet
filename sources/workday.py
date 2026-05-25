"""Workday job-board source.

Workday has a public JSON API per-tenant that returns job postings without
authentication. Each company has a {tenant, cluster, site} triple — e.g.
ServiceTitan = ('servicetitan', 'wd1', 'ServiceTitan'). Tenants are listed
in config/workday_tenants.json.

POST https://{tenant}.{cluster}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs
Body: {"appliedFacets":{}, "limit":N, "offset":M, "searchText":""}
Returns: {"total":N, "jobPostings":[...]}

To get a job's full description: GET externalPath from the listing as a job
detail page — but Workday's job detail JSON is at a different endpoint.
For now we pack the listing-card content into raw_text; deep description
pulled at score time.

Adding a new tenant: append to config/workday_tenants.json with verified
{tenant, cluster, site} (validate via POST to the URL above — should return
200, not 404/422).
"""
from __future__ import annotations

import json
import time
import httpx
from datetime import datetime, timezone, timedelta
from pathlib import Path

# Reuse operator-track title whitelist from ATS (same as builtin uses)
from .ats_aggregator import title_passes

ROOT = Path(__file__).resolve().parent.parent
NAME = "workday"

UA = "Mozilla/5.0 (compatible; next-bet pipeline; contact: zfy@stairvoid.com)"
TIMEOUT = 20
PAGE_SIZE = 20
MAX_PAGES_PER_TENANT = 8     # 20 * 8 = 160 jobs max per company per discover run
TENANT_SLEEP = 1.0           # polite delay between tenant fetches
PAGE_SLEEP = 0.4             # delay between paginated requests for same tenant


def _load_tenants() -> list[dict]:
    p = ROOT / "config" / "workday_tenants.json"
    if not p.exists():
        return []
    return json.loads(p.read_text(encoding="utf-8")).get("tenants", [])


def _parse_posted_iso(s: str | None) -> str | None:
    """Workday returns postedOn like 'Posted Today', 'Posted Yesterday',
    'Posted 5 Days Ago'. Convert to ISO date or None if can't parse."""
    if not s:
        return None
    s = s.strip()
    now = datetime.now(timezone.utc)
    if "Today" in s:
        return now.date().isoformat()
    if "Yesterday" in s:
        return (now - timedelta(days=1)).date().isoformat()
    import re
    m = re.search(r"(\d+)\+?\s+(Day|Days|Week|Weeks|Month|Months)\s+Ago", s, re.I)
    if m:
        n = int(m.group(1))
        unit = m.group(2).lower()
        days = n if unit.startswith("day") else n * 7 if unit.startswith("week") else n * 30
        return (now - timedelta(days=days)).date().isoformat()
    return None


def _fetch_job_detail(client: httpx.Client, tenant: str, cluster: str, site: str, external_path: str) -> str:
    """Fetch the full job description JSON for one posting. externalPath is
    like '/job/Glendale-CA/Senior-Software-Engineer_R12345' (already includes
    leading '/job/'), so we append directly to the cxs base."""
    url = f"https://{tenant}.{cluster}.myworkdayjobs.com/wday/cxs/{tenant}/{site}{external_path}"
    try:
        r = client.get(url, timeout=TIMEOUT)
        if r.status_code != 200:
            return ""
        data = r.json()
        info = data.get("jobPostingInfo", {})
        title = info.get("title") or ""
        location = info.get("location") or ""
        description = info.get("jobDescription") or ""
        # jobDescription often contains HTML. Strip basic tags for clean text.
        import re
        description = re.sub(r"<[^>]+>", " ", description)
        description = re.sub(r"\s+", " ", description).strip()
        return f"{title}\nLocation: {location}\n\n{description}"
    except Exception:
        return ""


def _fetch_tenant(client: httpx.Client, tenant: str, cluster: str, site: str, company_name: str) -> list[dict]:
    """Fetch all (paginated) job postings from one Workday tenant."""
    api_base = f"https://{tenant}.{cluster}.myworkdayjobs.com"
    api_jobs = f"{api_base}/wday/cxs/{tenant}/{site}/jobs"
    headers = {
        "User-Agent": UA,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    items: list[dict] = []
    for page in range(MAX_PAGES_PER_TENANT):
        offset = page * PAGE_SIZE
        body = {"appliedFacets": {}, "limit": PAGE_SIZE, "offset": offset, "searchText": ""}
        try:
            r = client.post(api_jobs, headers=headers, json=body, timeout=TIMEOUT)
            if r.status_code != 200:
                print(f"  [workday:{company_name}] page {page} status={r.status_code}, stopping")
                break
            data = r.json()
        except Exception as e:
            print(f"  [workday:{company_name}] page {page} error: {type(e).__name__}: {str(e)[:80]}")
            break
        postings = data.get("jobPostings") or []
        if not postings:
            break
        for p in postings:
            external_path = p.get("externalPath") or ""
            if not external_path:
                continue
            title = p.get("title", "") or ""
            # Operator-track title gate BEFORE detail fetch — saves HTTP cost
            # for IC engineer / SDR / designer roles that won't pass thesis anyway.
            if not title_passes(title):
                continue
            job_url = f"{api_base}{external_path}".replace("/job/", f"/en-US/{site}/job/", 1)
            location = p.get("locationsText") or p.get("primaryLocation") or ""
            posted_at = _parse_posted_iso(p.get("postedOn"))
            # Fetch full description (1 extra request per posting, only for thesis-passing titles)
            detail_text = _fetch_job_detail(client, tenant, cluster, site, external_path)
            time.sleep(0.15)  # polite per-detail delay
            raw_parts = [
                f"{company_name} - {title}",
                f"Location: {location}",
                f"Source: Workday ({tenant})",
                f"URL: {job_url}",
            ]
            if detail_text:
                raw_parts.extend(["", detail_text])
            raw = "\n".join(raw_parts)[:8000]
            items.append({
                "source": NAME,
                "source_id": f"{tenant}:{external_path}",
                "source_url": job_url,
                "raw_text": raw,
                "posted_at": posted_at,
            })
        # If we got fewer than page size, we're done
        if len(postings) < PAGE_SIZE:
            break
        time.sleep(PAGE_SLEEP)
    return items


def discover() -> list[dict]:
    """Discover entry point. Reads config/workday_tenants.json + scrapes each."""
    tenants = _load_tenants()
    if not tenants:
        print("  [workday] no tenants configured (see config/workday_tenants.json)")
        return []
    items: list[dict] = []
    with httpx.Client(follow_redirects=True) as client:
        for t in tenants:
            tenant = t.get("tenant")
            cluster = t.get("cluster")
            site = t.get("site")
            company_name = t.get("name") or tenant
            if not (tenant and cluster and site):
                continue
            try:
                got = _fetch_tenant(client, tenant, cluster, site, company_name)
                items.extend(got)
                print(f"  [workday:{company_name}] {len(got)} items")
            except Exception as e:
                print(f"  [workday:{company_name}] FATAL: {type(e).__name__}: {e}")
            time.sleep(TENANT_SLEEP)
    return items


if __name__ == "__main__":
    items = discover()
    print(f"\nDiscovered {len(items)} items total")
    for it in items[:3]:
        print("---")
        print(it["source_url"])
        print("posted_at:", it["posted_at"])
        print(it["raw_text"][:400])
