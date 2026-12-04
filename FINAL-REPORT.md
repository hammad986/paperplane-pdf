# Paperplane PDF Editor v1.0.0 — Final Launch-Readiness Report

**Release Version:** `1.0.0`  
**Live Deployment:** `https://paperplane.qd.je` (`54.173.39.145`)  
**Verified App/Asset Commit:** `e89d7b8d0f93336371a799a9ebdb589bf24ae174` (`e89d7b8`)  
**Live `/api/health`:** `{"status":"ok","service":"paperplane-pdf","version":"1.0.0","auth_required":false,"workers":2,"max_file_size_mb":500,"job_ttl_hours":24}`

---

## 1. What Was Fixed, Item by Item

### A. Phase A Gate Items (P0 Blockers, Critical P1s, Core 9, and Hammad's Plan)

#### P0 Release Items (`IDs 1, 2, 4, 93, 98, 101, 340, 358`)

| ID | Issue | Resolution & Verification Status | Key Files & Live Evidence |
| --- | --- | --- | --- |
| **ID 1** | AI Translate failing/timing out on 4p & 69p ES/HI (and non-Latin scripts) | **Fixed & Verified Live (12/12 + 3/3 AR/JA/ZH).** Replaced multi-font per-block `@font-face` (`24.35 MB` per block) and in-memory multi-page overlay PDFs (which caused container `OOMKilled` at `98%` on 69p) with compiled-in MuPDF script rendering (`_supports_builtin_html_script`), script-filtered `_load_translation_script_fonts`, disk-backed 1-page scratch PNG composition, cross-worker `fcntl.flock` rolling Bluesminds RPM pacing (`5` requests / `64.0s` refreshing timestamp at HTTP completion), burst-vs-RPM `429` separation, `60 segs / 6200 chars` batching on 69p (`24` batches), and `DOCUMENT_AI_BUDGET_SECONDS = 720.0` / `AI_TRANSLATION_REQUEST_TIMEOUT_SECONDS = 760.0`. | `ai_engine.py`, `server.py`, `tests/test_v38_regressions.py` — Live EC2: `translate_4p_es` 3/3 (`19.34s–20.84s`), `translate_4p_hi` 3/3 (`17.30s–56.16s`), `translate_69p_es` 3/3 (`555.96s–658.02s`, 69p, 0 replacement chars), `translate_69p_hi` 3/3 (`592.05s–640.56s`, 69p, 0 replacement chars). |
| **ID 2** | Executive Brief / AI Summarize / AI Chat & Extract failing on 69p documents | **Fixed & Verified Live (8/8).** Added `_document_ai_deadline`, `"chat_template_kwargs": {"enable_thinking": False}` (with automatic strip-and-retry on `400`/`422`), empty `[DONE]` stream error detection in `stream_bluesminds`, chunk halving recovery on 69p Brief synthesis, `48.0s` live brief call budget (preserving `SUMMARY_CALL_TIMEOUT_SECONDS = 30.0`), and `AI_SUMMARY_REQUEST_TIMEOUT_SECONDS = 760.0`. | `ai_engine.py`, `server.py`, `tests/test_v38_regressions.py` — Live EC2: `brief_69p` 3/3 `provider_synthesized` PDFs (`889,972–913,772 B`, `17–35` citations), `summarize_4p_under_40s` (`8.75s`, `2,606 chars`), `ai_extract_4p_live` (`200 OK`), `chat_summarize_69p` SSE stream 3/3 (`25.86s–66.45s`, `leaked_http=False`). |
| **ID 4** | Cloud Import from Google Drive / URL unreliable or multi-worker artifact mismatch | **Fixed & Verified Live.** Hardened Cloud Sync artifact routing (`/api/cloud/sync`, `/api/cloud/sync/artifact/{artifact_id}` backed by shared storage across workers), SSRF/redirect/content-type validation, and non-PDF rejection. | `server.py`, `converters.py` — Live EC2 (`id4_cloud_sync_live`): W3C PDF import `HTTP 200`, Google Drive non-PDF (`PNG`) rejected `HTTP 400`. |
| **ID 93** | Redeploy wipes user accounts/billing data | **Fixed & Verified Live.** Configured persistent host mount for `/data` (`PAPERPLANE_DATA_DIR=/data`, `DATABASE=/data/paperplane.sqlite3`), verified `paperplane-backup` healthy, and verified newly registered test user survives full EC2 container recreation. | `config.py`, `persistence.py` — Live EC2 (`core9_az`): test user persisted cleanly across `paperplane-app` container restart (`db_survives_restart` PASS). |
| **ID 98** | Pro checkout is Cashfree sandbox (`TEST`) in production | **Owner-Gated (Code Ready / Env Still `TEST`).** Verified Cashfree signature verification (`_signed_cashfree_webhook`), idempotent settlement, `DISPUTE_CREATED` vs `DISPUTE_CLOSED` (`MERCHANT_LOST`) webhook logic, tier downgrade guard (`409` on lower-tier checkout), and Launch Reset Order Reconciliation in code & pytest. Live EC2 still runs `CASHFREE_ENV='TEST'`; real ₹19 `PROD` transaction + webhook verification must be completed by the Owner after switching to `PROD` credentials. | `server.py`, `persistence.py`, `config.py`, `tests/test_v38_regressions.py` (`test_id577`, `test_id578`). |
| **ID 101** | Public repo / secret exposure / admin secret code risk | **Partially Completed (Scrubbed History Clean; Owner Must Lock Repo & Rotate).** Verified no hardcoded fallback secret in `server.py` (uses `PAPERPLANE_ADMIN_CODE` / runtime config), narrowed `.gitleaks.toml` to synthetic test strings, reduced `.git` to `9.3M`, and verified `85 commits scanned` with **`no leaks found`**. Still **Owner-Gated**: making the GitHub repository Private, force-pushing scrubbed `main` (`origin/main` is still at `5078e49` because container lacks GitHub push credentials), and final rotation of all deployment/API/SMTP/OAuth/Cashfree keys. | `.gitleaks.toml`, `.gitignore`, `server.py` — Local Gitleaks re-scan: `no leaks found`. |
| **ID 340** | Mobile bottom bar overlaps desktop/laptop controls / sticky footer collisions | **Fixed & Verified Live.** Scoped responsive breakpoints cleanly across `390x844` mobile, `820x1180` tablet, `1366x768`, and `1440x900` desktop so bottom bar, toast stack, cookie banner, and action buttons never collide or truncate controls. | `web/assets/styles.css`, `web/index.html` — Live Playwright (`browser_mobile_tablet_390_820`): PASS on `390x844` & `820x1180`. |
| **ID 358** | Sign-in reliability (`Email 2FA` + Google OAuth) | **Partially Completed (Email/2FA + Popup Fallback Fixed & Verified Live; Interactive Consumer Google OAuth Owner-Gated).** Fixed email delivery (`Paperplane-Email/1.0`, SMTP enabled on EC2), verified `3x` consecutive Email 2FA OTP logins (`EMAIL=[True, True, True]`) + `/api/auth/google` backend verification (`tests/test_frontend_contracts.py`) + live popup-blocker button reset (`id358_google_signin_error_reset`). Interactive end-to-end consumer click through Google's live hosted consent screen requires a human Google account Owner sign-in check. | `email_service.py`, `server.py`, `web/assets/app.js` — Live EC2: 3/3 Email 2FA logins PASS, blocked-popup state reset PASS. |

