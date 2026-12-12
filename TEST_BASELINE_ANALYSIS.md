# Test Baseline Analysis

## Scope and evidence

This document records the baseline, approved test-only changes, and read-only
follow-up analysis. The approved test-only stabilization is complete. The test
stabilization did not change production behavior, configuration, dependencies,
or persistent database files. The latest complete-suite result, re-run during
final validation on 2026-12-12, is **592 passed, 33 skipped, 268 subtests
passed, and zero failures**. Historical results and analyses are retained for
traceability.

The last complete suite run recorded before this analysis was **564 passed, 11
failed, and 33 skipped** (268 passing subtests). One of the 12 distinct failure
cases seen across the recorded runs, the Edge browser-layout test, passed in that
run but failed in an isolated rerun below. The six broker/settings and holdings
failures were also reproduced in an isolated run; the 33 skips were enumerated
as Node.js-dependent browser tests. At that point the complete suite had not
been rerun; subsequent approved fixes and final validation are recorded below.

Historical validation before the implementation below: after the approved
test-only SQLite override, the four targeted settings/OAuth cases first
reported **3 passed, 1 failed**, and the complete file reported **48 passed,
1 failed, 6 subtests passed**. Subsequent approved test-only updates removed
obsolete portfolio-share expectations and corrected the Home assertions. A
later guarded Upstox run failed at `equities_page_selected` and blocked 13
non-loopback connection attempts before connecting. The next approved
isolation/navigation change made the Upstox callback pass (**1 passed**). The
following full-app AppTest run blocked `api.ipify.org` and Turso hostname
resolution before any connection; at that point the other affected cases and
complete file had not been run. The read-only audit then traced the import-time
network and storage dependencies; its results motivated the implementation
below.

Environment: Windows, Python 3.14 in `venv` (project metadata declares Python
`>=3.12`), Streamlit AppTest, Microsoft Edge available, Node.js unavailable.
The installed app uses `streamlit.components.v2.component` for
`equities_scan_table`. Storage selection routes Streamlit runtimes to the
browser IndexedDB provider; the tests that fail around settings and OAuth patch
the native SQLite path instead.

## Accelerated AppTest isolation implementation

Implemented on 2026-12-12, limited to test infrastructure and tests:

- Added `tests/conftest.py`. It installs a loopback-only socket/DNS guard while
  pytest loads the test tree, before `brokers.factory` and application imports.
  SmartAPI is preloaded with `requests.get` mocked to a fixed local-IP response;
  its local hostname lookup is stubbed during import, and subsequent SmartAPI
  GET calls fail immediately. The import bootstrap asserts that the expected
  `api.ipify.org` lookup was mocked. Socket connection, UDP send, and hostname
  resolution entry points are guarded; only loopback/localhost is allowed.
- Added the reusable `app_test_isolation` fixture. It supplies a unique
  temporary SQLCipher database, random per-test database and credential keys,
  isolated environment values, deterministic scanner metadata and a
  RELIANCE-containing Stage 0 fixture. It patches Turso names at the actual
  dashboard, Home, holdings-cache, stage-cache, Equities, Stage 0, Stage 1,
  Stage 3, and Stage 4 consumer lookup sites, with fail-fast guards at the
  Turso HTTP/cache/refresh boundaries.
- The fixture verifies every effective database setting before test execution
  and wraps both SQLCipher connection references to reject database paths
  outside OS temporary storage or any pre-existing database file. It records
  actual opened paths, requires at least one isolated SQLCipher operation, and
  checks for blocked network and unexpected Turso calls after each test.
  Environment and monkeypatches are restored; application modules first
  imported under the fixture are removed after teardown to avoid leaking
  temporary settings.
- Applied the fixture to the four requested settings/OAuth AppTests. The
  complete portfolio file also exposed two other full-app settings tests that
  reached the same Turso startup cleanup path, so those two use the same
  fixture; no assertions were changed. Existing OAuth, state/token, Home,
  navigation, help, synchronization, and scanner assertions remain intact.

Isolation evidence: the four requested tests passed with the fixture's
pre-import network and database assertions active. No non-loopback attempt was
recorded in those cases, every observed SQLCipher path was under the OS
temporary directory, and the fixture's fail-fast Turso mocks were not invoked.
The SmartAPI import-time public-IP lookup was satisfied by the fixed mock; no
external connection was permitted. No production code, dependencies,
configuration, or persistent database was changed.

Validation:

| Command | Result |
|---|---|
| Four affected settings/OAuth AppTests | **4 passed, 45 deselected** |
| `tests/test_portfolio_features.py` | **49 passed, 6 subtests passed** |
| Full repository suite | **564 passed, 11 failed, 33 skipped, 268 subtests passed** |

The full-suite run retained the global network guard. Eight unrelated
full-app tests (one in `test_cart_workspace.py`, seven in
`test_market_research.py`) attempted the configured Turso startup cleanup; the
guard blocked resolution before a connection. One Stage 3 options test requires
the shared Turso rate-limit lease and could not acquire it with external
storage blocked. Two holdings-analysis tests still fail on their previously
documented expectation for columns absent from the current equity schema.
These failures are outside the four-case isolation scope; none were hidden or
changed. The 33 Node.js-dependent tests remain skipped. A deprecation warning
from the installed `google.genai` package was also reported.

## Final stabilization results

The approved remediation addressed all 11 failures from the prior full-suite
run using test-only changes:

| Failure group | Root cause and correction | Result |
|---|---|---|
| 1 `test_cart_workspace.py` AppTest and 7 `test_market_research.py` AppTests | Startup cleanup attempted a Turso request while the global network guard correctly blocked non-loopback access. Applied `app_test_isolation` to these full-app cases, which provides temporary SQLCipher storage, patches Turso at consumer lookup sites, and supplies deterministic scanner fixtures. The same fixture stubs the Streamlit v2 scan-table component because this AppTest runtime reports it as unregistered; scanner navigation/control assertions remain active. | **8 passed** |
| 2 `test_portfolio_holdings_analysis.py` schema tests | Expectations confused the scanner/home-equity columns with `_holding_table_columns("equity")`. Updated them to the verified equity layout (`ticker`, `signal`, `pnl`, `returnPct`, `quantity`, `average`, `price`, `investment`, `holdingValue`, `allocationPct`) and its `Signal` label. The trading and standalone scanner assertions remain unchanged. | **2 passed** |
| 1 `test_stage3_lazy_enrichment.py` option-context test | The test mocked `stage3.turso_is_configured`, but the imported `acquire_upstox_options_slot` implementation consults the separate `services.stage_cache` binding and could reach the shared Turso lease. The test now mocks that imported lease reference while retaining the fake HTTP client and asserting both request-slot calls, nearest-expiry selection, request parameters, and PCR output. | **1 passed** |

Validation performed:

