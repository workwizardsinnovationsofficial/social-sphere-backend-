# Socialsphere Swagger UI Manual Testing Guide

Complete step-by-step guide to manually test authentication, Google Login, YouTube OAuth, X OAuth, Pinterest status, drafts, publishing, and job tracking using FastAPI Swagger UI without any frontend.

Swagger UI URL: **http://localhost:8000/docs**

---

## Prerequisites

1. Ensure local MongoDB (`127.0.0.1:27017`) and Docker Redis (`socialhub-redis` on `127.0.0.1:6379`) are running.
2. Developer credentials in `backend/.env` (never commit `.env`):
   - `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`
   - `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`, `YOUTUBE_REDIRECT_URI`
   - `X_CLIENT_ID`, `X_CLIENT_SECRET`, `X_REDIRECT_URI`
   - `FACEBOOK_CLIENT_ID`, `FACEBOOK_CLIENT_SECRET`, `FACEBOOK_CONFIG_ID`, `FACEBOOK_REDIRECT_URI`
   - `INSTAGRAM_CLIENT_ID`, `INSTAGRAM_CLIENT_SECRET`, `INSTAGRAM_CONFIG_ID`, `INSTAGRAM_REDIRECT_URI`
   - `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_BOT_ID`, `TELEGRAM_API_BASE_URL`
   - `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_BUSINESS_ACCOUNT_ID`, `WHATSAPP_ACCESS_TOKEN`
   - (`PINTEREST_CLIENT_SECRET` and `PINTEREST_ENABLED=true` only after trial access approval)
3. Start FastAPI:
   ```cmd
   cd backend
   .venv\Scripts\activate
   python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
   ```
4. Open **http://localhost:8000/docs** in your browser.

---

## Step 1: Health & Connectivity Checks

Under **Health**:
1. Expand `GET /health` -> **Try it out** -> **Execute** -> Expect `200 {"status": "ok"}`.
2. Expand `GET /health/ready` -> **Try it out** -> **Execute** -> Expect `200 {"status": "ready"}`.

---

## Step 2: Register, Verify Email & Authorize Swagger

### Option A — Standard Email/Password Signup
1. Under **Authentication**, call `POST /api/v1/auth/register`:
   ```json
   {
     "name": "Test User",
     "email": "tester@example.com",
     "password": "StrongPassword123!",
     "timezone": "UTC",
     "language": "en"
   }
   ```
2. Copy `data.access_token` from the response.
3. Click **Authorize** (lock icon at top-right of Swagger UI), paste the token into **HTTPBearer** (Swagger sends `Authorization: Bearer <token>`), and click **Authorize**.
4. Test `GET /api/v1/auth/me` -> Expect `200`.
5. Notice `is_verified` is `false`: calling `POST /api/v1/posts` returns `403 EMAIL_NOT_VERIFIED`.
6. To verify email:
   - Call `POST /api/v1/auth/send-verification` (uses Gmail SMTP `SMTP_HOST=smtp.gmail.com`, `SMTP_PORT=587`, `SMTP_USERNAME`, and `SMTP_PASSWORD` from `.env`), check the recipient inbox for the **Verify Email Address** email (`${FRONTEND_URL}/verify-email?token=...`), then submit the token to `POST /api/v1/auth/verify-email` (or `GET /api/v1/auth/verify-email?token=...&redirect=true`).

### Option B — Google Website Login (OIDC + Dev Login Code)
> Requires `GOOGLE_CLIENT_SECRET` configured in `backend/.env` and `http://localhost:8000/api/v1/auth/google/callback` added in Google Cloud Console.

1. Under **Google Login**, call `GET /api/v1/auth/google/login` -> **Execute**.
2. Copy `data.authorization_url` from the response JSON and open it in a browser tab.
3. Select your Google account and grant consent (`openid`, `email`, `profile`).
4. Google redirects to `http://localhost:8000/api/v1/auth/google/callback` and displays JSON containing:
   - `data.login_code` (single-use, expires in 120 seconds; access tokens are never placed in URLs!)
5. Copy `data.login_code`.
6. Back in Swagger UI under **Google Login**, execute `POST /api/v1/auth/google/exchange-code`:
   ```json
   {
     "login_code": "PASTE_LOGIN_CODE_HERE"
   }
   ```
7. Copy `data.access_token` from the response and paste it into Swagger's **Authorize** button.
8. Confirm `GET /api/v1/auth/me` returns your authenticated Socialsphere profile, and confirm `GET /api/v1/youtube/status` shows **0 connected channels** (Google Login does not grant YouTube publishing access).

