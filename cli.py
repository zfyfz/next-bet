"""next-bet daily orchestrator.

Subcommands:
  discover    pull from all sources, dedupe into db
  score       LLM-score new opportunities against thesis
  digest      write today's markdown digest of top opps
  status      print db summary

Usage:
  python cli.py discover
  python cli.py score [--limit N]
  python cli.py digest
  python cli.py status
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import traceback
import urllib.request
import urllib.error
from datetime import datetime, date, timezone, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path

# Supabase marks table: mirrors browser dashboard mark state so CLI and web
# stay in sync across devices. Optional - set SUPABASE_URL + SUPABASE_KEY in
# env to enable. Publishable key is frontend-safe by Supabase design, but you
# should NOT use someone else's project URL: any writes you make would land
# in their data.
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_PUBLISHABLE_KEY", "")


def _supabase_enabled() -> bool:
    return bool(SUPABASE_URL and SUPABASE_KEY)


def supabase_upsert_mark(opp_id: int, status: str) -> bool:
    """Mirror a mark to supabase. Non-fatal on failure (CLI's local DB write
    is authoritative; supabase is for dashboard cross-device sync)."""
    if not _supabase_enabled():
        return False
    # Map db statuses to the constrained set the marks table accepts.
    sb_status = {"sent": "sent", "dropped": "dropped", "rejected": "rejected"}.get(status)
    if sb_status is None:
        return False  # 'scored' / 'queued' / 'replied' etc. don't belong on the marks board
    try:
        body = json.dumps({
            "opportunity_id": int(opp_id),
            "status": sb_status,
            "marked_at": datetime.now(timezone.utc).isoformat(),
            "marked_by": "cli",
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{SUPABASE_URL}/rest/v1/marks",
            data=body,
            headers={
                "apikey": SUPABASE_KEY,
                "Authorization": f"Bearer {SUPABASE_KEY}",
                "Content-Type": "application/json",
                "Prefer": "resolution=merge-duplicates,return=minimal",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
        return True
    except Exception as e:
        print(f"  ⚠ supabase mark upsert failed (local DB still updated): {e}", file=sys.stderr)
        return False


def supabase_delete_mark(opp_id: int) -> bool:
    """Used when reverting status back to 'scored' (un-mark)."""
    if not _supabase_enabled():
        return False
    try:
        req = urllib.request.Request(
            f"{SUPABASE_URL}/rest/v1/marks?opportunity_id=eq.{int(opp_id)}",
            headers={
                "apikey": SUPABASE_KEY,
                "Authorization": f"Bearer {SUPABASE_KEY}",
            },
            method="DELETE",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
        return True
    except Exception as e:
        print(f"  ⚠ supabase mark delete failed: {e}", file=sys.stderr)
        return False

# Windows cp1252 console crashes on emoji / non-Latin1 chars. Force UTF-8 with replace.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "next-bet.db"
DIGESTS_DIR = ROOT / "digests"
DOCS_DIR = ROOT / "docs"
TEMPLATES_DIR = ROOT / "templates"


def db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def ensure_schema():
    if not DB_PATH.exists():
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = db_conn()
    conn.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
    # Idempotent migrations for existing DBs
    cols = {r[1] for r in conn.execute("PRAGMA table_info(opportunities)").fetchall()}
    if "posted_at" not in cols:
        conn.execute("ALTER TABLE opportunities ADD COLUMN posted_at TEXT")
    # Intel block (added when contact_mode design replaced the binary 4-bucket plan)
    for col in (
        "company_momentum",
        "reachable_channels",
        "jd_specificity",
        "why_now_hook",
        "suggested_play",
        "visa_signal",
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE opportunities ADD COLUMN {col} TEXT")
    # A2 architecture: CC (Opus 4.7) writes deep analysis back to these columns.
    # nb's Haiku gives rough fit_score; CC's analysis is the calibrated take.
    for col, coltype in (
        ("cc_verdict", "TEXT"),           # 'jingxiu' | 'zhitou' | 'stretch' | 'skip' | 'visa_block'
        ("cc_realistic_fit", "REAL"),     # 0-10 CC-recalibrated fit (uses resume)
        ("cc_visa_check", "TEXT"),        # 'ok' | 'defense' | 'citizenship' | 'clearance' | 'sponsor_unclear'
        ("cc_seniority_match", "TEXT"),   # 'fit' | 'stretch' | 'reach' | 'big_reach'
        ("cc_analysis", "TEXT"),          # paragraph: why this verdict
        ("cc_next_action", "TEXT"),       # one concrete next step
        ("cc_analyzed_at", "TIMESTAMP"),
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE opportunities ADD COLUMN {col} {coltype}")
    # A3 architecture: tier classification + auto-generated outreach.
    # CC auto-analyzes new fit>=8 items, classifies into T1 (warm/network), T2 (cold/CC-drafted),
    # T3 (batch mass-apply), T4 (skip). T2/T3 include pre-written outreach drafts.
    for col, coltype in (
        ("cc_tier", "TEXT"),              # 'T1' (manual warm) | 'T2' (CC-drafted send-as-is) | 'T3' (batch) | 'T4' (skip)
        ("cc_network_signal", "TEXT"),    # 'School CS 2019 alum' | 'Mutual: X knows GP at fund Y' | null
        ("cc_outreach_draft", "TEXT"),    # full cover letter / DM text for T2/T3
        ("cc_action_summary", "TEXT"),    # one sentence: what the candidate should do next
        ("cc_apply_link", "TEXT"),        # direct application URL (may differ from source_url)
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE opportunities ADD COLUMN {col} {coltype}")
    # Application form question scraping + LLM pre-fill (5/22 feature).
    # Replaces the per-job Opus cover-letter pre-write (which user found useless
    # because Opus didn't know the actual portal questions). New flow: scrape
    # the portal's application form, then LLM-answer those specific questions
    # under strict anti-AI-tell rules.
    for col, coltype in (
        ("application_questions", "TEXT"),      # JSON: [{label, hint?, type, required, options?}]
        ("application_answers", "TEXT"),        # JSON: [{label, answer, kind}] — kind = 'essay'|'binary'|'select'
        ("application_fetched_at", "TIMESTAMP"),
        ("application_fetch_status", "TEXT"),   # 'success' | 'no_form' | 'unsupported_ats' | 'error_<reason>'
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE opportunities ADD COLUMN {col} {coltype}")
    conn.commit()
    conn.close()


# ---------- discover ----------

def cmd_discover(args):
    ensure_schema()
    from sources import hn_whos_hiring, hn_jobs, yc_companies, ats_aggregator, builtin, workday

    all_sources = {
        "hn_whos_hiring": hn_whos_hiring,
        "hn_jobs": hn_jobs,
        "yc_companies": yc_companies,
        "ats_aggregator": ats_aggregator,
        "builtin": builtin,
        "workday": workday,
    }
    # --source filter: limit to one source by name (e.g. for one-off backfills)
    if getattr(args, "source", None):
        if args.source not in all_sources:
            print(f"ERROR: unknown source '{args.source}'. Pick from {list(all_sources)}", file=sys.stderr)
            sys.exit(2)
        sources = [all_sources[args.source]]
    else:
        sources = list(all_sources.values())

    # --max-age-days: drop items posted more than N days ago (only score current openings).
    # Source-specific policy:
    #   ats/hn:    drop if posted_at missing OR older than cutoff (these reliably emit posted_at)
    #   builtin:   drop only if posted_at present AND older than cutoff (missing = current board)
    #   yc:        skip filter entirely (no role-level posted_at; rule-scored, free)
    max_age = getattr(args, "max_age_days", None)
    cutoff_ts = None
    if max_age and max_age > 0:
        cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=max_age)).timestamp()

    conn = db_conn()
    total_new = 0
    total_dropped_stale = 0
    for src in sources:
        name = src.NAME
        t0 = datetime.utcnow()
        err = None
        items = []
        new_count = 0
        dropped_stale = 0
        try:
            items = src.discover()
            for it in items:
                existing = conn.execute(
                    "SELECT id, role_description FROM opportunities WHERE source=? AND source_id=?",
                    (name, it["source_id"]),
                ).fetchone()
                if existing:
                    # Existing row with thin JD + incoming has real JD -> patch it.
                    # This lets re-discovery heal rows that earlier source bugs left
                    # without a usable description. Otherwise we skip (already-have-jd).
                    incoming_jd = it.get("raw_text") or ""
                    existing_jd = existing["role_description"] or ""
                    if len(existing_jd) < 300 and len(incoming_jd) >= 300:
                        conn.execute(
                            "UPDATE opportunities SET role_description = ? WHERE id = ?",
                            (incoming_jd[:8000], existing["id"]),
                        )
                    continue
                pa = it.get("posted_at")
                # Apply max-age filter (skip for yc — it has no role-level posted_at)
                if cutoff_ts is not None and name != "yc_companies":
                    if pa:
                        try:
                            if int(pa) < cutoff_ts:
                                dropped_stale += 1
                                continue
                        except (ValueError, TypeError):
                            pass
                    else:
                        # No posted_at: builtin = current job board (keep); ats/hn = skip
                        if name != "builtin":
                            dropped_stale += 1
                            continue
                # Convert posted_at (Unix ts) to ISO timestamp string for SQLite
                pa_iso = None
                if pa:
                    try:
                        pa_iso = datetime.fromtimestamp(int(pa), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                    except Exception:
                        pa_iso = None
                conn.execute(
                    """
                    INSERT INTO opportunities
                        (source, source_id, source_url, role_description, posted_at, status)
                    VALUES (?, ?, ?, ?, ?, 'discovered')
                    """,
                    (name, it["source_id"], it["source_url"], it.get("raw_text", "")[:8000], pa_iso),
                )
                new_count += 1
            conn.commit()
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            traceback.print_exc()
        duration = (datetime.utcnow() - t0).total_seconds()
        conn.execute(
            """
            INSERT INTO source_runs (source, items_discovered, items_new, duration_seconds, error)
            VALUES (?, ?, ?, ?, ?)
            """,
            (name, len(items), new_count, duration, err),
        )
        conn.commit()
        total_new += new_count
        total_dropped_stale += dropped_stale
        print(f"[{name}] discovered={len(items)} new={new_count} stale_dropped={dropped_stale} err={err or 'none'} ({duration:.1f}s)")
    conn.close()
    print(f"TOTAL new: {total_new}  (skipped {total_dropped_stale} as stale/no-date; max_age={max_age}d)")


# ---------- score ----------

def cmd_score(args):
    """Score discovered opportunities via `claude -p` subprocess (OAuth/Max sub auth).

    YC companies are rule-scored (free, no LLM). All other sources are LLM-scored
    in batches via Claude Haiku 4.5. No API key required — must run locally where
    `claude` CLI is logged in (cron/CI cannot run this).
    """
    import shutil
    ensure_schema()
    from pipeline import score as scoring
    from pipeline import rule_score

    if not shutil.which("claude"):
        print("ERROR: `claude` CLI not found on PATH. This command requires Claude Code logged in locally.", file=sys.stderr)
        sys.exit(1)
    if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
        print("ERROR: score must run locally (Max sub OAuth), not in CI. Aborting.", file=sys.stderr)
        sys.exit(1)

    conn = db_conn()
    where_id = ""
    params: list = []
    if getattr(args, "ids", None):
        placeholders = ",".join("?" for _ in args.ids)
        where_id = f" AND id IN ({placeholders})"
        params.extend(args.ids)
    # --la-rescore: pull existing LA items (any status) for re-scoring with the
    # LA-track prompt. Skips status='discovered' filter that's used for fresh runs.
    if getattr(args, "la_rescore", False):
        # Broad SQL prefilter for any Greater-LA / SoCal location keyword; refined
        # by Python LA_REGEX (covers LA + OC + Inland Empire + Ventura).
        # Order by existing fit_score DESC so a budget cap kills low-fit tail first.
        params.append(args.limit)
        rows = conn.execute(
            f"""SELECT * FROM opportunities
                WHERE fit_score IS NOT NULL{where_id}
                  AND role_location IS NOT NULL
                ORDER BY fit_score DESC, discovered_at DESC LIMIT ?""",
            params,
        ).fetchall()
        from pipeline import score as scoring
        before = len(rows)
        rows = [r for r in rows if scoring.is_la_location(r["role_location"])]
        # Skip items already rescored within the last 6 hours to avoid wasting budget
        # if user runs --la-rescore multiple times in one session.
        rows = [r for r in rows
                if not (r["scored_at"] and r["scored_at"] >= __import__("datetime").datetime.utcnow().replace(microsecond=0).isoformat(" ").replace("T", " ") and False)]
        # ^ disabled (always True). Simpler: filter by checking scored_at > 6h ago.
        from datetime import datetime, timedelta
        cutoff = (datetime.utcnow() - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
        before2 = len(rows)
        rows = [r for r in rows if not r["scored_at"] or r["scored_at"] < cutoff]
        print(f"--la-rescore: {before} candidates -> {before2} Greater-LA -> {len(rows)} not-yet-rescored-this-session")
    else:
        # Posted-at freshness filter: only score items posted within the last
        # `args.posted_days` days, OR posted_at IS NULL (data missing isn't a
        # signal that the job is bad — many ATS sources don't expose post date).
        # Prevents Haiku quota waste on 1-4 month-old listings that keep getting
        # re-discovered every cron because the role is still open.
        posted_days = getattr(args, "posted_days", 30)
        params.append(args.limit)
        rows = conn.execute(
            f"""SELECT * FROM opportunities
                WHERE status='discovered'{where_id}
                  AND (posted_at IS NULL OR date(posted_at) >= date('now', '-{int(posted_days)} day'))
                ORDER BY discovered_at DESC LIMIT ?""",
            params,
        ).fetchall()

    # Hard guard: every posting MUST carry a real JD to be scorable.
    # Haiku's scoring rule requires fit_reasoning to reference specific JD phrases;
    # postings with empty/thin role_description make Haiku refuse the batch entirely,
    # which wipes 10+ rows of scoring work for one bad input. yc_companies is rule-
    # scored (no LLM, no JD requirement) so it bypasses this gate.
    before_jd = len(rows)
    MIN_JD_LEN_FOR_SCORE = 300
    rows = [r for r in rows
            if r["source"] == "yc_companies"
            or (r["role_description"] and len(r["role_description"]) >= MIN_JD_LEN_FOR_SCORE)]
    if len(rows) < before_jd:
        print(f"pre-filter jd-required: {before_jd} -> {len(rows)} rows ({before_jd - len(rows)} skipped — missing/thin JD)")

    # Pre-filter: op-track non-bigco (cost-saving — drops 80%+ of ats noise).
    # ONLY applies to ats_aggregator items; HN / YC / BuiltIn pass through unchanged.
    if getattr(args, "pre_filter", None) == "op-track-non-bigco":
        import re
        BIG_COS = {'waymo','samsara','gitlab','roku','toast','zscaler','surveymonkey','smartsheet',
                   'veeamsoftware','purestorage','coreweave','klaviyo','thumbtack','grafanalabs',
                   'natera','upstart','pointclickcare','sigmacomputing','jobgether','airwallex',
                   'remotecom','gen-digital','fanaticscollectibles','hirehangar','securityscorecard'}
        OP_KW = re.compile(r'(founding|chief of staff|head of|forward deployed|fde|business operations|biz ops|growth lead|gtm lead|analyst|associate|coordinator|specialist)', re.I)
        before = len(rows)
        filtered = []
        for r in rows:
            if r["source"] != "ats_aggregator":
                filtered.append(r)
                continue
            rd = r["role_description"] or ""
            m_c = re.search(r'Company:\s*(.+)', rd)
            m_r = re.search(r'Role:\s*(.+)', rd)
            co = (m_c.group(1).strip() if m_c else '').lower()
            role = m_r.group(1).strip() if m_r else ''
            if co in BIG_COS:
                continue
            if not OP_KW.search(role):
                continue
            filtered.append(r)
        rows = filtered
        print(f"pre-filter op-track-non-bigco: {before} -> {len(rows)} rows ({before - len(rows)} skipped)")

    print(f"scoring {len(rows)} opportunities (batch_size={args.batch_size} parallel={args.parallel} budget=${args.max_cost_usd or 'inf'})")

    # Split: rule-scored (free) vs LLM-scored
    rule_rows = [r for r in rows if r["source"] == "yc_companies"]
    llm_rows = [r for r in rows if r["source"] != "yc_companies"]

    def write_result(r, result: dict, status_override: str | None = None):
        new_status = status_override or ("rejected" if result.get("auto_reject") else "scored")
        rc = result.get("reachable_channels")
        rc_json = json.dumps(rc, ensure_ascii=False) if isinstance(rc, list) and rc else None
        conn.execute(
            """
            UPDATE opportunities SET
                fit_score = ?, fit_reasoning = ?,
                company_name = ?, company_stage = ?, company_size = ?, company_sector = ?,
                role_title = ?, role_track = ?, role_location = ?,
                founder_name = ?, contact_email = ?,
                company_momentum = ?, reachable_channels = ?, jd_specificity = ?,
                why_now_hook = ?, suggested_play = ?, visa_signal = ?,
                status = ?, scored_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                result.get("fit_score"), result.get("fit_reasoning"),
                result.get("company_name"), result.get("company_stage"),
                result.get("company_size"), result.get("company_sector"),
                result.get("role_title"), result.get("role_track"),
                result.get("role_location"),
                result.get("founder_name"), result.get("contact_email"),
                result.get("company_momentum"), rc_json, result.get("jd_specificity"),
                result.get("why_now_hook"), result.get("suggested_play"),
                result.get("visa_signal"),
                new_status, r["id"],
            ),
        )

    ok = 0
    err = 0

    # Rule score (free)
    for r in rule_rows:
        try:
            result = rule_score.score_yc_company(r["role_description"] or "")
            write_result(r, result)
            conn.commit()
            ok += 1
            print(f"  [{r['id']:>4}] rule score={result.get('fit_score')} {result.get('company_name') or '?'}")
        except Exception as e:
            err += 1
            print(f"  [{r['id']:>4}] ERROR: {type(e).__name__}: {e}", file=sys.stderr)

    # LLM score (claude -p subprocess, batched). LA-located rows get the
    # LA-track supplemented system prompt; everyone else gets the base prompt.
    # Splitting the batches keeps the two prompt caches separate at the
    # `claude -p` subprocess level (different sha256 → different sysprompt file).
    if llm_rows:
        thesis, filters = scoring.load_thesis_and_filters()
        la_supplement = scoring.load_la_supplement()
        base_system = scoring.build_system_text(thesis, filters)
        la_system = scoring.build_la_system_text(thesis, filters, la_supplement)
        la_rows = [r for r in llm_rows if scoring.is_la_location(r["role_location"])]
        non_la_rows = [r for r in llm_rows if not scoring.is_la_location(r["role_location"])]
        if la_supplement:
            print(f"  region split: {len(non_la_rows)} pan-CA (base prompt) + {len(la_rows)} LA (supplemented prompt)")
        else:
            print(f"  WARN: no LA supplement found at config/thesis-la-supplement.md — all rows use base prompt")
            non_la_rows = llm_rows
            la_rows = []

        row_by_id = {r["id"]: r for r in llm_rows}
        track_total_cost = 0.0
        track_total_errors = 0
        track_all_results: list = []

        def make_handler(track_label: str, total_rows: int):
            def on_batch_done(idx: int, results: list, cost: float, cumulative: float):
                for res in results:
                    rid = res.get("id")
                    if rid is None or rid not in row_by_id:
                        continue
                    try:
                        write_result(row_by_id[rid], res)
                        print(f"  [{rid:>4}] [{track_label}] score={res.get('fit_score')} {res.get('company_name') or '?'} — {res.get('role_title') or '?'}")
                    except Exception as e:
                        print(f"  [{rid:>4}] DB ERROR: {e}", file=sys.stderr)
                conn.commit()
                n_batches_total = (total_rows + args.batch_size - 1) // args.batch_size
                print(f"  -- [{track_label}] batch {idx + 1}/{n_batches_total} done | cost ${cost:.4f} | total ${cumulative:.4f}")
            return on_batch_done

        # Run non-LA first (typically the bulk), then LA. Sequential to keep
        # the budget cap honest across both tracks.
        for track_label, batch_rows, system_text in [
            ("pan-CA", non_la_rows, base_system),
            ("LA", la_rows, la_system),
        ]:
            if not batch_rows:
                continue
            postings = [{"id": r["id"], "role_description": r["role_description"]} for r in batch_rows]
            remaining_budget = None
            if args.max_cost_usd is not None:
                remaining_budget = max(0.0, args.max_cost_usd - track_total_cost)
                if remaining_budget == 0.0:
                    print(f"  [{track_label}] budget exhausted before start — skipping")
                    continue
            results, cost, batch_errors = scoring.score_in_batches(
                postings, system_text,
                batch_size=args.batch_size,
                parallel=args.parallel,
                max_cost_usd=remaining_budget,
                on_batch_done=make_handler(track_label, len(batch_rows)),
            )
            track_all_results.extend(results)
            track_total_cost += cost
            track_total_errors += batch_errors

        scored_ids = {res.get("id") for res in track_all_results}
        unscored = [r for r in llm_rows if r["id"] not in scored_ids]
        ok += len(track_all_results)
        err += track_total_errors
        print(f"  LLM batches: {len(track_all_results)} scored / {len(unscored)} unscored / {track_total_errors} batch errors")
        print(f"  Total Max-sub cost: ${track_total_cost:.4f}")

    conn.close()
    print(f"scored: {ok}  errors: {err}")


