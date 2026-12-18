# SocialHub Backend — AI-Powered Multi-Social Media Management Platform

Production-oriented FastAPI, MongoDB, Redis, and Celery modular monolith backend enabling users to connect multiple social media accounts, upload media to private Cloudflare R2 storage, generate platform-specific AI content, preview and validate posts, schedule posts in user timezones, and publish concurrently across selected platforms with a single confirmation.

## Tech Stack

- **API Framework**: Python 3.11.9, FastAPI, Uvicorn, Pydantic v2, Pydantic Settings
- **Database**: MongoDB (`pymongo.AsyncMongoClient` for FastAPI, `pymongo.MongoClient` for Celery)
- **Cache, Locks, Rate Limits & Broker**: Redis + Celery + Celery Beat
- **Auth & Security**: Argon2 (`pwdlib[argon2]`), PyJWT (HS256 short-lived access tokens), opaque rotating refresh tokens with reuse detection, HttpOnly cookies + CSRF double-submit protection, MultiFernet token encryption with key rotation
- **Storage & Media**: Cloudflare R2 (Boto3 S3v4 private bucket + presigned PUT/multipart/GET URLs), Pillow, FFmpeg/FFprobe (optional on Windows dev; installed in Docker)
- **AI & Email**: Configurable OpenAI-compatible multimodal AI service, Resend / Brevo transactional email via Celery
- **Testing & Quality**: pytest, pytest-asyncio, pytest-cov, ruff, mypy, pip-audit

## Quick Local Setup (Windows)

```cmd
cd backend
python -m venv .venv
.venv\Scripts\activate
python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt
python -m pip check
```

1. Ensure local MongoDB (`127.0.0.1:27017`) and Docker Redis (`socialhub-redis` on `127.0.0.1:6379`) are running.
2. Copy `.env.example` to `.env` (or verify generated secrets in `.env`).
3. Verify connectivity and ensure MongoDB indexes:

```cmd
python scripts/verify_connections.py
python scripts/init_indexes.py
```

4. Provision an administrator account explicitly via CLI:

```cmd
python scripts/create_admin.py --name "Platform Admin" --email admin@example.com
```

5. Start the API server:

```cmd
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

6. Start Celery worker & Celery Beat (Windows local terminals; use Docker/WSL2 for Linux prefork concurrency):

```cmd
# Terminal 2 — Background publishing, email, media, and scheduler worker (Windows)
celery -A app.workers.celery_app:celery_app worker --pool=solo --loglevel=INFO -Q publishing,email,media,ai,scheduler

# Terminal 3 — Celery Beat scheduler (due scheduled posts every 15s + outbox recovery every 30s)
celery -A app.workers.celery_app:celery_app beat --loglevel=INFO
```

(Or on Linux / WSL2 prefork: omit `--pool=solo` and add `--concurrency=4`.)

## Documentation Index

- [Architecture](docs/ARCHITECTURE.md)
- [API Reference](docs/API_REFERENCE.md)
- [Authentication](docs/AUTHENTICATION.md)
- [Frontend Integration](docs/FRONTEND_INTEGRATION.md)
- [Database Schema](docs/DATABASE_SCHEMA.md)
- [Social Platform Setup](docs/SOCIAL_PLATFORM_SETUP.md)
- [Cloudflare R2 Setup](docs/CLOUDFLARE_R2_SETUP.md)
- [Email Setup](docs/EMAIL_SETUP.md)
- [AI Setup](docs/AI_SETUP.md)
- [Redis & Celery Setup](docs/REDIS_CELERY_SETUP.md)
- [Security](docs/SECURITY.md)
- [Testing](docs/TESTING.md)
- [Deployment](docs/DEPLOYMENT.md)
- [Troubleshooting](docs/TROUBLESHOOTING.md)
- [Postman Collection](docs/SocialHub_API.postman_collection.json)

