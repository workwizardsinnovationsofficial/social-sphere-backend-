# Redis & Celery Architecture Setup

## Redis Database Isolation

- `REDIS_URL=redis://127.0.0.1:6379/0`: User-isolated caches (`cache:u:{user_id}:*`), OAuth state, distributed locks, rate limiting, and Pub/Sub live events (`events:user:{user_id}`).
- `CELERY_BROKER_URL=redis://127.0.0.1:6379/1`: Celery task broker.
- `CELERY_RESULT_BACKEND=redis://127.0.0.1:6379/2`: Celery task result backend.
- Automated tests isolate completely onto DB `15`/`14`/`13` and MongoDB `socialhub_test`.

## Dedicated Queues

- `publishing`: `execute_publish_job` (one independent job per destination account)
- `email`: `send_email_task`
- `media`: `cleanup_orphaned_media`
- `ai`: reserved for async background AI/analytics tasks
- `scheduler`: `process_due_scheduled_posts`, `reconcile_outbox_and_stale_jobs`, `check_expiring_social_tokens`, `sync_recent_analytics`

## Windows Development Note

Native Celery prefork multiprocessing is unsupported on Windows.
- Option 1 — Run Celery workers locally on Windows (recommended for local dev):
  ```cmd
  cd backend
  .venv\Scripts\activate
  celery -A app.workers.celery_app:celery_app worker --pool=solo --loglevel=INFO -Q publishing,email,media,ai,scheduler
  ```
  And in a separate terminal (required for scheduled posts and outbox recovery):
  ```cmd
  cd backend
  .venv\Scripts\activate
  celery -A app.workers.celery_app:celery_app beat --loglevel=INFO
  ```
- Option 2 — Run Celery workers and Beat inside Docker:
  ```cmd
  docker compose up worker-publishing worker-background beat
  ```
- Remember: inside Docker containers on Windows, `127.0.0.1` refers to the container itself, so `docker-compose.yml` configures `host.docker.internal` to reach `socialhub-redis` and local MongoDB.