---

## Step 3: Check Provider Availability Status

1. Under **Social Connections** and **Integration Diagnostics**:
   - Execute `GET /api/v1/connections/status-summary` to inspect configured vs pending providers.
   - Execute `GET /api/v1/integrations/health` (or `GET /api/v1/integrations/telegram/health?live=true`) to inspect MongoDB, Redis, and provider readiness.

---

## Step 4: Connect YouTube Channel (Customer OAuth)

> Requires `YOUTUBE_CLIENT_SECRET` configured in `backend/.env` and `http://localhost:8000/api/v1/connections/youtube/callback` registered on the **YouTube** OAuth Client in Google Cloud Console. Your Google account must also be listed under Test Users if the Google OAuth app is in Testing mode.

1. Ensure Swagger is authorized with your verified Socialsphere JWT token.
2. Under **YouTube**, execute `GET /api/v1/connections/youtube/authorize`.
3. Copy `data.authorization_url` and open it in your browser.
4. Select the customer's YouTube channel / Google account and approve scopes (`youtube.upload`, `youtube.readonly`).
5. Google redirects to `http://localhost:8000/api/v1/connections/youtube/callback` and shows JSON:
   - If 1 channel exists, it connects automatically and returns `connected_accounts`.
   - If multiple channels exist, copy `selection_token` and submit to `POST /api/v1/connections/youtube/select-accounts`.
6. Verify under **YouTube** -> `GET /api/v1/youtube/status` that your channel ID and name appear (tokens remain encrypted in MongoDB and are never exposed).
7. To disconnect: `DELETE /api/v1/youtube/connections/{account_id}` or `DELETE /api/v1/connections/{connection_id}`.

---

## Step 5: Connect X (Twitter) Account (OAuth 2.0 PKCE)

> Requires `X_CLIENT_SECRET` configured in `backend/.env` and `http://localhost:8000/api/v1/connections/x/callback` registered in X Developer Portal (OAuth 2.0 Confidential Client).

1. Under **X**, execute `GET /api/v1/connections/x/authorize`.
2. Copy `data.authorization_url` and open it in your browser.
3. Authorize Socialsphere in X (`tweet.read`, `tweet.write`, `users.read`, `media.write`, `offline.access`).
4. X redirects to `http://localhost:8000/api/v1/connections/x/callback` and connects your X account.
5. Verify via `GET /api/v1/x/status`.
   - **Important**: Successful OAuth connection does not guarantee X API write credits; X publishing checks tier/credits errors (`402`/`403`) cleanly without blind retries.

---

## Step 6: Verify Pinterest Pending Behavior

1. Under **Pinterest**, execute `GET /api/v1/pinterest/status`:
   - Expect `200` with `"configured": false`, `"availability_status": "trial_access_pending"`.
2. Execute `GET /api/v1/connections/pinterest/authorize` or `GET /api/v1/pinterest/boards`:
   - Expect `503` with `error.code == "PROVIDER_UNCONFIGURED"`.

---

## Step 7: Connect Facebook Pages, Instagram, Telegram & WhatsApp (Multi-User Destinations)

### Facebook Pages & Instagram Professional (Unified Login)

#### Facebook Pages
1. Execute `GET /api/v1/connections/facebook/authorize` (uses `FACEBOOK_CONFIG_ID` with `override_default_response_type=true` for Facebook Login for Business, returning `redirect_uri=http://localhost:8000/api/v1/connections/facebook/callback`).
2. Copy `data.authorization_url` and open it in your browser, log into Facebook, approve the Page permissions configured in your Meta Business Login configuration, and allow the callback redirect to complete.
3. Verify connected Page status via `GET /api/v1/connections/facebook/status` or `GET /api/v1/connections/facebook/accounts` (and `POST /api/v1/connections/facebook/select-accounts` if multiple Pages appear).

#### Instagram (Meta Instagram API with Unified Login — No Facebook Page Required)
> Requires `INSTAGRAM_CLIENT_ID`, `INSTAGRAM_CLIENT_SECRET`, `INSTAGRAM_CONFIG_ID`, and `INSTAGRAM_REDIRECT_URI` (HTTPS callback matching Meta App Dashboard *Valid OAuth Redirect URIs*). Must use an Instagram **Professional** (Business or Creator) account assigned in a Meta Business Portfolio; personal Instagram accounts cannot connect via Meta's API.

