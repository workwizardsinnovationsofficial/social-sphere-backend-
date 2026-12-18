# Transactional Email Setup (Resend / Brevo)

All transactional emails (email verification, password resets, alerts) are delivered asynchronously via Celery (`email` queue) so HTTP request latency never depends on external SMTP/API calls.

## Resend Configuration (Default)

1. Sign up at https://resend.com/ and verify your sending domain (`SPF`, `DKIM`, `DMARC`).
2. Create an API key and set in `.env`:
   ```dotenv
   EMAIL_PROVIDER=resend
   RESEND_API_KEY=re_...
   EMAIL_FROM=noreply@yourdomain.com
   EMAIL_FROM_NAME=SocialHub
   ```

## Brevo Configuration (Alternative)

1. Sign up at https://www.brevo.com/ and verify your sender domain/email.
2. Generate an API v3 key and set in `.env`:
   ```dotenv
   EMAIL_PROVIDER=brevo
   BREVO_API_KEY=xkeysib-...
   EMAIL_FROM=noreply@yourdomain.com
   EMAIL_FROM_NAME=SocialHub
   ```

## Abuse Prevention

- Verification emails are never auto-sent on signup; only sent upon explicit user action (`POST /api/v1/auth/send-verification`).
- Enforces `VERIFICATION_RESEND_COOLDOWN_SECONDS=60` in Redis and `VERIFICATION_DAILY_LIMIT=5` in MongoDB per 24h.
- Verification & reset tokens are stored only as SHA-256 hashes and atomically invalidated upon consumption or newer requests.

