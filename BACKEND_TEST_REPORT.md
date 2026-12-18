# Socialsphere Backend Test Report

**Test Environment**:
- OS: Windows (Python 3.11.9 in `backend/.venv`)
- Timezone: `Asia/Kolkata` (IST, UTC+05:30; UTC stored internally in MongoDB)
- Database: Local MongoDB (`127.0.0.1:27017`), isolated test database `socialhub_test`
- Cache / Queue: Local Docker Redis (`127.0.0.1:6379`), isolated test DB `15` (Celery eager mode for deterministic unit/integration testing)
- External APIs in Automated Tests: **Mocked** (Google OIDC/OAuth, YouTube Data API v3, X API v2, Pinterest API v5, Meta Graph API for Facebook/Instagram/WhatsApp, Telegram Bot API, LinkedIn API, Cloudflare R2, OpenAI, Gmail SMTP) — zero external posts, messages, or emails sent during automated pytest runs.

---

## 1. Automated Verification Summary

| Check | Command | Outcome | Notes |
|---|---|---|---|
| Unit, Integration & Security Suite | `python -m pytest -v --tb=short` | **65 passed in 29.31s** | 0 failed, 0 skipped across unit, security, and integration tests |
| Static Linter & Security Lint | `python -m ruff check .` | **All checks passed** | 0 errors across `app` and `tests` |
| Static Type Checking | `python -m mypy app` | **Success** | 0 issues found across 115 source files |
| Dependency Compatibility | `python -m pip check` | **Passed** | No broken requirements found |
| Live Server & Swagger Probe | `uvicorn app.main:app` + HTTP probe | **Passed** | `/health` (`200`), `/health/ready` (`200`), `/docs` (`200`), `/openapi.json` (`116` paths, `15` OpenAPI tags, `HTTPBearer` enabled), unauthenticated protected endpoints (`401`) |
| Live Auth, Gmail SMTP & R2 E2E | Live `uvicorn` + `socialhub` MongoDB + Redis + `smtp.gmail.com:587` + Cloudflare R2 `socialsphere-media` | **Passed** | Signup (`201`), duplicate (`409`), login (`200`/`401`), unverified `403 EMAIL_NOT_VERIFIED`, Gmail SMTP TLS verification send (`200`), cooldown (`429`), expired/invalid/valid/reused token checks, R2 presign PUT (`200`) -> complete (`200`) -> `HeadObject` (`92` bytes, `image/png`) -> presign GET (`200`, SHA-256 match) -> cleanup DELETE (`200`, `404` verified) |
| Safe Read-Only Credential Probes | Python `httpx` / adapter probes (`live`, read-only `GET`s) | **Verified where non-interactive** | Google OIDC discovery (`200`), Telegram `getMe` (`@SocialspherePublishBot`) + `getChat`/`getChatMember` (`-1005683367313` admin w/ `can_post_messages`), WhatsApp Cloud API `validate_cloud_api` (`phone_number_id=1536152552906521`, `Test Number`, `GREEN`); Pinterest cleanly disabled (`Missing PINTEREST_CLIENT_SECRET`); zero external writes/messages performed |

---

## 2. Test Coverage by Category

### Unit Tests (`tests/unit/`)
- Security & core (`test_security_and_core.py`): Argon2 hashing, password complexity, JWT issuance/expiry, `MultiFernet` key rotation, production secret/CORS validation, SSRF IP/metadata blocking, path traversal & NoSQL operator rejection, magic-byte media signature validation.
- Timezone IST (`test_timezone_ist.py`): `Asia/Kolkata` conversion helpers, midnight boundary checks, single-conversion invariants, DD/MM/YYYY + 12h AM/PM display serialization, IST calendar day boundaries.

