# Frontend Integration Contract

This document defines how any future frontend integrates with the SocialHub backend without violating security or UX workflows.

## 1. Standard Response Envelope

**Success**:
```json
{
  "success": true,
  "message": "Operation completed successfully",
  "data": {},
  "request_id": "uuid"
}
```

**Failure**:
```json
{
  "success": false,
  "error": {
    "code": "ERROR_CODE",
    "message": "Readable message",
    "details": null
  },
  "request_id": "uuid"
}
```

## 2. Cookies, Tokens & CSRF

- Browser clients should use **HttpOnly cookies** (`sh_access_token`, `sh_refresh_token`) automatically sent with `credentials: "include"` (`withCredentials: true`).
- **Never store long-lived authentication or refresh tokens in `localStorage`.**
- For every state-changing cookie-authenticated request (`POST`, `PUT`, `PATCH`, `DELETE`), read the readable `sh_csrf_token` cookie (or `data.csrf_token` from login/register/refresh) and attach it as the `X-CSRF-Token` request header.

## 3. Route Guards & Auth Handling

On initial app load:
1. Call `GET /api/v1/auth/session` with credentials.
2. If `data.is_authenticated === false`, redirect unauthenticated users away from protected routes (`/dashboard`, `/posts`, `/media`, `/connections`, `/settings`) to `/login`.
3. Never rely solely on frontend route guards — the backend enforces `401 UNAUTHORIZED` and `403` on all private routes.
4. Handle HTTP status codes globally:
   - `401`: Attempt single silent `POST /api/v1/auth/refresh`; if refresh fails, clear UI session and redirect to `/login`.
   - `403` with `error.code === "EMAIL_NOT_VERIFIED"` (or `error.show_verification_popup === true`): Open the email verification modal with **Send Email** (`POST /api/v1/auth/send-verification`) and **Cancel** buttons.
   - `403` with `error.code === "FORBIDDEN"`: Show permission denied screen.
   - `409` with `error.code === "VERSION_CONFLICT"`: Re-fetch `GET /api/v1/posts/{id}` and merge user edits before retrying.
   - `422`: Highlight field errors from `error.details`.
   - `429`: Honor `Retry-After` response header before retrying.

## 4. Direct Browser-to-R2 Media Upload Flow

1. Request upload URL: `POST /api/v1/media/upload-url`.
2. Upload binary directly to Cloudflare R2 `upload_url` using `PUT` with exact `required_headers` (or upload chunks to `part_urls` collecting `ETag` headers for multipart).
3. Finalize & verify: `POST /api/v1/media/upload-complete`. Wait until `status === "ready"` before attaching to posts.

## 5. Draft -> AI -> Preview -> Confirm -> Live Status Flow

1. Create/update draft (`POST /api/v1/posts`, `PATCH /api/v1/posts/{id}`).
2. Generate AI variants (`POST /api/v1/posts/{id}/generate`).
3. Render platform previews from `GET /api/v1/posts/{id}/previews`. Display `rendering_disclaimer` noting final social platform layout may vary, plus `validation_errors`, `validation_warnings`, and `unsupported_feature_info`.
4. User edits variants (`PATCH /api/v1/posts/{id}/variants/{variant_id}`) — note that any edit increments `version` and invalidates prior confirmation.
5. Explicit confirmation click calls `POST /api/v1/posts/{id}/publish` with `{ confirm_publish: true, expected_version, idempotency_key }`.
6. Subscribe to live status SSE (`GET /api/v1/publishing/posts/{id}/events`) with `EventSource` (`withCredentials: true`). On reconnect, the initial `snapshot` event reconciles missed events from MongoDB. Fallback polling is available at `GET /api/v1/posts/{id}/status`.

