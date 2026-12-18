from typing import Any

from app.core.logging import get_logger
from app.services.email_service import EmailService
from app.workers.celery_app import celery_app

logger = get_logger(__name__)


@celery_app.task(
    name="app.workers.email_tasks.send_email_task",
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    max_retries=3,
)
def send_email_task(
    self,
    *,
    to_email: str,
    subject: str,
    html_body: str,
    text_body: str,
) -> dict[str, Any]:
    """Celery task for reliable transactional email delivery."""
    service = EmailService()
    return service.send_email_sync(
        to_email=to_email,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
    )
