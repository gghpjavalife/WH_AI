# GGHP Application Audit and Modernization Readiness

**Status:** Initial audit plus approved Phase 4/5 cleanup and extraction record.
The initial audit was read-only; subsequent approved, behavior-preserving
changes are recorded in the phase history below. Do not remove or rewrite any
functionality based only on this report; cleanup requires evidence and
regression coverage.

## Executive summary

GGHP is a Python 3.12+ Streamlit portfolio companion with a meaningful domain
layer behind its UI. It integrates four Indian brokers, deterministic portfolio
and trade guardrails, cached market research, an explicit-action AI analysis
workflow, local/browser-first settings storage, and a scheduled equity-data
pipeline. The README is unusually detailed and documents most user-visible
behavior and important safeguards.

The latest recorded complete Python regression run, performed during final
validation on 2026-12-12 with the fail-closed network guard and temporary
database isolation enabled, completed with **592 passed, 33 skipped, 268
passing subtests, and 0 failures**. Node.js is unavailable in the validation
environment; the 33 skips are the documented Node.js-dependent browser tests.
The earlier 563-passed/12-failed result below is historical and was resolved by
approved test-isolation and expectation corrections; it is not the current
baseline. See `TEST_BASELINE_ANALYSIS.md` for the chronological results.

The largest remaining modernization risks are:

1. **The application composition root is oversized:** `src/application/dashboard.py`
   is about 3,122 lines and owns session initialization, authentication, broker
   connection, navigation, workspace routing, and other orchestration. It is a
   high-risk change surface, not evidence that those workflows are unused.
2. **There are multiple scheduled-job definitions:** root
   `modal_worker.py` defines three scheduled jobs, while
   `src/services/equity_pipeline_modal.py` defines a daily single-pipeline
   schedule. README deployment instructions point to the latter; repository
   searches found no references to the root file. Confirm what is deployed
   before retiring either schedule.
3. **Dependency declarations drift:** `requirements.txt` and `pyproject.toml`
   specify different minimum Plotly versions (`>=5.24.0` and `>=5.0.0`).
4. **The migration target does not exist yet:** this repository contains no
   first-party REST API or Angular client. Existing Streamlit session state,
   IndexedDB and in-memory caches must be treated as intentional contracts,
   not incidental implementation details.

The README accurately calls out that F&O data/research is unavailable and that
the equity research and AI outputs are informational rather than personalized
investment advice. It also documents important data-quality gaps and storage
boundaries. No removal of trading, authentication, storage, risk, or background
processing code is recommended without tracing its callers and adding tests.

## Scope and evidence

Reviewed the repository layout, README, Python package and test inventory,
`pyproject.toml`, `requirements.txt`, root entry point, scheduler definitions,
GitHub Actions workflows, application composition, broker factory, storage
contracts/providers, integration services, key JEV rules, and representative
regression tests. The ignored `.env`, local database, browser/device data,
virtual environment, caches, and IDE state were not inspected for contents.
The existing unrelated worktree change is `.idea/wh-ai.iml`; it was left
untouched.

This is a repository implementation audit, not a live-provider contract
certification. Provider APIs, entitlements, rate limits, prices, and production
deployment state can change independently of this code.

## Implemented feature inventory

