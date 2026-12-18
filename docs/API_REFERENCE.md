# SocialHub API Reference

Base Prefix: `/api/v1` (except minimal public liveness/readiness probes `/health/live`, `/health/ready`).

## Public Endpoints (Explicitly Allowlisted)

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/health/live` | Public | Minimal liveness probe (`{"status": "ok"}`) |
| `GET` | `/health/ready` | Public | Readiness check for MongoDB & Redis |
| `POST` | `/api/v1/auth/register` | Public | Manual signup (returns unverified session & popup flags) |
| `POST` | `/api/v1/auth/login` | Public | Email/password login |
| `POST` | `/api/v1/auth/refresh` | Public / Refresh token | Rotate refresh token & reissue access token |
| `GET` | `/api/v1/auth/session` | Optional | Minimal session status (no private data if unauthenticated) |
| `POST` | `/api/v1/auth/verify-email` | Public (Token) | Verify email with single-use token |
| `POST` | `/api/v1/auth/forgot-password` | Public | Enumeration-safe password reset email request |
| `POST` | `/api/v1/auth/reset-password` | Public (Token) | Reset password and revoke all sessions |
| `GET` | `/api/v1/auth/oauth/{provider}` | Public | Start website login OAuth (`google`, `facebook`, `linkedin`, `x`) |
| `GET` | `/api/v1/auth/oauth/{provider}/callback` | Public (State) | Complete website login OAuth |
| `GET` | `/api/v1/connections/{provider}/callback` | OAuth State | Social publishing OAuth callback (bound to user & session in Redis) |
| `GET`/`POST` | `/api/v1/webhooks/meta` | Signature | Meta Graph / WhatsApp webhook challenge & `X-Hub-Signature-256` events |
| `GET`/`POST` | `/api/v1/webhooks/x` | Signature | X CRC challenge & HMAC-SHA256 webhook events |

## Authenticated Endpoints (Unverified Allowed)

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/v1/auth/logout` | Revoke current session & clear cookies |
| `POST` | `/api/v1/auth/logout-all` | Revoke all user sessions |
| `GET` | `/api/v1/auth/me` | Current user profile |
| `POST` | `/api/v1/auth/send-verification` | Request verification email (cooldown + daily limit) |
| `POST` | `/api/v1/auth/complete-email` | Supply email when social login didn't provide one |
| `POST` | `/api/v1/auth/change-password` | Change password & revoke other sessions |
| `GET` | `/api/v1/auth/sessions` | List active user sessions |
| `DELETE` | `/api/v1/auth/sessions/{session_id}` | Revoke a specific owned session |
| `GET` | `/api/v1/dashboard` | Limited/full dashboard metrics & verification popup flags |
| `GET`/`PATCH` | `/api/v1/users/me` | View / update profile |
| `GET` | `/api/v1/users/me/activity` | Activity history |
| `GET` | `/api/v1/users/me/export` | Export user data JSON |
| `DELETE` | `/api/v1/users/me` | Delete account & revoke credentials |
| `GET`/`PATCH` | `/api/v1/settings` | User timezone, language, and alert preferences |
| `GET` | `/api/v1/notifications` | List in-app notifications |
| `PATCH` | `/api/v1/notifications/{id}/read` | Mark notification read |
| `POST` | `/api/v1/notifications/read-all` | Mark all notifications read |

## Verified User Endpoints (`require_verified_user`)

- **Connections**: `GET /connections`, `GET /connections/providers`, `GET /connections/{id}`, `POST /connections/{provider}/authorize`, `GET /connections/{provider}/available-accounts`, `POST /connections/{provider}/select-accounts`, `POST /connections/{id}/reconnect`, `POST /connections/{id}/validate`, `DELETE /connections/{id}` (`SocialAccountOut` includes `account_capabilities` with `eligibility_status`, `can_publish`, `missing_permissions`, `supported_content_types`, `supported_settings`, `media_constraints`, `api_tier`, `api_version`)
- **Platform Discovery**:
  - `GET /youtube/playlists`, `GET /youtube/categories`
  - `GET /pinterest/boards`, `POST /pinterest/boards`, `GET /pinterest/boards/{board_id}/sections`, `POST /pinterest/pins`
- **Media**: `POST /media/upload`, `POST /media/upload-url`, `POST /media/upload-complete`, `GET /media`, `GET /media/{id}`, `GET /media/{id}/metadata` (includes `platform_compatibility` across all 6 platforms), `POST /media/{id}/transform` (creates platform-specific derived media asset in R2 without overwriting original), `POST /media/{id}/extract-frame`, `GET /media/processing/{job_id}`, `POST /media/processing/{job_id}/cancel`, `GET /media/{id}/download-url`, `DELETE /media/{id}`, `POST /media/folders`, `GET /media/folders`
- **Posts & Previews**: `POST /posts`, `GET /posts`, `GET /posts/{id}`, `PATCH /posts/{id}`, `DELETE /posts/{id}`, `POST /posts/{id}/duplicate`, `POST /posts/{id}/generate` (supports per-platform `platform_formats`), `POST /posts/{id}/regenerate`, `GET /posts/{id}/previews`, `PATCH /posts/{id}/variants/{variant_id}`, `POST /posts/{id}/validate`, `POST /posts/{id}/publish`, `GET /posts/{id}/status`, `POST /posts/{id}/retry`, `POST /posts/{id}/schedule`, `POST /posts/{id}/cancel`, `GET /previews/posts/{id}` (`CreatePostRequest`/`UpdatePostRequest`/`PostOut` support optional `shared_content_type` (`text|post|reel|story|video`) and `platform_configs`)
- **Publishing History & Insights**: `GET /history`, `GET /history/{publication_id}`, `GET /history/{publication_id}/insights`, `POST /history/{publication_id}/insights/refresh`, `GET /history/{publication_id}/insights/trends`, `GET /history/{publication_id}/comments`, `POST /history/{publication_id}/comments/{comment_id}/reply`, `POST /history/{publication_id}/comments/{comment_id}/moderate`
- **AI**: `GET /ai/status`, `POST /ai/generate`
- **Publishing & Live Stream**: `GET /publishing/jobs/{job_id}/attempts`, `GET /publishing/posts/{post_id}/events` (SSE)
- **Scheduling**: `GET /scheduling`, `POST /scheduling/posts/{post_id}`, `PATCH /scheduling/posts/{post_id}/reschedule`, `POST /scheduling/posts/{post_id}/cancel`
- **Analytics**: `GET /analytics`, `POST /analytics/posts/{post_id}/sync`

## Administrator Endpoints (`require_admin`)

- `GET /api/v1/admin/health`
- `GET /api/v1/admin/users`
- `PATCH /api/v1/admin/users/{user_id}`
- `GET /api/v1/admin/jobs/failed`
- `GET /api/v1/admin/audit-logs`
- `GET /api/v1/admin/feature-flags`
- `PATCH /api/v1/admin/feature-flags`

