-- next-bet pipeline DB schema
-- SQLite — single file, no infra

CREATE TABLE IF NOT EXISTS opportunities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    -- Source
    source TEXT NOT NULL,              -- 'yc_was', 'hn_whoshiring', 'wellfound', 'twitter', 'vc_portfolio', 'manual'
    source_url TEXT NOT NULL,
    source_id TEXT,                    -- external id if any (for dedupe)
    discovered_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,

    -- Company
    company_name TEXT,
    company_url TEXT,
    company_stage TEXT,                -- 'pre-seed', 'seed', 'series-a', 'series-b', 'unknown'
    company_size TEXT,                 -- '1-10', '11-50', '51-200', etc
    company_funding TEXT,              -- raw funding string
    company_sector TEXT,               -- 'ai', 'hardware', 'vertical-saas', etc (multi-tag)
    company_yc_batch TEXT,             -- 'W25', 'S24', null
    company_description TEXT,

    -- Role
    role_title TEXT,
    role_description TEXT,
    role_track TEXT,                   -- 'operator', 'founder', 'unclear'
    role_location TEXT,                -- 'remote', 'sf', 'nyc', 'hybrid-sf', etc
    role_compensation TEXT,            -- raw

    -- Posting metadata
    posted_at TEXT,                    -- ISO datetime when company posted the role (from ATS API)

    -- Founder/contact
    founder_name TEXT,
    founder_linkedin TEXT,
    founder_twitter TEXT,
    contact_email TEXT,

    -- Enrichment
    enriched_at TIMESTAMP,
    enrichment_notes TEXT,             -- JSON blob with extras

    -- Scoring
    fit_score REAL,                    -- 0-10 from LLM
    fit_reasoning TEXT,                -- LLM's reasoning
    scored_at TIMESTAMP,

    -- Outreach intel (LLM-extracted at score time, no extra call)
    company_momentum TEXT,             -- e.g. "Just raised Series B 1 week ago" or null
    reachable_channels TEXT,           -- JSON list e.g. ["greenhouse_apply","founder_twitter:@xyz","email:careers@x"]
    jd_specificity TEXT,               -- 'custom_role' | 'templated' | 'generic'
    why_now_hook TEXT,                 -- one-sentence opening hook for cold outreach
    suggested_play TEXT,               -- concrete next action sentence

    -- State machine
    status TEXT NOT NULL DEFAULT 'discovered',
    -- 'discovered' → 'enriched' → 'scored' → 'queued' → 'drafted' → 'sent' → 'replied' / 'no_reply' / 'rejected' / 'dropped'

    -- Outreach
    draft_path TEXT,                   -- path to draft file
    sent_at TIMESTAMP,
    sent_via TEXT,                     -- 'email', 'linkedin', 'twitter_dm', 'application'
    followup_count INTEGER DEFAULT 0,
    last_followup_at TIMESTAMP,
    next_action_at TIMESTAMP,          -- e.g. follow up reminder

    -- Outcome
    response_received_at TIMESTAMP,
    response_summary TEXT,
    outcome TEXT,                      -- 'interview', 'rejected', 'ghosted', 'in_progress', null

    -- User notes
    notes TEXT
);

CREATE INDEX IF NOT EXISTS idx_status ON opportunities(status);
CREATE INDEX IF NOT EXISTS idx_score ON opportunities(fit_score DESC);
CREATE INDEX IF NOT EXISTS idx_discovered ON opportunities(discovered_at DESC);
CREATE INDEX IF NOT EXISTS idx_source ON opportunities(source, source_id);

-- Source run log
CREATE TABLE IF NOT EXISTS source_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    run_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    items_discovered INTEGER NOT NULL DEFAULT 0,
    items_new INTEGER NOT NULL DEFAULT 0,
    duration_seconds REAL,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_source_runs_source_time ON source_runs(source, run_at DESC);
