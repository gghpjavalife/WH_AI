# GGHP Final Python Cleanup and Migration Readiness

## Executive assessment

GGHP is a useful, regression-tested Python reference implementation, but it is
not yet a complete migration specification. The latest recorded full-suite
baseline is **592 passed, 33 skipped, 268 passing subtests, and 0 failures**.
The 33 skips are Node.js-dependent browser tests; Node.js is unavailable in the
final validation environment, so they were accounted for but not executed.
`AUDIT.md` and the opening summary of `TEST_BASELINE_ANALYSIS.md` have been
updated to identify the latest result.

**Recommendation:** broad Python cleanup can stop. Preserve the current code as
the behavioral reference and avoid further structural change unless it closes
one of the migration blockers below. Do not start migration implementation
until identity/session/persistence behavior, real-browser coverage, and
scheduled-job ownership are resolved. This recommendation does not mean every
deployment or integration contract has been verified.

Final validation ran the complete Python test suite with the repository's
fail-closed network guard and temporary-database isolation active:
**592 passed, 33 skipped, 268 subtests passed, 0 failed** (one third-party
deprecation warning). Node.js was unavailable, so the 33 browser-dependent
skips remain. No persistent database or external service was accessed. This
validation changed no application code, tests, configuration, or dependencies.

## Prioritized remaining checklist

### Must fix before migration

- [ ] **Specify identity, session, and persistence semantics.** Document which
  information is session-only, browser/device-persistent, encrypted, or
  one-time. Preserve the current distinction between Streamlit IndexedDB
  storage and native SQLCipher storage, including encryption, explicit consent,
  user scoping, OAuth callback-state expiry/one-time consumption, and cleanup
  behavior. Decide the intended persistence contract before designing
  replacement APIs or state.
- [ ] **Verify browser behavior before replacing its storage/UI boundary.** Run
  and account for the 33 Node.js-dependent skipped tests in an environment with
  the required runtime. They cover browser/IndexedDB-dependent behavior, which
  mocked AppTests do not establish. Keep these tests or provide equivalent
  browser-level regression coverage before changing the bridge or storage
  semantics.
- [ ] **Establish the deployed scheduled-job inventory.** There are distinct
  Modal definitions in root `modal_worker.py` and
  `src/services/equity_pipeline_modal.py`, plus scheduled GitHub Actions
  workflows. Their job definitions and secret names differ. Confirm which
  schedules are deployed, their ownership, timing, inputs/outputs, and
  credentials before consolidating or retiring any. The available evidence
  does not establish that any of them is obsolete.
- [ ] **Confirm shared-deployment authentication and tenant isolation.** Login
  is disabled by default (`WEALTH_HOME_REQUIRE_LOGIN=false`). The README
  correctly warns that unauthenticated settings are session/browser scoped and
  are unsuitable for shared-user isolation. Define and verify the OIDC,
  tenant-identity, logout, and data-isolation contract for any shared
  deployment before migration.

### Recommended improvement

- [x] **Update stale audit and baseline summaries.** The executive summaries now
  state the latest 592 passed / 33 skipped / 0 failed result; earlier results
  remain historical.
- [x] **Document the custom read-only broker behavior.** The README now records
  its allow-listed HTTPS host, GET-only behavior, session bearer token,
  unsupported orders, and lack of verified ATR data.
- [ ] **Choose and document a dependency-manifest source of truth.**
  `pyproject.toml` and `requirements.txt` differ on the Plotly minimum
  (`>=5.0.0` versus `>=5.24.0`). `pyproject.toml` also makes Streamlit a
  required dependency, so installing the project for worker jobs includes UI
  dependencies. README guidance, lockfile usage, and CI/worker installation
  paths should be reconciled deliberately; no dependency change is proposed
  here.
- [ ] **Keep separating UI, orchestration, domain, and infrastructure at
  high-value seams.** `src/application/dashboard.py` remains a large
  composition root for initialization, authentication, broker connection,
  navigation, and workspace routing. `src/features/equities/pipeline.py`
  remains a large Stage 0–4 module combining Streamlit/session state,
  orchestration, storage/service calls, and transformations. These are
  migration risks, not grounds for a broad rewrite. If future changes are
  needed, characterize one narrow behavior at a time and preserve public
  imports.
