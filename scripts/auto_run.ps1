# next-bet auto run -- discover (free) + cc-analyze-auto (Max sub OAuth) + html + push
# Triggered by Windows Task Scheduler. Runs without user interaction.
# Logs to <repo>/scripts/auto_run.log (gitignored).
#
# Path-agnostic: derives the repo root from the script's own location so the
# same file works regardless of where you cloned next-bet (Google Drive,
# C:\Users\<you>\next-bet, etc.) without per-machine edits.
#
# To schedule on Windows: Task Scheduler -> Create Task -> Action: PowerShell.exe
# -> Argument: -NoProfile -ExecutionPolicy Bypass -File "<absolute path to this script>"
# Trigger: Daily at the time you want the pipeline to run.

$ErrorActionPreference = "Continue"
$NextBetDir = Split-Path $PSScriptRoot -Parent
$LogFile    = Join-Path $PSScriptRoot "auto_run.log"

function Log {
    param([string]$msg)
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    "$ts | $msg" | Out-File -FilePath $LogFile -Append -Encoding utf8
    Write-Output "$ts | $msg"
}

Log "===== auto_run start ====="

# Verify environment
$claudeCmd = Get-Command claude -ErrorAction SilentlyContinue
if (-not $claudeCmd) {
    Log "FATAL: claude CLI not found on PATH. Aborting."
    exit 1
}
Log "claude CLI: $($claudeCmd.Source)"

$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pythonCmd) {
    Log "FATAL: python not found. Aborting."
    exit 1
}

Set-Location $NextBetDir

# 1. Refresh git stat-cache. Google Drive sync / Windows metadata writes can
#    bump a binary's mtime even when the content hash still matches HEAD; git
#    then reports the file as "modified" via stat-only check, and pull --rebase
#    refuses with "You have unstaged changes" despite git diff being empty.
#    (Incident 5/20: data/next-bet.db hash matched HEAD but stash+pull failed.)
#    --refresh re-checksums any stat-mismatched paths and clears the false dirty.
#    Exit code is non-zero whenever paths needed updating; that is expected, not an error.
git update-index --refresh 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8

# 2. Stash any unrelated working-dir changes so pull rebase doesn't abort.
#    (Last incident 5/14: edited auto_run.ps1 unstaged -> pull rebase refused -> push later rejected.)
$stashed = $false
$dirty = git status --porcelain 2>&1
if ($dirty) {
    Log "working dir dirty, stashing before pull..."
    git stash push --include-untracked -m "auto_run pre-pull stash" 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
    if ($LASTEXITCODE -eq 0) { $stashed = $true }
}

# 2. git pull (fast-forward in the happy path; no strategy flag so conflicts fail loud)
Log "git pull..."
git pull --rebase origin main 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
$pullExit = $LASTEXITCODE
Log "pull exit code: $pullExit"
if ($pullExit -ne 0) {
    Log "FATAL: git pull failed. Aborting before any LLM spend."
    git rebase --abort 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
    if ($stashed) { git stash pop 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8 }
    exit 1
}

if ($stashed) {
    Log "restoring stashed changes..."
    git stash pop 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
}

# 2b. Discover new postings from all 6 sources (BuiltIn needs Playwright locally;
#     GH Actions cron no longer runs discover so this is the sole entry point).
Log "discover starting (all sources)..."
python cli.py discover 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
$discExit = $LASTEXITCODE
Log "discover exit code: $discExit"

# 3. Haiku score on new discoveries: full op-track non-bigco pre-filter +
#    posted_at <= 30d (cli.py default). No budget cap — Max sub plan absorbs
#    the cost; we'd rather finish the night's queue than carry backlog.
Log "Haiku score starting (no cap, posted<=30d)..."
python cli.py score --pre-filter op-track-non-bigco --batch-size 10 --parallel 3 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
$scoreExit = $LASTEXITCODE
Log "score exit code: $scoreExit"

# 4a. LA-only Opus at fit>=7 (loosest bar: LA is candidate's home market,
#     pool is structurally smaller, no-relocation is real value).
#     Limit 60 to handle backlog-clear nights — sized so the full pool
#     (typically 20-50 unanalyzed LA fit>=7) clears in one cron, no carry-over.
Log "cc-analyze-auto [LA fit>=7] starting..."
python cli.py cc-analyze-auto --min-fit 7 --la-only --limit 0 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
$ccExitLA = $LASTEXITCODE
Log "cc-analyze-auto [LA] exit code: $ccExitLA"