#### Critical P1 Items (`IDs 453, 498, 542, 563, 573, 582`)

| ID | Issue | Resolution & Verification Status | Key Files & Live Evidence |
| --- | --- | --- | --- |
| **ID 453** | 3rd consecutive 2FA sign-in rejects valid OTP | **Fixed & Verified Live.** Stabilized OTP consumption/session creation and rate-limit handling across repeated sign-ins. | `server.py`, `persistence.py` — Live EC2 (`live_phase_a.py`): 3 consecutive fresh OTP logins + 3 Admin logins (`EMAIL=[True, True, True] \| ADMIN=[True, True, True]`). |
| **ID 498** | Guest quota counter stale / out of sync across tabs | **Fixed & Verified Live.** Added `broadcastQuotaOperationsToday` cross-tab storage propagation + server `/api/quota/check` refresh so guest quota stays synchronized across tabs and reloads (`paperplane_guest_quota`). | `web/assets/app.js`, `server.py` — Live EC2 (`browser_cross_tab_quota_sync`): `before='0 / 10'`, after server op synced across tabs to `'1 / 10'`. |
| **ID 542** | Legal/compliance pages 404 or placeholder grievance details | **Code/Routes Fixed; Owner Grievance Values Needed.** Implemented live HTTP 200 HTML routes for `/privacy`, `/terms`, `/cookies`, `/refund`, `/contact`, `/about`, `/grievance`, `/pricing`, `/download`, `/apps`, `/faq`, `/developers`, and `/ads.txt`; verified `browser_visible_info_legal_clean` (`issues=[]`). `PAPERPLANE_GRIEVANCE_OFFICER_{NAME,EMAIL,PHONE,ADDRESS}` and `SUPPORT_EMAIL` remain unset on EC2 (`<set:False>`) pending Owner-supplied details. | `server.py`, `web/index.html` — Live EC2: all routes `HTTP 200`, `fake_phone=False`, `issues=[]` (`DRAFT` match in raw HTML confirmed to be only Studio Stamp button `<span class="stamp-badge">DRAFT</span>`, `72 DPI (Draft)`, and `Studio draft recovery`). |
| **ID 563** | Missing AI fallback / poor 429 busy handling | **Fixed in Code & Tested Live on Primary; Owner Secondary Vendor Key Needed.** Unified Bluesminds retry/cooldown pacing and user-facing busy messaging across Chat, SSE Stream, Extract, Brief, and Translate (`test_id566_id563_chat_and_stream_429_retries_and_busy_copy`). `ADMIN_AI_PROVIDER=''` / `ADMIN_AI_MODEL=''` on EC2; Owner must configure a secondary fallback API key/model in Admin if a non-Bluesminds vendor failover is desired. | `ai_engine.py`, `server.py`, `tests/test_v38_regressions.py` |
| **ID 573** | HTML-to-PDF RAW-HTML SSRF & JS execution | **Fixed & Verified Live.** Added `_validate_raw_html_ssrf` pre-flight blocking internal/loopback/metadata/file URIs in HTML, CSS `url(...)`, and `<meta refresh>`, enforced headless Chrome `disable_js=True` and pinned public DNS `host_resolver_rules` (`MAP host ip`). | `converters.py`, `tests/test_v38_regressions.py` (`test_id573_*`) — Live EC2 (`id573_live_ssrf_block`): internal IP URL rejected cleanly in browser/server. |
| **ID 582** | Gitleaks hits & repo hygiene | **Fixed & Verified Local (`0` leaks).** Removed `reports/` artifacts from git tracking via `.gitignore`, added narrow `.gitleaks.toml` allowlists strictly for documented synthetic test strings (`RESEND_API_KEY`, fake `reset_token`, `SMTP_PASSWORD`) and API retry docs, and verified full git history clean. | `.gitleaks.toml`, `.gitignore` — `85 commits scanned`, `no leaks found`. |

