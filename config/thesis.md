# Thesis — TEMPLATE

> Source of truth for both scoring and CC deep analysis. This file is read at runtime
> by the LLM scoring prompt, so leading with strengths shapes higher-quality fit
> signal. Replace every `<PLACEHOLDER>` and bracketed example with your specifics.

---

## One-liner

`<ONE-SENTENCE POSITIONING — what role-track + what stage + what differentiator>`.

Examples (delete these and write your own):
- "AI-native pre-PMF operator. 10 months at a sub-$5M AI startup, shipped 5 production systems by directing AI agents. Looking for founding ops at seed-A AI startup."
- "Solutions Engineer with 3 years at a Series A fintech. Looking for FDE at seed-A AI infra company."

---

## 90-second pitch

> Use this as your default "tell me about yourself" structure. Edit it as your
> story changes. Two parallel versions (English + secondary language) are useful
> if you target cross-border startups.

`<YOUR PITCH — 3-4 paragraphs covering: current role + scope, 3-5 concrete shipped outcomes with measurable impact, the kind of role you're targeting and why>`.

---

## Edge / Differentiation

1. `<EDGE_1 — what about you is uncommon and provable>`
2. `<EDGE_2>`
3. `<EDGE_3>`

Aim for 5-9 bullet points. Each should be defensible with a story from your Autonomy
Moments (see `pipeline/application_answers.py`).

---

## Target track A — primary roles you're searching for

List 5-15 specific role titles. Examples (delete and replace):
- Chief of Staff (founder office) at seed / Series A
- Head of Operations / first ops hire at pre-seed / seed
- Founding GM / GM of new vertical
- Founding Solutions Engineer / Forward-Deployed Engineer
- First business hire at technical-founder-led startup
- BizOps / RevOps lead at seed-A
- Customer Engineer / AI implementation lead

## Target track B — secondary / opportunistic

List 3-6 roles you'd consider if a strong match appears, but aren't actively
searching for. Examples:
- Cofounder pairing (with a technical founder needing business + AI execution)
- Operator-in-Residence at a fund
- Solo accelerator application (YC / Techstars)

## Sectors open to

List 5-15 industry verticals you'd take a role in. Used by the LLM scorer to weight
matching sectors higher.

## Anti-fit (auto-filter out)

List 4-8 categories you do NOT want to see. Used as hard filters. Examples:
- `<LOCATION_REJECT — non-CA, or non-NYC, etc.>`
- `<VISA_REJECT — defense / cleared / US-citizen-only if you're visa-restricted>`
- Pure IC engineering role (`Senior/Staff/Software Engineer` with no business scope)
- Pure SDR / BDR / inside sales IC (not strategic)
- Crypto / Web3 / NFT-only without real product
- Companies that explicitly state "no visa sponsorship" (if visa-restricted)

---

## Visa context (if applicable, delete this section if US citizen)

- **Current status:** `<F1/OPT/H1B/L1/etc>`
- **Major:** `<your major>` (note STEM-eligibility if visa-relevant)
- **Sponsorship needs:** `<H1B sponsorship needed for >12-month tenure, etc>`
- **Hard blocks:** `<defense / cleared / US-citizen-only>`
- **Preference:** Companies with H1B sponsorship track record

---

## Realistic seniority calibration

Be honest about which tier of role you can actually compete for. This shapes the
LLM scorer's expectations and prevents wasted Opus spend on big-reach roles.

- 🎯 **Primary target**: `<seniority + stage>`. Example: "pre-seed / seed founding operator, founding GTM, FDE/SE at AI startup, first business hire — 1-3 yr experience range"
- ⚠️ **Stretch (worth pitching, lower hit-rate)**: `<seniority + stage>`. Example: "Series A 'Strategy & Ops Manager' / 'Business Operations Lead' at <50-person co"
- 🚀 **Big reach (don't spend time customizing)**: `<seniority + stage>`. Example: "Series B+ 'Chief of Staff' / 'Director of X' wanting 5+ yrs consulting/banking"
- ❌ **Skip**: Any title in your Anti-fit list, plus any role requiring credentials you lack

---

## Key sample work (for outreach reference)

This section is the LLM's library of accomplishments to cite when drafting answers
or action summaries. List 5-15 things you've shipped or driven, organized by type.

**Production systems shipped** (if engineer/builder):
- `<SYSTEM_1 — name + 1-line description + measurable scope (users / revenue / time saved)>`
- `<SYSTEM_2>`
- ...

**Strategy / governance docs owned** (if operator):
- `<DOC_1 — what decision did this drive? Who reviewed?>`
- `<DOC_2>`
- ...

**Diagnostic / research wins** (if analyst / strategist):
- `<DIAGNOSIS_1 — what did the team think before vs after your input?>`
- `<DIAGNOSIS_2>`
- ...

---

## How this file is used

`pipeline/score.py` reads this file as context for the Haiku-tier fit scorer.
`pipeline/cc_analyze.py` references the candidate profile separately (edit the
SYSTEM_TEMPLATE in that file). Keep this file in sync with the candidate-profile
section of `cc_analyze.py` if you want consistent fit calibration across tiers.
