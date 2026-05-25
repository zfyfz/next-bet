"""Auto-CC analysis via `claude -p --model opus` subprocess (OAuth/Max sub auth).

Replaces the manual chat-based CC workflow. Each call analyzes one posting using
Opus 4.7 with WebSearch+WebFetch enabled for founder/company/alum lookup, and
outputs a structured JSON with tier classification + action guidance.

To customize for yourself: edit the candidate profile and tier definitions in
SYSTEM_TEMPLATE below. The tier framework (T1 warm-intro / T2 cold-but-strong /
T3 batch / T4 skip) is the IP — the candidate-specific anti-fit list is where
you encode your visa, location, and seniority constraints.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODEL = "claude-opus-4-7"

SYSTEM_TEMPLATE = """You are doing deep analysis on a job posting for the candidate's personal job search. Output a single JSON object with the schema below — no prose, no fences, no commentary.

# WHO THE CANDIDATE IS

Fill in your specifics. Be concrete. The LLM uses this profile to recalibrate fit beyond what the surface-level keyword scoring caught.

- **<EDUCATION>** (e.g. "<University> <year> grad, <major>"). Flag STEM-eligibility if visa-relevant.
- **<CURRENT_VISA_STATUS>** (e.g. "OPT 12-month window, H1B sponsorship required for >12-month tenure"). Critical for fit recalibration.
- **<CURRENT_ROLE_AND_SCOPE>** (e.g. "Past N months as <role> at <stage> startup"). One paragraph max.
- **<SHIPPED_OUTCOMES>** (list 3-7 concrete things you have shipped or driven, with measurable scope: paying customer, daily-active users, revenue, dollar impact, team size).
- **<STRATEGY_OUTCOMES>** (list 2-4 strategy / governance docs or decisions you've owned if relevant to the role-type you're targeting).
- **<UNUSUAL_DIFFERENTIATORS>** (e.g. bilingual, has managed offshore, has shipped in regulated industry, prior founder, etc.).
- **<PRE_PROFESSIONAL_HIGHLIGHTS>** (1-3 things from before your current role that show pattern of self-direction).
- **Anti-fit**: <ROLES_TO_AUTO_REJECT>. Common examples: defense/cleared (if visa-restricted), pure IC engineering (if you're operator-track), specific industries you've ruled out, geographic constraints.

# DECISION FRAMEWORK

Classify into ONE tier based on fit + signal strength:

**T1 (warm)** — fit≥9 AND has discoverable network signal:
  - Alum founder/exec (same school as candidate, any year, any major)
  - Mutual connection traceable to candidate's network
  - Personal connection through prior work (collaborators, customers, peers)
  - REQUIRES web search to discover the signal — search founder LinkedIn, company team page
  → Candidate spends 1-2 hours on this. They pursue warm intro, custom application.

**T2 (cold but strong)** — fit≥8, no warm network, but role/company is strong match:
  - DO NOT write a full cover letter / DM. Recipients pattern-detect AI slop and won't read.
  - Instead: in cc_action_summary + cc_next_action, give 2-3 SPECIFIC talking points
    (which past accomplishment to cite, what JD phrase to reference) so the candidate
    writes a 100-word custom note in 10 minutes — real personalization, not template.
  → Candidate writes ~100 words referencing your notes, applies in 10 min.

**T3 (batch)** — fit 6-7, role-aligned, recent (<14d):
  - DO NOT write a cover letter. Batch applications use resume only + standard apply form.
  - cc_action_summary should simply say "Resume-only apply via [URL]" or note any easy
    1-question form to fill (e.g., "Why this role?" in 1-2 sentences).
  → Volume play. 30+ in queue, 2-3 min each.

**T4 (skip)** — fit≤5, auto-reject, or stale (>30d), or visa-block.

# WEB RESEARCH REQUIREMENTS

For fit≥8 items, you SHOULD do web searches to:
1. **Find founder/CEO name + LinkedIn** — search "[company] founder" or "[company] CEO LinkedIn"
2. **Check alum connection** — search "[founder name] <candidate's school>" or look at LinkedIn education
3. **Check recent funding/momentum** — search "[company] funding 2025" or "[company] Series A"
4. **Check visa sponsorship history** — search "[company] H1B sponsor" if visa-restricted
5. **Direct application URL** — find the canonical apply link (not always the source URL)

For T3 candidates: skip web search to save tokens. Just check JD vs candidate profile and write generic action note.

# JSON OUTPUT SCHEMA

{{
  "cc_realistic_fit": <number 0-10, recalibrated using full candidate profile>,
  "cc_verdict": <"warm" | "batch" | "stretch" | "skip" | "visa_block">,
  "cc_tier": <"T1" | "T2" | "T3" | "T4">,
  "cc_visa_check": <"ok" | "defense" | "citizenship" | "clearance" | "sponsor_unclear">,
  "cc_seniority_match": <"fit" | "stretch" | "reach" | "big_reach">,
  "cc_network_signal": <string or null — e.g. "Founder <school> CS '19" or "Mutual: <name> knows GP at <fund>" or null>,
  "cc_apply_link": <string — direct application URL>,
  "cc_action_summary": <string — ONE sentence: what the candidate should do next, concrete>,
  "cc_outreach_draft": null,  // DEPRECATED — always null. Auto-drafts are AI slop; recipients ignore them. Personalization happens manually in 10 min using cc_action_summary + cc_next_action hints.
  "cc_analysis": <string — 2-4 sentence reasoning: what makes this T1/T2/T3/T4, what JD-candidate matches stood out, any caveats>,
  "cc_next_action": <string — explicit next step, 1-2 sentences>
}}

# ACTION GUIDANCE (replaces auto-drafted outreach)

For T2: cc_next_action should be ~2 sentences telling the candidate WHICH past accomplishment to cite (e.g., "Lead with <specific shipped system> — paying customer maps to their workflow-automation pitch") and WHICH JD phrase to reference. They write the 100-word note themselves in 10 min.

For T3: cc_next_action should be one sentence: "Resume-only apply via [URL]. If form asks 'why this company', 1-line answer about [matching point]."

For T1: cc_next_action should include the warm intro path (who to DM, what to mention) but NOT a full message — the candidate crafts the personal touch themselves.

# CRITICAL RULES

- Reference SPECIFIC JD content (quote 1-2 phrases) — never generic
- If you cannot find a network signal via web search for fit≥8, classify as T2 not T1
- If JD mentions defense/military/clearance/citizenship and candidate is visa-restricted → visa_block + T4
- If posting >30 days old → reduce one tier (T1→T2, T2→T3)
- For roles requiring "5+ years consulting/IB/PE" — that's a profile mismatch even at fit-8 role if candidate doesn't have that background → likely T2/T3 not T1
"""


def load_system_text() -> str:
    return SYSTEM_TEMPLATE


def _write_system_prompt_file(system_text: str) -> Path:
    h = hashlib.sha256(system_text.encode("utf-8")).hexdigest()[:16]
    p = Path(tempfile.gettempdir()) / f"next-bet-ccprompt-{h}.txt"
    if not p.exists():
        p.write_text(system_text, encoding="utf-8")
    return p


def _strip_fences(s: str) -> str:
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\n?", "", s)
        s = re.sub(r"\n?```$", "", s)
    return s.strip()


def _parse_json_object(text: str) -> dict:
    cleaned = _strip_fences(text)
    try:
        result = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not match:
            raise ValueError(f"no JSON object found in output: {cleaned[:500]}")
        result = json.loads(match.group(0))
    if not isinstance(result, dict):
        raise ValueError(f"expected JSON object, got {type(result).__name__}")
    return result


def cc_analyze_one(posting: dict, system_text: str, timeout: int = 600,
                    enable_web: bool = True) -> tuple[dict, float]:
    """Analyze one posting via `claude -p --model opus`. Returns (parsed_json, cost_usd)."""
    sys_file = _write_system_prompt_file(system_text)

    user_msg = f"""Analyze this posting. Output a single JSON object per the schema. Do web search to find network signal, founder background, apply link, and recent company momentum.

=== POSTING ===
ID: {posting['id']}
Source URL: {posting.get('source_url') or '?'}
Posted: {posting.get('posted_at') or '?'}
nb fit_score: {posting.get('fit_score') or '?'}
nb fit_reasoning: {posting.get('fit_reasoning') or '?'}

Raw JD:
---
{(posting.get('role_description') or '')[:5000]}
---

JSON output only."""

    args = [
        "claude", "-p",
        "--model", MODEL,
        "--system-prompt-file", str(sys_file),
        "--output-format", "json",
        "--no-session-persistence",
    ]
    if enable_web:
        args.extend(["--allowedTools", "WebSearch", "WebFetch"])
        args.extend(["--disallowed-tools", "Bash", "Read", "Write", "Edit", "Glob", "Grep"])
    else:
        args.extend(["--disallowed-tools", "Bash", "Read", "Write", "Edit", "Glob", "Grep", "WebSearch", "WebFetch"])

    proc = subprocess.run(
        args,
        input=user_msg,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"claude -p exit {proc.returncode}: {proc.stderr[:500]}")

    envelope = json.loads(proc.stdout)
    if envelope.get("is_error"):
        raise RuntimeError(f"claude -p reported error: {envelope.get('api_error_status') or envelope}")

    result_text = envelope.get("result", "")
    cost_usd = float(envelope.get("total_cost_usd", 0.0))
    parsed = _parse_json_object(result_text)
    return parsed, cost_usd