1. Under **Social Connections**, execute `GET /api/v1/connections/instagram/authorize`.
2. Copy `data.authorization_url` (pointed at `https://www.facebook.com/dialog/oauth` with `config_id`, `display=popup`, `override_default_response_type=true`, `response_type=code`, `prompt=login`, and dynamic single-use `state`).
3. Open that URL in your browser, complete Meta Unified Login, choose/assign your Business Portfolio and Instagram Professional account, and allow Meta to redirect to `INSTAGRAM_REDIRECT_URI` (`GET /api/v1/connections/instagram/callback`).
4. Note the callback response:
   - The backend validates `state` against Redis, exchanges `code` via `graph.facebook.com/{ver}/oauth/access_token`, queries `me/assigned_instagram_accounts` (no Facebook Page required), and encrypts the Instagram token in MongoDB separately from Facebook.
   - If multiple Instagram accounts are returned (`selection_required: true`), copy `data.selection_token` and submit to `POST /api/v1/connections/instagram/select-accounts` (or `select-account`).
5. Verify via `GET /api/v1/connections/instagram/status`, `GET /api/v1/connections/instagram/accounts`, and `POST /api/v1/connections/instagram/test`.
6. To disconnect Instagram without affecting Facebook connections: `DELETE /api/v1/connections/instagram` (or `DELETE /api/v1/connections/{connection_id}`).

### Telegram (Per-User Destination Ownership Verification)
1. Ensure you have added `@SocialspherePublishBot` as an Administrator with **Post Messages** rights in your target Telegram channel or group.
2. Under **Telegram**, call `POST /api/v1/connections/telegram/challenge` with `{"chat_id": "@your_channel"}` (or numeric `-100...`).
3. Post the returned `data.verification_code` inside that Telegram channel/group (or temporarily in its description/pinned message).
4. Execute `POST /api/v1/connections/telegram/connect` with `chat_id` and `verification_code`.
5. Confirm status via `GET /api/v1/connections/telegram/status` and live permission check via `POST /api/v1/connections/telegram/test`.

### WhatsApp Business Cloud API (Per-User Phone Connection)
1. Under **Social Connections**, execute `POST /api/v1/connections/whatsapp/connect` with your `phone_number_id`, optional `waba_id`, and user/system `access_token`.
2. Verify connection status with `GET /api/v1/connections/whatsapp/status`.

---

## Step 8: Upload Media, Create Draft, Preview, Publish & Track Jobs

1. (Optional) Under **Media**, upload an image via `POST /api/v1/media/upload` (`multipart/form-data`, `media_type=image`) or request a presigned R2 URL via `POST /api/v1/media/upload-url`.
2. Under **Social Connections**, call `GET /api/v1/connections` and note your connected `account_id` values.
3. Under **Posts**, execute `POST /api/v1/posts`:
   ```json
   {
     "title": "Test Draft",
     "description": "SocialSphere API Integration Test\n\nTesting secure multi-platform publishing through the SocialSphere backend.",
     "target_account_ids": ["PASTE_ACCOUNT_ID"]
   }
   ```
4. Preview and validate via `GET /api/v1/posts/{post_id}/previews` and `POST /api/v1/posts/{post_id}/validate`.
5. **Only when ready to publish explicitly** (note YouTube defaults to `private` visibility unless changed; WhatsApp requires an opted-in `recipient_phone` + approved template outside the 24h window):
   Execute `POST /api/v1/posts/{post_id}/publish`:
   ```json
   {
     "platforms": ["facebook", "telegram"],
     "publish_now": true,
     "confirm_publish": true,
     "expected_version": 1,
     "idempotency_key": "swagger-test-001"
   }
   ```
   > Any enabled variants omitted from `platforms` are recorded with job status `skipped`. On Windows, ensure the Celery worker (`celery -A app.workers.celery_app:celery_app worker --pool=solo --loglevel=INFO -Q publishing,email,media,ai,scheduler`) and Celery Beat (`celery -A app.workers.celery_app:celery_app beat --loglevel=INFO`) are running in separate terminals (or run via Docker Compose).
6. Copy a `job_id` from the `202 Accepted` response and check progress under **Jobs**:
   - `GET /api/v1/jobs/{job_id}`
   - `GET /api/v1/jobs/{job_id}/attempts`
   - Or under **Posts**: `GET /api/v1/posts/{post_id}/status` (if only some destinations failed, call `POST /api/v1/posts/{post_id}/retry` to retry failed jobs without republishing successful ones).
