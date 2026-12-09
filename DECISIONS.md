# Architectural & Product Decisions (`DECISIONS.md`)

Every non-trivial technical or product decision is recorded here with rationale and date.

---

## D-001: Zero Clarifying Questions Asked (2026-12-09)
- **Decision:** Proceeded immediately without pausing for a clarifying question.
- **Why:** All user preferences (topics, thresholds, channels, quiet hours, language, prices, AI on/off) are explicitly designed to be live-editable in the Control Center, the prompt mandates "do not hard-code user preferences", and all external credentials are mocked until user setup (Section 12).

## D-002: Zero-Build Frontend CSS Strategy (2026-12-09)
- **Decision:** Use semantic CSS custom properties (`theme.css`) + utility classes + vendored lightweight HTMX (`htmx.min.js` local static copy or pinned fallback) instead of requiring a Node/npm build step or relying on external Tailwind CDN at runtime.
- **Why:** Matches "No heavy build step" AND ensures the PWA, Control Center, and dark/light deep-navy/cyan/gold theme work reliably offline, inside restricted networks, and on low-RAM free servers without external CDN failures.

## D-003: Excluded & Replaced Sources Based on Live Verification (2026-12-09)
- **Decision:** Exclude `news.google.com/rss/*` and `search.cnbc.com/rs/*` from the default active catalogue because their `robots.txt` specifies `Disallow: /` for `User-agent: *`. Exclude `pib.gov.in`, `incometaxindia.gov.in`, and `business-standard.com` (HTTP 403 Forbidden), `dea.gov.in` / `cbic.gov.in` (incomplete SSL intermediate chain), `moneycontrol.com/rss/latestnews.xml` (items >2 years stale), `livemint.com/rss/homepage` (malformed XML; replaced with `livemint.com/rss/markets`, `/money`), `sachet.ndma.gov.in/.../rss_india.xml` (returns HTML; replaced with NDMA Sachet's official live JSON endpoint `FetchAllAlertDetails`), and `api.gdeltproject.org` from active defaults (intermittent 429 rate-limit / SSL timeouts; kept `gdelt_doc` parser preset available for optional custom addition, replaced Tier-3 active default with `hnrss.org/frontpage` and added Tier-2 `Hindustan Times India` and `Times of India Business`).
- **Why:** Accuracy Contract requires respecting `robots.txt` and shipping zero dead or stale feeds.

## D-004: Dual-Provider Price Verification Architecture (2026-12-09)
- **Decision:**
  - **Gold/Silver Spot (USD/oz):** Cross-check `api.gold-api.com` against `forex-data-feed.swissquote.com` (`XAU/USD`, `XAG/USD`), with Yahoo Finance (`GC=F`, `SI=F`) as third futures reference.
  - **USD/INR:** Cross-check `api.frankfurter.dev` against `open.er-api.com` (with visible *"Rates By Exchange Rate API"* attribution per terms) and Yahoo `USDINR=X`.
  - **IBJA Benchmark:** Parse `https://ibjarates.com/` via semantic DOM IDs (`#lblGold999_AM`, `#lblGold999_PM`, `#lblSilver999_AM`, `#lblSilver999_PM`) and label strictly as `"IBJA benchmark"`.
  - **Gold INR/10g Estimate:** Computed from cross-checked Spot XAU * USD/INR / 31.1034768 * 10, strictly labelled `"International-spot-based estimate"`.
  - **Bitcoin:** Cross-check CoinGecko, Coinbase, and Binance public JSON APIs.
  - **Nifty / Sensex / Brent Crude:** Live-fetched from Yahoo Finance (`^NSEI`, `^BSESN`, `BZ=F`); since only 1 free keyless real-time feed is active out of the box for Indian equity indices, numeric alert triggers enforce `verified` (>= 2 sources within 0.3% tolerance) unless the user adds a second provider or adjusts `min_providers` in the Control Center.
- **Why:** Verified live on 2026-12-09 that Frankfurter does not support `XAU` (HTTP 404) while Gold-API + Swissquote + IBJA + ER-API + CoinGecko/Coinbase/Binance all work reliably at ₹0 cost.

## D-005: Meta WhatsApp Cloud API Version & Window Protection (2026-12-09)
- **Decision:** Default Graph API version to `v27.0` (verified latest official release from Nov 4, 2026, configurable in Control Center). Track `last_inbound_at` per sender/recipient, validate `X-Hub-Signature-256` against raw request bytes, enforce idempotency on `inbound_messages(channel, external_id)`, send free-form inside 24h window, queue outside 24h window and send at most ONE approved utility template (`taza_khabari_alert_digest_prompt`) until user replies `OK`, and warn at 800/1000 free monthly service messages.
- **Why:** Prevents accidental Meta billing charges and strictly obeys official Cloud API rules.

## D-006: Gemini API Integration & Deterministic Fallback (2026-12-09)
- **Decision:** Call `generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent` using header `X-goog-api-key` (never query parameter, to avoid secret leakage in logs). Default model `gemini-2.5-flash` (or user-selectable from live `models` list in Control Center; also supports optional local Ollama URL). Whenever AI is OFF, unconfigured, rate-limited (`429`), or fails the regex number-grounding guard, fall back 100% deterministically to rule-based NLP, extraction, and raw headline output.
- **Why:** Guarantees zero external dependency failure and zero fabricated numbers.

## D-007: Oracle Cloud Always Free Idle-Reclaim Mitigation & Plan B (2026-12-09)
- **Decision:** Document OCI's official 7-day <20% CPU/Network/Memory idle reclaim policy and the Pay-As-You-Go upgrade path (staying within Always Free limits = ₹0, stops idle reclamation, requires card verification), plus automated nightly encrypted backups and a `<30 min` rebuild/restore script. Document Render Free Web Service (15-min sleep, 50-60s cold start, 750 hrs/mo) + external 5-min pinger + Neon Free Postgres (1 GB/project, 100 CU-hr/mo) as Plan B for zero-card setups.
- **Why:** Verified directly against Oracle and Render/Neon 2026 official documentation.

## D-008: SQLite WAL + FTS5 Multi-User-Ready Schema (2026-12-09)
- **Decision:** Use Python's built-in `sqlite3` (3.50.4 locally, 3.45+ in Python 3.12-slim) in `WAL` mode with `busy_timeout=5000`, `foreign_keys=ON`, and `FTS5` virtual tables with triggers. Include `user_id` (default `1`) across preferences, rules, alerts, feedback, and push subscriptions so multi-user support requires no schema rewrite.
- **Why:** Lightweight enough for 512MB–24GB free VMs, zero extra DB daemon required for Plan A, fast full-text search.

## D-009: Python 3.12+ Compatibility & Pure-Python Security Stack (2026-12-09)
- **Decision:** Target `>=3.12` in `pyproject.toml` (tested locally on Python 3.14.7, container built on `python:3.12-slim`). Use `hashlib.scrypt` + `hmac.compare_digest` for password hashing, `cryptography.fernet.Fernet` for encrypted DB secret storage and backups, `pyotp` (or RFC 6238 pure-Python TOTP) for optional 2FA, and `pywebpush` for VAPID Web Push.
- **Why:** Clean, audited cryptography with no fragile native C compilers needed on ARM64 or Windows.

## D-010: Zero-PC Ephemeral Free Cloud Persistence + Quick Customizer + Simple Bot Style (2026-12-09)
- **Decision:** Add `monitoring/cloud_sync.py` (encrypted SQLite snapshot sync to a Private GitHub Gist via `httpx` with zero new dependencies), root `render.yaml` Blueprint, `HEAD /health` support for uptime pingers, `${PORT:-8000}` Docker support, `/admin/customize` Universal Quick Customizer, and default `bot_message_style="simple"` keeping Telegram/WhatsApp alerts compact while preserving all Accuracy Contract fields.
- **Why:** Verified 2026 rules show Hugging Face Docker Spaces now require paid PRO ($9/mo), whereas Render Free Web Service (750 hrs/mo, no credit card) + 5-min `cron-job.org` ping runs 24/7 for ₹0 — adding encrypted GitHub Gist persistence ensures zero user rules/settings are lost across ephemeral container restarts.
