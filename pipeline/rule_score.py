"""Rule-based scoring for sources where LLM scoring adds little signal.

Currently used for yc_companies — entries are company-level (no specific
role), so LLM evaluation just regurgitates sector/stage facts. Rules give
the same signal at $0.
"""
from __future__ import annotations

import re

# Thesis sector keywords. Match-insensitive substring search against
# industries / tags / one-liner / description.
THESIS_SECTORS = [
    # AI core
    "ai", "artificial intelligence", "machine learning", "ml",
    "agents", "llm", "generative",
    # Hardware
    "hardware", "robotics", "iot", "embedded", "device",
    # Fintech
    "fintech", "payments", "billing", "banking", "lending",
    # Healthcare
    "healthcare", "healthtech", "digital health", "biotech", "medical",
    # Vertical / B2B SaaS
    "vertical saas", "b2b", "saas", "enterprise",
    # Devtools / infra
    "developer tools", "devtools", "devops", "infrastructure", "cloud",
    "platform", "api",
    # Marketplace / commerce
    "marketplace", "ecommerce", "e-commerce", "commerce",
    # Climate / energy
    "climate", "energy", "sustainability",
    # Education
    "education", "edtech", "learning",
    # Media / video / voice
    "video", "audio", "voice", "media", "content",
    # Workflow / automation
    "automation", "workflow", "productivity",
    # Other thesis-aligned
    "operations", "ops", "logistics", "supply chain",
    "construction", "real estate", "proptech",
    "legal", "legaltech",
]

# Recent YC batches (more recent = earlier stage = better fit)
RECENT_BATCHES = {"W24", "S24", "F24", "W25", "S25", "F25", "W26", "S26"}
EARLIER_BATCHES = {"W23", "S23", "W22", "S22"}


def _extract(pat: str, text: str) -> str | None:
    m = re.search(pat, text)
    return m.group(1).strip() if m else None


def score_yc_company(raw_text: str) -> dict:
    """Rule-score a yc_companies entry. Returns the same dict shape as LLM scoring."""
    name = _extract(r"YC Company:\s*(.+)", raw_text)
    batch = _extract(r"Batch:\s*(.+)", raw_text)
    stage_raw = _extract(r"Stage:\s*(.+)", raw_text) or ""
    size_str = _extract(r"Team size:\s*(\d+)", raw_text)
    location = _extract(r"Location:\s*(.+)", raw_text)
    industries = _extract(r"Industries:\s*(.+)", raw_text) or ""
    tags = _extract(r"Tags:\s*(.+)", raw_text) or ""
    one_liner = _extract(r"One-liner:\s*(.+)", raw_text) or ""

    # Sector matching
    text_blob = " ".join([industries, tags, one_liner]).lower()
    matched = []
    for kw in THESIS_SECTORS:
        # Word-boundary-ish match to avoid false positives on substrings
        if re.search(r"\b" + re.escape(kw) + r"\b", text_blob):
            if kw not in matched:
                matched.append(kw)

    score = 5.0
    reasons = []

    # Sector match — strongest signal
    if matched:
        if len(matched) >= 3:
            score += 1.5
            reasons.append(f"strong sector match ({len(matched)} hits)")
        else:
            score += 1.0
            reasons.append(f"sector match: {', '.join(matched[:3])}")
    else:
        reasons.append("no thesis sector match")

    # Team size — founding-stage operator sweet spot
    size = int(size_str) if size_str and size_str.isdigit() else 0
    if 5 <= size <= 30:
        score += 0.7
        reasons.append(f"founding-size team ({size})")
    elif 31 <= size <= 80:
        score += 0.4
        reasons.append(f"early-scale team ({size})")
    elif size <= 4 and size > 0:
        score += 0.2
        reasons.append(f"very early ({size})")
    elif size > 200:
        score -= 0.3
        reasons.append(f"larger team ({size})")

    # Recent batch — momentum signal
    if batch and any(b in batch for b in RECENT_BATCHES):
        score += 0.5
        reasons.append(f"recent batch {batch}")
    elif batch and any(b in batch for b in EARLIER_BATCHES):
        score += 0.2

    # Stage normalization
    stage_norm = "unknown"
    sl = stage_raw.lower()
    if "growth" in sl:
        stage_norm = "series-b"
    elif "early" in sl:
        stage_norm = "seed"
    elif "ipo" in sl or "public" in sl:
        stage_norm = "series-c+"

    # Cap — no specific role known, so don't score above 7.5
    score = min(round(score, 1), 7.5)
    score = max(score, 3.0)

    sector_tag = ", ".join(matched[:5]) if matched else (industries[:80] or None)
    reasoning = (
        f"Rule-scored CA YC company. " + "; ".join(reasons)
        + ". (No specific role — check company careers page.)"
    )

    return {
        "fit_score": score,
        "company_name": name,
        "company_stage": stage_norm,
        "company_size": str(size) if size else None,
        "company_sector": sector_tag,
        "role_title": None,
        "role_track": "unclear",
        "role_location": location,
        "fit_reasoning": reasoning,
        "auto_reject": False,
    }