#### Core 9 Items (`IDs 333, 369, 375, 376, 427, 434, 435, 456, 467`) + Hammad's Plan (`IDs 458–460`)

| ID | Issue | Resolution & Verification Status | Key Files & Live Evidence |
| --- | --- | --- | --- |
| **ID 333** | Metadata edit blanks Creator/CreationDate/ModDate | **Fixed & Verified Live.** Fixed client XMP provenance fallback (`web/assets/local_pdf_worker.js`) and server metadata preservation across incremental xref/stream saves. | `web/assets/local_pdf_worker.js`, `converters.py` — Live EC2 (`live_core9_az.py`): 69p metadata save (`meta_69p.pdf`, `5,535,295 B`, `pages=69`) PASS. |
| **ID 369** | Stale document shown in fresh Studio session | **Fixed & Verified Live.** Isolated Studio IndexedDB/session restore per active document session so new guest/fresh sessions boot empty (`page_count='0'`). | `web/assets/app.js`, `web/assets/editor.js` — Live EC2 (`id369_fresh_session_empty_studio`): `page_count='0'`. |
| **ID 375** | Studio Compress modal fails silently after quota deduction | **Fixed & Verified Live.** Fixed Studio compression progress modal, optimization worker communication (`web/assets/optimization_engine.js`), and downloaded file integrity. | `web/assets/optimization_engine.js`, `web/assets/app.js` — Live EC2 (`id375_compress_exam_pass_disk`): `4p`, `154,109 B`; Playwright `id524_studio_compress_progress`: `progress_seen=True`. |
| **ID 376** | Studio OCR stalls at 60% / fails on 69p scanned docs | **Fixed & Verified Live.** Fixed OCR worker batching/grouping (`_ocr_single_page_worker`), monotonic progress tracking, and Studio `Selected Pages` count accuracy. | `converters.py`, `web/assets/app.js` — Live EC2 (`id376_ocr_69p_disk`): 69p OCR completed in `96.53s`, `69p`, `125,574 chars`, `ocr_69p.pdf` (`5,849,382 B`). |
| **ID 427** | Execute Hardened Redaction fails / false positives | **Fixed & Verified Live.** Fixed dehyphenated wrapped-term redaction + honest missing-keyword error reporting (`tests/test_v26_phase1_regressions.py::test_id14_annotate_and_redact_dehyphenated_wrapped_terms`). | `converters.py`, `web/assets/app.js` — Live EC2 (`live_core9_az.py`): `"confidential"` completely erased from `redacted.pdf` (`1,008 B`). |
| **ID 434** | `1366x768` topbar overlap (Native Apps vs View plans) | **Fixed & Verified Live.** Adjusted topbar tab flex/breakpoint layout so tabs and CTA never overlap at `1366x768`. | `web/assets/styles.css` — Live EC2 (`layout_1366x768_topbar`): `apps=None` (clean collapse/wrap) vs `plans={'x':974,'y':12,...}`. |
| **ID 435** | Silent Google Sign-In failure under blocked popups | **Fixed & Verified Live.** Wrapped `invokeGoogleCodeClientWithPopupFallback` so blocked/suppressed popups reset button spinner/busy state and display actionable fallback error copy. | `web/assets/app.js` — Live EC2 (`id358_google_signin_error_reset`): `hasBtn=True`, `busy=False`. |
| **ID 456** | Plan expiry date/time missing / stale expiry on upgrades | **Fixed & Verified Live.** Rendered `formatPlanExpiryDate(subscription_expires_at)` in Billing UI (`Active plan valid until ...` vs `Active (Legacy Pro · no fixed expiry)`), plus cleared stale `subscription_expires_at` (`NULL`) in `set_user_tier` on unbounded plan transitions (`004dc19`). | `persistence.py`, `server.py`, `web/assets/app.js`, `tests/test_v38_regressions.py` (`test_id456_*`) — Live EC2 (`plan_expiry_vs_unbounded`): PASS. |
| **ID 467** | Studio reload loses document / annotations | **Fixed & Verified Live.** Persisted Studio document state + annotations cleanly across same-session page reload. | `web/assets/app.js`, `web/assets/editor.js` — Live EC2 (`id467_studio_reload_restores`): `restored_objs=1`. |
| **IDs 458–460** | Hammad's Plan (Co-admin session RBAC, 24h lockout removal, 3-step Step1 -> OTP -> Admin Secret Code auth) | **Fixed & Verified Live.** Enforced co-admin session read-only revoke (`403` on DELETE, `ID 458`), removed 24h lockout in favor of email verification recovery (`ID 459`), and enforced 3-step Owner admin login (`ID 460`). | `server.py`, `persistence.py`, `web/assets/admin.js`, `tests/test_admin_security_v9.py`, `tests/test_launch_audit_v13.py` — Live EC2 (`hammad_plan_admin`): `unauth=401 status=200 bad_step1=401`, `ADMIN=[True, True, True]`. |

