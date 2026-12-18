# Architecture Overview

## Modular Monolith Design

SocialHub follows a layered modular monolith pattern inside `app/`:

- **`app/api/v1/`**: Thin HTTP / SSE routers handling request parsing, dependency-injected auth/verification/rate-limit enforcement, and standardized `ApiResponse` envelopes.
- **`app/middleware/`**: `RequestContextMiddleware` (Request ID & timing), `RequestSizeLimitMiddleware` (10 MB API payload limit), `SecurityHeadersMiddleware`, CORS, `TrustedHostMiddleware`, and centralized `error_handler`.
- **`app/services/`**: Domain business logic (`auth_service`, `user_service`, `oauth_service`, `token_service`, `storage_service`, `media_service`, `ai_service`, `post_service`, `preview_service`, `publish_service`, `scheduling_service`, `dashboard_service`, `notification_service`, `email_service`).
- **`app/repositories/`**: MongoDB data access layer enforcing user ownership filters (`user_id`), atomic optimistic concurrency updates, single-use token consumption, and safe field projections.
- **`app/integrations/`**: Provider adapter implementations behind `BaseSocialAdapter` for Facebook Pages, Instagram Business/Creator, LinkedIn Personal/Organization, X, YouTube, and WhatsApp Business.
- **`app/workers/`**: Celery worker tasks across dedicated queues (`publishing`, `email`, `media`, `ai`, `scheduler`) plus Celery Beat periodic tasks.

## Async API + Sync Worker Execution Model

- **FastAPI API**: Uses `pymongo.AsyncMongoClient`, `redis.asyncio.Redis`, and `httpx.AsyncClient` for non-blocking I/O. Synchronous Boto3 calls and Pillow image operations run inside `asyncio.to_thread(...)`.
- **Celery Workers**: Standard prefork/Linux workers use synchronous `pymongo.MongoClient`, `redis.Redis`, and `httpx.Client` to avoid event-loop nesting issues while processing publishing jobs concurrently.

## Parallel Publishing & Reliability Architecture

1. User confirms publication (`confirm_publish=true`, `expected_version`).
2. `PublishService` validates ownership, account connection status, media readiness, and per-platform constraints.
3. `PublishService` creates immutable per-destination snapshots inside `publish_jobs` and durable entries in `job_outbox`.
4. Jobs are dispatched to Celery (`publishing` queue) and return HTTP `202 Accepted`.
5. Workers claim jobs atomically using MongoDB `find_one_and_update` with a 120s lease, enforce per-account Redis rate limits, acquire distributed token-refresh locks when needed, stream temporary presigned R2 URLs, publish concurrently, record `publish_attempts`, and publish user-isolated events to Redis Pub/Sub (`events:user:{user_id}`).
6. Celery Beat reconciles pending `job_outbox` entries every 30 seconds and recovers crashed worker leases safely (retrying pre-publish crashes; marking mid-publish crashes `unknown` to prevent duplicate external posts).

