from datetime import timedelta
from typing import Any

from app.core.config import get_settings
from app.core.database import Collections, get_db_manager
from app.core.logging import get_logger
from app.core.redis import get_redis_manager
from app.enums.notification import NotificationChannel, NotificationType
from app.enums.social import ConnectionStatus
from app.services.token_service import TokenService
from app.utils.time import utc_now
from app.workers.celery_app import celery_app

logger = get_logger(__name__)


@celery_app.task(name="app.workers.token_tasks.check_expiring_social_tokens")
def check_expiring_social_tokens() -> dict[str, Any]:
    """Proactively refresh expiring tokens or notify users when reconnection is needed."""
    settings = get_settings()
    db = get_db_manager().get_sync_db()
    redis_mgr = get_redis_manager()
    token_service = TokenService(redis_mgr=redis_mgr, settings=settings)

    now = utc_now()
    threshold = now + timedelta(hours=72)

    expiring_accounts = list(
        db[Collections.SOCIAL_ACCOUNTS]
        .find(
            {
                "status": ConnectionStatus.CONNECTED,
                "token_expires_at": {"$ne": None, "$lte": threshold},
            }
        )
        .limit(200)
    )

    refreshed = 0
    alerted = 0
    for account in expiring_accounts:
        try:
            token_service.get_valid_access_token_sync(
                db, user_id=account["user_id"], account=account
            )
            refreshed += 1
        except Exception:
            alerted += 1
            db[Collections.NOTIFICATIONS].insert_one(
                {
                    "user_id": account["user_id"],
                    "type": NotificationType.TOKEN_EXPIRING,
                    "channel": NotificationChannel.IN_APP,
                    "title": f"Reconnect {account.get('display_name')} ({account['platform']})",
                    "message": "Your social account access token is expiring soon and requires reconnection.",
                    "is_read": False,
                    "read_at": None,
                    "metadata": {
                        "social_account_id": str(account["_id"]),
                        "platform": account["platform"],
                    },
                    "created_at": now,
                    "updated_at": now,
                }
            )

    return {"checked": len(expiring_accounts), "refreshed": refreshed, "alerted": alerted}