### B. Phase B Backlog Items Verified in Release `v1.0.0`

- **ID 514 (`24h` / `86,400s` Retention Parity & Live Purge):** Aligned `config.py`, `.env.example`, `README.md`, `docs/DEPLOYMENT.md`, `server.py`, `web/index.html`, `/api/health`, and `/privacy` on `24 hours` (`86400s`), and verified live disk deletion (`TTL=86400|BEFORE=True|AFTER=False`).
- **ID 524, 536, 537, 538 (Studio UX):** Live Playwright verified Studio Compress progress visibility (`id524_studio_compress_progress`), Page Clear wiping placed objects (`id536_studio_clear_page`), Export PDF clearing the unsaved/dirty badge (`id537_studio_export_clears_unsaved`, `studio_edited.pdf` `309,215 B`), and OCR `Selected Pages (10)` label accuracy (`id538_studio_ocr_selected_count`).
- **ID 529 (Cold Boot Guest Quota):** Resolved `Checking usage…` hang on initial load; live EC2 displays `0 / 10` and `Guest Explorer` cleanly (`id529_guest_cold_boot`).
- **ID 540, 547 (Modal Close Target & Toast Stacking):** Live mobile (`390x844`) & desktop verified modal close buttons `>= 42x42px` (`>= 40x40` spec) and modals dismissal/z-index cleanly above transient toasts.
- **ID 541 / 585 (OCR Multi-Word Visual Line Grouping):** Grouped extracted OCR words on the same horizontal visual line into coherent lines (`_insert_grouped_ocr_words`); live EC2 verified `ocr_multiline.pdf` (`16,016 B`, `9.14s`, `2` grouped lines).
- **ID 544 (Fill Form Field Chips):** Live Playwright verified `CHECKBOX` and `TEXT` chips render cleanly on uploaded AcroForm PDFs (`id544_fill_form_checkbox_chip`).
- **ID 546 / 580 (Guest Large Compare):** Live EC2 completed 69p vs 10p text comparison for unauthenticated guest (`compare_guest.txt`, `82,829 B` on disk, `>80,165` compared chars).
- **ID 551 (Multi-Script CJK & Arabic PDF Translation):** Live EC2 translated 10p `notes_10p.pdf` cleanly into Arabic (`trans_10p_ar.pdf`, `10,120,551 B`, `97.75s`, `Noto Sans Arabic Regular`), Japanese (`trans_10p_ja.pdf`, `12,919,367 B`, `43.45s`, `IPAPGothic Regular`), and Simplified Chinese (`trans_10p_zh.pdf`, `9,790,185 B`, `151.53s`, `WenQuanYi Zen Hei Regular`), all `100%` (`1.0`), `10p`, `0` replacement glyphs, with page-1 PNG renders visually inspected via `read_file`.
- **ID 554 (`/api/system/cleanup` RBAC):** Live EC2 verified `401` unauthenticated, `403` signed-in `pro` user, and `200` superadmin session.
- **ID 564 (Admin Launch Reset):** Preview/OTP/confirmed-LAUNCH reset and Cashfree `UNKNOWN` order reconciler active in `server.py`, `persistence.py`, and `web/assets/admin.js` (to be executed by Owner only at launch cutover).
- **ID 575 (PNG Target-KB Export):** Live Playwright compressed noisy >100 KB PNG to `compressed.png` (`40,140 B`, within `<= 46 KB` target).
- **ID 576 (`app.py` `.env` & Uvicorn Worker Config):** Tested `.env` loading, TCP port range validation, `1..N` worker validation, and `timeout_worker_healthcheck` (`test_id576_app_reads_dotenv_and_validates_port_and_workers`).
- **ID 577 & 578 (Billing Tier Protection & Disputes):** Verified active higher-tier downgrade block (`409` on checkout + ignored downgrade webhook) and dispute open vs lost entitlement revocation (`test_id577_*`, `test_id578_*`).
- **ID 579 (Partial Translation Ratio Accounting):** Verified progress/failure percentages reflect translated *source characters* rather than total block counts (`test_id579_partial_translation_counts_only_translated_source_chars`).
- **ID 583 (Back/Forward History Across 6 Aliases):** Live Playwright verified direct load and browser `go_back()` / `go_forward()` across `/login`, `/signin`, `/signup`, `/register`, `/convert-pdf`, and `/pdf-security` (`auth_bf=[True, True, True, True]`).
- **ID 584 (Accessible Modals & Synchronous Focus Trap):** Fixed synchronous Settings focus trap (`996b858`), verified `role="dialog"`, `aria-modal="true"`, Tab trapping, Escape close, and focus restoration on `#command-modal` and `#settings-modal`.

