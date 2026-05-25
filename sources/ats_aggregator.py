"""ATS aggregator — fetches open roles from company career pages hosted on
Greenhouse / Lever / Ashby. Public JSON endpoints, no auth, no rate limit.

Add companies to the lists below as you discover them. Phase 2b will
auto-detect ATS from YC company websites and grow this list.
"""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

NAME = "ats_aggregator"

UA = "next-bet pipeline (personal job pipeline; contact: zfy@stairvoid.com)"
TIMEOUT = 30
ROOT = Path(__file__).resolve().parent.parent
EXPANDED_PATH = ROOT / "config" / "ats_expanded.json"
PARALLEL_WORKERS = 20  # concurrent ATS endpoint fetches

# ---------------------------------------------------------------------------
# Seed list of CA-based / CA-hiring companies and their ATS slugs.
# Add (display_name, ats_slug). Slug = the value the ATS API needs.
# 404s are logged and skipped; safe to over-include.
# ---------------------------------------------------------------------------

GREENHOUSE_COMPANIES = [
    # AI / ML core
    ("Anthropic", "anthropic"),
    ("OpenAI", "openai"),
    ("Scale AI", "scaleai"),
    ("Glean", "glean"),
    ("Adept", "adept"),
    ("Together AI", "togetherai"),
    ("Cohere", "cohere"),
    ("Hugging Face", "huggingface"),
    ("Imbue", "imbue"),
    ("Sierra", "sierra"),
    ("Sakana AI", "sakanaai"),
    ("Sentient AI", "sentient"),
    ("xAI", "xai"),
    ("Inflection AI", "inflectionai"),
    ("Anysphere (Cursor)", "cursor"),
    # Devtools / infra
    ("Stripe", "stripe"),
    ("Plaid", "plaid"),
    ("Retool", "retool"),
    ("Sourcegraph", "sourcegraph"),
    ("Hex", "hex"),
    ("Snowflake", "snowflake"),
    ("Databricks", "databricks"),
    ("Mixpanel", "mixpanel"),
    ("Amplitude", "amplitudeanalytics"),
    ("Datadog", "datadog"),
    ("Twilio", "twilio"),
    ("Slack", "slack"),
    ("Asana", "asana"),
    ("Notion", "notion"),
    ("Figma", "figma"),
    ("Airtable", "airtable"),
    ("Webflow", "webflow"),
    ("Atlassian", "atlassian"),
    ("HashiCorp", "hashicorp"),
    ("MongoDB", "mongodb"),
    ("Confluent", "confluent"),
    ("Heroku", "heroku"),
    ("Sourcegraph", "sourcegraph"),
    ("Cloudflare", "cloudflare"),
    ("Fastly", "fastly"),
    ("Elastic", "elastic"),
    ("Splunk", "splunk"),
    # Fintech
    ("Brex", "brex"),
    ("Ramp", "ramp"),
    ("Mercury", "mercurytechnologies"),
    ("Chime", "chime"),
    ("Robinhood", "robinhood"),
    ("Coinbase", "coinbase"),
    ("Carta", "carta"),
    ("Gusto", "gusto"),
    ("Rippling", "rippling"),
    ("Affirm", "affirm"),
    ("Square / Block", "block"),
    ("SoFi", "sofi"),
    ("Marqeta", "marqeta"),
    ("Anchorage Digital", "anchoragedigital"),
    ("Plaid", "plaid"),
    # Healthcare / vertical
    ("Benchling", "benchling"),
    ("Color Health", "color"),
    ("Verily", "verily"),
    ("Devoted Health", "devotedhealth"),
    ("Veeva Systems", "veeva"),
    ("Olive AI", "olive"),
    # Real estate / construction
    ("Opendoor", "opendoor"),
    ("Procore Technologies", "procoretechnologies"),
    ("ServiceTitan", "servicetitan"),
    # Marketplace / consumer
    ("Airbnb", "airbnb"),
    ("DoorDash", "doordash"),
    ("Lyft", "lyft"),
    ("Pinterest", "pinterest"),
    ("Instacart", "instacart"),
    ("Whatnot", "whatnot"),
    ("Discord", "discord"),
    ("Twitch", "twitch"),
    ("Reddit", "reddit"),
    ("Roblox", "roblox"),
    ("Yelp", "yelp"),
    ("Quora", "quora"),
    ("Hipcamp", "hipcamp"),
    ("Faire Wholesale", "faire"),
    # Hardware / robotics / aerospace
    ("Skydio", "skydio"),
    ("Nuro", "nuro"),
    ("Saronic", "saronic"),
    ("Crusoe", "crusoe"),
    ("Anduril Industries", "anduril"),
    ("Aurora Innovation", "aurora"),
    ("Zipline International", "zipline"),
    ("Boom Supersonic", "boomsupersonic"),
    ("Astranis", "astranis"),
    ("Relativity Space", "relativityspace"),
    ("Shield AI", "shieldai"),
    # Climate / energy
    ("Antora Energy", "antora"),
    ("Sila Nanotechnologies", "silanano"),
    ("Lyten", "lyten"),
    ("KoBold Metals", "koboldmetals"),
    ("Twelve", "twelve"),
    ("Form Energy", "formenergy"),
    # Security
    ("Vanta", "vanta"),
    ("Wiz", "wiz"),
    ("CrowdStrike", "crowdstrike"),
    ("Okta", "okta"),
    # Sales / CRM / B2B
    ("Gong", "gong"),
    ("Salesforce", "salesforce"),
    ("Zendesk", "zendesk"),
    ("Calendly", "calendly"),
    # Productivity
    ("Dropbox", "dropbox"),
    ("Box", "box"),
    ("ClickUp", "clickup"),
]