| Area | Implemented behavior | Primary code/evidence |
|---|---|---|
| Streamlit application | Root `app.py` adds `src/` to the import path and starts the dashboard. The dashboard owns authentication, session state, workspace routing and shared UI. | `app.py`; `src/application/dashboard.py` |
| User settings and identity | Profile/contact details, broker credentials, AI-provider configuration, risk preferences, optional OIDC sign-in and explicit consent for encrypted local persistence. Settings are device-local; portfolio/session information is not a durable user account vault. | `src/ui/user_settings.py`; `src/services/user_settings.py`; `src/storage/` |
| Broker connections | Upstox and Zerodha OAuth; Angel One credential/TOTP login; Dhan consent/token flow. Common adapter contract supports balance, holdings, quotes, mutual-fund capability and order operations; broker capabilities differ. | `src/brokers/factory.py`; `src/security/oauth.py`; broker tests |
| Home/portfolio | Account/cash and portfolio summaries, allocation and holdings views, broker refresh, scoped/full-portfolio analysis and diagnostics. | `src/features/home/`; `src/features/portfolio/`; dashboard |
| Equities/trades research | Yahoo daily market history and technical indicators, filters, scanner/table, market research, stock detail/context and watch/cart selection. Some screens use cached data and may display stale or unavailable provider results. | `src/features/equities/`; `src/features/trades/`; `src/features/analysis/` |
| Governed equity pipeline | Stage 0 universe/fundamentals; Stage 1 live quotes; Stage 2 local deterministic features and decisions; Stage 3 provider enrichment; Stage 4 explicitly triggered AI theses. Producer jobs publish cached snapshots for the scanner. | `src/services/stage*`; `src/services/equity_pipeline_job.py`; `src/services/pipeline_jobs.py`; `src/features/equities/pipeline.py` |
| Local stock context | Pydantic context assembled from Yahoo and optional Upstox data, technical calculations, news/financial sections and a local deterministic gatekeeper. Missing or stale data is intended to remain explicit. | `src/services/stock_context*.py`; `src/features/analysis/` |
| AI analysis | Multiple provider/model configurations, provider connection tests, scoped portfolio/workspace analysis, and a separate governed stock-thesis workflow. AI calls are explicit actions; the local stock context itself does not require an LLM. | `src/services/ai.py`; Stage 4 service; settings UI |
| JEV trade review and controls | Deterministic forward-chaining filters AI trade candidates, maintains an audit trail, calculates quantities within available cash/allocation limits, and rechecks buy constraints at execution. | `src/features/trades/rules.py`; `tests/test_jev_rules.py` |
| Cart/review | Session-only signed whole-share quantities and checkout/review; known holdings constrain sells. Cart estimates use saved prices and do not by themselves submit an order. | `src/features/cart/`; README cart workflow |
| Mutual funds | Broker-supplied holdings where supported; CSV import for providers without an MF holdings feed; NAV/return research and validation. | `src/features/mutual_funds/`; broker adapters |
| Notifications and help | Email and WhatsApp delivery helpers are called through application services; deterministic in-app help does not require an LLM. | `src/services/notifications.py`; `src/services/ai.py`; dashboard |
| Storage | Streamlit uses a browser IndexedDB component for settings/OAuth state; native runtimes use SQLCipher-backed SQLite. Shared equity-pipeline data uses optional Turso; in-memory fallback is process-local. | `src/storage/`; `src/services/database.py`; `src/services/cloud.py` |
| F&O | Navigation/workspace presence only; README explicitly says verified contract, option-chain, quote and margin feeds are not integrated, so the feature remains unavailable. | `src/core/constants.py`; dashboard; README |

### Functional requirements currently implied by implementation

- Users can connect a supported broker, inspect available portfolio data, and
  refresh account data without converting scanner output into orders.
- Unsupported broker capabilities and unpriced/unknown data must remain
  explicit; mutual-fund CSV import is a supported fallback for Angel One and
  Dhan.
- Users can review holdings, perform explainable historical equity/trade
  research, and stage proposed buys/sells in a session-only cart.
- AI use is user-triggered. Stage 4 stock theses require a valid quote, an
  unlocked instrument and a passing Stage 2 decision. A stale-but-valid quote
  can be used only with age caveats; missing/invalid quotes and circuit locks
  block the thesis.
- The scanner reads published snapshots; opening or polling the page does not
  initiate a full market-data refresh. Producer work is scheduled or explicitly
  triggered and uses bounded concurrency, caching and leases.
- Settings and OAuth callback state are device-local in Streamlit. Confidential
  fields are not persisted unless the user gives explicit encrypted-storage
  consent. Portfolio data, broker sessions and analysis results are session
  state, not a durable portfolio store.
- All analytical results need to preserve timestamps, source provenance,
  currency context and unknown values. Missing data must not be interpreted as
  zero, safe, or a passing risk check.

## Business rules and validation

The following are compatibility constraints for cleanup and migration. Treat
them as existing behavior to verify and preserve, not recommendations to change.

### JEV trade engine

`src/features/trades/rules.py` validates candidates before evaluation:

- Ticker must be in the known ticker map or supplied live-price set; entry and
  target prices must be finite and positive; confidence must be finite and from
  0 through 100. Duplicate tickers retain the candidate with the highest
  confidence.
