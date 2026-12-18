from fastapi import APIRouter

from app.api.v1 import (
    admin,
    ai,
    analytics,
    auth,
    connections,
    dashboard,
    history,
    integrations,
    jobs,
    media,
    notifications,
    pinterest,
    posts,
    previews,
    publishing,
    scheduling,
    settings,
    users,
    webhooks,
    x,
    youtube,
)

api_v1_router = APIRouter()

api_v1_router.include_router(auth.router)
api_v1_router.include_router(auth.google_router)
api_v1_router.include_router(users.router)
api_v1_router.include_router(dashboard.router)
api_v1_router.include_router(connections.router)
api_v1_router.include_router(youtube.router)
api_v1_router.include_router(x.router)
api_v1_router.include_router(pinterest.router)
api_v1_router.include_router(media.router)
api_v1_router.include_router(posts.router)
api_v1_router.include_router(ai.router)
api_v1_router.include_router(previews.router)
api_v1_router.include_router(publishing.router)
api_v1_router.include_router(jobs.router)
api_v1_router.include_router(scheduling.router)
api_v1_router.include_router(analytics.router)
api_v1_router.include_router(history.router)
api_v1_router.include_router(notifications.router)
api_v1_router.include_router(settings.router)
api_v1_router.include_router(webhooks.router)
api_v1_router.include_router(admin.router)
api_v1_router.include_router(integrations.router)
