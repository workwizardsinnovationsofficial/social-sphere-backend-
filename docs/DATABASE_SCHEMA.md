# MongoDB Database Schema & Indexes

All timestamps are stored as timezone-aware UTC datetimes (`tz_aware=True`). Internal IDs use BSON `ObjectId` and are serialized as strings in API responses.

## Collections & Required Indexes

| Collection | Purpose | Indexes |
|---|---|---|
| `users` | User accounts & verification state | Unique `email_normalized`; `(status, created_at DESC)` |
| `auth_identities` | Website login identities (`local`, `google`, etc.) | Unique `(provider, provider_user_id)`; `user_id` |
| `sessions` | Refresh token hashes & revocation state | Unique `refresh_token_hash`; `(user_id, revoked_at)`; TTL `expires_at` (`expireAfterSeconds=0`) |
| `email_verifications` | Single-use hashed email verification tokens | Unique `token_hash`; `(user_id, created_at DESC)`; TTL `expires_at` (`expireAfterSeconds=0`) |
| `password_resets` | Single-use hashed password reset tokens | Unique `token_hash`; `(user_id, created_at DESC)`; TTL `expires_at` (`expireAfterSeconds=0`) |
| `social_accounts` | Connected publishing destinations | Unique `(user_id, platform, platform_account_id)`; `(user_id, status)` |
| `oauth_connections` | Encrypted social OAuth tokens | Unique `social_account_id`; `(user_id, platform)` |
| `media` | Uploaded original media & derived platform variants (`source_media_id`, `transform_spec`, aspect ratio) | `(user_id, created_at DESC)`; Unique `(user_id, object_key)`; `(user_id, folder_id, status)`; `(status, created_at)` |
| `media_processing_jobs` | Async/sync crop & FFmpeg trim job telemetry (`target_platform`, `target_account_id`) | `(user_id, created_at DESC)`; `(media_id, status)` |
| `media_folders` | User media folders | Unique `(user_id, name_normalized)` |
| `posts` | Multi-platform drafts (`platform_configs`, `media_edits`) & publishing status | `(user_id, created_at DESC)`; `(user_id, status, created_at DESC)` |
| `post_variants` | Per-account content variants (`content_type`, platform settings & media variant IDs) | Unique `(post_id, social_account_id)`; `(user_id, post_id)` |
| `publish_jobs` | Immutable snapshots (`target_platform`, `target_account_id`) & per-destination job state | Unique `(operation_id, social_account_id)`; Unique `idempotency_key`; `(status, scheduled_for)`; `(user_id, post_id, created_at DESC)`; `(status, lease_expires_at)` |
| `publish_attempts` | Detailed attempt telemetry & HTTP diagnostics | Unique `(job_id, attempt_number)`; `(user_id, created_at DESC)` |
| `job_outbox` | Recoverable Celery dispatch outbox | Unique `job_id`; `(status, next_attempt_at)` |
| `scheduled_posts` | Future scheduled execution records | Unique `(post_id, schedule_version)`; `(status, scheduled_at_utc)`; `(user_id, scheduled_at_utc)` |
| `notifications` | In-app notifications & read state | `(user_id, created_at DESC)`; `(user_id, is_read, created_at DESC)` |
| `analytics` | Synced external engagement metrics | Unique `(user_id, social_account_id, external_post_id)`; `(user_id, synced_at DESC)` |
| `user_settings` | User timezone, language & alert preferences | Unique `user_id` |
| `activity_logs` | User action history | `(user_id, created_at DESC)` |
| `audit_logs` | Security & administrative audit trail | `(actor_id, created_at DESC)`; `(action, created_at DESC)` |
| `webhook_events` | Verified webhook deduplication log | Unique `(provider, event_id)`; TTL `expires_at` (`expireAfterSeconds=0`) |
| `usage_limits` | Daily per-user quota counters (AI, etc.) | Unique `(user_id, period_key, metric)` |

## Local Standalone vs Production Replica Set Note

Local MongoDB installations on Windows typically run as standalone instances without a replica set, so multi-document ACID transactions (`client.start_session()`) are not assumed. SocialHub uses atomic single-document `find_one_and_update` operations, optimistic `version` checks, and the `job_outbox` recovery pattern so state remains consistent locally. In production, deploy MongoDB Atlas or a 3-node replica set (`--replSet rs0`) for high availability and automatic failover.

