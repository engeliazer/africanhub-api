"""Celery task wrapper for bulk SMS batch processing."""

from celery_config import celery
from public.services.sms_batch_processor import process_sms_batch as _process_sms_batch


@celery.task(
    name="tasks_sms.process_sms_batch",
    bind=True,
    max_retries=0,
    soft_time_limit=86300,
    time_limit=86400,
)
def process_sms_batch(self, batch_id: int):
    """Send pending recipients for one saved SMS batch."""
    _process_sms_batch(batch_id)