ASHBY_COMPANIES = [
    # AI / agents (most modern AI startups use Ashby)
    ("Perplexity", "perplexity"),
    ("Mistral AI", "mistral"),
    ("Cursor (Anysphere)", "anysphere"),
    ("Character AI", "character"),
    ("Runway", "runway"),
    ("Pika", "pika"),
    ("Suno", "suno"),
    ("Cresta", "cresta"),
    ("Decagon", "decagon"),
    ("Harvey", "harvey"),
    ("Hippocratic AI", "hippocraticai"),
    ("Lindy AI", "lindy"),
    ("MultiOn", "multion"),
    ("Tome", "tome"),
    ("Reka AI", "reka"),
    ("Captions", "captions"),
    ("Tavus", "tavus"),
    ("Glide AI", "glide"),
    ("Patchwork", "patchwork"),
    ("Coval", "coval"),
    # Devtools
    ("Linear", "linear"),
    ("Vercel", "vercel"),
    ("PostHog", "posthog"),
    ("Replit", "replit"),
    ("Supabase", "supabase"),
    ("Railway", "railway"),
    ("Browserbase", "browserbase"),
    ("E2B", "e2b"),
    ("Modal Labs", "modal"),
    ("Baseten", "baseten"),
    ("Fal", "fal"),
    ("Val Town", "valtown"),
    ("Arc Browser", "thebrowsercompany"),
    ("Cognition (Devin)", "cognition"),
    ("Phind", "phind"),
    ("Buildkite", "buildkite"),
    ("Rerun", "rerun"),
    ("Doppler", "doppler"),
    ("Convex", "convex"),
    ("Trigger.dev", "trigger"),
    ("Inngest", "inngest"),
    # Fintech / commerce
    ("Mercury Bank", "mercury"),
    ("Pylon", "pylon"),
    ("Pipe", "pipe"),
    # Sales / GTM tooling
    ("Apollo.io", "apollo"),
    ("Lattice", "lattice"),
    ("Pave", "pave"),
    # Healthcare / vertical
    ("Abridge", "abridge"),
    ("Nourish", "nourish"),
]

LEVER_COMPANIES = [
    # Lever has gotten thin — most companies migrated to Greenhouse / Ashby.
    # Add only confirmed-working slugs here.
]


