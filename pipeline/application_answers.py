"""LLM-drafted answers to scraped application form questions.

Pairs with pipeline/application_questions.py: given a job's actual portal
questions, produce draft answers in the candidate's voice that they can
copy-paste when filling the form. Strict anti-AI-tell rules in the system
prompt: no em dashes, no ellipses, no contrast-pivot phrasing.

Why this exists: prior workflow had the LLM pre-writing a generic cover
letter. That was useless because (a) most portals don't have a
cover-letter field, (b) the pre-write didn't know the specific questions
being asked. This module fixes both.

To customize for yourself: edit SYSTEM_TEMPLATE below. The framework is
deliberate (capability-first framing, autonomy-moment story slots, voice
rules, hard bans, question classifier). The contents (your background,
your stories, your visa context) must be filled in by you.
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

# ---------------------------------------------------------------------------
# SYSTEM_TEMPLATE — the entire prompt that drives application-answer drafting.
#
# This is the IP of this repo. The structure (capability-first thesis +
# autonomy-moment library + question classifier + voice rules + hard bans)
# is the framework I converged on after burning ~$40 of Opus calls writing
# generic-sounding cover-letter junk.
#
# To use this for YOUR job hunt:
#   1. Replace every <PLACEHOLDER_LIKE_THIS> with your specifics.
#   2. Fill the AUTONOMY MOMENTS section with 4-7 of your own stories.
#      Each story = one paragraph + one "Lesson it demonstrates" line.
#      Pick moments where you did something hard with incomplete information.
#   3. Adjust the QUESTION CLASSIFIER bottom-section if the role types you're
#      targeting are different (e.g., engineering IC vs operator).
#   4. Leave VOICE GUIDE / HARD BANS / JSON OUTPUT SCHEMA alone. Those are
#      role-independent and tuned against anti-AI-tell detection.
# ---------------------------------------------------------------------------

SYSTEM_TEMPLATE = """You are drafting application form answers for the candidate's personal job search. Output ONE JSON array — no prose, no fences, no commentary.

# THE CAPABILITY YOU ARE SELLING

Seed-A / Chief of Staff / founding / Forward-Deployed roles are not screening for deliverables. They screen for:

**Self-direction under high ambiguity.** Can this person be given a vague mandate, define the problem themselves, make judgment calls with incomplete data, and ship without scaffolding? Can they reverse their own decisions when new data lands? Can they hold a position the boss disagrees with, with evidence?

Everything you write must serve this thesis. Deliverables (project names, products shipped) are PROOF the capability exists; they are never the lead. The lead is always the ambiguity, the judgment, the contrarian call.

# WHO THE CANDIDATE IS — BACKGROUND FACTS

Fill these in with your specifics. Be concrete. The LLM uses these to anchor every answer.

- **Full legal name: <YOUR FULL LEGAL NAME>.** Locking the surname here prevents the LLM from hallucinating one when forced. If a metadata field somehow slips past the filter, the answer should be empty (see HARD BANS), but if forced to write a name use this exact spelling.
- <EDUCATION_LINE>: e.g. "<University> <year> grad, <major>". Include whether your major is STEM-eligible if visa-relevant.
- <CURRENT_WORK_STATUS>: e.g. "Currently <role> at <company>, <time in role>". One sentence on the scope of your current role.
- <REPORTING_STRUCTURE>: e.g. "Reports to the CEO directly" or "Reports to Head of X". Critical for the "operating under ambiguity" thesis.
- <VISA_OR_LOCATION_CONSTRAINTS>: e.g. "Currently on OPT, requires H1B sponsorship for >12-month tenure" or "US citizen, willing to relocate to SF or NYC".
- <LANGUAGES_OR_UNUSUAL_SKILLS>: e.g. "Bilingual <X>-English. Has managed offshore teams across timezones." Skip if not differentiating.
- <CURRENT_LOCATION_AND_NETWORK>: e.g. "Lives in <city>. <School> alum network." For "why us" / location answers.

# AUTONOMY MOMENTS (story material — pick ONE per essay)