---

## 2. Deployed Build Identity

- **Live Base URL:** `https://paperplane.qd.je` (`54.173.39.145`)
- **Verified Code & Runtime Commit (`EC2_HEAD`):** `e89d7b8d0f93336371a799a9ebdb589bf24ae174` (`2026-12-05T00:04:34+05:30`, `Cap live Bluesminds RPM at 5/64s and set 720s large-doc translation budget`)
- **Docker Services:** `paperplane-app` (image built `2026-12-04 18:35:47 +0000 UTC`, healthy), `paperplane-backup` (healthy), `paperplane-pdf-nginx-1`
- **Health Endpoint (`GET /api/health`):**  
  `{"status":"ok","service":"paperplane-pdf","version":"1.0.0","auth_required":false,"workers":2,"max_file_size_mb":500,"job_ttl_hours":24}`
- **Live vs Local Asset Parity (`0` diff lines across all audited bundles):**

| File | Local MD5 (`e89d7b8`) | Live EC2 MD5 (`paperplane.qd.je`) | Exact Match |
| --- | --- | --- | --- |
| `web/assets/app.js` | `1601688f6114ba28c06cdf98c6e2d09c` | `1601688f6114ba28c06cdf98c6e2d09c` | **YES (`DIFF_LINES_0`)** |
| `web/assets/styles.css` | `43da7d24a2ad425d9bf988b91c2eb065` | `43da7d24a2ad425d9bf988b91c2eb065` | **YES (`DIFF_LINES_0`)** |
| `web/assets/pdf_runtime.js` | `aed5c9b8764296b6cb040fa8f37b84c1` | `aed5c9b8764296b6cb040fa8f37b84c1` | **YES (`DIFF_LINES_0`)** |

- **Syntax Validation:** `node --check` passed on all `web/assets/*.js` files.
- **Note on This Documentation Commit:** Immediately after writing `FINAL-REPORT.md`, it is committed as a documentation-only commit atop `e89d7b8` and synced to EC2 so `EC2_HEAD == LOCAL_HEAD` with zero code/asset changes and identical MD5s.

---

## 3. Pytest Logs (Full Suite on Immutable Code Commit `e89d7b8`)

- **Gate Thresholds:** Gate `>= 891` | Floor `>= 831` | Required Explicit Regression: `tests/test_v26_phase1_regressions.py::test_id14_annotate_and_redact_dehyphenated_wrapped_terms`

### Run 1 (`PAPERPLANE_SKIP_DOTENV=1 python3 -m pytest -q`)

```text
........................................................................ [  7%]
........................................................................ [ 15%]
........................................................................ [ 23%]
........................................................................ [ 31%]
........................................................................ [ 39%]
........................................................................ [ 47%]
........................................................................ [ 55%]
........................................................................ [ 63%]
.................................................................... [ 70%]
........................................................................ [ 78%]
........................................................................ [ 86%]
........................................................................ [ 94%]
..................................................                       [100%]
910 passed, 6 warnings, 4 subtests passed in 287.91s (0:04:47)
```

### Run 2 (`PAPERPLANE_SKIP_DOTENV=1 python3 -m pytest -q`)

```text
........................................................................ [  7%]
........................................................................ [ 15%]
........................................................................ [ 23%]
........................................................................ [ 31%]
........................................................................ [ 39%]
........................................................................ [ 47%]
........................................................................ [ 55%]
........................................................................ [ 63%]
.................................................................... [ 70%]
........................................................................ [ 78%]
........................................................................ [ 86%]
........................................................................ [ 94%]
..................................................                       [100%]
910 passed, 6 warnings, 4 subtests passed in 282.70s (0:04:42)
```

### Explicit `ID 14` Wrapped-Term Annotate & Redact Check (`PAPERPLANE_SKIP_DOTENV=1 python3 -m pytest tests/test_v26_phase1_regressions.py::test_id14_annotate_and_redact_dehyphenated_wrapped_terms -v`)

```text
tests/test_v26_phase1_regressions.py::test_id14_annotate_and_redact_dehyphenated_wrapped_terms PASSED [100%]
======================== 1 passed, 2 warnings in 3.06s =========================
```

---

## 4. Security (`ID 582`), Retention (`ID 514`), Routing (`ID 583`), and Single-Session Live AI (`IDs 1, 2`)

### A. Gitleaks Classification & Full-History Re-Scan (`ID 582`)