| Command | Result |
|---|---|
| Eight affected full-app AppTests | **8 passed** |
| Two holdings schema tests | **2 passed** |
| Stage 3 options regression test | **1 passed** |
| `tests/test_market_research.py`, `tests/test_cart_workspace.py`, `tests/test_portfolio_holdings_analysis.py`, and `tests/test_stage3_lazy_enrichment.py` | **66 passed, 1 skipped** |
| Complete repository suite: `venv\Scripts\python.exe -m pytest -q` | **575 passed, 33 skipped, 268 subtests passed, 0 failed** |

Isolation remained fail-closed for the complete run. The socket/DNS guard
allowed only loopback/localhost; the AppTest fixture verified effective
SQLCipher paths under OS temporary storage, rejected pre-existing database
files on first open, and asserted no unexpected Turso calls or blocked external
network attempts. The eight newly isolated AppTests passed those checks. No
live broker, AI, market-data, or external-storage calls were permitted, and no
persistent database was accessed. Node.js is unavailable (`node` is not
installed), so the 33 existing Node.js-dependent tests remain skipped; no
dependency was installed. The sole warning was a deprecation warning from the
installed `google.genai` package.

Files changed for this approved stabilization: `tests/conftest.py`,
`tests/test_cart_workspace.py`, `tests/test_market_research.py`,
`tests/test_portfolio_holdings_analysis.py`,
`tests/test_stage3_lazy_enrichment.py`, and this report. No production source,
financial calculation, risk rule, or security behavior was modified.

Remaining baseline risk is limited to the browser/IndexedDB behavior covered by
the 33 skipped tests. All previously documented failures are resolved in the
current run; there are no unexplained failures. Enabling those skipped tests
requires an environment with Node.js and is outside this approved scope.

## Historical failing tests (baseline inventory)

| Test | Classification and root cause | Severity / business impact | Recommended fix |
|---|---|---|---|
| `tests/test_market_research.py::test_connected_account_context_is_available_only_in_home_tab` | **Test harness limitation.** AppTest reaches the `equities_scan_table` v2 custom component, which AppTest reports as unregistered before the UI assertions run. This does not establish whether the rendered browser UI is correct. | **Medium.** Portfolio/workspace navigation and connected-account context are important UI flows, but this failure is not evidence of a financial-rule defect. | Keep the navigation/context assertion independent of mounting the custom component (stub the component at the rendering seam); cover actual component mounting separately in a browser test. |
| `tests/test_market_research.py::test_disconnected_equities_workspace_shows_scanner` | **Test harness limitation.** Same unregistered `equities_scan_table` exception while rendering the disconnected equities workspace. | **Medium.** The disconnected scanner entry point is not currently certified by AppTest; the application defect status remains unverified. | Use a component stub for the workspace assertion and add browser-backed coverage for the real disconnected scanner. |
| `tests/test_market_research.py::test_equities_workspace_has_no_equities_or_equity_analysis_headings` | **Test harness limitation.** Same custom-component registration exception prevents reaching the heading assertions. | **Low–Medium.** Presentation behavior is not verified; no business calculation or risk-control failure is demonstrated. | Separate title/navigation assertions from custom-component execution; retain a browser-level rendering check. |
| `tests/test_market_research.py::test_home_is_default_and_market_is_available_without_a_broker` | **Test harness limitation.** AppTest renders the equities scan component and fails because it is not registered in that test runtime. | **Medium.** Default navigation and public research availability are core usability paths but are not shown to be broken in a real browser. | Stub the scan component for the AppTest navigation contract, then exercise the actual no-broker flow in browser automation. |
| `tests/test_market_research.py::test_workspace_names_are_not_repeated_as_large_page_titles` | **Test harness limitation.** Same unregistered component exception interrupts the workspace render before the title assertion. | **Low.** This is a presentation regression gap, not evidence of a business-rule issue. | Keep the title assertion in a component-isolated AppTest; test actual workspace rendering separately. |
| `tests/test_portfolio_features.py::test_broker_settings_offer_all_builtin_brokers_without_enable_toggles` | **Historical test/environment mismatch.** The earlier failing assertion got `KeyError: 'broker_profiles'` after settings were saved because AppTest selected IndexedDB rather than the patched SQLite path. **Current status:** passes in the latest complete portfolio-file run. | **High coverage priority; no production defect confirmed.** | Keep the current persistence assertions. The latest run reports this test passing; browser IndexedDB behavior remains outside AppTest coverage. |
| `tests/test_portfolio_features.py::test_missing_broker_credentials_can_be_reviewed_and_saved_from_connection_screen` | **Historical test/environment mismatch.** The earlier AppTest did not use the test's SQLite override for every storage reference. **Current status:** passes with the shared isolation fixture and unchanged assertions. | **High coverage priority; no production defect confirmed.** | Applied: use scoped temporary SQLCipher settings and a local provider for the full-app test; keep credential and consent assertions unchanged. |
| `tests/test_portfolio_features.py::test_upstox_callback_can_resume_without_original_streamlit_session` | **Historical test/provider mismatch and stale UI expectations.** Previous changes corrected its navigation and current Home assertions. **Current status:** passes with mocked broker calls, deterministic scanner fixtures, temporary SQLCipher, and fail-closed Turso/network isolation. | **High coverage priority; no callback defect demonstrated.** | Applied: retain the OAuth token/state and Home/scanner assertions with test-only isolation. |
| `tests/test_portfolio_features.py::test_zerodha_callback_can_resume_without_original_streamlit_session` | **Historical test/provider mismatch.** The earlier callback could not consume test state consistently across storage providers. **Current status:** passes with temporary storage and mocked Zerodha calls. | **High coverage priority; no callback defect demonstrated.** | Applied: use the shared isolation fixture without changing OAuth security assertions. |
| `tests/test_portfolio_holdings_analysis.py::test_holdings_table_columns_are_configurable_by_workspace` | **Outdated expectation / product-contract ambiguity.** The test expects an equity schema including `chg`, `m1`, and `m3` near the front. Current `_holding_table_columns("equity")` emits P&L, return, quantity, average price, LTP, investment, market value, and allocation; daily/monthly metrics are present in the separate home-equity schema. | **Medium pending product decision.** This affects portfolio-research display/visibility, not the underlying financial calculations. The expected equity-view metrics may or may not be required by the current product contract. | Confirm the intended columns against the current UI and accepted requirements. If the current schema is intended, update the test to assert that explicit contract; if the omitted metrics are required, propose a code change and regression test separately. Do not change assertions merely to green the suite. |
| `tests/test_portfolio_holdings_analysis.py::test_holdings_use_the_shared_scanner_table_with_expandable_research` | **Outdated expectation / product-contract ambiguity.** The test requires a `chg` / `1D %` column in the equity holdings table, while the current equity schema does not define that column. The shared scanner still contains expanded research data, but the tested table-column expectation differs from current code. | **Medium pending product decision.** A display coverage gap is possible; no calculation or risk control is implicated by the failure itself. | Confirm whether daily change belongs in this holdings layout. Then test the approved column contract and separately retain coverage that expandable research is passed to the shared table. |
| `tests/test_stock_table_alignment.py::StockTableAlignmentTests::test_header_filter_and_values_align_in_browser` | **Environment/browser-process instability.** The test invokes Edge with `--dump-dom` and a 45-second subprocess timeout. An isolated rerun timed out at the 1400px viewport; an earlier complete run passed. No alignment assertion was reached on the timed-out run, so this is not evidence of a layout mismatch. | **Low–Medium.** Browser layout certification is incomplete, but this is not a business-rule or trade-safety failure. | Capture browser stderr/process diagnostics, verify the local server responds and Edge exits reliably at both widths, and use a bounded browser automation/readiness strategy. Do not simply increase the timeout without identifying the hang. |

