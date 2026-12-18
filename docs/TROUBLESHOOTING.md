# Troubleshooting Guide

## Common Issues & Resolutions

1. **`Invalid host header` (HTTP 400)**
   - Ensure the request `Host` header matches an entry in `ALLOWED_HOSTS` inside `.env`.

2. **Celery worker hangs or tasks do not execute concurrently on Windows**
   - Native Celery prefork multiprocessing does not run cleanly on Windows. Use `docker compose up worker-publishing worker-background beat` or WSL2 Ubuntu for concurrent workers, or `--pool=solo` strictly for local single-process debugging.

3. **FFmpeg / FFprobe metadata unavailable on Windows**
   - `FFmpeg` is optional during local Windows development; video uploads will still validate magic bytes and mark `READY` with `ffprobe_available: false`. In Docker/Linux production (`Dockerfile`), `ffmpeg` is pre-installed automatically.

4. **`PROVIDER_UNCONFIGURED` (HTTP 503)**
   - Optional external integrations (OAuth providers, R2, Resend/Brevo, OpenAI) return HTTP 503 with `PROVIDER_UNCONFIGURED` when their credentials are blank in `.env`, rather than crashing startup. Populate the corresponding credentials in `.env` and restart.

5. **`EMAIL_NOT_VERIFIED` (HTTP 403)**
   - Trigger `POST /api/v1/auth/send-verification` and complete `POST /api/v1/auth/verify-email` before accessing restricted features (`posts`, `media`, `connections`, `ai`, `publishing`, `scheduling`).

6. **`VERSION_CONFLICT` (HTTP 409)**
   - Draft was updated or regenerated elsewhere. Re-fetch `GET /api/v1/posts/{post_id}` to get the latest `version` before calling `PATCH` or `POST /publish`.