### Security Tests (`tests/security/test_security_controls.py`)
- Default-deny `401 Unauthorized` across protected routes.
- Unverified user limited dashboard access vs `403 EMAIL_NOT_VERIFIED` on restricted routes.
- Cross-user IDOR isolation across accounts, media, posts, previews, publishing, SSE, and jobs.
- Admin RBAC enforcement (`403`) & anti-mass-assignment (`422`).
- Cookie CSRF double-submit enforcement (`403 CSRF_ERROR`).
- NoSQL operator rejection, per-user Redis cache isolation, webhook HMAC signature verification & replay deduplication, production OpenAPI/docs disabling.

### Integration Tests (`tests/integration/`)
- **Auth & Verification** (`test_auth_and_verification.py`): Registration popup flags, normalized duplicate email `409 Conflict`, verification email cooldown & single-use token verification, expired/replayed token handling, login/logout, refresh token rotation + reuse detection, password reset revoking sessions, OAuth state replay & non-auto-merge rules.
- **Google OIDC, YouTube, X, Pinterest, Jobs & Swagger** (`test_google_youtube_x_pinterest_swagger.py`): Mocked Google OIDC `id_token` validation (`iss`, `aud`, `nonce`, `email_verified`) + dev `login_code` exchange, strict Google vs YouTube credential separation, mocked YouTube & X OAuth callbacks, X `402`/`403` error classification, YouTube `private` default, Pinterest `503 PROVIDER_UNCONFIGURED`, job ownership, Swagger schema checks.
- **IST End-to-End Flows** (`test_ist_timezone_flows.py`): Auth/verification/settings/activity/notifications/scheduling/analytics timestamps in IST with UTC internal storage.
- **Multi-Platform Integrations & Diagnostics** (`test_multi_platform_integrations_and_diagnostics.py`):
  - `GET /api/v1/integrations/health`, `GET /api/v1/integrations/{platform}/health`, `GET /api/v1/auth/google` alias, unverified `403 EMAIL_NOT_VERIFIED` & unauth `401` gates, admin-only `POST /api/v1/integrations/{platform}/test-publish`.
  - Facebook Pages OAuth (Login for Business `config_id=996584373177885` with `override_default_response_type=true` and fallback scopes), `/me/permissions` granted-scope lookup, `/me/accounts` multi-page selection, encrypted Page token storage, end-to-end draft + publish, localhost media guard (`MEDIA_URL_NOT_PUBLIC`), and Meta error code `190` mapping (`META_TOKEN_EXPIRED`).
  - Instagram Business/Creator Unified Login (`https://www.facebook.com/dialog/oauth` with `INSTAGRAM_CONFIG_ID`, `display=popup`, `override_default_response_type=true`, `response_type=code`, `prompt=login`, dynamic Redis `state`), `/me/assigned_instagram_accounts` discovery (no Facebook Page required), encrypted SUAT storage separate from Facebook, state replay/503 guards, localhost media guard, and video carousel container polling before `media_publish`.
  - Telegram Bot API multi-user ownership challenge (`POST /connections/telegram/challenge` + `POST /connections/telegram/connect`), bot admin `can_post_messages` verification (`403` when lacking rights), replay rejection (`401`), cross-user channel claim conflict (`409`), `sendMessage`/`sendPhoto`, `429` retry handling, token redaction, status/test/disconnect.
  - WhatsApp Business Cloud API per-user connection (`POST /connections/whatsapp/connect`), cross-user claim blocking (`409`), error `131047` mapping (`WHATSAPP_WINDOW_EXPIRED`), manual `wa.me` share fallback, signed Meta webhook `statuses` delivery tracking (`wamid.*`).
  - X credits `402` error classification, YouTube text/image rejection, direct multipart upload (`POST /api/v1/media/upload`) with magic-byte + cross-user guards, and multi-platform `platforms` filtering with `PublishJobStatus.SKIPPED` + partial failure + retry-failed-only + idempotency key replay.