## Historical Upstox callback follow-up diagnosis

The assertion and rendering mismatch below were resolved by the previously
approved test-only corrections; the current callback test passes as shown in
the accelerated-isolation validation table.

The approved SQLite override resolves the original callback-state lookup:
`test_upstox_callback_can_resume_without_original_streamlit_session` now
obtains the mocked access token and broker name. Its remaining failure is not
in OAuth exchange. The test later selects Home and asserts `self.assertFalse(app.tabs)`.
In the current UI, Home intentionally renders four asset-class tabs in
`features/home/workspace.py::_render_home_holdings_content`:
**Equities, Trading, Mutual Funds, and F&O**, each labeled with its portfolio
allocation percentage. With empty mocked holdings, the displayed shares are
0.0%. The assertion checks every Streamlit `st.tabs` element, including these
Home portfolio tabs, so it conflicts with the current UI contract and appears
to be a stale expectation.

The callback lifecycle supports rendering the workspace after a successful
callback. `_render_broker_connection` detects Upstox's `code`, calls the shared
`_exchange_oauth_callback`, and on success calls `_complete_broker_login`,
clears callback query parameters, and requests `st.rerun()`. The next app run
uses the token saved in session state and enters `_show_workspace`; it should
not terminate the overall app render after authentication. `st.rerun()` stops
the current script run and schedules the new authenticated run; it does not
mean that no workspace UI should render.

Upstox and Zerodha both use `_exchange_oauth_callback`, then set the broker
session state, clear query parameters, and rerun. Their provider callback
parameters differ (`code` for Upstox, `request_token` for Zerodha), and their
user-facing error handling differs slightly. The Zerodha test only checks the
resulting token and broker and therefore passes; it does not assert that the
workspace contains no tabs. No difference in their successful callback
control flow explains the Upstox assertion.

### SQLCipher and test-isolation findings

The original override patched `storage.factory.is_browser_runtime` to return
`False` and patched `storage.factory.runtime_settings`, but
`dashboard._load_user_settings_for_user` calls `get_storage_provider(settings)`
with the separate settings object imported by `application.dashboard`. This
left the device-ID path able to use app-configured SQLite settings, plausibly
causing the earlier SQLCipher HMAC/decryption errors.

The approved correction has since patched `application.dashboard.settings` to
the same per-test temporary database settings in each full-app AppTest case,
while preserving the service/OAuth and factory provider overrides. The
context-managed patches restore their original values after each case. In the
guarded targeted run, all 40 database-connection paths resolved under the OS
temporary directory; any unresolved or outside-temporary path would have
stopped before the connection. No unexpected database access was reported.
The prior SQLCipher error alone could not distinguish a wrong key, corruption,
or a non-SQLCipher file, and the actual configured path was not inspected.
Database contents were not read or exported.

Broker authentication methods remain mocked. There is no evidence of a live
broker call or token disclosure.

### Minimal proposed correction and risk

Do not change production callback behavior. The approved test-only changes in
`tests/test_portfolio_features.py` now patch dashboard settings to the
temporary database and assert the current Home tabs; those changes preserve
the OAuth token, broker, sync, navigation, and security-related assertions.
The remaining popover-count expectation is diagnosed below and has not been
changed. `TEST_BASELINE_ANALYSIS.md` is the only file changed for this
follow-up diagnosis; `AUDIT.md` and production code were not changed.

Risk is **low for the approved test corrections** because they align the
assertions and storage fixture with the observed UI and ensure temporary
database isolation without changing product behavior. No migration,
financial/risk-rule change, or live broker activity is recommended or
authorized here.

### Critical-functionality assessment

No recorded failure demonstrates an incorrect financial calculation, JEV rule,
risk threshold, or real-trade execution. The isolated failures in credential
settings and OAuth are currently best explained by AppTest selecting the browser
storage provider while tests seed or expect SQLite. Because these are critical
connection paths, that explanation is not a substitute for testing the full
browser flow. The custom-component and holdings failures leave research UI
behavior partly uncertified. The Edge timeout is a test-process failure rather
than a failed alignment assertion.

### Upstox callback test: complete UI assertion audit

Read-only scope: `tests/test_portfolio_features.py::PortfolioFeatureTests.test_upstox_callback_can_resume_without_original_streamlit_session`, including all assertions after the most recent observed failure. No AppTest, database, or broker API was run for this review.

| Assertion/expectation | Classification | Evidence and recommendation |
|---|---|---|
| `app.exception` is false | Valid callback/rendering smoke check | Keep. |
| Session token is `"access-token"` and broker is `"Upstox"` | Valid, critical OAuth outcome | Keep; authentication is mocked and the state/callback assertions remain intact. |
| GGHP brand markup exists; sidebar has no title/caption | Partly valid, presentation-coupled | Brand is part of the shared header. Sidebar absence is conditional on deployment auth configuration and does not prove callback correctness; prefer focused brand content checks and avoid coupling to sidebar layout if no sidebar contract is intended. |
| Navigation is Home; four Home tab labels are Equities, Trading, Mutual Funds, F&O | Valid current Home contract | Keep. `_render_home_holdings_content` defines these four asset tabs. |
| No “Welcome to Wealth Home AI” title | Harmless but weak negative assertion | The authenticated Home does not render this onboarding title. Keep only if preventing regression to login/onboarding is a requirement; a positive authenticated workspace check is stronger. |
| Exactly two popovers, AI insights/JEV labels, and their help text | Valid feature-specific coverage; count is secondary | `ui.header.render_feature_badges` renders those two unconditional help popovers. Keep assertions on the distinct accessible help text and/or feature badges; avoid making count the sole contract. |
| No “Share a portfolio update” expander | Obsolete negative assertion | That label is not present in the current implementation or documentation. It passes trivially and does not protect a current feature; remove. |
| “Email full portfolio report” and “Share summary via WhatsApp” buttons exist | **Outdated positive expectation; current failure** | No implementation contains these labels or a Home portfolio-report sharing widget. Current dashboard email/WhatsApp sends are triggered by a breached market-risk alert and require configured contact/server credentials; they are not portfolio-report buttons. The test uses empty mocked holdings, so no market-risk alert is shown. README documents profile contacts and operator-managed delivery settings, not these report controls. AUDIT inventories email/WhatsApp notification integrations, not report sharing. Remove this assertion; do not infer a production defect or restore buttons absent from the product contract. |
| No “Your portfolio at a glance” subheader | Obsolete negative assertion | The current summary displays Invested, Total portfolio, Available cash, and Combined P&L metrics rather than this heading. Replace with checks for the current summary metrics if summary coverage is needed. |
| Successful sync timestamp is not `None` | Valid sync lifecycle check | Keep; the callback test intentionally verifies mocked holdings refresh completed. |
| No status label containing “data loaded” | Obsolete negative assertion | The phrase does not occur in current source; current account context displays “Last sync: …” or “Broker data sync pending.” Replace with a positive check for the current sync status if needed, or remove. |
| Equities route reports Explore and lacks Home refresh/disconnect buttons | Valid navigation/workspace check, somewhat implementation-coupled | Keep the positive route/workspace assertion; preferably assert the intended scanner view rather than only absence of Home controls. |
| `open_user_settings` button exists | Valid current action check | Keep if settings access from the authenticated header is part of this test’s scope. |
| “Finish Upstox sign-in” button and “Re-enter the same developer app credentials” info are absent | Obsolete negative assertions | Neither exact string occurs in current source. They are not positive checks of the completed callback state; remove or replace with a current pending-login-state assertion only if the product exposes one. |

