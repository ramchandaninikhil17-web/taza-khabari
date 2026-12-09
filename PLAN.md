# Taza Khabari — Master Engineering Plan

**Tagline:** *Sach. Sabse pehle.* ("Truth. First.")  
**Target Budget:** ₹0 / month  
**Owner Timezone:** IST (`Asia/Kolkata`)  
**Target Deployment:** Oracle Cloud Always Free (Ampere A1 ARM, Ubuntu, Docker Compose + Caddy + DuckDNS/Cloudflare Tunnel), with documented Plan B (Render Free Web Service + Neon Free Postgres + external 5-minute pinger).

---

## 1. Architecture Overview

```
                    +-------------------------------------------+
                    |         External Free Data Sources        |
                    |  Tier 1 (Official) | Tier 2 | Tier 3      |
                    |  Numeric Price APIs (2+ independent each) |
                    +---------------------+---------------------+
                                          |
                     (robots.txt check, per-host rate limit,
                      ETag/IMS conditional GET, circuit breaker)
                                          v
+-----------------------------------------------------------------------+
|                       INGESTION & PIPELINE ENGINE                     |
|                                                                       |
|  1. Normalize (canonical URL, IST/UTC timestamps, language, opinion)  |
|  2. Classify  (rules-first taxonomy + entities + optional AI label)   |
|  3. Dedupe & Cluster (URL + rapidfuzz title + wire syndication dedupe)|
|  4. Verify    (Tier-1 >= 1 OR >= N independent Tier-2; prices <=0.3%) |
|  5. Score     (0-100 explainable weights + feedback deltas + overrides)|
|  6. Summarize (grounded numbers regex-checked; AI optional)           |
|  7. Route     (per-topic rules, quiet hours, snooze, cooldown, budget)|
+--------------------+----------------------------------+---------------+
                     |                                  |
                     v                                  v
+--------------------------------+      +-------------------------------+
|     SQLite (WAL) + FTS5 DB     |      |    Crash-Safe Alert Outbox    |
|  multi-user-ready (`user_id`)  |      |  idempotent `dedupe_key`      |
|  versioned configs + audit log |      |  retry + digest + WA queueing |
+----------------+---------------+      +---------------+---------------+
                 |                                      |
      +----------+----------+             +-------------+-------------+
      |                     |             |             |             |
      v                     v             v             v             v
+------------+      +-------------+  +---------+  +-----------+  +--------+
|  Public    |      |  Control    |  |Telegram |  | WhatsApp  |  |Web Push|
| Dashboard  |      |   Center    |  |Long Poll|  |Cloud API  |  |+ Email |
|PWA/SSE/API |      |Admin + Undo |  |Buttons  |  |v27.0 24h  |  |VAPID   |
+------------+      +-------------+  +---------+  +-----------+  +--------+
```

---

## 2. Module Layout