- **Connections & Media** (`test_connections_and_media.py`) & **Posts, AI, Publishing & Scheduling** (`test_posts_ai_and_publishing.py`, `test_additional_features_and_adapters.py`): Concurrent lock refresh, R2 presigned upload validation, draft optimistic concurrency, AI generation, scheduling, crash recovery, notifications, analytics, admin APIs, non-YouTube `privacy_status` defaults + Facebook warning, duplicate publish blocking on `PUBLISHED` posts, queued worker execution with Page token/ID, external URL/ID storage, and IST attempt timestamps.

---

## 3. Live Provider Integration Status

| Platform | Credentials Configured | Auth / Connection Flow | Live Read-Only Probe | Live Publishing |
|---|---|---|---|---|
| **Google Login** | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI` | Implemented (OIDC + PKCE + `nonce` + dev `login_code`) | OIDC Discovery `200`; Auth URL verified | N/A (Login only) |
| **Facebook Pages** | `FACEBOOK_CLIENT_ID`, `FACEBOOK_CLIENT_SECRET`, `FACEBOOK_CONFIG_ID`, `FACEBOOK_REDIRECT_URI` | Implemented (Facebook Login for Business `config_id` + `override_default_response_type=true` + non-expiring Page token exchange) | Auth URL (`config_id=996584373177885`), `/me` Page identity (`1492788973918322`, `Santhosh41`), invalid-state rejection (`401`) verified | **PASSED** (Live Celery `--pool=solo` worker published 3 Page `/feed` posts `200 OK`, incl. `6b1dc0fa9e1721a45eb62932` -> `1492788973918322_122098971003581417`) |
| **Instagram** | `INSTAGRAM_CLIENT_ID`, `INSTAGRAM_CLIENT_SECRET`, `INSTAGRAM_CONFIG_ID`, `INSTAGRAM_REDIRECT_URI` | Implemented (Meta Unified Login: `https://www.facebook.com/dialog/oauth` + `/me/assigned_instagram_accounts`, no Facebook Page required) | Unified Login dialog URL (`302` -> `business.facebook.com/business/loginpage/`) & `/oauth` param validation verified; needs interactive browser login/Business Portfolio assignment | **NOT TESTED** (Requires browser consent + Business Portfolio asset assignment + public HTTPS media) |
| **YouTube** | `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`, `YOUTUBE_REDIRECT_URI` | Implemented (Separate YouTube OAuth + refresh token; `private` default) | Auth URL verified; needs browser consent | **NOT TESTED** (Requires browser consent & user approval) |
| **X (Twitter)** | `X_CLIENT_ID`, `X_CLIENT_SECRET`, `X_REDIRECT_URI` | Implemented (OAuth 2.0 PKCE + v2 API) | Auth URL verified; needs browser consent | **NOT TESTED** (Requires consent & paid API credits) |
| **Pinterest** | `PINTEREST_CLIENT_ID=1653290`, `PINTEREST_CLIENT_SECRET=` (**Missing**), `PINTEREST_ENABLED=false` | Implemented (gated disabled) | Returns `503 PROVIDER_UNCONFIGURED` cleanly | **BLOCKED** (Trial access & client secret pending) |
| **Telegram** | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_BOT_ID`, `TELEGRAM_CHAT_ID` | Implemented (Per-user challenge/connect ownership verification) | **PASSED**: `getMe` (`@SocialspherePublishBot`) + `getChatMember` (`-1005683367313` admin `can_post_messages`) | **NOT TESTED** (Awaiting explicit user approval before sending message) |
| **WhatsApp Business** | `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_BUSINESS_ACCOUNT_ID`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_WEBHOOK_VERIFY_TOKEN` (`WHATSAPP_APP_ID`/`SECRET` unset) | Implemented (Per-user Cloud API connect + Embedded Signup stub when App ID/Secret added) | **PASSED**: Graph API phone check (`1536152552906521`, `Test Number`, `GREEN`) | **NOT TESTED** (Requires opted-in test recipient + explicit user approval) |