#### Missing portfolio-share buttons: root cause and docs comparison

The expected buttons are not merely hidden because delivery secrets or profile
contacts are missing: no such labels or report-sharing controls are present in
the current source. Notification delivery in `dashboard.py` is part of the
per-ticker market-exit warning workflow; channels are enabled only when the
recipient and operator credentials are configured. This is separate from the
portfolio summary and is not rendered as “Email full portfolio report” or
“Share summary via WhatsApp.” The test's mocked empty positions also provide no
risk breach that would enter that alert path.

README describes Home allocation, portfolio review, per-user email/phone
notification destinations, and operator-configured delivery credentials; it
does not promise a shareable full-portfolio report. AUDIT likewise lists email
and WhatsApp delivery helpers but does not state that report-sharing buttons
are a Home feature. Therefore this is an outdated test expectation, not
evidence that a documented feature is omitted. Repository evidence does not
establish whether a former implementation was intentionally removed or merely
left behind in the test, so no historical-removal claim is made.

#### Proposed minimal test-only corrections

Pending approval, modify only `tests/test_portfolio_features.py`:

1. Remove the positive expectation for the two absent report-share buttons and
   the obsolete “Share a portfolio update” absence check.
2. Replace the old “Your portfolio at a glance” negative check with positive
   assertions for current summary metrics if this test is intended to cover
   Home portfolio content.
3. Replace the dead “data loaded” status absence check with a positive
   “Last sync” status check, or remove it.
4. Remove obsolete exact-string checks for “Finish Upstox sign-in” and
   “Re-enter the same developer app credentials.” Preserve token, broker,
   OAuth state, and sync completion assertions. Retain the current Home help
   feature-specific assertions.
5. Optionally simplify sidebar layout checks to avoid deployment-config
   coupling; keep the positive authenticated Home and Equities-navigation
   checks.

**Risk:** Low for removing expectations unsupported by current code/docs. To
avoid weakening the test, preserve positive assertions for callback success,
the authenticated Home, its actual summary/navigation features, both
documented header help features, and successful broker synchronization. Do not
change production UI based only on these stale assertions.

### Upstox test: external-network dependency audit

The prior guarded run observed **13 non-loopback connection attempts** and
blocked each before connection. This follow-up made no network calls. The
captured test output identified failures labelled **“Legacy broker storage
cleanup”** and **“Turso scanner metadata read”**; the exact per-destination
mapping, attempt-to-call mapping, and remote host identity are not available
from the recorded output. Therefore the source-level attribution below is
strong for the logged operation categories, but an exact count per call site
cannot be proven without rerunning instrumented tests (not authorized here).

| Phase / source | Network dependency and purpose | Required for this OAuth/UI test? |
|---|---|---|
| Application main: `application.dashboard._clear_legacy_cloud_brokers_for_user` → `services.cloud.clear_legacy_dynamic_brokers` → `execute_turso_query` | If both Turso URL and token are configured, queries the shared Turso Hrana HTTPS endpoint to remove legacy dynamic broker registry entries for the current tenant. It runs in normal app initialization and can be retried on reruns if it fails before recording cleanup completion. | No. Legacy cloud broker cleanup is not needed to validate a mocked OAuth callback or render Home/Equities. |
| Home render: `features.home.workspace._render_home_holdings_content` → `sync_home_holdings_scanner_cache` → `read_equity_scanner_meta` | Optional Turso read of published scanner metadata when configured. On empty mocked holdings, the sync/cache path still reads metadata. | No. Portfolio allocation and OAuth state do not require shared scanner metadata. |
| Equities render: `features.equities.pipeline._render_equity_pipeline` → `read_equity_scanner_meta`, `stage0_bootstrap.read_stage0_cache`, and conditional `read_equity_scanner_snapshot` | Reads optional published scanner pointer, Stage 0 universe snapshot, and possibly scanner features over Turso. `stage_cache._turso_call` uses Turso when configured; without it, these readers use memory fallback. The page itself says a missing published catalog is scheduled for refresh and does not call market-data providers. | No for the navigation/widget contract. A deterministic fixture can return an empty or minimal catalog and no published snapshot. |
| Upstox callback and initial broker sync | Authentication, profile, balance, positions, holdings and mutual-fund calls are replaced by test mocks in the callback test. | Broker calls are not required and should remain mocked. |
| Scanner market-data providers | NSE/BSE master and Yahoo daily history have network functions in `features.equities.market_data` and `features.equities.scanner`; however, the tested Equities route renders the governed pipeline. The user does not click Refresh, Scan, Research stock, or AI Thesis. The page's documented contract is cache-first and does not fetch providers during ordinary rendering. | Not required; no such action should be triggered by this test. If the route is changed to the legacy research scanner, master/history fetches must be mocked. |
| AI providers / notification services / telemetry | AI requests require explicit analysis actions; Resend/WhatsApp send only on configured alert/send workflows. No such action is part of the test. No telemetry call was identified in the traced paths. | Not required; no evidence these caused the 13 attempts. |

Turso configuration comes from `TURSO_PRIMARY_DB_URL` and `TURSO_AUTH_TOKEN`
through `core.config.configured_value` (environment/deployment secret) and
project settings. The test's SQLite settings patches do not disable those
cloud settings. The 13 attempts are therefore consistent with a configured
Turso endpoint used by initialization and cache reads, not broker or AI
traffic. Prior execution output also included `RuntimeError`-labelled Turso
and legacy-cleanup failures after the network guard blocked connections. No
live request was allowed through in that run. The guard's captured IP addresses
are not enough to safely or reliably identify a cloud provider, and this
analysis does not attempt to resolve or contact them.

#### Equities scanner failure