# ---------------------------------------------------------------------------
# Location filter — California or CA-friendly remote.
# ---------------------------------------------------------------------------

CA_TOKENS = [
    "california", "san francisco", "san francisco bay", "bay area",
    "south san francisco", "palo alto", "mountain view", "menlo park",
    "redwood city", "san mateo", "san jose", "sunnyvale", "santa clara",
    "cupertino", "berkeley", "oakland", "emeryville", "alameda",
    "los angeles", " la,", " la ", "santa monica", "venice", "culver city",
    "pasadena", "burbank", "long beach", "hollywood", "el segundo",
    "san diego", "irvine", "newport beach", "anaheim", "santa ana",
    "sacramento", "san luis obispo",
    "ca,", " ca ", "ca/", "/ca", " ca)",
]
REMOTE_TOKENS = ["remote", "anywhere", "worldwide", "global", "distributed"]
REMOTE_EXCLUDE = [
    # US-region exclusions that lock out CA
    "us east", "east coast", "ny only", "nyc only", "remote, ny",
    "us, except california", "remote (excluding ca)", "remote (no ca)",
    "outside california",
    # Non-US locations the user can't work from LA (timezone / visa)
    "colombia", "brazil", "mexico", "argentina", "chile",
    "united kingdom", " uk,", " uk)", " uk ", " uk/", "ireland", "scotland", "wales",
    "germany", "france", "spain", "portugal", "italy", "netherlands", "belgium",
    "denmark", "sweden", "norway", "finland", "poland", "czechia", "austria", "switzerland",
    "estonia", "lithuania", "latvia", "ukraine", "romania", "bulgaria", "greece",
    "europe", "eu only", "emea",
    "india", "china", "japan", "korea", "singapore", "philippines", "vietnam",
    "indonesia", "malaysia", "thailand", "hong kong", "taiwan", "pakistan",
    "australia", "new zealand", "apac",
    "israel", "egypt", "uae", "saudi", "turkey",
    "south africa", "nigeria", "kenya",
    "canada only", "remote, canada", "canada-only",
]


def location_ok(loc: str | None) -> bool:
    if not loc:
        return True  # missing → don't filter at source, let LLM decide
    s = loc.lower()
    if any(t in s for t in CA_TOKENS):
        return True
    if any(t in s for t in REMOTE_TOKENS) and not any(e in s for e in REMOTE_EXCLUDE):
        return True
    return False


# ---------------------------------------------------------------------------
# Title filter — drop pure IC engineering roles (no business scope).
# ---------------------------------------------------------------------------

IC_ENGINEERING_RE = re.compile(
    r"^\s*"
    r"(senior\s+|staff\s+|principal\s+|lead\s+|sr\.?\s+|jr\.?\s+|junior\s+|associate\s+|"
    r"distinguished\s+)?"
    r"(software|backend|back[-\s]end|frontend|front[-\s]end|fullstack|full[-\s]?stack|"
    r"web|mobile|ios|android|infrastructure|infra|platform|systems|kernel|embedded|"
    r"firmware|security|qa|test|devops|sre|site reliability|"
    r"data|machine learning|ml|ai|computer vision|nlp|research|applied)"
    r"\s+(engineer|scientist|researcher)\b",
    re.IGNORECASE,
)
DATA_SCIENTIST_RE = re.compile(r"\bdata\s+(engineer|scientist|analyst)\b", re.I)
NON_OPERATOR_RE = re.compile(
    r"\b("
    r"recruiter|sourcer|coordinator|administrative\s+assistant|executive\s+assistant|"
    r"office\s+manager|receptionist|"
    r"customer\s+(support|service|success)\s+(rep|representative|specialist|agent|associate)|"
    r"sales\s+development\s+representative|account\s+executive|sdr|bdr|"
    r"barista|janitor|driver|delivery|warehouse|technician|"
    r"copywriter|content\s+writer|illustrator|videographer|photographer|"
    r"physical\s+therapist|nurse|dentist|pharmacist|physician|veterinarian"
    r")\b",
    re.IGNORECASE,
)
DESIGNER_RE = re.compile(r"\b(senior\s+|staff\s+|principal\s+|lead\s+)?(product|ux|ui|graphic|visual|brand|industrial)\s+designer\b", re.I)