- **Command:** `gitleaks git --config .gitleaks.toml --redact -v .`
- **Result (code commit `e89d7b8`):** `85 commits scanned.` | `scanned ~15928214 bytes (15.93 MB) in 4.08s` | **`no leaks found`** (also re-verified `0` leaks after committing `FINAL-REPORT.md`)
- **Repository `.git` Size:** `9.3M` (`< 30M` gate)
- **Allowlist Classification in `.gitleaks.toml`:**
  1. `paperplane-admin-fallback` / `paperplane-compose-admin-fallback`: allows literal `[REDACTED]` scrubbing marker and synthetic fallback assembly exclusively inside `tests/test_launch_audit_v14.py`.
  2. `curl-auth-header`: allows shell documentation variable placeholders (`${PAPERPLANE_API_KEY}`, `YOUR...API KEY`).
  3. `generic-api-key`: allows variable name `custom_key`, synthetic idempotency strings in `docs/API_GUIDE.md` / `docs/TEST_EVIDENCE.md` / `reports/launch-audit-v23/browser-id106-idempotent-submit-retry.json`, and strictly enumerated unit-test dummy placeholders (synthetic Resend mock value, mock reset token, and synthetic SMTP password in `tests/test_v37_regressions.py`, `tests/test_v35_regressions.py`, and `tests/test_email_and_waitlist.py`). **Zero live credentials or secret values exist in tracked files or git history.**

### B. 24-Hour Retention Alignment & Live Disk Purge (`ID 514`)

- **Static Parity:** `config.py` (`JOB_TTL_SECONDS = 24 * 60 * 60`), `.env.example` (`86400`), `docs/DEPLOYMENT.md` (`86400` / `24 hours`), `README.md` (`24 hours`), `server.py` (all operation descriptions + `/api/health`), `web/index.html` (`24 hours by default`), and `/privacy` (`200 OK`) all agree on **24 hours (`86,400s`)**.
- **Live EC2 Purge Check (`id514_live_ttl_cleanup_disk`):** Verified live container env reports `TTL=86400`, stale test job artifact present before purge (`BEFORE=True`), and removed on disk after cleanup execution (`AFTER=False`).

### C. Back/Forward History Regression (`ID 583`)

- Live Playwright Chromium (`live_phase_a.py`) loaded `/login`, `/signin`, `/signup`, `/register` directly (opening `#auth-modal` on all 4), pushed `/convert-pdf` -> `/pdf-security` -> `/login` -> `/signin` -> `/signup` -> `/register`, and verified `page.go_back()` / `page.go_forward()` restored the exact active view/modal on every step (`auth_bf=[True, True, True, True]`).

### D. Single-Session Live Bluesminds AI Matrix (`live_phase_b_ai.py` on EC2 — `23/23` PASS, `0` Failures)

Executed inside one continuous live session against `https://paperplane.qd.je` on commit `e89d7b8` (ephemeral QA user `a8447c1246c243f2b6540f7eb18b6af0`, deleted cleanly after run):

| Check | Runs | Live Result & Observed Metrics |
| --- | --- | --- |
| `brief_69p` (Executive Brief 69p PDF & MD) | 3/3 | Run 1: `361.38s` (`5,247 chars`, `26` citations, `2p`, `895,563 B`); Run 2: `118.18s` (`3,910 chars`, `17` citations, `2p`, `889,972 B`); Run 3: `124.93s` (`9,411 chars`, `35` citations, `3p`, `913,772 B`). All `provider_synthesized`. |
| `summarize_4p_under_40s` | 1/1 | `8.75s` (`provider_synthesized`, `2,606 chars`, `citations=[1, 2, 3, 4]`). |
| `ai_extract_4p_live` | 1/1 | `200 OK`, `doc_type="general"`, `title="Introduction to Machine Learning Class Notes"`. |
| `chat_summarize_69p` (SSE stream) | 3/3 | Run 1: `25.86s` (`6,479 chars`); Run 2: `51.58s` (`3,560 chars`); Run 3: `66.45s` (`5,737 chars`). All cited, `leaked_http=False`. |
| `translate_4p_es` (`<60s`, `100%`) | 3/3 | Run 1: `20.84s` (`895,858 B`); Run 2: `19.34s` (`900,291 B`); Run 3: `20.22s` (`905,417 B`). |
| `translate_4p_hi` (`<60s`, `100%`) | 3/3 | Run 1: `56.16s` (`872,076 B`); Run 2: `17.30s` (`873,401 B`); Run 3: `21.31s` (`864,180 B`). |
| `translate_69p_es` (`100%`, `69p`, 0 tofu) | 3/3 | Run 1: `658.02s` (`11,088,941 B`); Run 2: `555.96s` (`11,042,323 B`); Run 3: `574.27s` (`11,406,875 B`). |
| `translate_69p_hi` (`100%`, `69p`, 0 tofu) | 3/3 | Run 1: `615.78s` (`18,011,211 B`); Run 2: `640.56s` (`17,966,699 B`); Run 3: `592.05s` (`18,034,377 B`). |
| `id551_translate_10p_{ar,ja,zh}` (`100%`, `10p`) | 3/3 | Arabic: `97.75s` (`10,120,551 B`, `Noto Sans Arabic Regular`); Japanese: `43.45s` (`12,919,367 B`, `IPAPGothic Regular`); Chinese: `151.53s` (`9,790,185 B`, `WenQuanYi Zen Hei Regular`). All 3 rendered PNGs inspected cleanly (`replacement_chars=0`). |

---

## 5. Self-Retest Results (`97/97` Live Checks Passed on `e89d7b8`)

### A. Live Suites Executed on Production (`https://paperplane.qd.je`)