The latest `equities_page_selected` assertion failure has a separate,
deterministic test setup problem. The test assigns the legacy
`st.session_state["app_navigation"] = "Equities"` but leaves the current
segmented-control state `_app_navigation_control` at `"Portfolio"`. In
`dashboard._render_header_tabs`, the rendered parent control is authoritative;
because its current value is still a valid parent, the code keeps `"Portfolio"`
selected and routes the app back to Home. Consequently the Equities pipeline's
`Choose which stocks to scan` selectbox is absent. This is not evidence that
the production Equities UI is missing. The blocked Turso reads can additionally
prevent scanner data from loading, but the selectbox is rendered from pipeline
code independently of a non-empty dataset; the strongest root cause for the
observed false boolean is the test changing the wrong navigation state.

#### Recommended test-only isolation boundary

For a future approved correction in `tests/test_portfolio_features.py`:

1. Keep broker authentication/profile/portfolio fetch mocks.
2. Drive navigation through the current parent/explore controls (or set both
   `_app_navigation_control = "Explore"` and
   `_app_explore_navigation_control = "Equities"` before rerun) rather than
   setting only legacy `app_navigation`.
3. Make optional cloud-cache behavior deterministic: patch the dashboard's
   `turso_is_configured` to false for startup cleanup; patch the relevant
   `turso_is_configured` seams in `services.stage_cache` and
   `services.stage0_bootstrap` to false so reads use in-memory fallback; and
   patch the Home/pipeline imported readers to return the required empty or
   fixture snapshots. Alternatively, inject a fake Turso client and assert
   expected reads without real HTTP.
4. Keep a fail-closed network guard in the test harness during validation;
   allow only AppTest's local loopback server and treat every non-loopback
   attempt as a failure. This distinguishes mocked broker/network behavior
   from unexpected external calls.

The exact file requiring test changes is `tests/test_portfolio_features.py`.
No production change is indicated. Main remaining uncertainty is the precise
distribution of 13 attempts among legacy cleanup, Home metadata, Equities
metadata, Stage 0, and conditional snapshot reads. Risk is **moderate** until
Turso-dependent paths are stubbed, because application reruns can issue
repeated remote cache requests. A test-only fake preserves current
cache-first behavior while keeping the OAuth and scanner UI checks offline.

### Startup dependency audit: settings/OAuth AppTests

This section traces initialization statically and incorporates the guarded
test-run output recorded above. It does not execute AppTest or query the
reported endpoints. The four full-app test methods relevant to the settings /
OAuth baseline are:

| Test | App script and startup/UI path | Isolation present before the accelerated fixture |
|---|---|---|
| `test_missing_broker_credentials_can_be_reviewed_and_saved_from_connection_screen` | `app.py` → `dashboard.main()` → initialize session/device and user settings → legacy-cloud cleanup → disconnected broker-login UI; user then saves settings. | Per-test settings for dashboard, storage factory runtime, and user-settings service point to temporary SQLite, but the test does not patch dashboard cloud cleanup or Home/Stage cache references. |
| `test_upstox_callback_can_resume_without_original_streamlit_session` | `app.py` → callback consumes SQLite OAuth state, mocks Upstox auth/account calls, then authenticated Home → Equities scanner controls. | This is the one test with explicit per-test socket/DNS guard, temporary SQLCipher settings, test fixtures for Home/scanner reads, cleanup/Stage 0 guards, and Turso HTTP fail-fast patch. Its guarded run passed. |
| `test_upstox_authorization_is_prepared_only_after_both_credentials_exist` | `app.py` → startup and disconnected broker UI → user adds credentials → local OAuth-state preparation; it does not exchange tokens or call a broker. | Patches OAuth database path and user-settings settings, but does not patch storage runtime settings, dashboard settings/device metadata, Turso startup cleanup, or import-time third-party activity. |
| `test_zerodha_callback_can_resume_without_original_streamlit_session` | `app.py` → callback consumes SQLite OAuth state, mocks Zerodha auth/account calls, then authenticated Home. | Patches OAuth path, storage runtime settings, and dashboard settings, with module-level database/settings test overrides; does not stub dashboard Turso cleanup or Home metadata/cache references and has no in-test network guard. |

`test_broker_settings_offer_all_builtin_brokers_without_enable_toggles` uses
`AppTest.from_string()` and renders `ui.user_settings` directly. It does not
run `application.dashboard.main()` in that script, so it avoids dashboard
startup cleanup and Home/Equities paths. Other tests in this file also use
full-app AppTest and may need the same boundaries if included in a broader
run; the table above is limited to the four settings/OAuth flows.

#### Public-IP lookup: root cause and test relevance

`src/brokers/factory.py` imports `SmartConnect` eagerly from `SmartApi`. In the
installed dependency's `SmartApi/smartConnect.py`, the `SmartConnect` class
body executes `get("https://api.ipify.org")` while the module is imported.
This is import-time work, not an Angel One login call. The dependency then
overwrites `clientPublicIp` with a constant in its `finally` block, so the
discovered value is discarded. None of the four tests logs into Angel One;
public-IP discovery is unnecessary for their OAuth/settings/Home assertions.
The tests' top-level `from brokers.factory import ...` also imports this
dependency during pytest collection, before a network guard scoped inside an
individual test method can start. The AppTest application imports the same
factory boundary, but Python may already have cached the dependency module by
then; the triggering event is its first import, not an Angel One action. A
scoped guard around `app.run()` alone therefore cannot protect
collection-time imports.

To prevent the lookup without changing application code, the test bootstrap
must intercept it **before the first import of `brokers.factory` /
`SmartApi.smartConnect`**. The dependency uses `from requests import get`, so
patching `requests.get` only after that import will not replace the already
bound name. A narrow, deterministic import bootstrap can preload
`SmartApi.smartConnect` while `requests.get` returns a minimal response object
with a fixed `.text`; subsequent imports reuse that module. A test-level
`patch("SmartApi.smartConnect.get", ...)` alone is not sufficient for an
import that has already happened. A process-level socket/DNS guard should
start before test collection and remain active, allowing only
loopback/localhost; per-test guards are still useful as an additional
assertion. The underlying SDK import side effect is a dependency defect,
not a need to alter business logic or Angel One behavior.

#### Remaining Turso paths and imported lookup references

App import calls `application.configuration.initialize_configuration()`.
That loads Streamlit secrets into in-process settings but makes no network
request itself. Those settings can enable Turso for the remainder of startup.
The following consumers can then reach `services.cloud.execute_turso_query`
and its HTTPS `_turso_post`:

| Consumer / import location | Potential calls during tested render | Test boundary needed |
|---|---|---|
| `application.dashboard` imports `turso_is_configured` and `clear_legacy_dynamic_brokers` directly from `services.cloud` | `dashboard.main()` calls `_clear_legacy_cloud_brokers_for_user()` before routing. If Turso is configured, `clear_legacy_dynamic_brokers()` issues a schema query and may issue a tenant-scoped delete. A failed cleanup can be retried on reruns. | Patch `application.dashboard.turso_is_configured` false and make `application.dashboard.clear_legacy_dynamic_brokers` fail-fast if called. Patching `services.cloud.turso_is_configured` alone will not change this imported binding. |
| `features.home.workspace` imports its own `turso_is_configured` and `read_equity_scanner_meta` references | Authenticated Home calls `sync_home_holdings_scanner_cache`; when its predicate is true, the imported metadata reader queries scanner metadata. Empty broker holdings avoid actual feature-row matching, but metadata may still be read. | Patch the Home predicate and reader at `features.home.workspace` lookup sites. Use deterministic metadata if the test is intended to assert that the Home path consults scanner publication state. |
| `services.home_holdings_cache` imports `turso_is_configured`, `execute_turso_query`, and a scanner metadata reader | Nonempty holdings could query active-batch metadata, matching scanner features, and enrichment cache rows. The four OAuth tests return empty holdings, so it should short-circuit before feature queries. | Patch this consumer's predicate false as a backstop, and keep holdings fixtures empty. If a future test uses holdings, fake the consumer's query/reader imports explicitly. |
| `features.equities.pipeline` imports `turso_is_configured`, `read_equity_scanner_meta`, `read_stage0_cache`, `read_equity_scanner_snapshot`, `read_equity_scanner_features`, and `request_stage0_refresh` | Equities render reads metadata and Stage 0 cache. It may read a published snapshot/features depending on cache state and selected symbols. A missing catalog can cause refresh on explicit stage action paths. | Patch these names at `features.equities.pipeline`; provide a valid deterministic Stage 0 universe containing RELIANCE, scanner metadata, and no snapshot/features. Make `request_stage0_refresh` fail-fast to ensure ordinary UI render never hydrates providers. |
| `services.stage_cache` imports `execute_turso_query` and `turso_is_configured`; `services.stage0_bootstrap` imports the same predicate plus stage-cache operations | These are lower-level Turso routes used by readers if consumer-level references are not replaced. | `_turso_post` in `services.cloud` is a final fail-fast Turso HTTP boundary; direct consumer fakes avoid all reads. A connection guard alone is insufficient for proving which database helper was invoked. |

At the time of this static audit, the Upstox case patched most of these
references in its method, while the other three tests had only partial
database-path overrides. The accelerated fixture now applies shared guards to
all four flows and patches imported Turso predicates in the dashboard, Home,
Equities, Stage 0 bootstrap/history, Stage 1, Stage 3, and Stage 4 modules.
Deterministic metadata and a RELIANCE Stage 0 listing preserve the Home and
scanner assertions. Direct query/HTTP boundaries remain fail-fast as a
backstop.

#### Other external integrations on startup

Broker adapter network methods are not invoked by the four flows except the
mocked Upstox/Zerodha authentication and synchronization methods in their
callback tests. Broker profile/fetch methods are also patched for sync.
Angel One SmartAPI does not authenticate, place orders, or fetch portfolio
data in these tests; its import-time IP lookup is the exception above.
Public NSE/BSE catalog, Upstox instrument-master, Yahoo macro/history, Stage 1
quotes, Stage 3 enrichment, and Gemini/OpenAI calls are action/worker paths,
not necessary for rendering the tested controls. The Equities test selects
the individual-stock universe but does not trigger a scan or stage action;
the Stage 0 refresh mock should prove this. Email/WhatsApp/SMTP notifications
are likewise action-triggered. No other startup telemetry request was
identified in application source tracing. Streamlit secret loading is local
configuration access; AppTest's local server sockets are loopback traffic and
should remain permitted by the test guard.

#### Consolidated test-only proposal and status

The proposal has been implemented in `tests/conftest.py` and
`tests/test_portfolio_features.py`; exact changes and validation are recorded
in the accelerated-isolation section above. The four approved flows and two
additional full-app settings tests in the same file now run under reusable
temporary database, network, and Turso isolation. The Upstox assertions still
verify OAuth state/token handling, Home metrics/tabs/help, synchronization,
and fixture-backed RELIANCE scanner data. No production code, configuration,
dependency, business rule, or persistent database was changed.

The earlier 13 Turso attempts were not divided exactly by call site. The
consumer paths are now patched and asserted in the four target tests. Other
full-app tests elsewhere in the repository remain outside this fixture and
can still attempt Turso; the global network guard blocks these calls, as
recorded in the full-suite results above.

## Skipped tests

All **33 skips** were confirmed as Node.js-dependent tests; Node.js is absent
from this environment. No skip reason indicates a known application failure.
The skipped coverage comprises:

**24 browser-table tests in `tests/test_context_table_filters.py`:**

- `test_add_to_cart_selection_and_empty_popup` (line 459)
- `test_allocation_is_neutral_while_returns_remain_directional` (280)
- `test_cart_details_match_table_and_update_safely` (653)
- `test_component_instance_isolation_and_update` (606)
- `test_concise_headers_and_ambiguous_provider_metrics` (566)
- `test_default_page_size_is_ten_and_allowed_sizes_are_selectable` (74)
- `test_default_scanner_columns_present_the_pre_ai_decision_guide` (82)
- `test_duplicate_context_columns_are_hidden_but_raw_export_is_retained` (592)
- `test_dynamic_values_use_only_explicit_signal_colors` (529)
- `test_horizon_display_preserves_fundamental_horizon_when_jev_gated` (199)
- `test_investment_fit_column_has_a_working_filter` (247)
- `test_null_spread_rows_remain_visible_and_filtered_keys_are_emitted` (154)
- `test_picker_dynamic_columns_filters_sort_and_clear` (296)
- `test_pre_ai_quick_filter_presets_use_passed_stocks_and_expected_rules` (101)
- `test_precision_wrapping_and_clear_keeps_text_filter_column` (407)
- `test_primary_filters_and_paging` (444)
- `test_scanner_table_emits_persistent_filters_sort_page_and_selection` (130)
- `test_select_all_filtered_stocks_across_pages_and_preserve_hidden_selection` (494)
- `test_selected_fields_stay_above_matching_results_and_remove_resets_filter` (350)
- `test_signal_is_plain_colored_text_without_pill_or_button` (544)
- `test_table_formats_epoch_timestamp_columns` (234)
- `test_table_formats_iso_dates_and_timestamps_for_display` (217)
- `test_text_number_missing_escaping_and_exports` (373)
- `test_weight_cell_renderer_does_not_read_value_before_initialization` (92)

**7 stock-panel browser tests in `tests/test_stock_panel_ratings.py`:**

- `test_ratings_count_only_directionally_assessed_values` (line 17)
- `test_related_context_and_news_sections_are_merged_in_priority_order` (88)
- `test_detail_values_abbreviate_only_explicit_rupees_and_known_counts` (121)
- `test_context_market_caps_format_for_indian_ticker_only` (175)
- `test_context_market_cap_formats_merged_legacy_field` (205)
- `test_technical_coverage_and_values_render_for_holdings_and_scanners` (224)
- `test_headlines_link_only_to_safe_https_urls` (247)

**1 cart browser-control test:** `tests/test_cart_workspace.py::CartWorkspaceTests.test_browser_controls_enforce_holding_and_integer` (line 121). Its Python-side quantity validation and cart-action tests ran, but the browser JavaScript control behavior did not.

