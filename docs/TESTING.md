# Testing & Quality Verification Guide

## Test Isolation

- Automated tests configure `APP_ENV=test`, isolating database operations to `MONGODB_TEST_DATABASE=socialhub_test` and Redis operations to DB `15` (Celery broker/backend on `14`/`13` with `CELERY_TASK_ALWAYS_EAGER=true`).
- Existing development (`socialhub`) and unrelated databases are never modified or cleared during tests.
- External social media, Cloudflare R2, OpenAI, and Resend/Brevo APIs are mocked in automated tests so no real external posts or emails are dispatched.

## Running Automated Checks (Windows)

```cmd
cd backend
.venv\Scripts\activate
python -m pytest -v
python -m pytest --cov=app --cov-report=term-missing
python -m ruff check .
python -m mypy app
python -m pip check
python -m pip_audit
```

## Live Integration Testing Status

Live sandbox/production API tests against Google/YouTube, Meta (Facebook, Instagram, WhatsApp), LinkedIn, X, Cloudflare R2, Resend, and OpenAI remain **pending** until real developer application credentials, verified domains, and approved app permissions are configured in `.env`.