- [ ] **Make non-Streamlit boundaries explicit where they are currently
  conditional or mixed.** Pure helpers now exist in portfolio, equity
  filtering/results, Home sizing, and AI response normalization. However,
  `features/equities/market_data.py` and
  `features/analysis/fundamentals.py` mix Streamlit caching with provider or
  calculation behavior, and `services/stage1_live_pulse.py` dynamically uses
  Streamlit session state. Treat these as adapters/orchestration until their
  responsibilities are separated and characterized; do not assume all current
  feature/service modules are framework-independent.
- [ ] **Maintain explicit integration contracts.** Broker OAuth and data
  providers, Yahoo Finance, AI providers, Turso cache/lease services, and
  optional email/WhatsApp delivery remain external boundaries. The test suite
  is deliberately isolated and provides meaningful deterministic coverage, but
  it does not prove interoperability with live providers or deployment secrets.
  Record request/response shapes, retry/rate-limit behavior, cache semantics,
  failure handling, and credential ownership at these boundaries before
  implementing replacements.
- [ ] **Retain compatibility exports as supported interfaces.** Compatibility
  imports remain in analysis/scanner/pipeline/dashboard modules after
  extractions. Preserve them during migration or remove them only after
  reference and caller analysis. This review found no additional business-logic
  module with sufficiently verified evidence to classify as obsolete.

### Safe to defer

- [ ] Further extraction of deterministic logic that is already covered by
  characterization tests, unless it directly reduces a migration blocker.
- [ ] Replacing all Streamlit components or finalizing Spring Boot,
  Angular/NgRx, or deployment architecture. This audit documents boundaries;
  it does not define the target architecture.
- [ ] Removing compatibility shims or consolidating the scheduled jobs before
  caller/deployment evidence exists.
- [ ] Removing any additional code as “unused.” No new deletion candidate was
  confirmed by this readiness review.

## Critical functionality and regression coverage

The current Python tests provide useful coverage across:

- Portfolio/holdings transformations and Home metrics, along with broker
  settings and callback behavior in the portfolio/AppTest coverage.
- Deterministic trade/JEV risk rules and portfolio sizing behavior.
- Equity scanner stages, filtering, result payloads/ranking, snapshots, cache
  behavior, background work, and job entry points.
- AI response normalization and validation without requiring provider calls.
- Storage architecture, user settings, encrypted SQLCipher initialization, and
  test-scoped network/database isolation.
- UI navigation and selected Streamlit AppTest workflows.

This coverage supports using the Python implementation as a behavioral
reference for deterministic rules and tested UI paths. It does **not** establish
real-browser IndexedDB behavior for the 33 skipped tests, production OAuth/OIDC
configuration, live-provider compatibility, or which scheduled jobs actually
run in production. Those distinctions should remain visible in any migration
parity checklist.

## Remaining architecture and integration risks

| Area | Current evidence | Migration concern |
|---|---|---|
| Streamlit coupling | Dashboard and equity pipeline combine UI, session state, and orchestration; market-data/fundamentals modules mix caching and provider/calculation work. | Keep UI/session state out of reusable domain services; preserve the Stage 0–4 workflow and existing rules while extracting only verified seams. |
| Storage and local-first behavior | Streamlit uses browser IndexedDB; native runtime uses SQLCipher. Sensitive browser records use Web Crypto, and native confidential records retain Fernet over SQLCipher. OAuth state is short-lived; portfolio/broker session and AI results are not durable restoration data. | Define data ownership, browser/device persistence, consent, encryption, key management, cleanup, and atomic one-time OAuth-state behavior before selecting replacement storage. |
| Identity and security | OIDC is optional and disabled by default; the README warns against shared-user deployment without it. Browser/device encryption does not protect against access to that same browser profile/device. | A migration must not turn session-scoped data into shared server data accidentally. Authentication, tenant scoping, credential handling, logout, and key lifecycle need explicit acceptance criteria. |
| External services | Broker APIs/OAuth, Yahoo Finance, AI providers, optional Turso, Resend, and WhatsApp integrations are present. | Preserve explicit user-triggered actions, timeout/retry/rate-limit behavior, provider-specific contracts, secret handling, and safe diagnostics. Tests use isolation/mocks rather than live integration checks. |
| Scheduled processing | Modal and GitHub Actions contain scheduled producer definitions with differing responsibilities/configuration. | Deployment ownership, cadence, idempotency, leases, checkpoints, and secret names are not safe to infer from source alone. |
| First-party API | No first-party REST API or Angular client exists in this repository. | API boundaries and transport contracts still need to be specified separately; do not treat Python module boundaries as finalized REST endpoints. |
| Packaging/deployment | `pyproject.toml`, `requirements.txt`, and `uv.lock` coexist; README and workflow installation paths differ. | Reproducible runtime/worker environments and the canonical manifest need a deliberate decision before deployment migration. |