- Default rule order is: daily-loss circuit breaker, weekday/time window,
  active-position cap, confidence threshold, capital allocation, and
  scarce-cash sector prioritization.
- Realized daily loss at or below **-3%** locks new buys for **24 hours**;
  active locks persist until expiry.
- New buys are restricted to **Monday–Friday, 09:45–15:00 Asia/Kolkata**.
- **Eight** active positions meets the cap and blocks additional buys.
- Default confidence threshold is **70%**. The rule engine supports user
  selection of rules for analytical filtering; execution guards independently
  recheck execution-sensitive constraints.
- Allocation is bounded by the user cap. With cash above **₹20,000**, eligible
  recommendations are equal-weighted; at or below that threshold the engine
  prioritizes an unheld sector, then confidence, and selects an affordable
  candidate.
- Realized loss is user-reported; README correctly notes that it is not a
  verified common broker P&L feed. The controls are app-side checks, not
  broker-side controls.

### Equity pipeline and stock-context guardrails

- Stage 0 instrument master is a current-universe snapshot, not historical
  delisting/suspension coverage. Fundamentals are refreshed from available
  public/provider feeds; unavailable fields remain unknown.
- Stage 1 batches Upstox quote keys (README: max 500 per request and three
  concurrent batches), caches snapshots, and allows explicitly marked stale
  data where policy permits.
- Stage 2 is deterministic and network-free once given its input snapshots.
  At least 50 history bars are required for scanner eligibility; 22 local
  technical indicators are computed. Configurable scanner defaults documented
  in README include price ₹20, spread 0.75%, daily volume 50,000, ADX 18,
  choppiness 61.8, Piotroski 4, Altman Z 1.81 and promoter pledge 25%.
- Investment classification is separate from the existing Jev technical
  `passed` decision. The documented short-term and long-term criteria, lender
  treatment, and 80%-of-available-checks rule are part of behavior; missing
  critical metrics must block or warn rather than be inferred.
- Stage 3 enrichment is best-effort, cache-backed and token-identity scoped.
  Provider coverage, option availability, rate limits and data omissions are
  not guarantees.
- Stage 4 is an explicit user action, gated by Stage 1/2, and cache/lease
  behavior prevents repeat AI charges on reruns where the context is unchanged.
  AI output remains informational, not order instructions.
- Circuit-band proximity, stale quotes, trading timestamps and corporate-action
  handling have explicit caveats in README. In particular, split/bonus events
  suppress only the technical-divergence rule, not other risk blocks.

### Cart, data display and validation

- Cart quantity is signed and whole-share: positive is buy and negative is
  sell. A known holding caps sells at owned whole shares; an unknown holding
  cannot be validated against that limit.
- Cart totals are estimates in quote currency only, exclude fees/taxes, and
  are shown only when prices and matching currencies are usable. No conversion
  is assumed.
- Missing metrics are not positive or negative assessments. Context/research
  values retain their own provenance; a newer context value takes display
  priority when both sources provide the same metric, without retroactively
  changing the separate research signal.
- Market research and scan results are explainable historical signals, not
  personalized advice. Scanner and cart review do not submit broker orders.

## Data flows and dependencies

### Interactive portfolio/settings flow

1. `app.py` loads `application.dashboard.main`.
2. Dashboard initialization selects an authenticated identity when OIDC is
   enabled; otherwise the local session/device context applies.
3. `services.user_settings` uses the repository contract and provider factory:
   browser IndexedDB in Streamlit, SQLCipher SQLite in native execution.
4. Broker adapters exchange credentials/tokens with the broker and retrieve
   supported account/holdings/quote data into Streamlit session state.
5. Workspaces call local analysis and provider services. Any AI/notification
   calls are initiated by application actions.
6. Browser writes are acknowledged through the Streamlit component bridge;
   OAuth state is short-lived and one-time. It is not a cloud portfolio store.

### Scheduled equity-data flow

1. Stage 0 obtains the current Upstox instrument master and Yahoo macro batch,
   establishes the NSE/BSE equity universe and queues fundamentals.
