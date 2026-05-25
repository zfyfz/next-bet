"""Fetch ATS application form questions via gstack browse subprocess.

User wants: open dashboard, see the actual application questions for each
job with LLM-drafted answers, copy them when filling the portal. Avoids the
old failure mode where Opus pre-wrote a generic cover letter that didn't
match the portal's actual questions.

Strategy:
  - Pre-filter URLs: only call browse for known ATS hosts. HN/YC/BuiltIn
    URLs aren't application forms — they're job-listing pages.
  - Drive the gstack browse CLI as a subprocess.
  - Navigate to the job's application URL, sleep briefly for SPA hydration,
    then run a JS extractor over <label> elements.
  - Restart the browse server after each call to avoid state accumulation
    that degrades repeated navigations (observed: ~9 calls in, browse
    starts throwing Node async errors).
  - Persist as JSON in opportunities.application_questions.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

BROWSE_BIN_CANDIDATES = [
    Path.home() / ".claude" / "skills" / "gstack" / "browse" / "dist" / "browse",
    Path.home() / ".claude" / "skills" / "gstack" / "browse" / "dist" / "browse.exe",
]

# Only these hosts have an actual application form we can scrape.
# Everything else (HN comments, YC profile pages, BuiltIn job pages,
# LinkedIn, company-custom careers pages) gets short-circuited to
# 'unsupported_url' without spending a browse call.
ATS_HOST_PATTERNS = [
    re.compile(r"jobs\.ashbyhq\.com", re.I),
    re.compile(r"(boards|job-boards)\.greenhouse\.io", re.I),
    re.compile(r"jobs\.lever\.co", re.I),
    re.compile(r"apply\.workable\.com", re.I),
    re.compile(r"jobs\.workable\.com", re.I),
    re.compile(r"\.bamboohr\.com.*?/careers", re.I),
    re.compile(r"\.smartrecruiters\.com", re.I),
    re.compile(r"\.recruitee\.com", re.I),
]


def is_supported_ats_url(url: str | None) -> bool:
    if not url:
        return False
    return any(p.search(url) for p in ATS_HOST_PATTERNS)


def browse_bin() -> str | None:
    for p in BROWSE_BIN_CANDIDATES:
        if p.exists():
            return str(p)
    return None


# JS extractor: walks <label> elements, infers input type, skips basic-info.
# Returns a JSON array. Heuristics tuned against Ashby / Greenhouse / Lever.
EXTRACTOR_JS = r"""
(() => {
  // Basic-info labels we always skip (not questions worth answering).
  // Matched as PREFIX (^foo) so suffixed variants — "LinkedIn URL",
  // "LinkedIn Profile", "Resume/CV ATTACH...", "GitHub Profile", "Twitter Handle"
  // etc. — also get filtered. Previously was a strict whole-word match which
  // let those slip through and triggered hallucinated answer drafts.
  const SKIP_LABEL_RX = /^(name|first[\s-]?name|last[\s-]?name|full[\s-]?name|email|phone|phone[\s-]?number|resume|cv|linkedin|location|address|city|state|country|zip|postal|upload|drag and drop|attach|date of birth|gender|race|ethnicity|veteran|disability|website|portfolio|github|twitter|x[\s-]?handle|profile[\s-]?url|personal[\s-]?website)\b/i;
  // Radio/checkbox option labels (e.g. "Yes", "No", "N/A") — these are option
  // values, not the underlying question. We want only the fieldset's legend
  // or the wrapping label, not the per-option labels.
  const OPTION_LABEL_RX = /^(yes|no|n\/?a|maybe|sometimes|other|prefer not to (answer|say)|none|i (am|do) not|true|false|agree|disagree|strongly (agree|disagree)|always|never|rarely|often|[0-9]{1,2})\W*$/i;
  const out = [];
  const seen = new Set();
  document.querySelectorAll('label, fieldset > legend').forEach(label => {
    let text = (label.textContent || '').trim().replace(/\s+/g, ' ');
    if (!text) return;
    if (text.length > 500) return;
    // Strip trailing required marker
    text = text.replace(/\s*\*+\s*$/, '').replace(/\s*\(required\)\s*$/i, '').trim();
    if (SKIP_LABEL_RX.test(text)) return;
    if (OPTION_LABEL_RX.test(text)) return;
    if (seen.has(text)) return;
    seen.add(text);
    // Find associated input
    let type = 'essay';  // default: assume essay
    let input = null;
    if (label.tagName === 'LABEL') {
      const forId = label.getAttribute('for');
      if (forId) input = document.getElementById(forId);
      if (!input) input = label.querySelector('input, select, textarea');
      if (!input) {
        const sib = label.nextElementSibling;
        if (sib) input = sib.querySelector ? sib.querySelector('input, select, textarea') : null;
      }
      if (!input && label.parentElement) {
        input = label.parentElement.querySelector('input, select, textarea');
      }
    } else if (label.tagName === 'LEGEND' && label.parentElement) {
      input = label.parentElement.querySelector('input, select, textarea');
    }
    if (input) {
      if (input.tagName === 'TEXTAREA') type = 'essay';
      else if (input.tagName === 'SELECT') type = 'select';
      else if (input.type === 'radio' || input.type === 'checkbox') type = 'binary';
      else if (input.type === 'email' || input.type === 'tel' || input.type === 'url') type = 'basic';
      else type = 'short';
    } else {
      // No direct input found. Check if sibling text suggests Yes/No
      const containerText = (label.parentElement && label.parentElement.textContent || '').toLowerCase();
      if (/\byes\b[\s\S]{0,40}\bno\b/.test(containerText) || /\bno\b[\s\S]{0,40}\byes\b/.test(containerText)) {
        type = 'binary';
      }
    }
    // Hint: look for sibling helper text (Ashby uses a small <p> after each label)
    let hint = '';
    const hintCandidates = [
      label.nextElementSibling,
      label.parentElement && label.parentElement.querySelector ? label.parentElement.querySelector('[class*="helper"], [class*="hint"], [class*="description"], [class*="sublabel"], [class*="subtext"]') : null,
    ];
    for (const c of hintCandidates) {
      if (!c) continue;
      const t = (c.textContent || '').trim();
      if (t && t !== text && t.length < 400 && /\?|:|\./.test(t) === false || (t.length > 5 && t.length < 200)) {
        hint = t;
        break;
      }
    }
    out.push({ label: text, type, hint: hint || null });
  });
  return JSON.stringify(out);
})()
"""


def fetch_questions_for_url(url: str, timeout_s: int = 30,
                             restart_after: bool = True,
                             render_sleep_s: float = 2.5) -> tuple[list[dict] | None, str]:
    """Drive browse subprocess to load `url` and extract application form questions.

    Returns (questions, status). status one of:
      'success'         — questions extracted (may be empty list if no essays)
      'no_form'         — page loaded but no labels matched
      'unsupported'     — browse binary not available
      'unsupported_url' — URL isn't a known ATS host, no point trying browse
      'error_<short>'   — navigation/extraction failed

    `restart_after=True` issues a `browse stop` at the end of each call, which
    forces a fresh process for the next invocation. Adds ~1s overhead but
    eliminates the state-accumulation degradation observed when running 9+
    consecutive fetches.

    `render_sleep_s` replaces the prior `wait --networkidle` (whose timeout
    flag was a no-op in this browse build). Pure time.sleep is dumb but works.
    """
    # Filter upfront so we don't burn a browse call on a HN comment URL.
    if not is_supported_ats_url(url):
        return None, "unsupported_url"

    b = browse_bin()
    if not b:
        return None, "unsupported"

    def run(args: list[str], timeout: int) -> tuple[int, str, str]:
        try:
            r = subprocess.run(
                [b, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            return r.returncode, r.stdout or "", r.stderr or ""
        except subprocess.TimeoutExpired:
            return -1, "", "timeout"

    try:
        # 1. Navigate. URL path conventions differ per ATS:
        #    - Ashby: bare /<id> shows the job description; /<id>/application is the form.
        #    - Lever: URL already ends in /apply when it's a form link. Appending
        #      /application gives a 404 (observed on RenoFi 5/22).
        #    - Greenhouse: form is on the same /jobs/<id> page (no suffix).
        #    Heuristic: only append /application for Ashby URLs that don't already have it.
        is_ashby = "ashbyhq.com" in url
        needs_appl_suffix = is_ashby and not url.rstrip("/").endswith("/application")
        appl_url = url.rstrip("/") + "/application" if needs_appl_suffix else url

        rc, _, err = run(["goto", appl_url], timeout=timeout_s)
        if rc != 0:
            # Fallback to bare URL if we tried the /application variant
            if needs_appl_suffix:
                rc, _, err = run(["goto", url], timeout=timeout_s)
            if rc != 0:
                short = (err or "").splitlines()[-1][:80] if err else "nav_failed"
                return None, f"error_{short[:60]}"

        # 2. Let SPA hydrate. (wait --networkidle's timeout flag is ignored in
        #    this browse build, so it returns after 1s regardless. Use a fixed
        #    sleep instead — crude but reliable.)
        time.sleep(render_sleep_s)

        # 3. Extract.
        rc, stdout, err = run(["js", EXTRACTOR_JS], timeout=15)
        if rc != 0:
            short = (err or "").splitlines()[-1][:80] if err else "js_failed"
            return None, f"error_{short[:60]}"

        raw = (stdout or "").strip()
        lines = [l for l in raw.splitlines() if l.strip() and not l.startswith("[browse]")]
        if not lines:
            return None, "no_form"
        payload = lines[-1].strip()
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            try:
                data = json.loads(json.loads(payload))
            except Exception:
                return None, "error_parse"
        if not isinstance(data, list):
            return None, "error_not_list"
        if not data:
            return [], "no_form"
        return data, "success"
    finally:
        # Reset browser state for the next call. We swallow errors here since
        # the value of this call already lives in the return path above.
        if restart_after:
            try:
                run(["stop"], timeout=8)
            except Exception:
                pass