## Future boundary map (not a target architecture)

The existing pure helpers and characterized rules are the strongest candidates
for direct behavioral mapping: portfolio calculations and normalization,
equity filters/identifiers/result ranking, Home sizing, AI response
normalization, and deterministic trade/JEV rules. Existing broker, market-data,
AI-provider, storage, and scheduled-job modules are integration or orchestration
boundaries, but several still depend on Streamlit or combine responsibilities.
Treat these as discovery points only; do not infer a final service/API design
from their current file layout.

For Angular/NgRx parity, inventory the actual user-visible navigation,
selected workspace/view, scanner selections and filters, staged cart, and
settings forms. Keep server secrets, broker tokens, AI credentials, portfolio
records, and risk decisions out of client state unless their existing
security/persistence contract explicitly allows the relevant data. This report
does not prescribe persistence of state that is currently session-only.

## Cleanup stop decision

**Python cleanup can stop at the current regression-tested baseline.** The
remaining issues are primarily migration contracts, unverified browser behavior,
deployment ownership, and documentation/packaging decisions—not evidence that
the Python application needs a broad cleanup pass. Preserve the green baseline,
avoid speculative dead-code removal, and close the “Must fix before migration”
items before implementing the new stack.

## Final validation and freeze decision

- **Regression:** `venv\Scripts\python.exe -m pytest -q -rs` — **592 passed, 33
  skipped, 268 subtests passed, 0 failed**, with one deprecation warning from
  the installed Google GenAI package. The test-scoped network guard and
  temporary SQLCipher path checks remained active.
- **Skipped tests:** all 33 are Node.js-dependent browser/IndexedDB tests.
  `-rs` verified the exact accounting: 24 browser-table cases in
  `test_context_table_filters.py`, 7 in `test_stock_panel_ratings.py`, 1 in
  `test_cart_workspace.py`, and 1 browser-bridge case in
  `test_storage_architecture.py`. Node.js is unavailable in this environment,
  so none were executed. Their skip conditions were not changed.
- **Business behavior:** this final validation made no production-code,
  calculation, authentication, schema, storage, dependency, or configuration
  changes. Earlier approved extraction changes remain covered by the complete
  passing suite and their characterization tests.
- **Documentation:** audit and baseline summaries now identify the latest
  result; the README now documents the custom read-only broker adapter.
- **Unresolved mandatory decisions:** identity/tenant and persistence semantics
  for the future stack; real-browser validation before replacing the browser
  bridge; deployed ownership and configuration of the Modal/GitHub scheduled
  jobs; and shared-deployment authentication/isolation. Packaging source of
  truth and exhaustive provider wire contracts also remain unresolved.
- **Git checkpoint:** `7f022406077d300b48db8cd9043dcaf4722beff9`
  (`chore: checkpoint validated Python reference baseline`). The checkpoint
  contains the 28 reviewed project files only; the unrelated
  `.idea/wh-ai.iml` worktree modification is excluded.

**Final status: BLOCKED — Python regression baseline verified; full freeze
withheld.** The applicable migration/readiness blockers above remain unresolved,
and the 33 browser tests could not run because Node.js is unavailable. The
passing Python suite alone is not sufficient evidence to mark the baseline
fully frozen under the requested criteria.