# ---------- digest ----------

def cmd_digest(args):
    ensure_schema()
    DIGESTS_DIR.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()

    conn = db_conn()
    # Anything scored today >= threshold, ordered by score desc
    threshold = args.threshold
    rows = conn.execute(
        """
        SELECT * FROM opportunities
        WHERE status='scored' AND fit_score >= ?
        ORDER BY fit_score DESC, scored_at DESC
        """,
        (threshold,),
    ).fetchall()

    total_in_db = conn.execute("SELECT COUNT(*) FROM opportunities").fetchone()[0]
    by_status = dict(conn.execute(
        "SELECT status, COUNT(*) FROM opportunities GROUP BY status"
    ).fetchall())
    conn.close()

    out: list[str] = []
    out.append(f"# Daily digest — {today}\n")
    out.append(f"**Surfaced (≥{threshold}):** {len(rows)}  ")
    out.append(f"**DB totals:** {total_in_db}  ")
    out.append(f"**By status:** " + ", ".join(f"{k}={v}" for k, v in by_status.items()))
    out.append("")
    out.append("---\n")

    if not rows:
        out.append("_No opportunities surfaced today._")
    else:
        for r in rows:
            score = r["fit_score"]
            company = r["company_name"] or "?"
            title = r["role_title"] or "?"
            out.append(f"## [{score}] {company} — {title}\n")
            meta = []
            if r["role_track"]:
                meta.append(f"**Track:** {r['role_track']}")
            if r["company_stage"]:
                meta.append(f"**Stage:** {r['company_stage']}")
            if r["company_size"]:
                meta.append(f"**Size:** {r['company_size']}")
            if r["role_location"]:
                meta.append(f"**Location:** {r['role_location']}")
            if r["company_sector"]:
                meta.append(f"**Sector:** {r['company_sector']}")
            out.append(" | ".join(meta))
            out.append("")
            if r["fit_reasoning"]:
                out.append(f"**Why:** {r['fit_reasoning']}")
                out.append("")
            out.append(f"**Source:** [{r['source']}]({r['source_url']})  ")
            out.append(f"**DB id:** `{r['id']}`")
            out.append("\n---\n")

    digest_path = DIGESTS_DIR / f"{today}.md"
    digest_path.write_text("\n".join(out), encoding="utf-8")
    print(f"digest -> {digest_path}")
    print(f"surfaced: {len(rows)}  threshold>={threshold}")

    # Mark surfaced items as 'digested' so they don't re-appear tomorrow.
    if rows:
        ids = [r["id"] for r in rows]
        conn = db_conn()
        conn.executemany(
            "UPDATE opportunities SET status='digested' WHERE id=?",
            [(i,) for i in ids],
        )
        conn.commit()
        conn.close()
        print(f"marked {len(ids)} items as digested")