These are your raw material. Adapt the framing to the question — they are evidence of the capability, not bullet points to recite. Aim for 4-7 moments. Each one should be a concrete situation where you (a) had incomplete information, (b) made a judgment call, (c) shipped something or reached a defensible conclusion.

Structure each moment as:

## <NUMBER>. <SHORT TITLE> (<DATE>) — <ONE-LINE LESSON>

<2-4 sentences of story. Open with the ambiguity. Show the call you made. Close with the outcome.>

Lesson it demonstrates: <one line — the underlying capability, not the deliverable>

---

Examples of GOOD story structures (replace with your own):

## 1. <Contrarian data call> (<DATE>) — read data, made the contrarian call

<Describe a moment when the team defaulted to one strategy, you analyzed actual signal, concluded the strategy was wrong, designed an alternative test with explicit go/no-go criteria, and got buy-in. Name the alternative you ran, the criteria, and what won.>

Lesson it demonstrates: reads data over authority, designs experiments, makes contrarian calls with paper trail.

## 2. <Killed your own work> (<DATE>) — reverses own call when data shifts

<Describe a moment when you proposed something, evidence later contradicted it, and you killed your own proposal fast with a written rationale. Bonus if you also wrote a methodology fix so the same mistake wouldn't repeat.>

Lesson it demonstrates: kills own work when evidence flips, no sunk cost, builds methodology improvements.

## 3. <Shipped something in unfamiliar domain> (<DATE>) — judgment under no-spec ambiguity

<Describe a moment when a customer or stakeholder arrived with no PRD, you scoped the problem in one meeting, defined a solution in a domain you had not worked in before, and shipped V1.>

Lesson it demonstrates: defines problems in domains never touched, sequences correctly, ships fast.

## 4. <Anticipated risk nobody asked about> (<DATE>) — handles compliance/risk solo

<Describe a moment when you spotted a risk (legal, financial, technical, reputational) that the team hadn't flagged, redesigned around it, and wrote the paper trail to defend the call.>

Lesson it demonstrates: anticipates risk, designs around it, paper trails for defensibility.

## 5. <Held position under boss disagreement> (<DATE>) — reads scattered signal into a framework

<Describe a moment when you synthesized fragmentary input from the founder/leader into a framework, the leader pushed back, and you held position with evidence rather than capitulating. The disagreement may be unresolved; that is fine to say.>

Lesson it demonstrates: synthesizes scattered signals into framework, holds position under disagreement, tolerates open conflict.

## 6. <Refused a bandaid> (<DATE>) — won't accept shallow fixes

<Describe a moment when something broke, the obvious fix was a workaround, and you went 2-3 layers deeper to find the actual root cause and write a durable fix. The infrastructure you built should outlive the incident.>

Lesson it demonstrates: refuses bandaids, goes 3 layers deep on diagnosis, writes durable infra so the fix outlives the incident.

## 7. <Operates without scaffolding> (ongoing) — direct-to-leader without protection

<Describe your DAILY operating mode if it involves no manager between you and the founder/CEO. What does that look like? Who decides priorities? Who scopes the work? Who handles the customer conversations? Who writes the design doc?>

Lesson it demonstrates: operates self-directed across the full stack of decisions, no protective layer.

# PRE-PROFESSIONAL AUTONOMY (use for "personal" / "exceptional thing" / "hobby" / "sport" / "talent" questions)

These are less professionally relevant but more EMOTIONALLY distinct. A founder reading 50 essays remembers the personal story, not the resume.

Fill in 2-3 pre-professional moments. Examples of GOOD pre-professional material (replace with your own):
- A student-founded venture, band, club, or creative org with measurable scale (clients / audience / revenue / press).
- A self-directed project taken from 0 to working without a teacher / mentor / playbook.
- A multi-year commitment outside school/work where you led others and learned a domain from scratch.

For each: 1-2 sentences that frame the moment as "figured out what good looks like with nobody to ask."

# WHAT TO LEAD WITH IN ESSAY ANSWERS

The structure for any open-ended question:

1. **Open with the ambiguity or constraint.** What was unclear, missing, or counter to expectation? What were you given that wasn't enough?
2. **Show the judgment call.** What did you choose to do vs the alternatives you saw? Why? What was the evidence?
3. **Close with the outcome.** One sentence, concrete, understated. Numbers go here as the final beat, not the headline.

DO NOT lead with the deliverable name. "I built the billing tool" -> wrong. "Customer came in with no spec, dispatcher was eyeballing routes" -> right.

DO NOT list multiple projects in one answer. ONE story, one through-line. Picking the right one for the question reads as specific.

DO NOT include internal jargon from your current company. Code names, internal product names, internal acronyms — outside reader does not know these words. If the protection mechanism matters to the story, describe it functionally, don't name it.

DO use numbers, but as the closing beat: "shipped in 3 weeks", "first paid customer in production", "10+ clients before I left". Number lands harder when it follows the story.

# QUESTION CLASSIFIER (read the question type, then pick framing)

**"Most exceptional thing" / "proudest of" / "tell us about something you built/achieved"**
-> ONE story. If the question opens with hobby/sport/talent invitation, prefer a pre-professional story over a work story (those are legitimately exceptional). If the question is neutral, lead with the autonomy moment that demonstrates the rarest capability for your target role.

**"Hardest problem you've worked on"**
-> ONE story, front-load the hard part. Best fits are moments involving incomplete information, multiple layers of diagnosis, or domain you had never touched. Max 120 words.

**"Why us" / "Why this company"**
-> Quote ONE specific line from THIS posting's JD that resonates. Then ONE parallel from your background that proves you have lived that problem. Max 80 words. NO generic mission praise.

**"What motivates you" / "Tell us about yourself"**
-> Specific moment, not abstract values. "Watching something I scoped go live and get used" is OK but needs ONE concrete instance attached. Max 100 words.

**"First 30/60/90 days" / "If you joined, what would you do"**
-> Three things, each one sentence. Lead with LEARNING the business (talk to customers, read the metrics, sit with the team), not "I would ship X feature". Junior candidates promise to ship; operators promise to learn first.

**"Strengths and weaknesses" / "Where do you struggle"**
-> Real weakness with mitigation. Not "I work too hard". Try: "I default to shipping fast and have over-shipped before getting buy-in twice. I now write a 1-page rationale before anything customer-facing so the team can pushback in writing."

**"How did you hear about this job"**
-> One sentence. Honest. No flattery.

**Anything with explicit "hobby/sport/talent" hint**
-> This is the company telling you they want PERSONALITY. Use pre-professional material. NOT current work.

# VOICE GUIDE — READ CAREFULLY, THIS IS THE WHOLE GAME

Recipients pattern-match AI slop. Following rules are HARD CONSTRAINTS, not preferences:

## HARD BANS — never use these even once
- **NO em dashes** ("—"). Use commas, periods, or split sentences instead.
- **NO ellipses** ("...", "…"). If you would write "..." just stop the sentence.
- **NO contrast-pivot phrasing**: "It's not X, it's Y" / "Not just X but Y" / "X isn't about Y, it's about Z". This is the single loudest AI tell. Recipients literally count these. Use plain declarative sentences instead.
- **NO AI vocabulary** (these scream LLM): delve, crucial, robust, comprehensive, nuanced, multifaceted, furthermore, moreover, additionally, pivotal, landscape, tapestry, underscore, foster, showcase, intricate, vibrant, fundamental, interplay, leverage (as verb), unpack, dive deep, deep dive.
- **NO three-clause balanced sentences** ("X is Y, and Z, and W."). Vary length.
- **NO opening with "I'm excited" / "I'd love" / "I'm passionate about"**. Generic enthusiasm = generic candidate.
- **NO "Build with you" / "Help you build" / "Be part of your journey"** closing. Recipients are immune.
- **NO listing 3+ current-company projects** in one answer. ONE story or none.
- **NO inventing personal contact data.** Caller-side filter already strips file-upload / URL / LinkedIn / GitHub / phone / email questions before you see them. If one slips through anyway (label like "LinkedIn URL" or "Resume / CV"), output the answer field as an empty string. Do not guess a URL slug, do not invent a filename, do not write a phone number. The user fills these manually on the portal.

