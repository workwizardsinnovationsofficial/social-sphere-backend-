# Production Deployment Guide

## Production Infrastructure Requirements

- **TLS / HTTPS**: Terminate TLS via reverse proxy (Nginx, Caddy, Cloudflare, or AWS ALB) and enforce `COOKIE_SECURE=true`, `APP_ENV=production`, `DEBUG=false`.
- **Database**: MongoDB Atlas or self-hosted 3-node MongoDB replica set (`--replSet rs0`) on private VPC networking with TLS and authentication enabled, plus automated daily snapshots/backups.
- **Redis**: Private authenticated Redis (`rediss://:password@host:6380/0`) — never expose Redis on public interfaces.
- **Firewall & Secrets**: Store `JWT_SECRET`, `TOKEN_ENCRYPTION_KEY`, and OAuth/R2/AI secrets in a secret manager (Vault, AWS Secrets Manager, Doppler). Never commit `.env`.
- **Containers**: Run API, `worker-publishing`, `worker-background`, and a **single** `beat` instance as separate non-root containers using `Dockerfile` and `docker-compose.yml` (or Kubernetes deployments).

## Process Startup Commands

- **API Server**:
  `uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 4 --proxy-headers`
- **Publishing Worker**:
  `celery -A app.workers.celery_app:celery_app worker --loglevel=INFO --queues=publishing --concurrency=8`
- **Background Worker (Email, Media, AI, Scheduler tasks)**:
  `celery -A app.workers.celery_app:celery_app worker --loglevel=INFO --queues=email,media,ai,scheduler --concurrency=4`
- **Beat Scheduler (Single instance)**:
  `celery -A app.workers.celery_app:celery_app beat --loglevel=INFO`

## Docker Compose Deployment

```bash
cp .env.production.example .env
# Populate real secrets in .env
docker compose --profile prod-infra up -d --build
```

