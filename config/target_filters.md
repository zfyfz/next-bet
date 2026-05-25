# Target Filters — scoring 用

scoring pipeline 用这个 file 给每个 opportunity 打 fit score (0-10)。

## Hard signals (positive)

- Company stage: pre-seed, seed, Series A, Series B (raised <$50M)
- Team size: 3-100
- Hiring: Chief of Staff / Head of Ops / first business hire / cofounder / GTM lead / BD / ops generalist / strategic ops / founding biz / first non-technical hire / Solutions Engineer / Forward-Deployed / PM / Field CTO / GM / Founding GM / Customer Engineer / AI implementation lead
- Sector: AI / hardware / vertical SaaS / fintech / healthcare / climate / robotics / devtools / B2B SaaS / marketplace / EdTech / video AI / voice AI / cross-border
- Technical founder / engineer founder team
- Recent funding (last 18 months) — signal of momentum
- Bilingual / China-bridge value（加分）

## Soft signals (positive)

- "Wear many hats" / "0 to 1" / "first business hire" / "shape the role" / "founding" 在 JD 里
- Founder Twitter / LinkedIn 公开 hiring（实名 founder，不是 anonymous recruiter）
- 在 YC W23/S23/W24/S24/W25/S25 batch
- a16z / Sequoia / YC / Initialized / Founders Fund / Khosla / Greylock / Benchmark / 8VC / SciFi VC / Lux Capital portfolio
- AI / hardware / robotics / vertical SaaS / fintech / healthtech / devtools sector
- "Building" / "shipping" 调性的 JD（vs. process-heavy corp lingo）

## Hard filters (auto-reject)

- **Location must be California** — auto_reject if location is clearly outside CA (other US state, EU, APAC, "Remote — US except CA", etc.). Accept if: any CA city (SF, Bay Area, San Francisco, San Jose, Palo Alto, Mountain View, Berkeley, Oakland, Los Angeles, LA, San Diego, Sacramento, Irvine, Santa Monica, Pasadena, etc.), "Remote — US" without CA exclusion, "Remote — global", "hybrid SF/NYC", or unspecified location with founder based in CA. **If location is genuinely unclear after reading the JD, default to NOT rejecting (let it through with note).**
- Pure IC engineering role（"Senior Engineer" / "Staff Engineer" / "Software Engineer" / "Backend Engineer" 等无 business scope）
- Pre-product / pre-incorporation cofounder posts ("looking for technical cofounder, I have an idea")
- Crypto / Web3 / NFT-only without real product or revenue
- Pure SDR / BDR / inside sales IC（不是 strategic / GTM lead）
- 完全 non-tech vertical（traditional retail / restaurant chain / staffing agency etc. 无 AI 应用）

## Soft filters (downrank)

- 200+ employees（除非是 founding GM of new business unit）
- 没 funding info / stealth without context（除非 founder background 强）
- US-only on-site no-remote（不 reject 但低优先）
- 招聘语气过度 corporate / process-heavy

## Scoring rubric

- 9-10: 极高 fit — JD 几乎是 written for him，company stage / sector / role 都对
- 7-8: 高 fit — sector 或 role 一项很对，其他 OK
- 5-6: medium — 有理由发但 personalize 难
- 3-4: low — pass
- 0-2: hard reject

只 surface ≥ 5 的进 review queue。每天给 top N（不限上限，按 score 排序）。