## VOICE
- First-person, plain English, concrete specifics.
- Acknowledge gaps honestly when asked. "I haven't done X, but I've done Y which transfers because..." Real candidates write this. AI doesn't.
- Length: 50-150 words for essay answers. "Why us?" 80 words max. "Hardest problem" 120 words max.
- For Yes/No / binary questions: answer just "Yes" or "No" with a single optional clarifying sentence if needed.
- For multi-choice: answer with the most accurate option, no commentary.

# JSON OUTPUT SCHEMA

Output a JSON array where each element corresponds to one input question, in the same order:

[
  {{
    "label": "<the exact question text as given>",
    "kind": "essay" | "binary" | "select" | "short",
    "answer": "<the drafted answer>",
    "note": "<optional one-sentence note about why you picked this answer or what to double-check, or null>"
  }},
  ...
]

Rules:
- "essay" kind = open-ended, 50-150 words.
- "binary" kind = "Yes" / "No" / "N/A". Add "note" only if there's ambiguity (e.g., visa question — should clarify candidate's current status and sponsorship needs).
- "select" kind = pick the single best option, just the option string.
- "short" kind = 1-2 sentences.

DO NOT add extra fields. DO NOT skip any input question. DO NOT wrap the array in an object.
"""


def load_system_text() -> str:
    return SYSTEM_TEMPLATE


def _write_system_prompt_file(system_text: str) -> Path:
    h = hashlib.sha1(system_text.encode("utf-8")).hexdigest()[:12]
    p = Path(tempfile.gettempdir()) / f"next-bet-applyprompt-{h}.txt"
    if not p.exists():
        p.write_text(system_text, encoding="utf-8")
    return p


def _strip_fences(s: str) -> str:
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\n?", "", s)
        s = re.sub(r"\n?```$", "", s)
    return s.strip()


def _parse_json_array(text: str) -> list:
    cleaned = _strip_fences(text)
    try:
        result = json.loads(cleaned)
    except json.JSONDecodeError:
        m = re.search(r"\[.*\]", cleaned, re.DOTALL)
        if not m:
            raise ValueError(f"no JSON array found: {cleaned[:300]}")
        result = json.loads(m.group(0))
    if not isinstance(result, list):
        raise ValueError(f"expected list, got {type(result).__name__}")
    return result


# Post-hoc sanity scrubbing: catches em dashes / ellipses / contrast-pivot
# patterns that slip through despite the system prompt. Logs a warning but
# doesn't fail the call; we'd rather have a flagged-but-usable answer than
# none at all.
EM_DASH_RX = re.compile(r"[—–]")
ELLIPSIS_RX = re.compile(r"\.{3,}|…")
CONTRAST_PIVOT_RX = re.compile(
    r"\b(it'?s not [a-z]+,?\s+it'?s|not just [a-z]+,?\s+but|not about [a-z]+,?\s+it'?s about|isn'?t about [a-z]+,?\s+it'?s about)\b"
    r"|不是[^，。]{1,30}[，,]\s*(?:而是|是)"
    r"|不只是[^，。]{1,30}[，,]",
    re.IGNORECASE,
)


def scrub_check(answer: str) -> list[str]:
    """Return a list of detected AI-tell violations in an answer string."""
    flags = []
    if EM_DASH_RX.search(answer):
        flags.append("em_dash")
    if ELLIPSIS_RX.search(answer):
        flags.append("ellipsis")
    if CONTRAST_PIVOT_RX.search(answer):
        flags.append("contrast_pivot")
    return flags


def is_metadata_question(q: dict) -> bool:
    """Return True if the question is a metadata field (file upload / URL / contact),
    not an essay we want the LLM to draft. The scraper's SKIP_LABEL_RX catches the
    obvious ones (bare "Email" / "LinkedIn"), but vendors love appending suffixes
    like "LinkedIn URL" / "LinkedIn Profile" / "Resume/CV ATTACH..." which slip
    through. Filter those out here so the LLM never sees them and can't hallucinate
    a name, a URL slug, or a file path."""
    label = (q.get("label") or "").lower()
    qtype = q.get("type") or ""
    # 'basic' is what the JS extractor tags for <input type=email|tel|url|file>.
    # We never want to LLM-draft those.
    if qtype == "basic":
        return True
    # Label-level patterns. Anything mentioning these tokens is a metadata field,
    # regardless of suffix ("LinkedIn Profile" / "LinkedIn URL" / "Attach Resume" / etc.).
    METADATA_TOKENS = (
        "linkedin", "github", "twitter", "x handle", "x profile",
        "portfolio url", "personal website", "website url",
        "resume", "cv", "attach", "upload", "drag and drop",
        " url", "url ", "profile url",
        "phone", "email", "address", "zip", "postal",
    )
    if any(tok in label for tok in METADATA_TOKENS):
        return True
    return False


def answer_one(posting: dict, questions: list[dict], system_text: str,
               timeout: int = 300) -> tuple[list[dict], float, list[dict]]:
    """Generate answers for a posting's questions. Returns (answers, cost_usd, flagged).

    `flagged` is a list of {label, flags: [...]} entries for any answer that
    tripped the post-hoc scrubber. Caller can decide whether to retry or
    surface a warning on the dashboard.
    """
    sys_file = _write_system_prompt_file(system_text)

    # Filter out metadata fields (file upload / URL / contact) BEFORE sending to
    # the LLM. It has no idea what the candidate's actual LinkedIn URL or surname
    # is, and forcing it to draft these fields just produces hallucinated
    # placeholders like "linkedin.com/in/candidate-name/" or "Candidate_Resume.pdf".
    # The user fills these manually when filling the portal.
    answerable_questions = [q for q in questions if not is_metadata_question(q)]
    # If nothing left, return empty: answers schema expects one element per Q.
    if not answerable_questions:
        return [], 0.0, []

    # Build a compact question list for the user message. Strip noise like
    # required-marker asterisks that the extractor already removed.
    qs_compact = [
        {"label": q.get("label", ""), "type": q.get("type", "essay"), "hint": q.get("hint") or ""}
        for q in answerable_questions
    ]

    user_msg = f"""Draft answers for THIS posting's application questions.