def is_ic_engineering_title(title: str) -> bool:
    """Drop pure non-operator-track roles by title pattern."""
    if not title:
        return False
    t = title.lower()
    # Whitelist: founding/forward-deployed/solutions/applied/customer engineer = operator-adjacent
    if any(p in t for p in ("founding engineer", "forward-deployed", "forward deployed",
                             "solutions engineer", "customer engineer",
                             "applied engineer", "deployment engineer")):
        return False
    if IC_ENGINEERING_RE.match(title):
        return True
    if DATA_SCIENTIST_RE.search(title):
        return True
    if NON_OPERATOR_RE.search(title):
        return True
    if DESIGNER_RE.match(title):
        return True
    return False


# Operator-track title whitelist — only titles containing these keywords are
# kept from ATS sources. Cuts volume aggressively (cost control). User can
# expand patterns when relevant roles are missed.
OPERATOR_KEYWORDS_RE = re.compile(
    r"\b("
    # Ops
    r"ops|operations|"
    # Leadership / chief of staff
    r"head of|vp |vice president|chief of staff|cos\b|"
    # GTM / sales strategy (NOT pure SDR/AE)
    r"gtm|go.to.market|"
    r"business development|biz\s*dev|partnerships?|alliances|"
    r"bizops|revops|revenue operations|sales operations|"
    # Strategy
    r"strategy|strategic|"
    # Growth / marketing
    r"growth|marketing|"
    # Product
    r"product manager|product mgr|principal product|product lead|head of product|"
    r"product marketing|product ops|"
    # Founding / GM
    r"founding|general manager|new venture|venture lead|"
    # Field / customer engineering
    r"implementation|deployment|"
    r"solutions engineer|solutions architect|solutions consultant|"
    r"forward.deployed|field engineer|customer engineer|applied engineer|"
    # Customer success (strategic, not support)
    r"customer success manager|customer success lead|head of customer|"
    # Program / project leadership
    r"program manager|technical program manager|tpm|"
    # Finance / strategy ops
    r"finance|financial planning|fp&a|"
    # AI implementation / consulting
    r"ai engineer|ai consultant|prompt engineer|llm engineer|"
    r"manager,|director,|director of|head,|head of"
    r")\b",
    re.IGNORECASE,
)


def is_operator_track_title(title: str) -> bool:
    if not title:
        return False
    return bool(OPERATOR_KEYWORDS_RE.search(title))


def title_passes(title: str) -> bool:
    """Combined gate: drop IC eng / non-operator AND require operator keyword."""
    if is_ic_engineering_title(title):
        return False
    if not is_operator_track_title(title):
        return False
    return True


# ---------------------------------------------------------------------------
# ATS fetchers
# ---------------------------------------------------------------------------


def _strip_html(html: str) -> str:
    if not html:
        return ""
    return BeautifulSoup(html, "html.parser").get_text("\n", strip=True)


def _parse_iso_to_unix(s: str | None) -> int | None:
    """Parse ISO datetime to Unix timestamp."""
    if not s:
        return None
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return int(dt.timestamp())
    except Exception:
        return None


def fetch_greenhouse(client: httpx.Client, name: str, slug: str) -> list[dict]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    try:
        r = client.get(url, timeout=TIMEOUT, headers={"User-Agent": UA})
    except Exception as e:
        print(f"  greenhouse:{slug}: HTTP error {e}")
        return []
    if r.status_code != 200:
        if r.status_code != 404:
            print(f"  greenhouse:{slug}: HTTP {r.status_code}")
        return []
    jobs = r.json().get("jobs", [])
    out = []
    for j in jobs:
        loc_name = ((j.get("location") or {}).get("name") or "")
        if not location_ok(loc_name):
            continue
        title = j.get("title") or ""
        if not title_passes(title):
            continue
        job_url = j.get("absolute_url") or ""
        content_html = j.get("content") or ""
        plain = _strip_html(content_html)
        raw = (
            f"Company: {name}\n"
            f"Role: {title}\n"
            f"Location: {loc_name}\n"
            f"URL: {job_url}\n\n"
            f"{plain}"
        )[:8000]
        # Greenhouse provides updated_at (and first_published when available)
        posted_at = _parse_iso_to_unix(j.get("first_published") or j.get("updated_at"))
        out.append({
            "source": "ats_greenhouse",
            "source_id": f"greenhouse-{slug}-{j.get('id')}",
            "source_url": job_url,
            "raw_text": raw,
            "posted_at": posted_at,
            "by": name,
        })
    return out


