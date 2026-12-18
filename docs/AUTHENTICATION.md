# Authentication & Verification Specification

## Two Separate Authentication Concepts

1. **Website Login Authentication** (`auth_identities`, `sessions`): Identifies the platform user (`local`, `google`, `facebook`, `linkedin`, `x`).
2. **Social Account Publishing Connections** (`social_accounts`, `oauth_connections`): Authorizes publishing to external pages/channels/profiles (`facebook`, `instagram`, `linkedin`, `x`, `youtube`, `whatsapp`).

## Signup & Email Verification Workflow

1. `POST /api/v1/auth/register` validates `name`, `email`, `password` (Argon2 hashed), forces `role="user"`, `is_verified=false`, and creates an active `sessions` record.
2. Returns HTTP `201` with:
   ```json
   {
     "is_authenticated": true,
     "is_verified": false,
     "verification_required": true,
     "show_verification_popup": true
   }
   ```
   **Important**: Signup does NOT automatically send an email.
3. When the user clicks **Send Email** in the popup, the frontend calls `POST /api/v1/auth/send-verification`.
4. Backend enforces cooldown (`VERIFICATION_RESEND_COOLDOWN_SECONDS=60`) and daily cap (`VERIFICATION_DAILY_LIMIT=5`), stores a SHA-256 hash of the random single-use token in `email_verifications`, and dispatches Celery `send_email_task` with `{FRONTEND_URL}/verify-email?token=...`.
5. Frontend submits the token to `POST /api/v1/auth/verify-email`. Backend atomically consumes the token, sets `is_verified=true` and `verified_at`, and invalidates cached user state.
6. If the user dismisses the popup (**Cancel**), `GET /api/v1/dashboard` still returns limited dashboard data, while restricted endpoints (`/posts`, `/media`, `/connections`, `/ai`, `/publishing`, `/scheduling`) reject requests with HTTP `403`:
   ```json
   {
     "success": false,
     "error": {
       "code": "EMAIL_NOT_VERIFIED",
       "message": "Please verify your email to access this feature.",
       "details": null,
       "show_verification_popup": true
     }
   }
   ```

## Session Security, Refresh Rotation & Reuse Detection

- Access tokens are short-lived JWTs (`ACCESS_TOKEN_EXPIRE_MINUTES=15`) validated for signature, `iss`, `aud`, `exp`, `type="access"`, and active non-revoked session in MongoDB `sessions`.
- Refresh tokens are 48-byte random opaque tokens stored only as SHA-256 hashes in `sessions`.
- Each `POST /api/v1/auth/refresh` call atomically rotates `refresh_token_hash` and archives the prior hash in `previous_token_hashes`.
- Replaying any previously rotated refresh token triggers `TOKEN_REUSE_DETECTED` and revokes the entire `token_family_id`.

## Social Login Safety

- OAuth `state` + PKCE `code_verifier` are stored in Redis (`oauth:login:{state}`) and atomically consumed on callback.
- Existing email accounts are **never** silently merged by matching email alone.
- If a social login provider does not supply a verified email (e.g., X or unverified Facebook email), `is_verified=false` and `requires_email_completion=true` are returned so the user must supply and verify an email via `POST /api/v1/auth/complete-email`.