```
taza-khabari/
├── pyproject.toml
├── .env.example
├── Dockerfile
├── docker-compose.yml
├── Caddyfile
├── .github/workflows/ci.yml
├── src/taza_khabari/
│   ├── __init__.py
│   ├── main.py                  # FastAPI lifespan, background workers, routes
│   ├── config.py                # pydantic-settings configuration
│   ├── logging_setup.py         # structlog with secret redaction
│   ├── db/
│   │   ├── schema.py            # SQLite WAL + FTS5 tables, indexes, triggers
│   │   ├── crypto.py            # Fernet secret store, scrypt passwords, TOTP
│   │   └── repository.py        # Typed async-friendly DB access + audit + versions
│   ├── sources/
│   │   ├── robots.py            # Cached robots.txt checker
│   │   ├── fetchers.py          # httpx conditional GET, rate limiter, circuit breaker
│   │   ├── parsers.py           # RSS/Atom, JSON API, Page-Watch (CSS) parsers
│   │   ├── prices.py            # Multi-provider spot/FX/IBJA/index/crypto fetchers
│   │   └── catalogue.py         # 14 starter categories + live-verified sources
│   ├── pipeline/
│   │   ├── normalize.py         # Canonical URLs, IST parsing, lang & opinion flags
│   │   ├── classify.py          # Rules-first topic/event/entity extraction
│   │   ├── dedupe.py            # Fuzzy + wire-syndication dedupe & clustering
│   │   ├── verify.py            # Strict Tier 1/2/3 & 2-source price verification
│   │   ├── score.py             # Explainable 0-100 scoring & alert levels
│   │   ├── summarize.py         # Grounded summary + regex number verification
│   │   ├── router.py            # Rule evaluation, budget, quiet hours, batching
│   │   └── engine.py            # Poll orchestration, replay, preview, why()
│   ├── rules/
│   │   ├── nl_builder.py        # Natural-language -> rules (Gemini/Ollama/rule-based)
│   │   ├── teach.py             # Teach-by-example rule extraction
│   │   ├── interview.py         # 9-question setup interview (Web + Telegram)
│   │   ├── feedback.py          # Transparent, reversible feedback weights
│   │   ├── backtest.py          # 7-day dry-run simulator
│   │   └── export_import.py     # YAML/JSON export, import, undo/rollback
│   ├── channels/
│   │   ├── base.py              # Unified ChannelAdapter interface
│   │   ├── telegram.py          # Long polling, inline buttons, Hindi/Hinglish cmds
│   │   ├── whatsapp.py          # Meta Cloud API v27.0, HMAC sig, 24h window, templates
│   │   ├── webpush.py           # VAPID Web Push sender
│   │   ├── email_channel.py     # Optional SMTP adapter
│   │   └── dispatcher.py        # Idempotent outbox dispatcher & digest scheduler
│   ├── monitoring/
│   │   ├── health.py            # Watchdog self-alerts (10m poll stall, disk, dead channel)
│   │   └── backup.py            # Online SQLite backup -> gzip -> Fernet -> remote/local
│   ├── admin/
│   │   ├── auth.py              # Session cookies, rate limit, CSRF, optional TOTP
│   │   └── routes.py            # Control Center HTMX endpoints
│   ├── web/
│   │   ├── routes.py            # Public Dashboard, SSE, PWA manifest, /api/v1, /health
│   │   ├── templates/           # Jinja2 + HTMX + Tailwind/custom navy-cyan-gold CSS
│   │   └── static/              # Diamond SVG, PWA manifest, service worker, icons
│   └── cli.py                   # CLI helpers (backup, restore, verify-sources, admin-pw)
├── scripts/
│   ├── verify_sources.py        # Live HTTP/robots/parse/freshness audit tool
│   ├── replay_demo.py           # Replay verification harness
│   └── restore.sh / restore.py  # Sub-30-min disaster recovery script
├── tests/
│   ├── fixtures/                # Recorded RSS/JSON/HTML/price fixtures
│   └── test_*.py                # Comprehensive unit + integration + UI tests
└── README.md
```

---

## 3. Live-Verified Source & Price Strategy

Tested live on **2026-12-09** before building:

- **Tier 1 (Official, Weight 90–95):**
  - RBI Press Releases (`https://rbi.org.in/pressreleases_rss.xml`) — HTTP 200, active.
  - RBI Notifications (`https://rbi.org.in/notifications_rss.xml`) — HTTP 200.
  - SEBI Official RSS (`https://www.sebi.gov.in/sebirss.xml`) — HTTP 200 (URL normalizer fixes double-domain bug in SEBI XML).
  - BSE Corporate Notices (`https://www.bseindia.com/data/xml/notices.xml`) — HTTP 200, active.
  - IMD District Nowcast (`https://mausam.imd.gov.in/imd_latest/contents/dist_nowcast_rss.php`) — HTTP 200, active.
  - NDMA Sachet CAP Alerts JSON (`https://sachet.ndma.gov.in/cap_public_website/FetchAllAlertDetails`) — HTTP 200 JSON (replaces broken HTML response on `rss_india.xml`).
  - US Federal Reserve Press All (`https://www.federalreserve.gov/feeds/press_all.xml`) — HTTP 200, active.
  - IBJA Rates (`https://ibjarates.com/`) — HTTP 200 page-watch (`#lblGold999_AM`, `#lblGold999_PM`, `#lblSilver999_AM`, etc.).
  - NTA Public Notices (`https://nta.ac.in/NoticeBoardArchive`) — HTTP 200 page-watch.
  - GST Council (`https://gstcouncil.gov.in/`) & DEA FinMin (`https://dea.gov.in/`) — HTTP 200 page-watch.
  - World Gold Council News (`https://www.gold.org/news`) — HTTP 200, `robots=allowed`, page-watch.
