"""LLM-based scoring against thesis. Uses Claude Haiku 4.5 via `claude -p` subprocess
(OAuth/Max sub auth) instead of Anthropic API key. Each subprocess invocation is a
fresh session — no cross-call prompt caching, so we batch N postings per call to
amortize the system-prompt cache_create cost.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODEL = "claude-haiku-4-5"

SYSTEM_TEMPLATE = """You score job postings against a user's job-search thesis. Cheap, fast first-pass triage.

Deep analysis (intel, visa check, seniority match, outreach strategy) is done separately by a stronger
model (Claude Opus in interactive session). Your job is to give a quick fit_score so the user can
decide WHICH roles to send for deep analysis.

Output a JSON ARRAY of objects (one per input posting, in the same order). Each object MUST have these keys:

{{
  "id": <integer, from the input posting>,
  "fit_score": <number 0-10>,
  "company_name": <string|null>,
  "company_stage": <"pre-seed"|"seed"|"series-a"|"series-b"|"series-c+"|"unknown">,
  "company_size": <string|null, e.g. "5-10", "20-50", "200+">,
  "company_sector": <string|null, comma-separated tags>,
  "role_title": <string|null>,
  "role_track": <"operator"|"founder"|"unclear">,
  "role_location": <string|null>,
  "fit_reasoning": <string, one sentence quoting specific JD content — NEVER use generic templates like "good fit at early stage">,
  "auto_reject": <true|false — true ONLY if matches a hard filter>
}}

USER THESIS (source of truth — score against this):
<thesis>
{thesis}
</thesis>

TARGET FILTERS (apply auto_reject if matches a hard filter):
<filters>
{filters}
</filters>

