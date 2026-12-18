# Security Engineering & Hardening Summary

## Authentication, Sessions & Cryptography

- **Password Hashing**: Argon2id via `pwdlib[argon2]`. Password complexity enforced server-side.
- **Access Tokens**: Short-lived signed JWTs (`HS256`, `iss`, `aud`, `exp`, `iat`, `type="access"`, `jti`, `sid`). Verified against active non-revoked MongoDB `sessions` on every request.
- **Refresh Tokens**: 48-byte random opaque tokens stored solely as SHA-256 hashes in MongoDB. Atomic rotation (`find_one_and_update`) with `previous_token_hashes` replay detection revoking the entire `token_family_id` upon reuse.
- **Social OAuth Token Storage**: Symmetric encryption using `cryptography.fernet.MultiFernet` (`TOKEN_ENCRYPTION_KEY` + `TOKEN_ENCRYPTION_PREVIOUS_KEYS` for zero-downtime key rotation). Social tokens are never exposed in API responses, logs, or AI prompts.
- **Brute-Force Protection**: Redis IP/user rate limiting plus 15-minute account lockouts after 5 consecutive failed logins.

## Authorization & Access Control

- **Default-Deny**: All private endpoints require `get_current_user` / `require_authenticated_user` / `require_verified_user` / `require_admin`.
- **Verification Gate**: Unverified accounts (`is_verified=false`) are restricted to `/auth/*`, limited `/dashboard`, `/users/me`, `/settings`, and `/notifications`. Creating posts, uploading media, connecting social accounts, AI generation, scheduling, and publishing fail with `403 EMAIL_NOT_VERIFIED` (`show_verification_popup: true`).
- **IDOR / BOLA Prevention**: Every database query for user-owned resources filters explicitly by `user_id` derived from the verified session. Missing or foreign resources return `404` without leaking existence.
- **Role Escalation Prevention**: `StrictRequestSchema` (`extra="forbid"`) blocks mass assignment (`role`, `is_verified`) during signup and profile updates. Administrators are provisioned solely via `scripts/create_admin.py` or existing admins.

## Injection, Web, Media & Infrastructure Protections

- **CSRF**: Double-submit `sh_csrf_token` cookie vs `X-CSRF-Token` header verified in constant time for cookie-authenticated state-changing requests (`POST`, `PUT`, `PATCH`, `DELETE`).
- **CORS & Host Validation**: Explicit origin list (`ALLOWED_ORIGINS`, wildcard `*` rejected with credentials), `TrustedHostMiddleware` (`ALLOWED_HOSTS`).
- **Security Headers**: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy`, `Permissions-Policy`, `Cache-Control: no-store` on `/api/*`, and `Strict-Transport-Security` in production.
- **NoSQL Injection**: Strict Pydantic request models (`extra="forbid"`), BSON `ObjectId` conversion validation, regex escaping on search terms (`re.escape`), and recursive `assert_no_mongo_operators` utility.
- **SSRF**: `validate_external_url` blocks non-HTTPS, localhost, RFC1918 private networks, link-local / cloud metadata IPs (`169.254.169.254`), and DNS-resolved private targets.
- **File Upload Security**: Randomized object keys prevent path traversal; quarantine checks verify real file size, binary magic-byte signatures, and Pillow decompression-bomb limits (`MAX_IMAGE_PIXELS=40_000_000`).
- **Webhooks**: Raw-body HMAC verification (`X-Hub-Signature-256` for Meta, `x-twitter-webhooks-signature` for X) and `webhook_events` deduplication prevent replay attacks.
- **Log Redaction**: `structlog` processor automatically redacts passwords, tokens, API keys, cookies, and Bearer headers.
- **Production Hardening**: `APP_ENV=production` rejects weak/missing `JWT_SECRET` or `TOKEN_ENCRYPTION_KEY`, enforces `COOKIE_SECURE=true`, requires `DEBUG=false`, and disables `/docs`, `/redoc`, and `/openapi.json`.