1. **`live_phase_a.py` (Chromium Playwright + API Security + Tier Matrix): `41/41` PASS (`0` failures, zero console page errors)**
   - Verified viewports: `1440x900` desktop, `1366x768` laptop topbar, `820x1180` tablet, `390x844` mobile.
   - Public routes (`16` HTML/text endpoints): all `HTTP 200`, `browser_visible_info_legal_clean` `issues=[]`, `/api/system/cleanup` RBAC (`401`/`403`), `3x` Email 2FA & Admin logins (`[True, True, True]`), all 4 paid tier capability matrices (`500 MB`, `Unlimited`), guest cold boot (`0 / 10`, `Guest Explorer`), `#command-modal` & `#settings-modal` dialog focus traps, 6-route Back/Forward, cross-tab guest quota sync (`0 / 10` -> `1 / 10`), Google popup-blocked UI recovery, Fill Form `CHECKBOX`/`TEXT` chips, SSRF private-IP rejection.
   - Verified disk artifacts: `compressed.png` (`40,140 B`), `compare_guest.txt` (`82,829 B`), `big_merged_800p.pdf` (`369,647 B`, `800p`), `ocr_multiline.pdf` (`16,016 B`, `9.14s`, 2 grouped lines), `studio_edited.pdf` (`309,215 B`, `unsaved` indicator cleared after export).
   - Ephemeral user `d15a54c582db43d6974ad2636925aa1f` deleted cleanly.

