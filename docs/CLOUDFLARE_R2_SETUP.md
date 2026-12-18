# Cloudflare R2 Object Storage Setup

SocialHub stores all images, videos, and thumbnails in a **private Cloudflare R2 bucket** using the S3-compatible Boto3 SDK (`signature_version="s3v4"`). MongoDB stores only metadata and object keys.

## Setup Steps

1. Log in to Cloudflare Dashboard -> **R2 Object Storage**.
2. Create a private bucket (e.g., `socialhub-media`). **Do NOT enable public r2.dev access**.
3. Copy your **Account ID** (`R2_ACCOUNT_ID`).
4. Create an **R2 API Token** with **Object Read & Write** permissions scoped specifically to `socialhub-media`, and record:
   - `R2_ACCESS_KEY`
   - `R2_SECRET_KEY`
5. Configure **Bucket CORS Policy** so browsers can perform direct `PUT` presigned uploads from `FRONTEND_URL`:

```json
[
  {
    "AllowedOrigins": ["http://localhost:3000"],
    "AllowedMethods": ["GET", "PUT", "HEAD"],
    "AllowedHeaders": ["Content-Type", "Content-Length", "ETag"],
    "ExposeHeaders": ["ETag"],
    "MaxAgeSeconds": 3600
  }
]
```

6. Set `.env` variables:
   - `R2_ACCOUNT_ID`, `R2_ACCESS_KEY`, `R2_SECRET_KEY`, `R2_BUCKET=socialhub-media`
   - Optional override: `R2_ENDPOINT_URL=https://<account_id>.r2.cloudflarestorage.com`

## Security Guarantees

- Object keys are randomized (`users/{user_id}/media/{uuid4}{ext}`), ignoring user-supplied filenames.
- Uploaded files remain in `pending_upload` / `quarantined` until `POST /api/v1/media/upload-complete` verifies actual `ContentLength`, real binary magic bytes, and Pillow image safety (`Image.MAX_IMAGE_PIXELS` decompression-bomb limit).
- Temporary presigned GET URLs (`900s` expiry) allow external social media APIs to fetch media securely during publishing without making the bucket public.
- Orphaned uncompleted/failed uploads older than 24h are purged by Celery Beat (`cleanup_orphaned_media`).