2. History sync and Stage 1 obtain/cache daily candles and quotes.
3. Stage 2 computes local features and decisions from supplied cached inputs.
4. Stage 3 fetches prioritized enrichment; Stage 4 runs only after a user action.
5. Producer publishes a complete scanner batch to Turso and switches its active
   pointer; leases/jobs avoid concurrent duplicate work.
6. The Streamlit scanner reads the active cached snapshot and retains UI state
   in the current Streamlit session.

### Storage boundaries

| Data | Current persistence | Migration constraint |
|---|---|---|
| User settings / consent | Browser IndexedDB in Streamlit; SQLCipher SQLite in native runtime | Preserve device-local operation and consent semantics; do not make a shared server DB the default for secrets. |
| OAuth state/context | Short-lived browser storage or encrypted SQLCipher record | Preserve one-time consume, expiry, state digest and encrypted callback credentials. |
| Portfolio, broker token, AI results, cart | Current Streamlit session | Not durable today; explicit product decision required before persisting or synchronizing. |
| Scanner, fundamentals, quotes, history, enrichment, pipeline jobs | Turso when configured; process memory fallback | Keep pipeline cache distinct from user/account data. Local fallback is not durable or shared across processes. |
| UI controls and scanner filter/selection | Browser component/session state, mostly ephemeral | Decide which controls require reload persistence before assigning NgRx state. |

README lists nine Turso tables: `equity_universe`,
`equity_pipeline_leases`, `equity_fundamentals`, `daily_equity_history`,
`equity_stock_enrichment`, `equity_ai_theses`, `pipeline_jobs`,
`equity_scanner_meta`, and `equity_scanner_features`.

## External integrations and API contracts

There is **no first-party HTTP/REST API** in the current application. These are
outbound contracts or the browser component boundary:

| Integration | Current contract/use | Data and constraints |
|---|---|---|
| Upstox | OAuth, official Python SDK plus REST/market-data endpoints; instrument master, quotes, candles, holdings/MF, enrichment | Account/app credentials and tokens; app limits batch/concurrency and caches data. V3 `full_d30` requires entitlement. |
| Zerodha/Kite | OAuth/token exchange and broker adapter APIs for account/holdings/orders/MF | Access token expires daily; callback URL must exactly match registered URI. |
| Angel One SmartAPI | API key, account ID, password and TOTP login; supported account/portfolio operations | Account-specific credential set; MF feed unavailable in this app. |
| DhanHQ | Consent/auth plus REST adapter and instrument master | Client ID/API credentials are account-bound; callback lacks state; static-IP/eligibility restrictions apply to some order paths; MF feed unavailable. |
| Yahoo Finance (`yahooquery`, `yfinance`, direct chart requests) | Daily prices/history, fundamentals, options/news where available, macro data | Public/delayed and potentially incomplete/throttled. The documented cache TTL is 15 minutes for interactive equity/trade history; provider absence is not a clean result. |
| Gemini and OpenAI-compatible providers | Gemini SDK; provider-specific and OpenAI-compatible HTTP requests; user-supplied API key/model/base URL | Calls may incur cost/quota; AI use is user initiated and outputs are bounded/validated for applicable thesis flow. |
| Turso/libSQL | HTTPS Hrana `/v2/pipeline`; parameterized SQL statements and JSON typed bind/result values | Shared market-pipeline cache/jobs, never browser-held portfolio credentials. Configured by operator URL/token. |
| Browser IndexedDB | Custom Streamlit component request/response messages for get/put/delete/consume/device ID | Device-local settings and OAuth state; encrypted confidential payloads use browser Web Crypto. |
| SQLCipher / OS keychain | Native storage; encrypted SQLite and existing tables | Native-only settings/OAuth storage; uses `sqlcipher3`, not stdlib SQLite. |
| Resend / Twilio WhatsApp / SMTP | Resend email endpoint; Twilio Messages API; TLS SMTP fallback | Operator-managed delivery secrets and user contact destination. No SMS contract is documented. |
| Streamlit OIDC | Streamlit `[auth]` configuration and login/logout | Optional; required for shared deployment isolation, but does not make session portfolio data durable. |

Before migration, convert the outbound integration rows into versioned
provider-specific DTOs and contract tests. Do not expose broker secrets or raw
provider responses through a new REST API. Any order endpoint must preserve
existing explicit user action, adapter capability checks, and JEV execution
guards.