2. **`live_core9_az.py` (Hammad's Plan, Core 9, Restart Persistence, 22 A–Z PDF Tools): `33/33` PASS (`0` failures)**
   - Admin 3-step auth/RBAC (`unauth=401 status=200 bad_step1=401`), Cloud Sync (`w3c=200`, PNG `400`), live 24h TTL cleanup (`TTL=86400|BEFORE=True|AFTER=False`), Plan expiry vs Legacy Pro (`Active plan valid until 05 Dec 2026, 02:46` vs unbounded), Studio reload object retention (`restored_objs=1`) vs fresh empty session (`page_count='0'`), and SQLite container restart survival (`db_survives_restart`).
   - Verified A–Z output downloads on disk: `meta_69p.pdf` (`5,535,295 B`, `69p`), `redacted.pdf` (`1,008 B`), `exam_compressed_4p.pdf` (`154,109 B`, `4p`), `ocr_69p.pdf` (`5,849,382 B`, `69p`, `96.53s`, `125,574 chars`), plus valid outputs for `split` (`60,356 B`), `rotate` (`155,975 B`), `remove` (`153,107 B`), `crop` (`154,183 B`), `watermark` (`176,035 B`), `page_numbers` (`167,339 B`), `sign` (`155,122 B`), `flatten` (`1,048 B`), `grayscale` (`260,439 B`), `mask_aadhaar` (`1,074 B`), `pdf_to_text` (`7,211 B`), `pdf_to_markdown` (`7,489 B`), `pdf_to_word` (`38,766 B`), `pdf_to_excel` (`7,507 B`), `pdf_to_pdfa` (`40,009 B`), `pdf_to_jpg` (`638,392 B`), `pdf_to_powerpoint` (`650,261 B`), `jpg_to_pdf` (`11,789 B`), `photo_resize` (`489 B`), `photo_merge` (`3,692 B`), `repair` (`154,374 B`), and `protect`/`unlock` roundtrip (`157,508 B`, `enc=1`, `clear=True`).
   - Ephemeral user `07c27ccbf88c48da95cc0af1e045bfbf` deleted cleanly.

3. **`live_phase_b_ai.py`: `23/23` PASS (`0` failures)** — see §4D above.

### B. Debug & Hardening Iteration Loops During Final Verification

Each live test failure uncovered during EC2 deployment was diagnosed, unit-tested, and re-verified on live production:

1. **`6e31abb`:** Bundled core Phase A/B fixes, SSRF HTML preflight, `.env` loader (`app.py`), `24h` TTL alignment, OCR line grouping, partial translation accounting, and initial `test_v38_regressions.py`.
2. **`996b858`:** Fixed synchronous Settings modal focus trap discovered during Playwright accessibility verification; bumped `app.js?v=267`.
3. **`004dc19`:** Fixed `set_user_tier` leaving stale `subscription_expires_at` when upgrading to unbounded tiers (`ID 456`).
4. **`01acc0f` & `546bd61`:** Resolved live 69p Brief chunk timeouts, `"chat_template_kwargs": {"enable_thinking": False}` handling in Bluesminds streams, empty `[DONE]` stream error propagation, and cross-worker `fcntl.flock` RPM pacing.
5. **`51d845e`:** Resolved container `OOMKilled` at `98%` on 69p translation by switching from per-block `@font-face` (`24.35 MB`/block) + 1,704-page overlay PDF in RAM to built-in MuPDF script rendering + disk scratch PNGs (`29.85s`, `+37.9 MB` delta RSS locally).
6. **`daf9484` & `e89d7b8`:** Resolved live upstream Bluesminds `8 req/min` 429 limits on 69p runs by capping live Bluesminds RPM at `5` per `64.0s` refreshed on HTTP completion, widening `69p` translation batches to `60 segs / 6200 chars` (`24` batches), and setting `DOCUMENT_AI_BUDGET_SECONDS = 720.0` / `760.0s` endpoint timeouts — yielding the clean `97/97` live pass.

---

## 6. Owner Steps Remaining

These items require Owner credentials, GitHub permissions, live payment cards/Accounts, or Owner legal/business inputs that cannot be executed by an automation agent:

- **ID 101 (GitHub Privacy, Scrubbed Push & Secret Rotation):** Change GitHub repository visibility to **Private**, force-push the scrubbed local `main` branch (`origin/main` is still at `5078e49` because this container has no GitHub credentials), and rotate all live deployment credentials (Admin code, session signing salt, AI provider tokens, SMTP password, Google OAuth credential, and Cashfree gateway credentials).
- **ID 98 (Live Production Cashfree ₹19 Checkout Verification):** Replace `CASHFREE_ENV=TEST` on EC2 `.env` with live `CASHFREE_ENV=PROD` + production `CASHFREE_APP_ID` / `CASHFREE_SECRET_KEY`, restart `paperplane-app`, and complete one real ₹19 Exam Pass payment + webhook verification in browser.
- **ID 358 (Live Consumer Google OAuth Consent Verification):** Using a real Google account in an unblocked browser, click `Continue with Google`, approve the Google consent popup, and verify live account sign-in/session creation against production redirect origins.
- **ID 542 / 556 (Grievance Officer & Legal Review):** Supply `PAPERPLANE_GRIEVANCE_OFFICER_NAME`, `PAPERPLANE_GRIEVANCE_OFFICER_EMAIL`, `PAPERPLANE_GRIEVANCE_OFFICER_PHONE`, `PAPERPLANE_GRIEVANCE_OFFICER_ADDRESS`, and `SUPPORT_EMAIL` in EC2 `.env` (currently unset), and have legal counsel review `/privacy`, `/terms`, `/refund`, `/grievance`, and `/cookies`.
- **ID 420 (Verified Custom Sending Domain):** Configure `SMTP_FROM` / `RESEND_API_KEY` and publish SPF/DKIM/DMARC DNS records for your chosen custom domain so transactional OTP and alert emails pass inbox authentication cleanly.
- **ID 563 / 493 (Secondary AI Fallback Provider — Optional):** If failover beyond Bluesminds is desired, choose a secondary vendor/model and configure `ADMIN_AI_PROVIDER`, `ADMIN_AI_MODEL`, and its API key inside `/admin`.
- **ID 367 / 49 / 564 (Owner Product Confirmations & Launch Reset):** Confirm Guest vs Signed-In/Pro tier rules, pricing/quota copy, and run Admin **Reset for Launch (`ID 564`)** right before opening public registration.

---

## 7. Launch Verdict: **NOT ALL CLEAR** (Owner-Gated Items Open)

**Verdict: `NOT ALL CLEAR` for unattended immediate public launch**, strictly because of the Owner-only actions enumerated in Section 6:
1. **`ID 98`:** Live EC2 `.env` is still configured with `CASHFREE_ENV='TEST'` (no real ₹19 `PROD` payment verified).
2. **`ID 101`:** GitHub repository privacy toggle, `git push --force` of scrubbed `main` (`origin/main` remains at `5078e49`), and final secret rotation await Owner credentials.
3. **`ID 358`:** Interactive end-to-end Google OAuth user login requires a real human Google account check.
4. **`IDs 542, 420, 563`:** `PAPERPLANE_GRIEVANCE_OFFICER_*`, `SUPPORT_EMAIL`, custom mail domain DNS, and optional secondary fallback AI provider await Owner values.

**All software engineering, stability, performance, security scan (`0` Gitleaks leaks), double `pytest` (`910/910` twice), and live EC2 QA verification gates (`97/97` live browser, A–Z tool, and Bluesminds AI checks on `e89d7b8`) are `100%` PASS.** Once the Owner executes Section 6, no code blockers remain for `v1.0.0`.

---

## 8. What the Owner Does Next

1. **Secure GitHub & Rotate Keys (`ID 101`):** Make the GitHub repository Private, `git push --force origin main` from a credentialed machine so remote `main` matches the scrubbed history, and rotate all secrets (`ADMIN_CODE`, session key, SMTP, Bluesminds, Google OAuth, Cashfree PROD).
2. **Update EC2 `.env` & Restart (`~/paperplane-pdf/.env`):** Set `CASHFREE_ENV=PROD` + live Cashfree keys, `PAPERPLANE_GRIEVANCE_OFFICER_{NAME,EMAIL,PHONE,ADDRESS}`, `SUPPORT_EMAIL`, custom-domain `SMTP_FROM`/`SMTP_FROM_EMAIL` (with SPF/DKIM/DMARC active), rotated secrets, and optional fallback AI credentials; run `docker compose up -d --build`.
3. **Run Owner Launch Reset (`ID 564`) & Smoke Tests (`IDs 98, 358`):** Log into `/admin`, verify fallback AI if set, run **Reset for Launch** (confirming `LAUNCH`), verify `GET /api/health` returns `version: "1.0.0"`, test one real Google login, and complete one real ₹19 Exam Pass payment before opening public traffic.
