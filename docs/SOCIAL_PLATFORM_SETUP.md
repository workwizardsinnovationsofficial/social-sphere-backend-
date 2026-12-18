# Social Media Platform Developer Setup & Official Restrictions

Official developer console setup instructions, OAuth callback URLs, permissions, app review requirements, and platform API limitations.

> **Important**: Live end-to-end publishing cannot be verified without real developer app credentials, approved scopes, and test accounts. Automated tests validate adapter contracts via mocks; live integration tests are marked pending until credentials are supplied.

## Callback URLs

Configure these exact redirect URIs in each developer portal (replace `http://localhost:8000` with your HTTPS production domain):

- **Website Login Callbacks**:
  - `http://localhost:8000/api/v1/auth/oauth/google/callback`
  - `http://localhost:8000/api/v1/auth/oauth/facebook/callback`
  - `http://localhost:8000/api/v1/auth/oauth/linkedin/callback`
  - `http://localhost:8000/api/v1/auth/oauth/x/callback`
- **Social Account Publishing Connection Callbacks**:
  - `http://localhost:8000/api/v1/connections/facebook/callback`
  - `http://localhost:8000/api/v1/connections/instagram/callback`
  - `http://localhost:8000/api/v1/connections/linkedin/callback`
  - `http://localhost:8000/api/v1/connections/x/callback`
  - `http://localhost:8000/api/v1/connections/youtube/callback`
  - `http://localhost:8000/api/v1/connections/pinterest/callback`
  - `http://localhost:8000/api/v1/connections/whatsapp/callback`

---

## 1. Google & YouTube (Google Cloud Console)

- **Official Portals**: https://console.cloud.google.com/ & https://developers.google.com/youtube/v3
- **Setup Steps**:
  1. Create a Google Cloud Project and enable **YouTube Data API v3**.
  2. Configure the **OAuth Consent Screen** (External/Internal), add scopes (`openid email profile` for website login; `https://www.googleapis.com/auth/youtube.upload` and `https://www.googleapis.com/auth/youtube.readonly` for YouTube).
  3. Create an **OAuth 2.0 Client ID** (Web application) and add both Google & YouTube callback URIs.
  4. Populate `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`.
- **Restrictions & Review**:
  - Unverified Google apps restrict `youtube.upload` so uploaded videos default to `private` until Google OAuth App Verification is completed.
  - **Unsupported**: YouTube Data API v3 supports **video uploads only**; ordinary text/image Community posts have no official publishing API (returns `UNSUPPORTED_OPERATION` + manual share payload).
- **Token Expiration**: Short-lived access token (~1 hour), long-lived `refresh_token` returned when `access_type=offline&prompt=consent` is used.

## 2. Meta (Facebook Pages, Instagram & WhatsApp Business)

- **Official Portals**:
  - https://developers.facebook.com/apps/
  - https://developers.facebook.com/docs/instagram-platform/
  - https://developers.facebook.com/docs/whatsapp/
- **Setup Steps**:
  1. Create a Meta App (Business type) and add products: **Facebook Login for Business**, **Instagram**, and **WhatsApp**.
  2. Add callback URLs under Facebook Login -> Valid OAuth Redirect URIs.
  3. Configure Meta Webhooks callback (`https://api.yourdomain.com/api/v1/webhooks/meta`) using `WHATSAPP_WEBHOOK_VERIFY_TOKEN`.
  4. Populate `FACEBOOK_APP_ID`, `FACEBOOK_APP_SECRET`, `INSTAGRAM_APP_ID`, `INSTAGRAM_APP_SECRET`, `WHATSAPP_APP_ID`, `WHATSAPP_APP_SECRET`, `META_GRAPH_VERSION=v22.0`.
- **Required Permissions & App Review**:
  - **Facebook Pages**: `pages_show_list`, `pages_read_engagement`, `pages_manage_posts`, `read_insights`. Requires Meta App Review + Business Verification for external users.
  - **Instagram**: `instagram_basic`, `instagram_content_publish`, `instagram_manage_insights`, `pages_show_list`, `pages_read_engagement`. Requires Instagram **Business** or **Creator** account linked to a Facebook Page.
  - **WhatsApp Business**: `whatsapp_business_messaging`, `whatsapp_business_management`, `business_management`.
- **Restrictions**:
  - Personal Facebook profiles cannot publish via official Graph API (Pages only).
  - Instagram does not support text-only posts (requires >= 1 image or video).
  - WhatsApp personal Status updates are unsupported; Cloud API requires an opted-in `recipient_phone` and approved templates outside the 24-hour window.
- **Token Expiration**: Short-lived tokens (~1h) are exchanged for 60-day long-lived tokens; Facebook Page tokens derived from long-lived tokens generally do not expire unless revoked/password changed, whereas user tokens expire after 60 days and require user reconnection.

## 3. LinkedIn

- **Official Portal**: https://www.linkedin.com/developers/apps
- **Setup Steps**:
  1. Create a LinkedIn App linked to a verified Company Page.
  2. Request products: **Sign In with LinkedIn using OpenID Connect** and **Share on LinkedIn** (for `w_member_social`).
  3. For organization page publishing (`urn:li:organization:...`), apply for **Community Management API** (`w_organization_social`, `r_organization_social`, `rw_organization_admin`).
  4. Populate `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET`, `LINKEDIN_REDIRECT_URI`, and `LINKEDIN_API_VERSION=202601`.
- **Supported Content Types & Restrictions**:
  - `text` (commentary + optional article link card), `image`, `carousel` (multi-image), `video` (chunked upload + finalize).
  - Member profiles (`urn:li:person:...`) support `PUBLIC` and `CONNECTIONS` visibility; organization pages (`urn:li:organization:...`) only support `PUBLIC` visibility.
- **Token Expiration**: Access tokens expire in 60 days; refresh tokens (when provisioned for approved apps) expire in 1 year.

## 4. X (Twitter)

- **Official Portal**: https://developer.x.com/
- **Setup Steps**:
  1. Create a Project and App in the X Developer Portal.
  2. Enable **User authentication settings** -> OAuth 2.0 (`Web App`, Confidential client), add callback URLs.
  3. Request scopes: `tweet.read`, `tweet.write`, `users.read`, `media.write`, `offline.access`.
  4. Populate `X_CLIENT_ID` and `X_CLIENT_SECRET`.
- **Restrictions & Tier Limits**:
  - X API v2 write volume and `public_metrics` analytics require an appropriate paid/Free tier plan on developer.x.com.
- **Token Expiration**: Access tokens expire in 2 hours; `offline.access` enables rotating refresh tokens (`refresh_access_token` guarded by distributed Redis locks).

## 5. Pinterest

- **Official Portal**: https://developers.pinterest.com/
- **Setup Steps**:
  1. Create a Pinterest App and request scopes: `boards:read`, `boards:write`, `pins:read`, `pins:write`, `user_accounts:read`.
  2. Add callback URL `http://localhost:8000/api/v1/connections/pinterest/callback`.
  3. Populate `PINTEREST_CLIENT_ID`, `PINTEREST_CLIENT_SECRET`, and `PINTEREST_ENABLED=true`.
- **Supported Content Types & Restrictions**:
  - `image_pin` and `video_pin` (uploaded via `/v5/media` + Pin creation).
  - Requires a real `board_id` belonging to the connected account (optional `board_section_id`), optional destination `link`, and `alt_text`.
- **Token Expiration**: Access tokens expire in 30 days; refresh tokens expire in 365 days (`continuous_refresh`).