# ---------- html ----------

def _freshness_bonus(posted_at_iso: str | None) -> float:
    """Bonus to fit_score based on how recent the role was posted.
    Newer = better (less competition, more likely still open).
    Returns adjustment in range -1.0 to +0.5."""
    if not posted_at_iso:
        return 0.0
    try:
        # Stored as 'YYYY-MM-DD HH:MM:SS' in UTC
        dt = datetime.strptime(posted_at_iso, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        age_days = (datetime.now(timezone.utc) - dt).days
    except Exception:
        return 0.0
    if age_days < 0:
        return 0.0
    if age_days <= 3:
        return 0.5
    if age_days <= 7:
        return 0.3
    if age_days <= 30:
        return 0.0
    if age_days <= 90:
        return -0.4
    return -1.0


def cmd_html(args):
    ensure_schema()
    DOCS_DIR.mkdir(parents=True, exist_ok=True)

    conn = db_conn()
    # Per-source thresholds:
    #   yc_companies: only "特别符合" — ≥ 7.0 (rule cap is 7.5; this surfaces ~30%)
    #   others: user-controlled min_score (default 5)
    yc_threshold = 7.0
    # ATS listings >120 days old are almost certainly stale (filled-and-forgotten).
    # Hard-exclude at SQL level — they never reach the dashboard regardless of UI filter.
    rows = conn.execute(
        """
        SELECT id, source, source_url, company_name, company_stage, company_size,
               company_sector, role_title, role_track, role_location, fit_score,
               fit_reasoning, status, scored_at, discovered_at, posted_at, sent_at,
               founder_name, contact_email, company_momentum, reachable_channels,
               jd_specificity, why_now_hook, suggested_play, visa_signal,
               cc_verdict, cc_realistic_fit, cc_visa_check, cc_seniority_match,
               cc_analysis, cc_next_action, cc_analyzed_at,
               cc_tier, cc_network_signal, cc_outreach_draft, cc_action_summary, cc_apply_link,
               application_questions, application_answers,
               application_fetched_at, application_fetch_status
        FROM opportunities
        WHERE fit_score IS NOT NULL
          AND (
            (source = 'yc_companies' AND fit_score >= ?)
            OR (source != 'yc_companies' AND fit_score >= ?)
          )
          AND NOT (
            source LIKE 'ats_%'
            AND posted_at IS NOT NULL
            AND julianday('now') - julianday(posted_at) > 120
          )
        ORDER BY fit_score DESC, scored_at DESC
        """,
        (yc_threshold, args.min_score),
    ).fetchall()

    data = []
    for r in rows:
        row = dict(r)
        bonus = _freshness_bonus(row.get("posted_at"))
        row["freshness_bonus"] = bonus
        raw = row.get("fit_score") or 0
        row["display_score"] = max(0.0, min(10.0, round(raw + bonus, 1)))
        # Deserialize reachable_channels JSON → list (or empty list)
        rc = row.get("reachable_channels")
        if rc:
            try:
                row["reachable_channels"] = json.loads(rc)
            except (json.JSONDecodeError, TypeError):
                row["reachable_channels"] = []
        else:
            row["reachable_channels"] = []
        data.append(row)
    total = conn.execute(
        "SELECT COUNT(*) FROM opportunities WHERE fit_score IS NOT NULL"
    ).fetchone()[0]
    surfaced = len(data)
    ca_passed = conn.execute(
        "SELECT COUNT(*) FROM opportunities WHERE status IN ('scored','digested','queued','drafted','sent','replied')"
    ).fetchone()[0]
    sources = [r[0] for r in conn.execute(
        "SELECT DISTINCT source FROM opportunities ORDER BY source"
    ).fetchall()]
    conn.close()

    meta = {
        "generated_at": datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d %H:%M %Z"),
        "total": total,
        "surfaced": surfaced,
        "ca_passed": ca_passed,
        "sources": sources,
    }

    template = (TEMPLATES_DIR / "index.html").read_text(encoding="utf-8")
    html = template.replace("__DATA__", json.dumps(data, default=str, ensure_ascii=False))
    # Substitute Supabase config from env (empty -> dashboard runs in localStorage-only mode).
    html = html.replace("__SUPABASE_URL__", SUPABASE_URL or "")
    html = html.replace("__SUPABASE_KEY__", SUPABASE_KEY or "")
    html = html.replace("__META__", json.dumps(meta, ensure_ascii=False))

    # Write to both repo root (for Vercel default serving) and docs/ (archive).
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    root_path = ROOT / "index.html"
    docs_path = DOCS_DIR / "index.html"
    root_path.write_text(html, encoding="utf-8")
    docs_path.write_text(html, encoding="utf-8")
    print(f"html -> {root_path} + {docs_path} ({surfaced}/{total} rows surfaced)")


# ---------- mark ----------

def cmd_mark(args):
    """Manually transition an opportunity status: e.g. `cli.py mark 123 sent`."""
    ensure_schema()
    valid = {"scored", "digested", "queued", "drafted", "sent", "replied", "rejected", "dropped"}
    if args.status not in valid:
        print(f"invalid status; choose from {sorted(valid)}", file=sys.stderr)
        sys.exit(2)
    conn = db_conn()
    # Also stamp sent_at when transitioning to 'sent' so the dashboard can show
    # "投了 N days ago" without needing an extra column.
    if args.status == "sent":
        n = conn.execute(
            "UPDATE opportunities SET status=?, sent_at=COALESCE(sent_at, CURRENT_TIMESTAMP) WHERE id=?",
            (args.status, args.id),
        ).rowcount
    else:
        n = conn.execute(
            "UPDATE opportunities SET status=? WHERE id=?",
            (args.status, args.id),
        ).rowcount
    conn.commit()
    row = conn.execute(
        "SELECT company_name, role_title, status, sent_at FROM opportunities WHERE id=?",
        (args.id,),
    ).fetchone()
    conn.close()
    if row:
        print(f"updated {n} row(s) | [{args.id}] {row['company_name']} - {row['role_title']} -> {row['status']}{' @ ' + row['sent_at'] if row['sent_at'] else ''}")
    else:
        print(f"updated {n} row(s) (id {args.id} not found)")

    # Mirror to supabase so the web dashboard reflects this change immediately
    # without waiting for the nightly cron to push a new db snapshot.
    if args.status in ("sent", "dropped", "rejected"):
        if supabase_upsert_mark(args.id, args.status):
            print(f"  ☁ synced to supabase marks (cross-device)")
    elif args.status == "scored":
        # Reverting a mark — remove from supabase too.
        if supabase_delete_mark(args.id):
            print(f"  ☁ cleared from supabase marks")


# ---------- fetch-questions ----------

def cmd_fetch_questions(args):
    """Scrape application form questions from each posting's portal.

    Drives the gstack browse subprocess. Stores raw question list as JSON
    in opportunities.application_questions. Fetch failures are recorded in
    application_fetch_status (success / no_form / unsupported / error_*).
    """
    ensure_schema()
    import shutil
    if not shutil.which("claude"):
        # We don't need claude for fetching, but warn that browse must exist.
        pass
    from pipeline import application_questions as aq

    if not aq.browse_bin():
        print("ERROR: gstack browse binary not found. Cannot scrape forms.", file=sys.stderr)
        sys.exit(1)

    conn = db_conn()
    where_id = ""
    params: list = []
    if args.ids:
        placeholders = ",".join("?" for _ in args.ids)
        where_id = f" AND o.id IN ({placeholders})"
        params.extend(args.ids)

    # Default selection: high-priority items the user might actually apply to.
    # T1 + T2 + T3 with cc_apply_link OR source_url that looks like an ATS portal,
    # not already fetched, not marked dropped, not skip/visa_block.
    bucket_filter = ""
    if args.bucket == "jingxiu":
        bucket_filter = " AND (o.cc_tier='T1' OR (o.cc_tier='T2' AND o.cc_verdict='jingxiu'))"
    elif args.bucket == "zhitou":
        bucket_filter = " AND o.cc_tier='T2' AND o.cc_verdict IN ('zhitou','stretch')"
    elif args.bucket == "batch":
        bucket_filter = " AND o.cc_tier='T3'"
    else:
        # Default: all active tiers (T1+T2+T3). T3 is the highest-value tier
        # to draft for: batch-tier roles aren't worth writing manually, just
        # copy-paste the LLM draft. T1 warm-intro applications are typically
        # written by hand for quality, so drafts there are optional.
        bucket_filter = " AND o.cc_tier IN ('T1','T2','T3') AND o.cc_verdict NOT IN ('skip','visa_block')"

    # Selection: never-fetched items first, then errored items >1 day old
    # for retry. unsupported_url never retries (the URL is the URL). no_form
    # also doesn't retry (the form simply isn't there).
    rows = conn.execute(
        f"""SELECT o.id, o.company_name, o.role_title, o.cc_apply_link, o.source_url, o.cc_tier
            FROM opportunities o
            WHERE (
                o.application_fetched_at IS NULL
                OR (
                    o.application_fetch_status LIKE 'error_%'
                    AND o.application_fetched_at < datetime('now', '-1 day')
                )
            ){where_id}{bucket_filter}
              AND (o.cc_apply_link IS NOT NULL OR o.source_url IS NOT NULL)
            ORDER BY o.cc_tier ASC, o.cc_realistic_fit DESC
            LIMIT ?""",
        params + [args.limit],
    ).fetchall()

    print(f"fetch-questions: {len(rows)} postings to scrape (bucket={args.bucket}, limit={args.limit})")
    ok = 0
    no_form = 0
    err = 0
    for i, r in enumerate(rows, 1):
        url = r["cc_apply_link"] or r["source_url"]
        if not url:
            continue
        print(f"  [{i}/{len(rows)}] {r['id']} {r['company_name']} {r['role_title'] or '?'} <- {url[:80]}")
        questions, status = aq.fetch_questions_for_url(url, timeout_s=args.timeout)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        if status == "success":
            ok += 1
            n_essays = sum(1 for q in (questions or []) if q.get("type") == "essay")
            print(f"     ok: {len(questions)} questions ({n_essays} essay)")
            conn.execute(
                "UPDATE opportunities SET application_questions=?, application_fetched_at=?, application_fetch_status=? WHERE id=?",
                (json.dumps(questions, ensure_ascii=False), now, status, r["id"]),
            )
        elif status == "no_form":
            no_form += 1
            print(f"     no_form")
            conn.execute(
                "UPDATE opportunities SET application_fetched_at=?, application_fetch_status=? WHERE id=?",
                (now, status, r["id"]),
            )
        elif status == "unsupported_url":
            # Distinct from error — the URL just isn't an ATS we can scrape.
            # No point ever retrying these.
            no_form += 1
            print(f"     unsupported_url ({(r['cc_apply_link'] or r['source_url'])[:60]})")
            conn.execute(
                "UPDATE opportunities SET application_fetched_at=?, application_fetch_status=? WHERE id=?",
                (now, status, r["id"]),
            )
        else:
            err += 1
            print(f"     {status}")
            conn.execute(
                "UPDATE opportunities SET application_fetched_at=?, application_fetch_status=? WHERE id=?",
                (now, status, r["id"]),
            )
        conn.commit()

    print(f"\nfetch-questions done: {ok} ok / {no_form} no_form-or-unsupported / {err} errors")


# ---------- answer-questions ----------

def cmd_answer_questions(args):
    """LLM-draft answers to scraped application questions under strict
    anti-AI-tell voice rules. Writes back to opportunities.application_answers."""
    ensure_schema()
    import shutil
    if not shutil.which("claude"):
        print("ERROR: claude CLI not found. answer-questions needs Max-sub OAuth.", file=sys.stderr)
        sys.exit(1)
    if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
        print("ERROR: answer-questions must run locally (Max sub OAuth), not in CI.", file=sys.stderr)
        sys.exit(1)
    from pipeline import application_answers as aa

    conn = db_conn()
    where_id = ""
    params: list = []
    if args.ids:
        placeholders = ",".join("?" for _ in args.ids)
        where_id = f" AND o.id IN ({placeholders})"
        params.extend(args.ids)

    rows = conn.execute(
        f"""SELECT o.* FROM opportunities o
            WHERE o.application_questions IS NOT NULL
              AND o.application_answers IS NULL
              AND o.application_fetch_status='success'{where_id}
            ORDER BY o.cc_tier ASC, o.cc_realistic_fit DESC
            LIMIT ?""",
        params + [args.limit],
    ).fetchall()

    print(f"answer-questions: {len(rows)} postings to draft (limit={args.limit})")
    system_text = aa.load_system_text()
    total_cost = 0.0
    ok = 0
    err = 0
    flagged_total = 0
    for i, r in enumerate(rows, 1):
        if args.max_cost_usd is not None and total_cost >= args.max_cost_usd:
            print(f"  budget cap ${args.max_cost_usd:.2f} reached at item {i}/{len(rows)} — stopping")
            break
        try:
            questions = json.loads(r["application_questions"])
        except Exception:
            err += 1
            continue
        # Skip postings with no essay-type questions — Yes/No only forms don't need LLM drafting.
        if not any(q.get("type") in ("essay", "short") for q in questions):
            print(f"  [{i}/{len(rows)}] {r['id']} {r['company_name']} — skip (no essay/short questions)")
            ok += 1
            conn.execute(
                "UPDATE opportunities SET application_answers=? WHERE id=?",
                (json.dumps([], ensure_ascii=False), r["id"]),
            )
            conn.commit()
            continue

        try:
            answers, cost, flagged = aa.answer_one(dict(r), questions, system_text, timeout=args.timeout)
            total_cost += cost
            if flagged:
                flagged_total += len(flagged)
                print(f"  [{i}/{len(rows)}] {r['id']} {r['company_name']} | ${cost:.4f} | ⚠ {len(flagged)} AI-tell flags: {flagged}")
            else:
                print(f"  [{i}/{len(rows)}] {r['id']} {r['company_name']} | ${cost:.4f} | clean")
            conn.execute(
                "UPDATE opportunities SET application_answers=? WHERE id=?",
                (json.dumps(answers, ensure_ascii=False), r["id"]),
            )
            conn.commit()
            ok += 1
        except Exception as e:
            err += 1
            print(f"  [{i}/{len(rows)}] {r['id']} ERROR: {type(e).__name__}: {str(e)[:200]}")

    print(f"\nanswer-questions done: {ok} ok / {err} errors / {flagged_total} answers flagged | total cost ${total_cost:.4f}")


# ---------- backfill-posted-at ----------

def cmd_backfill_posted_at(args):
    """Re-fetch all ATS endpoints once and UPDATE posted_at on existing rows
    by matching source_id. No LLM scoring, no new items inserted."""
    ensure_schema()
    from sources import ats_aggregator

    print("Re-fetching all ATS sources...")
    items = ats_aggregator.discover()
    by_id = {}
    for it in items:
        if it.get("posted_at"):
            try:
                ts = int(it["posted_at"])
                iso = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                by_id[it["source_id"]] = iso
            except Exception:
                pass
    print(f"Got posted_at for {len(by_id)} ATS items currently live")

    conn = db_conn()
    rows = conn.execute(
        "SELECT id, source_id FROM opportunities WHERE source LIKE 'ats_%' AND posted_at IS NULL"
    ).fetchall()
    print(f"DB has {len(rows)} ATS rows missing posted_at")

    updated = 0
    for r in rows:
        if r["source_id"] in by_id:
            conn.execute(
                "UPDATE opportunities SET posted_at = ? WHERE id = ?",
                (by_id[r["source_id"]], r["id"]),
            )
            updated += 1
    conn.commit()
    conn.close()
    print(f"Updated {updated} rows with posted_at")
    print(f"Remaining {len(rows) - updated} rows: role no longer live in ATS (closed / removed)")


# ---------- cc-analyze (A2 architecture: CC writes deep analysis to DB) ----------

VALID_VERDICTS = {"jingxiu", "zhitou", "stretch", "skip", "visa_block"}
VALID_VISA = {"ok", "defense", "citizenship", "clearance", "sponsor_unclear"}
VALID_SENIORITY = {"fit", "stretch", "reach", "big_reach"}


def cmd_cc_analyze(args):
    """Write CC's deep analysis to the cc_* columns of a specific opportunity.
    Invoked by CC (Claude Code, Opus 4.7) after reading the JD + user resume.
    Does NOT call any LLM API — pure DB write. Free."""
    ensure_schema()
    if args.verdict not in VALID_VERDICTS:
        print(f"ERROR: --verdict must be one of {sorted(VALID_VERDICTS)}", file=sys.stderr)
        sys.exit(2)
    if args.visa and args.visa not in VALID_VISA:
        print(f"ERROR: --visa must be one of {sorted(VALID_VISA)}", file=sys.stderr)
        sys.exit(2)
    if args.seniority and args.seniority not in VALID_SENIORITY:
        print(f"ERROR: --seniority must be one of {sorted(VALID_SENIORITY)}", file=sys.stderr)
        sys.exit(2)
    if args.fit is not None and not (0 <= args.fit <= 10):
        print("ERROR: --fit must be between 0 and 10", file=sys.stderr)
        sys.exit(2)

    conn = db_conn()
    existing = conn.execute("SELECT id, company_name, role_title FROM opportunities WHERE id=?", (args.id,)).fetchone()
    if not existing:
        print(f"ERROR: opportunity id={args.id} not found", file=sys.stderr)
        sys.exit(2)

    conn.execute(
        """
        UPDATE opportunities SET
            cc_verdict = ?,
            cc_realistic_fit = ?,
            cc_visa_check = ?,
            cc_seniority_match = ?,
            cc_analysis = ?,
            cc_next_action = ?,
            cc_analyzed_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (
            args.verdict,
            args.fit,
            args.visa,
            args.seniority,
            args.analysis,
            args.next_action,
            args.id,
        ),
    )
    conn.commit()
    conn.close()
    print(f"[cc-analyze] id={args.id} verdict={args.verdict} fit={args.fit} ({existing['company_name']} — {existing['role_title']})")


# ---------- cc-analyze-auto (A3: Opus subprocess + WebSearch, $0 cash) ----------

VALID_TIERS = {"T1", "T2", "T3", "T4"}


def cmd_cc_analyze_auto(args):
    """Auto-CC analysis via `claude -p --model opus` subprocess. Each item gets
    deep analysis + tier classification (T1/T2/T3/T4) + outreach draft if applicable.
    Local-only (Max sub OAuth)."""
    import shutil
    ensure_schema()
    from pipeline import cc_analyze

    if not shutil.which("claude"):
        print("ERROR: `claude` CLI not found. cc-analyze-auto requires Claude Code logged in locally.", file=sys.stderr)
        sys.exit(1)
    if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
        print("ERROR: cc-analyze-auto must run locally (Max sub OAuth), not in CI.", file=sys.stderr)
        sys.exit(1)

    conn = db_conn()
    if args.ids:
        placeholders = ",".join("?" for _ in args.ids)
        rows = conn.execute(
            f"SELECT * FROM opportunities WHERE id IN ({placeholders})",
            args.ids,
        ).fetchall()
    else:
        # When a location filter is set, fetch a wider pool then Python-filter
        # via the appropriate regex (SQLite has no regex). fit_score floor still
        # applies in SQL.
        location_filter = (
            "la" if getattr(args, "la_only", False)
            else "sf" if getattr(args, "sf_only", False)
            else "remote" if getattr(args, "remote_only", False)
            else None
        )
        # SQL LIMIT bug fix (5/22): when a location filter is set, we can't
        # predict how the target region is distributed across the fit-sorted
        # pool. `args.limit * 5` assumed regions are ~1/5 of the pool, but
        # in practice LA was 13/300 on 5/21 — the other 32 LA fit>=7 items
        # got truncated below SQL LIMIT and never reached the Python filter.
        # Fix: when location filter is on, pull ALL unanalyzed fit>=N items
        # (-1 = no SQL limit), Python-filter, then truncate to args.limit.
        sql_limit = -1 if location_filter else args.limit
        rows = conn.execute(
            """SELECT * FROM opportunities
            WHERE fit_score >= ?
              AND (cc_verdict IS NULL OR cc_verdict = '')
              AND status IN ('scored', 'rejected')
            ORDER BY fit_score DESC
            LIMIT ?""",
            (args.min_fit, sql_limit),
        ).fetchall()
        if location_filter:
            from pipeline import score as scoring
            check = {
                "la": scoring.is_la_location,
                "sf": scoring.is_sf_location,
                "remote": scoring.is_remote_location,
            }[location_filter]
            before = len(rows)
            filtered = [r for r in rows if check(r["role_location"])]
            rows = filtered if args.limit <= 0 else filtered[:args.limit]
            print(f"  --{location_filter}-only: {before} candidates -> {len(rows)} {location_filter}-located")
    print(f"cc-analyze-auto: {len(rows)} candidates (min_fit={args.min_fit} budget=${args.max_cost_usd or 'inf'})")

    if not rows:
        print("nothing to do")
        return

    system_text = cc_analyze.load_system_text()
    total_cost = 0.0
    ok = 0
    err = 0
    for i, r in enumerate(rows, 1):
        if args.max_cost_usd is not None and total_cost >= args.max_cost_usd:
            print(f"  budget cap ${args.max_cost_usd:.2f} reached at item {i}/{len(rows)} — stopping")
            break
        posting = {
            "id": r["id"],
            "source_url": r["source_url"],
            "posted_at": r["posted_at"],
            "fit_score": r["fit_score"],
            "fit_reasoning": r["fit_reasoning"],
            "role_description": r["role_description"],
            "role_title": r["role_title"],
            "company_name": r["company_name"],
        }
        # For fit < 8 use disabled web (T3 batch — save tokens)
        enable_web = (r["fit_score"] or 0) >= 8
        try:
            result, cost = cc_analyze.cc_analyze_one(posting, system_text, enable_web=enable_web)
            total_cost += cost
            tier = result.get("cc_tier")
            if tier not in VALID_TIERS:
                print(f"  [{r['id']:>4}] WARN: invalid cc_tier='{tier}', defaulting to T2")
                tier = "T2"
            conn.execute(
                """UPDATE opportunities SET
                    cc_verdict = ?, cc_realistic_fit = ?, cc_visa_check = ?,
                    cc_seniority_match = ?, cc_analysis = ?, cc_next_action = ?,
                    cc_tier = ?, cc_network_signal = ?, cc_outreach_draft = ?,
                    cc_action_summary = ?, cc_apply_link = ?,
                    cc_analyzed_at = CURRENT_TIMESTAMP
                WHERE id = ?""",
                (
                    result.get("cc_verdict"), result.get("cc_realistic_fit"),
                    result.get("cc_visa_check"), result.get("cc_seniority_match"),
                    result.get("cc_analysis"), result.get("cc_next_action"),
                    tier, result.get("cc_network_signal"),
                    result.get("cc_outreach_draft"), result.get("cc_action_summary"),
                    result.get("cc_apply_link"), r["id"],
                ),
            )
            conn.commit()
            ok += 1
            sig = (result.get("cc_network_signal") or "")[:40]
            print(f"  [{r['id']:>4}] {tier} fit={result.get('cc_realistic_fit')} verdict={result.get('cc_verdict')} | {r['company_name']} — {(r['role_title'] or '')[:40]}")
            if sig:
                print(f"         🎯 {sig}")
            print(f"         ${cost:.4f} | total ${total_cost:.4f}")
        except Exception as e:
            err += 1
            print(f"  [{r['id']:>4}] ERROR: {type(e).__name__}: {str(e)[:200]}", file=sys.stderr)
    conn.close()
    print(f"cc-analyze-auto: {ok} ok, {err} errors, total ${total_cost:.4f}")


# ---------- backfill-intel ----------

def cmd_backfill_intel(args):
    """Re-score existing high-fit rows so they get the outreach intel block
    populated. Targets rows where why_now_hook IS NULL (i.e. scored before
    the intel fields existed). Same LLM cost as a fresh score — ~$0.004 each.
    Run on top-end only (--min-score 7 default) to bound cost."""
    ensure_schema()
    from anthropic import Anthropic
    from pipeline import score as scoring

    conn = db_conn()
    rows = conn.execute(
        """
        SELECT * FROM opportunities
        WHERE fit_score >= ?
          AND source != 'yc_companies'
          AND why_now_hook IS NULL
          AND role_description IS NOT NULL
        ORDER BY fit_score DESC
        LIMIT ?
        """,
        (args.min_score, args.limit),
    ).fetchall()
    print(f"backfilling intel for {len(rows)} rows (fit >= {args.min_score})")
    est_cost = len(rows) * 0.004
    print(f"estimated cost: ~${est_cost:.2f}")

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print("ERROR: ANTHROPIC_API_KEY not set", file=sys.stderr)
        sys.exit(1)
    client = Anthropic(api_key=api_key)
    thesis, filters = scoring.load_thesis_and_filters()
    system = scoring.build_system(thesis, filters)

    ok = 0
    err = 0
    for r in rows:
        posting = {
            "source": r["source"],
            "source_url": r["source_url"],
            "raw_text": r["role_description"] or "",
        }
        try:
            result = scoring.score_one(client, system, posting)
            rc = result.get("reachable_channels")
            rc_json = json.dumps(rc, ensure_ascii=False) if isinstance(rc, list) and rc else None
            # Only UPDATE intel fields; preserve original fit_score / status.
            conn.execute(
                """
                UPDATE opportunities SET
                    founder_name = COALESCE(founder_name, ?),
                    contact_email = COALESCE(contact_email, ?),
                    company_momentum = ?,
                    reachable_channels = ?,
                    jd_specificity = ?,
                    why_now_hook = ?,
                    suggested_play = ?,
                    visa_signal = ?
                WHERE id = ?
                """,
                (
                    result.get("founder_name"),
                    result.get("contact_email"),
                    result.get("company_momentum"),
                    rc_json,
                    result.get("jd_specificity"),
                    result.get("why_now_hook"),
                    result.get("suggested_play"),
                    result.get("visa_signal"),
                    r["id"],
                ),
            )
            conn.commit()
            ok += 1
            company = result.get("company_name") or r["company_name"] or "?"
            hook = (result.get("why_now_hook") or "")[:60]
            print(f"  [{r['id']:>4}] {company} hook=\"{hook}\"")
        except Exception as e:
            err += 1
            print(f"  [{r['id']:>4}] ERROR: {type(e).__name__}: {e}", file=sys.stderr)
    conn.close()
    print(f"backfilled: {ok}  errors: {err}")


# ---------- discover-ats ----------

def cmd_discover_ats(args):
    """One-shot: walk yc_companies in DB, detect ATS for each, save JSON."""
    ensure_schema()
    from pipeline import ats_discover
    ats_discover.discover_yc_company_ats(skip_existing=not args.rerun)


# ---------- grow-ats-list (recurring company-list growth) ----------

def cmd_grow_ats_list(args):
    """Harvest new company names from BuiltInLA's Companies directory and/or
    from observed company_names in the opportunities DB, probe each against
    Greenhouse/Lever/Ashby, and append hits to config/ats_expanded.json.

    Recurring growth mechanism: weekly cron picks up newly-listed companies
    + companies seen via other sources but not yet poll-registered.
    Pure HTTP, no LLM. Probed companies are tracked in data/probed_companies.json
    to avoid re-work.
    """
    from datetime import date
    from pipeline import ats_probe, builtinla_companies

    today = date.today().isoformat()

    # 1. Collect candidate names from chosen sources
    candidates: list[str] = []

    if args.source in ("builtinla", "both"):
        print(f"[grow-ats-list] harvesting BuiltInLA companies dir (up to {args.max_pages} pages)...")
        b_items = builtinla_companies.fetch_pages(1, args.max_pages)
        print(f"  -> {len(b_items)} unique companies from BuiltInLA")
        candidates.extend(it["name"] for it in b_items)

    if args.source in ("db", "both"):
        conn = db_conn()
        rows = conn.execute(
            "SELECT DISTINCT company_name FROM opportunities WHERE company_name IS NOT NULL"
        ).fetchall()
        conn.close()
        db_names = [r[0] for r in rows]
        print(f"[grow-ats-list] {len(db_names)} unique company_names in DB")
        candidates.extend(db_names)

    # 2. Filter against already-probed history
    state = ats_probe.load_probed()
    fresh = ats_probe.filter_unprobed(state, candidates)
    print(f"[grow-ats-list] {len(candidates)} total candidates, {len(fresh)} not yet probed")
    if not fresh:
        print("nothing new to probe; exiting")
        return

    # 3. Probe in parallel
    def on_progress(done: int, total: int, hits_far: int):
        print(f"  ... probed {done}/{total} ({hits_far} hits so far)")

    print(f"[grow-ats-list] probing {len(fresh)} names (parallel={args.parallel})...")
    hits, misses = ats_probe.probe_batch(fresh, parallel=args.parallel, on_progress=on_progress)
    print(f"[grow-ats-list] done: {len(hits)} hits / {len(misses)} misses (hit rate {100*len(hits)/max(1,len(fresh)):.1f}%)")

    # 4. Print top hits by job_count
    if hits:
        top = sorted(hits, key=lambda h: -h["job_count"])[:15]
        print("\nTop 15 new hits by open-job count:")
        for h in top:
            print(f"  {h['provider']:10} {h['slug']:30} jobs={h['job_count']:4}  ({h['name']})")

    # 5. Persist state + merge into ats_expanded.json
    if args.dry_run:
        print("\n[grow-ats-list] --dry-run: not writing files. (Would add {} hits to ats_expanded.json)".format(len(hits)))
        return
    ats_probe.record_results(state, hits, misses, today)
    ats_probe.save_probed(state)
    added = ats_probe.merge_into_ats_expanded(hits)
    print(f"\n[grow-ats-list] state file updated. {added} new (provider,slug) pairs added to ats_expanded.json")


# ---------- status ----------

def cmd_status(args):
    ensure_schema()
    conn = db_conn()
    total = conn.execute("SELECT COUNT(*) FROM opportunities").fetchone()[0]
    by_status = dict(conn.execute(
        "SELECT status, COUNT(*) FROM opportunities GROUP BY status"
    ).fetchall())
    by_source = dict(conn.execute(
        "SELECT source, COUNT(*) FROM opportunities GROUP BY source"
    ).fetchall())
    avg_score = conn.execute(
        "SELECT AVG(fit_score) FROM opportunities WHERE fit_score IS NOT NULL"
    ).fetchone()[0]
    last_runs = conn.execute(
        "SELECT * FROM source_runs ORDER BY run_at DESC LIMIT 5"
    ).fetchall()
    conn.close()
    print(json.dumps({
        "total": total,
        "by_status": by_status,
        "by_source": by_source,
        "avg_score": round(avg_score, 2) if avg_score else None,
        "last_runs": [{
            "source": r["source"],
            "run_at": r["run_at"],
            "discovered": r["items_discovered"],
            "new": r["items_new"],
            "duration": r["duration_seconds"],
            "error": r["error"],
        } for r in last_runs],
    }, indent=2))


# ---------- flow-report ----------

# Predicted tier distribution from the 5/14 first-run sample (21 items).
# Drift from these ratios is what flow-report should make visible — if T2 drops
# from 57% to 30% over a few weeks, that's a real signal (Opus calibration shift,
# or input quality change), not noise.
PREDICTED_TIER_PCT = {"T1": 5, "T2": 57, "T3": 29, "T4": 10}

def cmd_flow_report(args):
    """Weekly tier breakdown — calibrate predicted vs actual flow rates.
    Usage: python cli.py flow-report [--weeks 4]
    """
    ensure_schema()
    conn = db_conn()
    weeks = max(1, args.weeks)

    # Week buckets keyed by Monday of that week (PT-naive: we use UTC date for
    # simplicity — close enough for trend tracking).
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    monday = now - timedelta(days=now.weekday())
    monday = monday.replace(hour=0, minute=0, second=0, microsecond=0)
    weeks_buckets = [(monday - timedelta(weeks=i)) for i in range(weeks)]

    rows = []
    for wstart in weeks_buckets:
        wend = wstart + timedelta(days=7)
        ws, we = wstart.strftime("%Y-%m-%d"), wend.strftime("%Y-%m-%d")
        disc = conn.execute(
            "SELECT COUNT(*) FROM opportunities WHERE discovered_at >= ? AND discovered_at < ?",
            (ws, we),
        ).fetchone()[0]
        scored = conn.execute(
            "SELECT COUNT(*) FROM opportunities WHERE scored_at >= ? AND scored_at < ?",
            (ws, we),
        ).fetchone()[0]
        fit_ge_8 = conn.execute(
            "SELECT COUNT(*) FROM opportunities WHERE scored_at >= ? AND scored_at < ? AND fit_score >= 8",
            (ws, we),
        ).fetchone()[0]
        tiers = dict(conn.execute(
            "SELECT cc_tier, COUNT(*) FROM opportunities WHERE cc_analyzed_at >= ? AND cc_analyzed_at < ? GROUP BY cc_tier",
            (ws, we),
        ).fetchall())
        sent = conn.execute(
            "SELECT COUNT(*) FROM opportunities WHERE sent_at >= ? AND sent_at < ?",
            (ws, we),
        ).fetchone()[0]
        rows.append({
            "week_of": ws, "disc": disc, "scored": scored, "fit8": fit_ge_8,
            "T1": tiers.get("T1", 0), "T2": tiers.get("T2", 0),
            "T3": tiers.get("T3", 0), "T4": tiers.get("T4", 0),
            "sent": sent,
        })

    print(f"flow report — last {weeks} weeks (week of = Monday UTC)")
    print()
    hdr = f"{'week_of':<12} {'disc':>5} {'scored':>6} {'fit≥8':>6} {'T1':>3} {'T2':>3} {'T3':>3} {'T4':>3} {'sent':>4}"
    print(hdr)
    print("-" * len(hdr))
    for r in rows:
        print(f"{r['week_of']:<12} {r['disc']:>5} {r['scored']:>6} {r['fit8']:>6} {r['T1']:>3} {r['T2']:>3} {r['T3']:>3} {r['T4']:>3} {r['sent']:>4}")

    # Aggregate tier percentages over the window for drift detection.
    tot = {k: sum(r[k] for r in rows) for k in ("T1", "T2", "T3", "T4")}
    tot_tiered = sum(tot.values())
    print()
    if tot_tiered == 0:
        print("no tiered items in window — cannot compute drift yet")
    else:
        print(f"tier mix over window ({tot_tiered} items): "
              + ", ".join(f"{k}={100*tot[k]/tot_tiered:.0f}%" for k in ("T1","T2","T3","T4")))
        print(f"predicted (from 5/14 sample): "
              + ", ".join(f"{k}={v}%" for k,v in PREDICTED_TIER_PCT.items()))
        drift = max(abs(100*tot[k]/tot_tiered - PREDICTED_TIER_PCT[k]) for k in PREDICTED_TIER_PCT)
        print(f"max absolute drift: {drift:.0f} pp" + (" — investigate" if drift > 20 else ""))

    # Headline funnel: input -> Opus output, all weeks.
    tot_disc = sum(r["disc"] for r in rows)
    tot_scored = sum(r["scored"] for r in rows)
    tot_fit8 = sum(r["fit8"] for r in rows)
    tot_sent = sum(r["sent"] for r in rows)
    print()
    print(f"funnel: discovered {tot_disc} -> scored {tot_scored} ({100*tot_scored/tot_disc if tot_disc else 0:.0f}%) "
          f"-> fit≥8 {tot_fit8} ({100*tot_fit8/tot_scored if tot_scored else 0:.0f}% of scored) "
          f"-> tiered {tot_tiered} -> sent {tot_sent}")
    conn.close()


# ---------- main ----------

def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("discover")
    sp.add_argument("--source", default=None,
                    help="Limit to one source by name (hn_whos_hiring/hn_jobs/yc_companies/ats_aggregator/builtin). Default: all.")
    sp.add_argument("--max-age-days", type=int, default=30, dest="max_age_days",
                    help="Drop items posted more than N days ago. Default 30. Set 0 to disable.")
    sp.set_defaults(fn=cmd_discover)

    sp = sub.add_parser("score",
                        help="Score discovered items via `claude -p` (OAuth/Max sub auth). Runs locally only.")
    sp.add_argument("--limit", type=int, default=10000,
                    help="Max rows to score in this run. Default 10000 (no practical limit).")
    sp.add_argument("--batch-size", type=int, default=10, dest="batch_size",
                    help="Number of postings per claude -p call. Default 10. 5-20 sensible.")
    sp.add_argument("--parallel", type=int, default=3,
                    help="Concurrent claude -p subprocesses. Default 3.")
    sp.add_argument("--max-cost-usd", type=float, default=None, dest="max_cost_usd",
                    help="Stop when cumulative Max-sub cost reaches this value. No default cap.")
    sp.add_argument("--ids", type=int, nargs="*", default=None,
                    help="Score only these specific opportunity IDs (overrides default 'all discovered').")
    sp.add_argument("--pre-filter", default=None, dest="pre_filter",
                    choices=["op-track-non-bigco"],
                    help="Cheap pre-LLM filter. 'op-track-non-bigco' = ATS items only, drop top-30 big-co + require founding/CoS/Head of/FDE keywords. Cuts 80%+ noise.")
    sp.add_argument("--la-rescore", action="store_true", dest="la_rescore",
                    help="Re-score existing LA-located items (any status) using the LA-track supplemented prompt. Bypasses the discovered-only filter.")
    sp.add_argument("--posted-days", type=int, default=30, dest="posted_days",
                    help="Only score items posted within last N days (posted_at IS NULL also passes — data missing isn't a signal). Default 30. Set 9999 to disable.")
    sp.set_defaults(fn=cmd_score)

    sp = sub.add_parser("digest")
    sp.add_argument("--threshold", type=float, default=5.0)
    sp.set_defaults(fn=cmd_digest)

    sp = sub.add_parser("html")
    sp.add_argument("--min-score", type=float, default=5.0, dest="min_score")
    sp.set_defaults(fn=cmd_html)

    sp = sub.add_parser("mark")
    sp.add_argument("id", type=int)
    sp.add_argument("status")
    sp.set_defaults(fn=cmd_mark)

    sp = sub.add_parser("fetch-questions",
                        help="Scrape application form questions from ATS portals via browser automation. Stores raw question list per opportunity.")
    sp.add_argument("--ids", type=int, nargs="*", default=None,
                    help="Specific opportunity IDs to fetch (overrides bucket/limit selection).")
    sp.add_argument("--bucket", default="default",
                    choices=["default", "jingxiu", "zhitou", "batch", "all"],
                    help="Which tier bucket to fetch (default: T1+T2 only).")
    sp.add_argument("--limit", type=int, default=20,
                    help="Cap rows per run (default 20). Each fetch is ~5-15s.")
    sp.add_argument("--timeout", type=int, default=30,
                    help="Per-fetch timeout seconds (default 30).")
    sp.set_defaults(fn=cmd_fetch_questions)

    sp = sub.add_parser("answer-questions",
                        help="LLM-draft answers to scraped application questions under strict anti-AI-tell voice rules.")
    sp.add_argument("--ids", type=int, nargs="*", default=None,
                    help="Specific opportunity IDs to answer (overrides limit).")
    sp.add_argument("--limit", type=int, default=20,
                    help="Cap rows per run (default 20).")
    sp.add_argument("--max-cost-usd", type=float, default=None, dest="max_cost_usd",
                    help="Stop when cumulative Max-sub cost reaches this. No default cap.")
    sp.add_argument("--timeout", type=int, default=300,
                    help="Per-call claude timeout seconds (default 300).")
    sp.set_defaults(fn=cmd_answer_questions)

    sp = sub.add_parser("discover-ats")
    sp.add_argument("--rerun", action="store_true", help="Re-check companies already in config")
    sp.set_defaults(fn=cmd_discover_ats)

    sp = sub.add_parser("cc-analyze",
                        help="Write CC's deep analysis to cc_* columns. Called by Claude Code, free.")
    sp.add_argument("--id", type=int, required=True, help="opportunity id")
    sp.add_argument("--verdict", required=True,
                    help=f"one of {sorted(VALID_VERDICTS)}")
    sp.add_argument("--fit", type=float, default=None,
                    help="CC-recalibrated fit_score 0-10 (using user resume)")
    sp.add_argument("--visa", default=None, help=f"one of {sorted(VALID_VISA)}")
    sp.add_argument("--seniority", default=None, help=f"one of {sorted(VALID_SENIORITY)}")
    sp.add_argument("--analysis", required=True, help="paragraph explaining the verdict")
    sp.add_argument("--next-action", required=True, dest="next_action",
                    help="one concrete next step the user should take")
    sp.set_defaults(fn=cmd_cc_analyze)

    sp = sub.add_parser("cc-analyze-auto",
                        help="Auto-CC analysis via claude -p --model opus subprocess. Bulk-tiers fit>=8 unanalyzed items.")
    sp.add_argument("--min-fit", type=float, default=8.0, dest="min_fit",
                    help="Only analyze rows with fit_score >= this (default 8.0)")
    sp.add_argument("--limit", type=int, default=50,
                    help="Cap rows per run (default 50)")
    sp.add_argument("--ids", type=int, nargs="*", default=None,
                    help="Analyze only these specific IDs (overrides min-fit/limit selection)")
    sp.add_argument("--max-cost-usd", type=float, default=None, dest="max_cost_usd",
                    help="Stop when cumulative Max-sub cost reaches this value. No default cap.")
    sp.add_argument("--la-only", action="store_true", dest="la_only",
                    help="Filter selection to Greater-LA / SoCal items only (used by auto_run for LA-relaxed-threshold pass).")
    sp.add_argument("--sf-only", action="store_true", dest="sf_only",
                    help="Filter selection to SF Bay Area items only.")
    sp.add_argument("--remote-only", action="store_true", dest="remote_only",
                    help="Filter selection to Remote items only.")
    sp.set_defaults(fn=cmd_cc_analyze_auto)

    sp = sub.add_parser("backfill-intel")
    sp.add_argument("--min-score", type=float, default=7.0, dest="min_score",
                    help="Only backfill rows with fit_score >= this (default 7.0)")
    sp.add_argument("--limit", type=int, default=500, help="Cap rows per run")
    sp.set_defaults(fn=cmd_backfill_intel)

    sp = sub.add_parser("backfill-posted-at")
    sp.set_defaults(fn=cmd_backfill_posted_at)

    sp = sub.add_parser("status")
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("grow-ats-list",
                        help="Probe Greenhouse/Lever/Ashby for company names (BuiltInLA dir + observed DB items) and append hits to ats_expanded.json. Recurring growth mechanism.")
    sp.add_argument("--source", choices=["builtinla", "db", "both"], default="both",
                    help="Where to source company names. builtinla=companies dir, db=unique company_name in opportunities, both=union.")
    sp.add_argument("--max-pages", type=int, default=50,
                    help="BuiltInLA pagination cap (20 companies/page). 50 = ~1000 companies. 350 = full catalog.")
    sp.add_argument("--parallel", type=int, default=8,
                    help="Concurrent probes (default 8 = ~24 simultaneous HTTP connections across 3 providers).")
    sp.add_argument("--dry-run", action="store_true",
                    help="Probe but don't write files. Useful to gauge hit rate.")
    sp.set_defaults(fn=cmd_grow_ats_list)

    sp = sub.add_parser("flow-report",
                        help="Weekly tier breakdown to calibrate pipeline output vs predicted.")
    sp.add_argument("--weeks", type=int, default=4)
    sp.set_defaults(fn=cmd_flow_report)

    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