- **Tier 2 (Established Media, Weight 70–85):**
  - Economic Times Top & Markets (`rssfeedstopstories.cms`, `1977021501.cms`) — HTTP 200, `robots=allowed`.
  - Mint Markets, Companies, Money, News (`livemint.com/rss/*`) — HTTP 200, `robots=allowed` (Mint homepage skipped due to malformed XML; specific feeds work cleanly).
  - The Hindu BusinessLine & Markets, The Hindu National & Business — HTTP 200, `robots=allowed`.
  - Indian Express India & Business — HTTP 200, `robots=allowed`.
  - NDTV Top Stories & Business (`feeds.feedburner.com/ndtvnews-top-stories`, `ndtvprofit-latest`) — HTTP 200, `robots=allowed`.
  - Zee Business (`zeebiz.com/india.xml`), Hindustan Times India, Times of India India & Business — HTTP 200, `robots=allowed`.
  - BBC Top News, BBC India, BBC Business; Al Jazeera All — HTTP 200, `robots=allowed`.
  - ESPNcricinfo (`espncricinfo.com/rss/content/story/feeds/0.xml`) & TechCrunch AI — HTTP 200.
- **Tier 3 (Discovery Only — NEVER alert alone, Weight 40):**
  - GDELT Doc 2.0 API (`api.gdeltproject.org/api/v2/doc/doc`) with slow 5-minute poll interval to respect rate limits.
- **Excluded (Respecting `robots.txt` / 403 / Stale):**
  - Google News RSS & CNBC RSS: `robots.txt` sets `Disallow: /` for all bots -> excluded from default active catalogue.
  - PIB RSS, Business Standard RSS, Income Tax India: HTTP 403 -> replaced with DEA FinMin / GST Council / RBI / SEBI + Tier 2 financial press.
  - Moneycontrol `latestnews.xml`: stale (items >2 years old) -> excluded.
- **Multi-Provider Numeric Series (2+ independent providers checked within 0.3% tolerance):**
  - Gold Spot (`XAU/USD`): `api.gold-api.com/price/XAU` + `forex-data-feed.swissquote.com/.../XAU/USD` (+ Yahoo `GC=F` reference).
  - Silver Spot (`XAG/USD`): `api.gold-api.com/price/XAG` + `forex-data-feed.swissquote.com/.../XAG/USD`.
  - `USD/INR`: `api.frankfurter.dev/v1/latest?base=USD&symbols=INR` + `open.er-api.com/v6/latest/USD` + Yahoo `USDINR=X`.
  - Gold INR/10g (`International-spot-based estimate`): derived from cross-checked `XAU/USD` & `USD/INR`.
  - IBJA Benchmark (`IBJA 999 Gold / 10g`, `IBJA 999 Silver / 1kg`): from `ibjarates.com`.
  - Bitcoin (`BTC/USD` & `BTC/INR`): `api.coingecko.com` + `api.coinbase.com` + `api.binance.com`.
  - Nifty 50, Sensex, Brent Crude: Yahoo Finance chart JSON (`^NSEI`, `^BSESN`, `BZ=F`), with second provider slot configurable and honest unverified flag when single-source only.

---

## 4. Phased Build & Verification Plan

### Phase 1: Core Engine
- Project bootstrap (`pyproject.toml`, `.env.example`, `.venv`, ruff + pytest).
- SQLite WAL + FTS5 schema, repository, encryption helpers, seed starter taxonomy (14 categories; **only Gold & Silver enabled by default**) and live-tested sources.
- Fetchers (`robots.txt`, ETag/IMS, per-host limiter, circuit breaker) + RSS/JSON/Page-Watch parsers + multi-provider price fetcher.
- Pipeline: normalize, classify, dedupe/cluster, verify (Tier 1/2/3 + price tolerance), score, grounded summary (number regex check + investment disclaimer), rule router + budget.
- Telegram adapter (long polling, inline buttons, commands + Hindi/Hinglish aliases) + crash-safe outbox dispatcher.
- **Verify Phase 1:** `pytest` on all fixtures + live source verification script + simulated replay pipeline tests + `ruff check` + `git commit`.

### Phase 2: Control Center (Admin Web App)
- Auth (scrypt password hash, signed HttpOnly cookies, rate-limited login, CSRF middleware, optional TOTP 2FA).
- Server-rendered Jinja2 + HTMX + custom deep-navy/cyan/gold theme (light & dark mode) + diamond 💎 SVG logo.
- Full live-editable management UI with zero redeploy:
  - Category → Topic → Sub-topic tree CRUD (create, rename, merge, split, reorder, toggle, delete).
  - Per-topic Rule Editor (include/exclude, AND/OR/NOT, regex, entities, event types, allow/block sources, tier/confirmation thresholds, weights, overrides, delivery, quiet hours, snooze/mute).
  - Numeric Watchers & Triggers CRUD.
  - Source Manager CRUD + "Test this source now" + live latency/health/error logs.
  - Alert Budget, Smart Batching, Scheduled Digests, System Settings, Channel Credentials (encrypted + Test buttons).
  - Config versioning, 1-click Undo, YAML/JSON export & import, Audit Log viewer.