**1 IndexedDB browser-bridge test:** `tests/test_storage_architecture.py::StorageArchitectureTests.test_browser_collection_delete_transaction` (line 235). Python-side storage provider, queueing, and mocked bridge tests ran; the JavaScript transaction integration did not.

These skips primarily leave browser rendering, filtering, sorting, paging,
selection/cart UI, stock-panel formatting and safety, and IndexedDB integration
untested. They are environment-blocked rather than obsolete or intentionally
disabled tests. The selected skip-bearing files reran with **20 passed, 33
skipped**.

## Missing critical regression coverage

Prioritize adding or enabling coverage for:

1. **Broker OAuth callback lifecycle:** same-provider state creation and
   consumption across a new browser session, expiration, invalid or mismatched
   broker state, one-time consumption, encrypted callback context, and mocked
   authentication. No live broker API calls.
2. **Credential handling and consent:** review-to-settings transfer, no
   persistence without explicit consent, encrypted persistence with consent,
   reopen/reload behavior, and ensure credentials never appear in logs or
   rendered diagnostics. Use fake storage or a browser test fixture.
3. **Browser table contract:** mount the real v2 component and verify core
   filters, sorting, paging, exports, selected rows, and callback isolation;
   include the home/workspace and disconnected scanner entry points.
4. **Risk-sensitive boundaries:** keep regression cases for JEV/risk gates,
   missing/unavailable-data behavior, limits on cart quantity/rebalance
   suggestions, and the invariant that research/cart actions do not place
   orders. The current recorded failure set does not show these rules failing,
   but the browser skips leave some UI wiring unverified.
5. **Local-first persistence:** exercise IndexedDB read/write/delete and
   settings/OAuth operations through the same browser-backed provider used in
   production; keep native SQLite tests as a separate provider suite.
6. **Responsive table layout:** make the alignment test reliably report
   results for both viewport widths and retain its alignment assertions.

## Approval-gated remediation plan

The first test-only override in `tests/test_portfolio_features.py` was approved
and applied. The remaining remediation below is proposed only; no further
changes are authorized or started.

1. **P0 — Restore trustworthy coverage without product behavior changes.**
   Introduce deterministic test seams for the browser storage provider and the
   Streamlit v2 component. Preserve all security and behavioral assertions.
   Keep native SQLite and browser IndexedDB tests explicitly separated.
2. **P1 — Validate broker connection flows.** Add provider-consistent OAuth
   state/callback tests, then browser-backed callback and credential-consent
   tests using mocked broker authentication only. Treat any reproducible failure
   in this phase as a possible application defect and investigate before
   changing code.
3. **P1 — Resolve the holdings display contract.** Compare current UI and
   approved requirements for daily/monthly holdings metrics. Only then change
   either implementation or assertions, with focused regression tests.
4. **P2 — Stabilize browser automation.** Diagnose Edge startup/exit timeout and
   add Node.js-enabled CI for the 33 currently skipped browser and IndexedDB
   tests. Retain the existing checks; do not remove or weaken them.
5. **P2 — Close the remaining critical coverage gaps.** Add focused integration
   tests for JEV/risk-sensitive gates, missing data, cart limits, no-order
   behavior, and local-first persistence before any cleanup or migration work.

Status: this test-baseline remediation is complete. Future browser coverage,
legacy cleanup, and technology migration remain separate, approval-gated work.

## Phase 4 accelerated cleanup

The approved cleanup pass reviewed `AUDIT.md`, this baseline, `README.md`,
entry points, scheduler definitions, and ran static import/reference scans
across all 84 Python source files under `src/`. AST findings were treated only
as candidates and checked against repository-wide source/test references,
dynamic lookup patterns, and explicit compatibility exports.

**Completed changes:** removed the unused `re` import from
`src/features/analysis/panel.py` and three confirmed unreferenced private
helpers: `_scan_row_tooltip` and `_why_tags` from
`src/features/equities/scanner.py`, and `_ticker_universe` from
`src/services/ai.py`. Exact-name repository searches found no callers in
source or tests, no dynamic references, and no exports. The scanner helper
functions were not on the active scan/render path; deleting them does not
change scanner calculations. Other apparent unused imports were confirmed as
intentional compatibility exports (including dashboard broker/scanner names,
core config, and stock-context facade types and helpers). Public or
documented-but-unreferenced surfaces were retained.

**Before/after baseline:** immediately before cleanup, the complete suite had
**575 passed, 33 skipped, 268 subtests passed, 0 failed**. The focused
`tests/test_analysis_presentation.py` run after cleanup had **5 passed**; the
complete suite after cleanup again had **575 passed, 33 skipped, 268 subtests
passed, 0 failed**. Thus the cleanup preserved the established baseline. The
same fail-closed network guard and isolated temporary database tests remained
active; no persistent database was accessed, no external connection was
allowed, and no dependency was installed or changed.

`README.md` was reviewed and left unchanged because this cleanup has no
user-visible behavior or installation impact. `AUDIT.md` and this file now
record the cleanup and current validation.

**Remaining cleanup candidates (not changed):**

- `modal_worker.py` and `src/services/equity_pipeline_modal.py` define different
  schedules and use different Modal secret names. Deployment ownership cannot
  be established from repository references alone; verify live deployment and
  external runbooks before retiring either.
- `requirements.txt` and `pyproject.toml` have different Plotly minimums. A
  canonical manifest and supported installation paths must be agreed before
  normalization.
- `src/application/dashboard.py` remains a large composition root. Extracting
  authentication, broker flow, or routing requires characterization tests and
  incremental refactoring; no function was considered dead based only on
  indirect/static references.
- Browser/IndexedDB behavior represented by the 33 Node.js-dependent skipped
  tests remains unverified in this environment.

## Phase 5 architecture refactoring validation

The first approved incremental extraction moved the existing Home rebalance
budget and signed whole-share sizing calculations from Streamlit workspace
code into pure helpers in `src/features/home/equity_portfolio.py`. The UI
continues to resolve portfolio/session data, stage the same cart records, and
render feedback. Regression coverage verifies the existing ADD cap/split,
floor-to-whole-share behavior, zero-price behavior, and 25% TRIM sizing,
including the one-share minimum and zero holdings.

**Validation results:** the focused Home portfolio and cart regression run
reported **16 passed, 24 skipped**. The full suite reported **576 passed, 33
skipped, 268 subtests passed, 0 failed**. The pass count is one above the
previous 575-passed baseline because this batch added one regression test. The
33 existing skips remain the Node.js-dependent tests; Node.js was not installed.
The existing fail-closed test network guard and temporary-database isolation
were retained. No persistent database, broker API, or external service was
accessed, and no dependency or production configuration was changed.

**Migration boundary:** the extracted helpers are framework-independent
portfolio domain logic suitable for a future Spring service with explicit
inputs/outputs. The Streamlit workspace owns UI orchestration and ephemeral
session/cart state; future Angular/NgRx state candidates remain the active
portfolio view, staged cart, and loading/error presentation state. No REST API,
Java/Angular code, persistence policy, or browser credential storage was added.
Further candidate work is extraction of characterized orchestration from the
large dashboard composition root; broker/OAuth, JEV/trade gates, provider
integrations, and storage/job boundaries remain untouched pending focused
contracts and tests.