def fetch_ashby(client: httpx.Client, name: str, slug: str) -> list[dict]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"
    try:
        r = client.get(url, timeout=TIMEOUT, headers={"User-Agent": UA})
    except Exception as e:
        print(f"  ashby:{slug}: HTTP error {e}")
        return []
    if r.status_code != 200:
        if r.status_code != 404:
            print(f"  ashby:{slug}: HTTP {r.status_code}")
        return []
    jobs = r.json().get("jobs", [])
    out = []
    for j in jobs:
        primary = j.get("location") or ""
        # secondaryLocations is a list of dicts {"location": "...", "address": {...}}
        sec_raw = j.get("secondaryLocations") or []
        sec_strs: list[str] = []
        for s in sec_raw:
            if isinstance(s, str):
                sec_strs.append(s)
            elif isinstance(s, dict):
                v = s.get("location") or s.get("name") or ""
                if v:
                    sec_strs.append(v)
        secondary = ", ".join(sec_strs)
        loc_name = ", ".join(filter(None, [primary, secondary]))
        if not location_ok(loc_name):
            continue
        title = j.get("title") or ""
        if not title_passes(title):
            continue
        job_url = j.get("jobUrl") or ""
        descr = j.get("descriptionPlain") or _strip_html(j.get("descriptionHtml") or "")
        team = j.get("team") or ""
        dept = j.get("department") or ""
        raw = (
            f"Company: {name}\n"
            f"Role: {title}\n"
            f"Location: {loc_name}\n"
            f"Team: {team} ({dept})\n"
            f"URL: {job_url}\n\n"
            f"{descr}"
        )[:8000]
        posted_at = _parse_iso_to_unix(j.get("publishedAt") or j.get("updatedAt"))
        out.append({
            "source": "ats_ashby",
            "source_id": f"ashby-{slug}-{j.get('id')}",
            "source_url": job_url,
            "raw_text": raw,
            "posted_at": posted_at,
            "by": name,
        })
    return out


def fetch_lever(client: httpx.Client, name: str, slug: str) -> list[dict]:
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    try:
        r = client.get(url, timeout=TIMEOUT, headers={"User-Agent": UA})
    except Exception as e:
        print(f"  lever:{slug}: HTTP error {e}")
        return []
    if r.status_code != 200:
        if r.status_code != 404:
            print(f"  lever:{slug}: HTTP {r.status_code}")
        return []
    postings = r.json()
    out = []
    for p in postings:
        cats = p.get("categories") or {}
        loc_name = cats.get("location") or ""
        if not location_ok(loc_name):
            continue
        title = p.get("text") or ""
        if not title_passes(title):
            continue
        job_url = p.get("hostedUrl") or ""
        descr = p.get("descriptionPlain") or _strip_html(p.get("description") or "")
        team = cats.get("team") or ""
        commitment = cats.get("commitment") or ""
        raw = (
            f"Company: {name}\n"
            f"Role: {title}\n"
            f"Location: {loc_name}\n"
            f"Team: {team} | Commitment: {commitment}\n"
            f"URL: {job_url}\n\n"
            f"{descr}"
        )[:8000]
        # Lever uses ms epoch
        ts_ms = p.get("createdAt")
        posted_at = int(ts_ms / 1000) if isinstance(ts_ms, (int, float)) else None
        out.append({
            "source": "ats_lever",
            "source_id": f"lever-{slug}-{p.get('id')}",
            "source_url": job_url,
            "raw_text": raw,
            "posted_at": posted_at,
            "by": name,
        })
    return out