CRITICAL Rules — DO NOT VIOLATE:
- Each posting must be scored INDEPENDENTLY using its actual JD content
- fit_reasoning MUST reference specific words/phrases from THAT posting's JD — if you write a generic sentence reusable across postings, you are wrong
- Apply hard filters first. If matched → auto_reject=true AND fit_score≤3
- Most postings should land 4-6. 8+ rare. 9+ = "written for him"
- The user has only ~1 year of paper work experience. Roles asking for "5+ years consulting/IB/PE" are profile mismatch — score 6-7, not 9
- Internships and contract roles are NOT a fit — score 3-4 even if thematic
- Defense/cleared/US-citizen-only/federal contractors → auto_reject=true. DO NOT auto-reject for "defense/clearance" unless the JD explicitly mentions defense/military/clearance/citizenship/government
- Big-co is OK ONLY for: FDE / Forward Deployed / Solutions Engineer / GM / Chief of Staff (AI-specific) / AI implementation lead / Customer Engineer at AI dev tools. Big-co generic Senior Manager / Director / VP → score 3-5
- Output ONLY the JSON array. No prose, no code fences, no commentary before or after
"""


def load_thesis_and_filters() -> tuple[str, str]:
    return (
        (ROOT / "config" / "thesis.md").read_text(encoding="utf-8"),
        (ROOT / "config" / "target_filters.md").read_text(encoding="utf-8"),
    )


def load_la_supplement() -> str:
    p = ROOT / "config" / "thesis-la-supplement.md"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def build_system_text(thesis: str, filters: str) -> str:
    return SYSTEM_TEMPLATE.format(thesis=thesis, filters=filters)


def build_la_system_text(thesis: str, filters: str, supplement: str) -> str:
    """LA-track system prompt: base thesis + appended LA-only sizing adjustment.
    Cache key (sha256 of full text) differs from base, so the temp file is separate."""
    base = SYSTEM_TEMPLATE.format(thesis=thesis, filters=filters)
    if not supplement:
        return base
    return base + "\n\n----- LA-TRACK SUPPLEMENT (this posting is LA-located) -----\n" + supplement


# Regex for detecting Greater LA / Southern California postings.
# Covers: LA County + Orange County + Inland Empire (SB + Riverside) + Ventura.
# Mirrors REGION_PATTERNS.la in templates/index.html (keep in sync).
LA_REGEX = re.compile(
    # LA County core
    r"\b(los angeles|\bla,\b|santa monica|venice|culver city|pasadena|burbank|"
    r"long beach|hollywood|west hollywood|el segundo|beverly hills|inglewood|"
    r"glendale|torrance|sherman oaks|studio city|north hollywood|woodland hills|"
    r"manhattan beach|hermosa beach|redondo beach|marina del rey|playa vista|"
    r"westwood|brentwood|santa clarita|pomona|west covina|downey|carson|gardena|"
    # Orange County
    r"orange county|\boc\b,|irvine|anaheim|santa ana|newport beach|costa mesa|"
    r"fullerton|huntington beach|garden grove|tustin|mission viejo|laguna beach|"
    r"laguna niguel|laguna hills|aliso viejo|orange,? ca|fountain valley|"
    r"lake forest|placentia|yorba linda|brea|cypress|"
    # Inland Empire (San Bernardino + Riverside)
    r"san bernardino|riverside|rancho cucamonga|ontario,? ca|fontana|redlands|"
    r"chino,? ca|chino hills|upland|corona,? ca|murrieta|temecula|moreno valley|"
    r"hemet|jurupa valley|"
    # Ventura County
    r"ventura|oxnard|thousand oaks|simi valley|camarillo|moorpark|"
    # Other Southern CA
    r"palm springs|indio|coachella|cathedral city|palm desert|"
    r"southern california|so[\s.-]?cal\b|greater los angeles|la metro|"
    r"socal\b)\b",
    re.I,
)


def is_la_location(loc: str | None) -> bool:
    return bool(loc) and bool(LA_REGEX.search(loc))


SF_REGEX = re.compile(
    r"(san francisco|\bsf\b|sf bay|south bay|north bay|east bay|bay area|"
    r"palo alto|mountain view|menlo park|sunnyvale|santa clara|cupertino|"
    r"redwood city|san mateo|foster city|burlingame|millbrae|brisbane,? ca|"
    r"daly city|south san francisco|ssf\b|san bruno|emeryville|berkeley|"
    r"oakland|alameda|san jose|fremont|hayward|san leandro|"
    r"silicon valley|peninsula,? ca)\b",
    re.I,
)


def is_sf_location(loc: str | None) -> bool:
    return bool(loc) and bool(SF_REGEX.search(loc))


REMOTE_REGEX = re.compile(
    r"\b(remote|anywhere|distributed|work from home|wfh|us[- ]remote|"
    r"remote[- ]us|remote[- ]first|fully remote|100% remote|remote ok|"
    r"remote/|/remote)\b",
    re.I,
)


def is_remote_location(loc: str | None) -> bool:
    return bool(loc) and bool(REMOTE_REGEX.search(loc))


def _strip_fences(s: str) -> str:
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\n?", "", s)
        s = re.sub(r"\n?```$", "", s)
    return s.strip()


def _parse_json_array(text: str) -> list[dict]:
    cleaned = _strip_fences(text)
    try:
        result = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\[.*\]", cleaned, re.DOTALL)
        if not match:
            raise ValueError(f"no JSON array found in output: {cleaned[:500]}")
        result = json.loads(match.group(0))
    if not isinstance(result, list):
        raise ValueError(f"expected JSON array, got {type(result).__name__}")
    return result


def _write_system_prompt_file(system_text: str) -> Path:
    """Write system prompt to a temp file keyed by content hash (reusable across calls)."""
    h = hashlib.sha256(system_text.encode("utf-8")).hexdigest()[:16]
    p = Path(tempfile.gettempdir()) / f"next-bet-sysprompt-{h}.txt"
    if not p.exists():
        p.write_text(system_text, encoding="utf-8")
    return p


def score_batch(postings: list[dict], system_text: str, timeout: int = 240) -> tuple[list[dict], float]:
    """Score a batch of postings via `claude -p` subprocess. Returns (results, cost_usd).

    System prompt is written to a temp file (keyed by content hash) to avoid Windows
    command-line length limits. User message is sent via stdin.
    """
    sys_file = _write_system_prompt_file(system_text)

    user_msg_parts = [
        f"Score these {len(postings)} postings. Output a JSON array of {len(postings)} objects, JSON only no prose:",
        "",
    ]
    for p in postings:
        user_msg_parts.append(f"=== POSTING id={p['id']} ===")
        user_msg_parts.append((p.get("role_description") or "")[:3000])
        user_msg_parts.append("")
    user_msg = "\n".join(user_msg_parts)

    proc = subprocess.run(
        [
            "claude", "-p",
            "--model", MODEL,
            "--system-prompt-file", str(sys_file),
            "--output-format", "json",
            "--no-session-persistence",
            "--disallowed-tools", "Bash", "Read", "Write", "Edit", "Glob", "Grep", "WebFetch", "WebSearch",
        ],
        input=user_msg,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"claude -p exit {proc.returncode}: {proc.stderr[:500]}")

    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"claude -p stdout not JSON: {proc.stdout[:500]}") from e

    if envelope.get("is_error"):
        raise RuntimeError(f"claude -p reported error: {envelope.get('api_error_status') or envelope}")

    result_text = envelope.get("result", "")
    cost_usd = float(envelope.get("total_cost_usd", 0.0))
    parsed = _parse_json_array(result_text)
    return parsed, cost_usd


def score_in_batches(
    postings: list[dict],
    system_text: str,
    batch_size: int = 10,
    parallel: int = 1,
    max_cost_usd: float | None = None,
    on_batch_done=None,
) -> tuple[list[dict], float, int]:
    """Process postings in batches. Optionally parallel. Returns (all_results, total_cost, num_errors).

    on_batch_done(batch_idx, results, cost, cumulative_cost) is called after each completed batch.
    """
    batches = [postings[i:i + batch_size] for i in range(0, len(postings), batch_size)]
    all_results: list[dict] = []
    total_cost = 0.0
    errors = 0

    if parallel <= 1:
        for idx, batch in enumerate(batches):
            if max_cost_usd is not None and total_cost >= max_cost_usd:
                print(f"  budget cap ${max_cost_usd:.2f} reached at batch {idx}/{len(batches)} — stopping")
                break
            try:
                results, cost = score_batch(batch, system_text)
                all_results.extend(results)
                total_cost += cost
                if on_batch_done:
                    on_batch_done(idx, results, cost, total_cost)
            except Exception as e:
                errors += 1
                print(f"  batch {idx} FAILED: {type(e).__name__}: {str(e)[:200]}")
        return all_results, total_cost, errors

    # parallel
    with ThreadPoolExecutor(max_workers=parallel) as pool:
        futures = {pool.submit(score_batch, b, system_text): (i, b) for i, b in enumerate(batches)}
        for fut in as_completed(futures):
            idx, batch = futures[fut]
            try:
                results, cost = fut.result()
                all_results.extend(results)
                total_cost += cost
                if on_batch_done:
                    on_batch_done(idx, results, cost, total_cost)
                if max_cost_usd is not None and total_cost >= max_cost_usd:
                    print(f"  budget cap ${max_cost_usd:.2f} reached — cancelling pending batches")
                    for f in futures:
                        f.cancel()
                    break
            except Exception as e:
                errors += 1
                print(f"  batch {idx} FAILED: {type(e).__name__}: {str(e)[:200]}")
    return all_results, total_cost, errors