# 4b. SF-only Opus at fit>=8 (stricter bar: relocation-required, higher-quality pool).
Log "cc-analyze-auto [SF fit>=8] starting..."
python cli.py cc-analyze-auto --min-fit 8 --sf-only --limit 0 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
$ccExitSF = $LASTEXITCODE
Log "cc-analyze-auto [SF] exit code: $ccExitSF"

# 4c. Remote-only Opus at fit>=8 (same bar as SF: no-relocation is candidate's preference
#     but many remote-AI roles are East-coast time-zone biased, so quality filter is high).
Log "cc-analyze-auto [Remote fit>=8] starting..."
python cli.py cc-analyze-auto --min-fit 8 --remote-only --limit 0 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
$ccExitRemote = $LASTEXITCODE
Log "cc-analyze-auto [Remote] exit code: $ccExitRemote"

# Other geos (NYC/Austin/Chicago/etc) intentionally not Opus-analyzed — Haiku score still surfaces them on dashboard for manual review.
$ccExit = if ($ccExitLA -ne 0) { $ccExitLA } elseif ($ccExitSF -ne 0) { $ccExitSF } else { $ccExitRemote }

# 4d. Scrape application form questions for T1+T2 items not yet fetched.
#     Browser automation, ~5-15s per posting. Default limit 20 keeps the
#     cron window bounded; rest will pick up tomorrow.
Log "fetch-questions [T1+T2 default bucket] starting..."
python cli.py fetch-questions --limit 200 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
$fqExit = $LASTEXITCODE
Log "fetch-questions exit code: $fqExit"

# 4e. LLM-draft answers for postings that have scraped questions but no
#     answers yet. Strict anti-AI-tell voice rules in the system prompt.
Log "answer-questions [bounded budget] starting..."
python cli.py answer-questions --limit 200 --max-cost-usd 12 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
$aqExit = $LASTEXITCODE
Log "answer-questions exit code: $aqExit"

# 5. Regen HTML
Log "html regen..."
python cli.py html --min-score 5 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8

# 6. Commit + push if changes
$status = git status --short 2>&1
if ($status -match "data/next-bet.db|docs/|index\.html") {
    Log "changes detected, committing..."
    git add data/next-bet.db docs/index.html index.html 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
    # NOTE: NO 2>&1 here — in PS 5.1 that wraps native stdout in ErrorRecord
    # objects (NativeCommandError), which breaks .Trim() and silently yields ''.
    # Outer single quotes keep PowerShell from parsing COUNT(*).
    $ccountRaw = python -c 'import sqlite3; print(sqlite3.connect("data/next-bet.db").execute("SELECT COUNT(*) FROM opportunities WHERE cc_tier IS NOT NULL").fetchone()[0])'
    $ccount = "$ccountRaw".Trim()
    $msg = "auto cc-analyze run $(Get-Date -Format 'yyyy-MM-dd HH:mm') -- total tiered=$ccount"
    git commit -m $msg 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8

    # 7. Push with one retry: if remote moved during the cc-analyze window (GitHub Actions
    #    discover cron commits every 6h), rebase our commit on top and try again.
    #    -X theirs keeps our DB (cc_tier writes); discovery rows we lose will reappear next cron.
    Log "git push..."
    git push origin main 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
    $pushExit = $LASTEXITCODE
    if ($pushExit -ne 0) {
        Log "push rejected, rebasing onto fresh origin/main and retrying..."
        git fetch origin main 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
        git rebase --strategy-option=theirs origin/main 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
        if ($LASTEXITCODE -ne 0) {
            Log "FATAL: rebase failed during push retry. Leaving for manual fix."
            git rebase --abort 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
            exit 1
        }
        git push origin main 2>&1 | Out-File -FilePath $LogFile -Append -Encoding utf8
        Log "push retry exit code: $LASTEXITCODE"
    }
} else {
    Log "no DB / dashboard changes, skip commit"
}

Log "===== auto_run end ====="
exit 0