- **Verify Phase 2:** Playwright/Browser & pytest verification of CRUD, live preview, undo, export/import, desktop & mobile viewports, zero console errors + `git commit`.

### Phase 3: "Understands Me" Layer
- Setup Interview (9 simple questions, identical state machine on Web & Telegram `setup`).
- Natural-Language Rule Builder (Gemini free API + Ollama optional + full deterministic rule-based parser when AI is OFF) with staged confirmation (`pending_confirmations`) before saving.
- Teach-by-Example (paste headline/URL -> extract topic/entities/event type -> propose rule for confirmation).
- Transparent, reversible Feedback Learning (`👍`, `👎`, `more/less like this`, `mute source`, `wrong category`, `"What I learned"` page + Undo button).
- 7-day Dry-Run / Backtest engine & Live Preview & `why` command/button (for both sent and suppressed items).
- **Verify Phase 3:** Test NL sentence from Section 5 with AI ON (mocked Gemini) and AI OFF, verify confirmation gate, `why` explanation, feedback adjust + undo, and 7-day dry-run + `git commit`.

### Phase 4: WhatsApp (Official Cloud API) + Web Push + Public Dashboard
- Official Meta WhatsApp Cloud API (`v27.0`) adapter: GET verify, POST `X-Hub-Signature-256` raw-body HMAC verification, `inbound_messages` idempotency, 24h `last_inbound_at` window tracking, queued alerts + single utility template (`"You have {{1}} new alerts. Reply OK to receive them."`), flush on `OK` reply, monthly counter + warning at 800/1000.
- Web Push (VAPID) adapter + browser subscription button + Service Worker (`sw.js`) + installable PWA (`manifest.webmanifest`).
- Optional Email (SMTP) adapter.
- Read-only Public Dashboard (`/`, `/feed`, `/alerts`, `/sources`, `/methodology`, `/api/v1/...`, `/events` SSE live updates), with sparkline price cards, cluster feed, filters, FTS5 search, and toggleable visibility/password-protection from Control Center.
- **Verify Phase 4:** Mocked WhatsApp webhook & 24h window/template/queue tests, Web Push VAPID tests, Public Dashboard UI + mobile/desktop screenshots + SSE live update check + `git commit`.

### Phase 5: Free 24/7 Deployment, Monitoring, Backups, Documentation & Final Verification
- Production `Dockerfile` (ARM64 + x86_64 compatible, Python 3.12-slim, non-root user), `docker-compose.yml`, `Caddyfile` (DuckDNS DNS-01 or Cloudflare Tunnel option), systemd fallback unit.
- Self-monitoring watchdog (10-min poll stall, crash loop, disk threshold, dead channel -> Telegram self-alert & `/health`).
- Nightly encrypted backup + retention + remote push support + one-command restore script + tested backup/restore round-trip.
- GitHub Actions CI (`ruff`, `pytest`).
- Beginner-friendly `README.md` (BotFather, Chat ID, Meta Cloud API System User & Utility Template exact text/steps, Oracle VM ports 80/443 & PAYG idle-reclaim prevention, DuckDNS/Cloudflare, Render Plan B, update/logs/backup/restore, Top 10 failure troubleshooting).
- Full Definition-of-Done verification suite (all 7 items with real outputs & screenshots) + final `git commit`.

---

## 5. Top Risks & Mitigations

| Risk | Mitigation |
|---|---|
| Oracle Always Free idle VM reclaim (<20% CPU/Net/Mem over 7 days) | Document exact Oracle PAYG upgrade rule (staying inside Always Free limits = ₹0), add nightly encrypted off-box backups + <30-min restore script. |
| Meta WhatsApp outside-24h template costs & monthly 1,000-msg quota | Track `last_inbound_at`, queue alerts outside 24h, send at most ONE utility template summary prompt until user replies `OK`, warn at 800/1000 monthly count. |
| AI hallucinating numbers or facts in summaries | Strict regex verification checking every number in summary against fetched text; deterministic fallback to raw headline; AI completely optional. |
| Dead/broken/blocked feeds or `robots.txt` violations | Pre-checked all default feeds; enforce `robots.txt` check; per-source circuit breaker + auto-disable + replacement suggestions. |
| Duplicate alerts or lost BREAKING alert on crash | DB-enforced unique `dedupe_key` on `alerts` + persistent outbox state before sending; WAL mode SQLite. |