def _merge_company_lists(*lists: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Merge multiple (name, slug) lists, dedup by lowercased slug. Earlier lists take precedence."""
    seen: set[str] = set()
    merged: list[tuple[str, str]] = []
    for lst in lists:
        for name, slug in lst:
            key = slug.lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append((name, slug))
    return merged


def _load_expanded() -> dict[str, list[tuple[str, str]]]:
    """Read config/ats_expanded.json -> {ats: [(name, slug)]}. Empty on missing/error."""
    empty = {"greenhouse": [], "ashby": [], "lever": []}
    if not EXPANDED_PATH.exists():
        return empty
    try:
        data = json.loads(EXPANDED_PATH.read_text(encoding="utf-8"))
    except Exception:
        return empty
    out = {}
    for ats in ("greenhouse", "ashby", "lever"):
        out[ats] = [(e["name"], e["slug"]) for e in data.get(ats, []) if e.get("slug")]
    return out


def _parallel_fetch(
    fetcher,
    companies: list[tuple[str, str]],
    label: str,
) -> tuple[list[dict], int]:
    """Fan out fetcher(client, name, slug) calls across PARALLEL_WORKERS threads."""
    out: list[dict] = []
    errors = 0
    with httpx.Client() as client:
        with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as pool:
            futures = {pool.submit(fetcher, client, name, slug): slug for name, slug in companies}
            for fut in as_completed(futures):
                slug = futures[fut]
                try:
                    items = fut.result()
                    out.extend(items)
                except Exception as e:
                    errors += 1
                    # Silent on most errors to avoid log spam at 9k+ companies
                    if errors <= 20:
                        print(f"  ERR {label}:{slug}: {e}")
    return out, errors


def discover() -> list[dict]:
    # Load auto-detected ATS map (from ats_discover) and merge with seed + expanded list
    try:
        from pipeline import ats_discover
        detected = ats_discover.load_detected()
    except Exception:
        detected = {"greenhouse": [], "ashby": [], "lever": [], "workable": []}

    expanded = _load_expanded()

    greenhouse_all = _merge_company_lists(
        GREENHOUSE_COMPANIES, detected.get("greenhouse", []), expanded["greenhouse"],
    )
    ashby_all = _merge_company_lists(
        ASHBY_COMPANIES, detected.get("ashby", []), expanded["ashby"],
    )
    lever_all = _merge_company_lists(
        LEVER_COMPANIES, detected.get("lever", []), expanded["lever"],
    )

    print(f"  ats companies: gh={len(greenhouse_all)} ashby={len(ashby_all)} lever={len(lever_all)} "
          f"(parallel workers={PARALLEL_WORKERS})")

    out: list[dict] = []
    stats = {"greenhouse": 0, "ashby": 0, "lever": 0, "errors": 0,
             "gh_companies": len(greenhouse_all), "ashby_companies": len(ashby_all),
             "lever_companies": len(lever_all)}

    gh_items, gh_err = _parallel_fetch(fetch_greenhouse, greenhouse_all, "greenhouse")
    out.extend(gh_items)
    stats["greenhouse"] = len(gh_items)
    stats["errors"] += gh_err

    ashby_items, ashby_err = _parallel_fetch(fetch_ashby, ashby_all, "ashby")
    out.extend(ashby_items)
    stats["ashby"] = len(ashby_items)
    stats["errors"] += ashby_err

    lever_items, lever_err = _parallel_fetch(fetch_lever, lever_all, "lever")
    out.extend(lever_items)
    stats["lever"] = len(lever_items)
    stats["errors"] += lever_err

    print(f"  ats stats: {stats}")
    return out


if __name__ == "__main__":
    items = discover()
    print(f"\nTOTAL: {len(items)} items")
    for it in items[:5]:
        print("---", it["source_url"])
        print(it["raw_text"][:300])
        print()