## README comparison and verified gaps

### Accurate or substantially aligned

- Source layout, supported brokers, local/browser settings, session-only
  portfolio state, encryption consent, OIDC caveat, scanner stages, missing-data
  treatment, user-triggered AI, F&O limitations, and cost/provider caveats are
  described in detail.
- README explicitly documents that F&O contract/quote/margin feeds are
  unverified and the feature is unavailable. The absence of a full derivatives
  feature package is therefore not evidence of an accidentally deleted feature.
- README calls out that local rules are app-side guardrails and do not control
  trades made outside the app.

### Drift, ambiguity, or incomplete coverage to resolve

- **Scheduler duplication:** `modal_worker.py` contains Stage 0, frequent
  Stage 1/2, and periodic Stage 3 Modal schedules. The separately documented
  `src/services/equity_pipeline_modal.py` schedules
  `services.equity_pipeline_job.run_pipeline` once daily. The latter is the
  documented deploy target; repository searches found no caller/deployment
  reference for the root scheduler. Confirm the live Modal app, secret name and
  deployment command before labelling the root file obsolete or deleting it.
- **Dependency source drift:** Plotly minimum version differs between
  `requirements.txt` and `pyproject.toml`. README's normal install uses `uv
  sync`, whereas GitHub Actions use `pip install .`; those routes can resolve
  different dependency sets.
- **Regression documentation:** README intentionally does not carry a local
  test-run status; the current result is maintained in
  `TEST_BASELINE_ANALYSIS.md`. The 12 failures listed in the initial baseline
  below are historical and were resolved during approved test-only remediation.
- **No internal service/API contract:** README correctly presents a Streamlit
  app, not an HTTP API, but the eventual REST boundaries and DTOs still need a
  separate approved migration design.
- **Legacy labels:** `LegacyAppNavigation` looks like cleanup by name but has
  live references in `dashboard.py`; do not remove it without migration tests.

## Missing, incomplete, obsolete and cleanup candidates

### Confirmed incomplete / intentionally unavailable

- F&O research/scanning is not implemented as a verified end-to-end feature;
  displayed option data in stock context does not amount to a verified F&O
  trading workflow.
- Fundamental classification inputs (quarterly growth, multi-year CAGR/OCF to
  PAT, lender metrics, promoter pledge, point-in-time filings) are not
  consistently available from public feeds. Missing critical values remain
  unknown/blocked.
- Intraday context requires a fresh entitled Upstox D30 stream; daily snapshots
  do not provide equivalent intraday assurance.
- Yahoo/provider snapshots can be delayed, incomplete, rate-limited or stale.
  The current app has no exchange holiday calendar for candle backfill.
- There is no durable portfolio/account history or first-party REST service.

### Candidates for approval-gated cleanup

| Candidate | Evidence | Safe next action |
|---|---|---|
| Root `modal_worker.py` | Scheduler duplicates a different active/documented Modal deployment; no repository references found. | Verify deployed scheduler and any out-of-repository deploy instructions, then remove or archive only with explicit approval and scheduler tests/docs. |
| Dependency manifest duplication | `requirements.txt` and `pyproject.toml` drift on Plotly minimum; project uses both uv and pip installation paths. | Choose one canonical dependency source and generate/validate the other; preserve the currently supported install paths. |
| Dashboard orchestration concentration | `dashboard.py` owns several unrelated entry-point responsibilities and exceeds 3,000 lines. | Add focused tests, then extract one cohesive boundary at a time (session/auth, broker flow, routing); no bulk rewrite. |
| Compatibility exports / legacy navigation | Compatibility imports and legacy labels exist; at least `LegacyAppNavigation` is still referenced. | Build a reference/call graph before any removal; test public imports and old navigation mappings. |
| Build/runtime artifacts | Repository tree contains local bytecode, egg metadata, caches and local runtime artifacts; `.env` is ignored. | Keep these out of source cleanup decisions; verify tracking/ignore status and clean only specifically approved generated files. |

No source function or business workflow is classified as confirmed unused by
this audit. Absence of a direct UI reference is insufficient proof for
scheduled jobs, provider adapters, compatibility APIs, or reusable services.

## Initial regression baseline and known test failures

Command run: `venv\Scripts\python.exe -m pytest -q` (Python 3.14 environment,
while `pyproject.toml` declares Python `>=3.12`).

**Initial result:** 563 passed, 12 failed, 33 skipped, 268 subtests passed.
This was the pre-remediation baseline; subsequent test-only remediation and the
latest verified result are documented in `TEST_BASELINE_ANALYSIS.md`.

- Five market-research `AppTest` cases and one holdings `AppTest` case reach
  the custom equities table and report
  `StreamlitAPIException: Component 'equities_scan_table' is not registered.`
- Two broker/settings tests fail: one raises `KeyError: 'broker_profiles'`,
  while another receives an empty API key instead of the expected value. Two
  OAuth callback tests receive `None` tokens instead of the expected values.
- A holdings table test expects a different data shape/column set than the
  rendered table.
- The browser alignment test's Edge `--dump-dom` subprocess timed out at its
  45-second limit.

These are not all proven to be product defects: custom-component test setup,
test expectations, runtime version and browser environment need triage. The
failures do establish that the current test suite cannot yet certify all
interactive workflows. Keep every failure visible while fixes are approved;
do not hide or weaken assertions merely to produce a green run.

## Python-to-Java/Angular/NgRx migration readiness

| Current component | Likely future boundary | Notes and preservation requirements |
|---|---|---|
| `core.config`, `core.constants` | Spring configuration/properties and shared typed contracts | Move secrets to deployment secret management; centralize timezone, timeouts, thresholds and provider settings. |
| `brokers.factory` and adapters | Spring broker-provider ports/adapters; account and order services | Keep provider capability differences, OAuth one-time state, token expiry and order authorization explicit. |
| `features/trades/rules.py`, Stage 2 gatekeeper | Pure Java domain services with deterministic unit tests | Port thresholds and unknown-data semantics exactly; keep audit trails and execution-time rechecks. |
| `services/stock_context*`, feature research | Spring application/domain services behind provider ports | Preserve provenance, timestamps, currencies, warnings, and cache TTL semantics; keep LLM calls outside deterministic gates. |
| `services/stage*`, pipeline jobs | Spring scheduled/worker services; durable job/lease abstraction | Preserve bounded work, retries, rate limits, atomic publication, leases and local operation without Turso where currently supported. |
| `services/cloud.py`, storage providers/repositories | Persistence ports with browser/local implementation and optional shared market-data store | Do not merge per-device private settings into shared Turso. Plan encrypted local storage and offline behavior before choosing server persistence. |
| `features/home/equity_portfolio.py` | Framework-independent portfolio application/domain service | Pure holding/research mapping and Home rebalance sizing; preserve existing inputs, outputs, and exact sizing rules. |
| Streamlit workspaces / component | Angular routes and feature components | Home, Equities, Trades, F&O-unavailable state, Mutual Funds, Cart and settings are routes/features. Preserve all placeholders and disabled-state explanations. |
| Session state | NgRx only for genuinely cross-component UI/application state | Candidate state: selected workspace/account, current portfolio view, filters/sort/page/selection, cart, analysis and loading/errors. Keep credentials/tokens out of persisted NgRx/browser storage; transient server/session state needs an explicit auth/session model. |
| No current HTTP API | Spring REST API designed after DTO/service contracts are approved | Candidate resources: broker connection/callback, account snapshot/holdings, research/scanner snapshot, analysis request/result, settings, cart/order review and diagnostics. Separate user/account data from public/shared market cache. |

Local-first needs clarification in the migration design: today user settings
are browser/device local, native settings use encrypted SQLite, portfolio and
analysis are session-only, and scanner cache is optional Turso with a
process-memory fallback. A Spring service that silently centralizes credentials,
portfolio snapshots or private history would change both privacy and operating
cost.

### Cost and deployment constraints

- Preserve the cache-first scanner; user page loads should not fan out into
  thousands of provider requests.
- Preserve explicit AI triggers, bounded concurrency, short-lived cache keys,
  and one-way credential fingerprints to avoid repeat API charges.
- Keep shared Turso storage optional for pipeline snapshots and keep user data
  separate. The no-Turso fallback is process memory and is neither durable nor
  cross-process.
- Keep daily/weekly job scheduling separated from interactive request handling.
  Confirm which Modal schedule is production before migrating it.
- Hosting, market-data access, broker entitlement, AI, messaging and email have
  provider quotas/possible costs; free tiers do not guarantee uptime.
- Browser keepalive automation can incur CI/Playwright cost and does not
  override host sleep policies. Avoid introducing always-on service costs
  without a measured requirement.

## Proposed approval-gated work

1. **Stabilize tests first:** investigate the custom component registration and
   the stale broker/settings/holdings expectations; separately classify the
   Edge timeout. Add or repair narrow regression coverage without weakening
   existing safety assertions.
2. **Resolve operational ambiguity:** confirm the deployed Modal file, schedule,
   secret name and job responsibilities; then update documentation and retire
   only the proven-unused scheduler with approval.
3. **Normalize dependency metadata:** agree the canonical dependency source,
   align Plotly and verify both documented install routes. Do not remove
   supported packages without import/reachability and workflow evidence.
4. **Create targeted characterization tests** for user settings consent, OAuth
   callback consume-once behavior, broker capability handling, JEV execution
   blocks, missing-data gates, cart limits and pipeline atomic publication
   before modifying those boundaries.
5. **Refactor incrementally:** after approval, extract cohesive services from
   `dashboard.py` and consolidate duplicated logic only where call sites and
   equivalence tests prove identical behavior. Avoid a broad rewrite.
6. **Keep the migration as a separate phase:** approve DTOs, REST ownership,
   authentication/tenant isolation, NgRx persistence policy and local-first
   storage before starting Java or Angular implementation.

## Phase 4 cleanup status

The approved Phase 4 pass reviewed the README, test baseline, Python package,
entry points, compatibility exports, and scheduler definitions, and ran
repository-wide static import/reference scans across the 84 Python source
files. Confirmed cleanup removed the unused `re` import from
`src/features/analysis/panel.py`, plus unreferenced private helpers
`_scan_row_tooltip` and `_why_tags` from `src/features/equities/scanner.py` and
`_ticker_universe` from `src/services/ai.py`. Exact-name searches across source
and tests found no callers or dynamic references; the helpers were not
exported. No referenced application workflow, public integration, scanner
calculation, feature, scheduler, dependency, financial rule, or storage
behavior was removed or changed.

The 575-passed/0-failed baseline was re-run after this cleanup; the current
result and skip accounting are recorded in `TEST_BASELINE_ANALYSIS.md`.
Remaining candidates are intentionally deferred: deployment ownership of the
two Modal schedules is unresolved, dependency manifests have divergent Plotly
minimums and need a deliberate canonical-source decision, and extracting
dashboard responsibilities needs separate characterization tests. Generated
artifacts and local runtime data were not inspected, opened, or deleted.

## Phase 5 architecture simplification status

The first incremental extraction moved Home rebalance sizing arithmetic from
`src/features/home/workspace.py` into pure helpers in
`src/features/home/equity_portfolio.py`. The helpers receive resolved numeric
inputs and have no Streamlit, storage, broker, or network dependencies. The
Home workspace remains responsible for session state, resolving portfolio
positions, creating cart records, and displaying Streamlit feedback. This
creates a narrow Spring Boot service/domain boundary candidate without changing
cart behavior or introducing a migration abstraction.

The existing sizing semantics are retained: ADD budget is capped by available
cash and 5% of portfolio value, divided by the number of ADD recommendations;
ADD orders are whole shares rounded down and non-positive prices produce zero;
TRIM is 25% of the holding rounded down, with a one-share minimum for nonzero
holdings, capped at the holding quantity. Focused regression tests cover these
rules and zero-price/zero-count/small-holding cases. The NgRx mapping remains
limited to UI state such as the active portfolio view and staged cart; sizing
remains deterministic server/domain logic. Credentials and tokens must not be
persisted in NgRx.

This batch did not change database schemas, API/data contracts, financial rules,
dependencies, deployment configuration, or integrations. Current service
boundaries to expand only with characterization coverage include broker
adapters, research and AI orchestration, deterministic trade/JEV gates, and
pipeline job/lease handling. Further extraction should keep presentation,
application orchestration, domain calculations, and infrastructure separate
without duplicating existing framework-independent helpers.

The next behavior-preserving batch separated three more deterministic
transformations from Streamlit-facing modules:

- `build_portfolio_holding_rows` and its number/ticker/text normalization moved
  from `features/analysis/holdings.py` to `features/portfolio/holdings.py`.
  The existing analysis-module import remains as a compatibility re-export.
- `matches_scanner_filters` moved from the mixed UI/provider
  `features/equities/market_data.py` module to `features/equities/filtering.py`.
  Both the scanner and the old market-data import path continue to resolve to
  the same function.
- Indian ISIN format/checksum validation moved from `features/equities/scanner.py`
  to `features/equities/identifiers.py`; the scanner retains its private
  compatibility alias.

Characterization coverage includes each portfolio asset class, signed equity
holding normalization, filter thresholds and optional relative-volume/ATR
conditions, ISIN format/checksum rejection, and prior exchange-master identity
mapping/fallback behavior. No calculation, threshold, ordering, output shape,
or error behavior was intentionally changed. Portfolio allocation and trading
gate logic are already in framework-independent modules; AI/provider response
handling was left in its provider integration boundary. The validated batch
result is recorded in `TEST_BASELINE_ANALYSIS.md`.

Scanner result-to-component payload construction still lives with the scanner
and table UI. Extract it only after its presentation schema, ordering, and
selection/cart metadata have dedicated characterization tests.

The next focused extraction moved Home trading-position calculations
(`Gross_Exposure`, signed `P&L`, `Returns_%`, and `Allocation_%`) from
`features/home/workspace.py` into `features/portfolio/positions.py`. The helper
operates on a DataFrame and aggregate investment total, returns a copy, and has
no Streamlit, broker, storage, or provider dependency. The renderer retains
session access, exchange/instrument eligibility, and table presentation.
Characterization coverage was run against the existing rendered table before
moving the calculations and covers long and short rows, zero-investment
returns, zero-total allocation, exact percentage values, and input immutability.

Trading risk rules in `features/trades/rules.py` are already a deterministic
framework-independent boundary and were left unchanged. Portfolio aggregate
metrics and the previously extracted scanner filtering/identifier helpers are
also already separated. AI response handling remains intertwined with
provider-specific contracts, while scanner-to-table transformations carry
component schema and cart-selection metadata; those are not extracted until
provider-neutral behavior or presentation contracts have dedicated evidence.
Potential future Spring service boundaries remain candidates, not a finalized
target architecture.

The deterministic JSON response-processing path in `services/ai.py` was then
extracted to `services/ai_response.py` as
`normalize_portfolio_analysis_response`. It validates the existing analysis and
assessment schema, applies the legacy assessment default, removes the optional
`scenarios` field, validates and filters trade targets against supplied live
prices/candidates, computes the existing risk/reward output, and preserves the
existing rejection note and provider-specific error text. `ask_llm_agent`
continues to own credentials, prompts, model/provider selection, network calls,
and provider-specific response-envelope extraction. No AI provider calls,
recommendation rules, financial formulas, or risk thresholds were changed.
Characterization and regression results are recorded in
`TEST_BASELINE_ANALYSIS.md`; the full suite remained green with all existing
Node.js-dependent skips accounted for.

Remaining AI migration-readiness work includes characterizing provider envelope
contracts separately from deterministic response validation. Scanner
result-to-component payload construction is now isolated, with its presentation
schema and ranking behavior covered by regression tests. No target architecture
has been finalized and no Java/Angular code was introduced.

The deterministic scanner results path was extracted to
`features/equities/results.py`. It now contains `build_scan_table_payload`,
indicator-value formatting/tone helpers, the table's signal-rank metadata, and
Stage 4 AI shortlist normalization and ranking. Compatibility imports remain in
`features.equities.scanner` and `features.equities.pipeline`, so existing
callers and import paths continue to work. Ranking retains confidence-descending
order, case-folded ticker tie-breaking, stable exact ties, the existing
confidence bands, invalid/non-finite score omission, and result field shapes.
Table payload transformation retains row order, score/tone presentation,
listing/currency mapping, missing-value handling, and sorted dynamic raw fields.
No Stage 0–4 orchestration, indicator calculations, filtering thresholds, or
risk rules moved or changed. Characterization and post-change results are in
`TEST_BASELINE_ANALYSIS.md`.