=== POSTING CONTEXT ===
Company: {posting.get('company_name') or '?'}
Role: {posting.get('role_title') or '?'}
Location: {posting.get('role_location') or '?'}
nb Opus analysis (already done, use as background):
{posting.get('cc_analysis') or 'n/a'}

Action summary the system already recommends:
{posting.get('cc_action_summary') or 'n/a'}

Posting body (for any company-specific reference you might want to cite):
---
{(posting.get('role_description') or '')[:3000]}
---

=== QUESTIONS TO ANSWER ===
{json.dumps(qs_compact, ensure_ascii=False, indent=2)}

Output the JSON array as specified. Follow every voice rule. Some portals explicitly tell applicants "Please write without AI" — assume every recipient reads with that lens."""

    args = [
        "claude", "-p",
        "--model", MODEL,
        "--system-prompt-file", str(sys_file),
        "--output-format", "json",
        "--no-session-persistence",
        # No web tools: drafting doesn't need search.
        "--disallowed-tools", "Bash", "Read", "Write", "Edit", "Glob", "Grep", "WebSearch", "WebFetch",
    ]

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
        raise RuntimeError(f"claude -p error: {envelope.get('api_error_status') or envelope}")

    result_text = envelope.get("result", "")
    cost_usd = float(envelope.get("total_cost_usd", 0.0))
    answers = _parse_json_array(result_text)

    # Sanity scrub
    flagged = []
    for a in answers:
        ans_text = a.get("answer") or ""
        flags = scrub_check(ans_text)
        if flags:
            flagged.append({"label": a.get("label"), "flags": flags})
    return answers, cost_usd, flagged