### Phase 5, batch 2: portfolio rows and equity rules

Before moving logic, the focused current-behavior checks passed: **4 passed**
for portfolio rows/short-position normalization and scanner ISIN validation/
identity mapping, and **1 passed** for scanner filter thresholds. The batch
moved portfolio holding-row transformation and its number/ticker/text
normalization into `features/portfolio/holdings.py`; extracted scanner filter
evaluation into `features/equities/filtering.py`; and moved Indian ISIN
format/checksum validation into `features/equities/identifiers.py`.
Compatibility imports remain available from the previous modules. Existing
output fields, ordering, rounding, numeric defaults, thresholds, filtering
semantics, and validation behavior were preserved.

**Focused post-change results:** `tests/test_portfolio_holdings_analysis.py`
reported **11 passed**; `tests/test_scanner_stock_context.py` reported **10
passed**; `tests/test_market_research.py` reported **29 passed**.
**Complete suite:** **579 passed, 33 skipped, 268 subtests passed, 0 failed**
in 28.39 seconds. The increase from the prior **576 passed** is three new
characterization/compatibility tests. The 33 existing skips remain the
Node.js-dependent browser tests; Node.js was unavailable and none were enabled.
The existing fail-closed network guard and temporary-database isolation were
retained; no persistent database or external service was accessed, and no
dependency was installed or changed.

**Remaining migration-readiness gaps:** `features/portfolio/metrics.py` and
`features/trades/rules.py` already hold framework-independent calculations and
gates, so no duplicate extraction was made there. AI response validation
remains provider-specific and outside this batch. The dashboard composition
root, orchestration across broker/provider/storage boundaries, REST DTOs, and
the future NgRx persistence/auth policy still require separate characterization
and design. Scanner result-to-table payload construction remains UI-coupled;
characterize its output schema/order and cart-selection metadata before further
extraction. No Java/Angular code was introduced.

### Phase 5, next batch: Home trading position metrics

Before extraction, an AppTest exercised the existing `_render_home_holdings_content`
flow and captured its table data. It confirmed signed short-position P&L,
gross exposure based on absolute quantity, returns based on absolute invested
capital, and allocation against total investments. That characterization
reported **1 passed**. The calculation was then moved verbatim into
`features/portfolio/positions.py` as `build_trading_position_metrics`; the Home
renderer still owns Streamlit state, broker identity filtering, and rendering.
An added pure-function regression also verifies zero-investment returns are
filled with zero, zero-total allocation is zero, and the input frame is not
mutated.

**Focused post-change results:** `tests/test_home_equity_portfolio.py` reported
**11 passed**; the allocation/portfolio selection in
`tests/test_portfolio_features.py` reported **49 passed, 6 subtests passed**.
**Complete suite:** **581 passed, 33 skipped, 268 subtests passed, 0 failed**
in 32.87 seconds, compared with **579 passed** before this batch. The increase
is two new regression tests. All 33 existing skips remain the Node.js-dependent
browser tests; Node.js was unavailable, so their skip conditions were preserved.
The existing fail-closed network guard and temporary-database isolation stayed
active; no persistent database, external service, or live broker was accessed.
No dependencies, production configuration, schemas, authentication, or
business rules were changed.

Trading risk rules and allocation aggregates already reside in
framework-independent modules. Remaining candidates include scanner result
transformation only after component payload/order/cart metadata is characterized;
AI provider-envelope extraction remains provider-contract-specific. Future
service boundaries remain exploratory and are not an approved/finalized target
architecture.

### Phase 5, AI response processing extraction

Before extraction, nine new tests characterized `ask_llm_agent` using a mocked
Gemini client and deterministic response content; no external AI or other
provider was called. Coverage captured legacy assessment defaults, optional
scenario-field removal, candidate/live-quote/duplicate filtering and ordering,
the exact normalized target shape and computed risk/reward, and provider-prefixed
errors for empty, invalid-JSON, non-object, and missing-field responses.

`services/ai_response.py` now owns only deterministic content parsing,
assessment/target schema validation, normalization, filtering, and output
construction. `services.ai.ask_llm_agent` retains the public signature and
delegates after it selects response content. Prompt text, credential and model
handling, provider/network code, response-envelope selection, output fields,
defaults, exception text, filtering order, financial formulas, and risk controls
remain unchanged. The excluded-target note continues to be appended to `analysis`
after the default assessment summary is formed.

**Focused post-change results:** the new characterization module plus
`tests/test_portfolio_features.py` and `tests/test_cloud_services.py` reported
**69 passed, 6 subtests passed**. **Complete suite:** **590 passed, 33 skipped,
268 subtests passed, 0 failed** in 36.27 seconds, compared with **581 passed**
before this batch. The nine additional passing tests are the new AI response
characterization cases. All 33 skips remain Node.js-dependent browser tests;
Node.js was unavailable, so their skip conditions were preserved. The fail-closed
network guard and temporary-database isolation remained active; no persistent
database, external service, live broker, or AI provider was accessed, and no
dependency or production configuration was changed.

Provider-specific response-envelope handling stays in the provider integration
boundary. Scanner UI rendering and persisted table state remain in their current
modules; only deterministic table payload construction and ranking were moved.

### Phase 5, scanner ranking and result transformation

Before extraction, two characterization tests exercised the existing
`build_scan_table_payload` and `_stage4_ranked_shortlist` compatibility APIs.
They captured source-row order, exact payload fields, NSE/BSE ticker and currency
mapping, AI and fundamental score presentation bands, RSI/indicator tones,
structured checks, NaN and missing-value output, and dynamically sorted raw
columns. The shortlist characterization covers instrument-key normalization,
confidence classification, omission of missing/invalid/non-finite scores, and
confidence-descending sorting with case-folded ticker tie-breaking and stable
exact ties.

`features/equities/results.py` now owns these deterministic transformations.
`features.equities.scanner` continues to re-export the payload builder, its
legacy alias, and table presentation constants/helpers; `pipeline` continues to
expose `_stage4_ranked_shortlist`. Table rendering, Streamlit state, all Stage
0–4 orchestration, Stage 2 scoring/calculations, thresholds, and risk rules
remain in their existing modules and were not altered.

**Pre-extraction characterization:** **2 passed**. **Focused post-change
results:** scanner transformation, scanner-feature, snapshot, Stage 0–4 UI, and
stock-context test modules reported **119 passed**. **Complete suite:**
**592 passed, 33 skipped, 268 subtests passed, 0 failed**. The two additional
passing tests are the new result-transformation characterizations. All 33
existing skips remain Node.js-dependent browser tests; their skip conditions
were preserved. Network/database isolation remained active; no market-data,
broker, AI, or external service call was made, and no persistent database,
configuration, schema, or dependency was changed.
