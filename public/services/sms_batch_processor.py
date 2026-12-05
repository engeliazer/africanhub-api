"""Persist a bulk SMS batch, then send each recipient in the background."""

import logging
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

BATCH_PROCESSING = "processing"
BATCH_COMPLETED = "completed"
RECIPIENT_PENDING = "pending"
RECIPIENT_SENDING = "sending"
RECIPIENT_SENT = "sent"
RECIPIENT_FAILED = "failed"

_active_batch_ids: set[int] = set()
_active_batches_lock = threading.Lock()


def batch_progress(status: str, counts: Dict[str, int]) -> Dict[str, Any]:
    """Collapse recipient statuses into the payload the client polls."""
    pending = int(counts.get(RECIPIENT_PENDING) or 0) + int(counts.get(RECIPIENT_SENDING) or 0)
    sent = int(counts.get(RECIPIENT_SENT) or 0)
    failed = int(counts.get(RECIPIENT_FAILED) or 0)
    return {
        "status": status,
        "total": pending + sent + failed,
        "pending": pending,
        "sent": sent,
        "failed": failed,
    }


def _apply_send_result(recipient, result: Dict[str, Any]) -> None:
    accepted = bool(result.get("success"))
    recipient.status = RECIPIENT_SENT if accepted else RECIPIENT_FAILED
    recipient.error_message = None if accepted else (result.get("message") or "SMS send failed")
    recipient.processed_at = datetime.utcnow()
    recipient.updated_at = datetime.utcnow()


def _open_batch_session():
    from database.db_connector import SessionLocal
    return SessionLocal()


def _batch_models():
    from applications.models.models import SmsBatch, SmsBatchRecipient
    return SmsBatch, SmsBatchRecipient


def _send_recipient(recipient, batch):
    from public.controllers.sms_controller import SMSService
    return SMSService.send_message(
        phone=recipient.phone,
        message=recipient.message,
        sender=recipient.sender_id or batch.sender_id,
        process_name="api_send_batch",
        created_by=batch.created_by,
        recipient_name=recipient.recipient_name,
        category="bulk",
        batch_name=batch.batch_name,
    )


def create_and_start_sms_batch(
    recipients: List[Dict[str, str]],
    sender: Optional[str] = None,
    batch_name: Optional[str] = None,
    created_by: Optional[int] = None,
) -> Dict[str, Any]:
    """Save every recipient as pending, then start background sending."""
    SmsBatch, SmsBatchRecipient = _batch_models()
    session = _open_batch_session()
    try:
        now = datetime.utcnow()
        batch = SmsBatch(
            batch_name=batch_name,
            sender_id=sender,
            status=BATCH_PROCESSING,
            created_by=created_by,
            started_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(batch)
        session.flush()
        for item in recipients:
            session.add(SmsBatchRecipient(
                batch_id=batch.id,
                phone=item.get("phone") or item.get("number") or "",
                recipient_name=item.get("name") or None,
                message=item.get("message") or item.get("msg") or "",
                sender_id=item.get("sender") or None,
                status=RECIPIENT_PENDING,
                created_at=now,
                updated_at=now,
            ))
        session.commit()
        batch_id = batch.id
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    # The API process sends the batch. Queuing to the mail worker left batches
    # pending whenever that worker had not loaded this task.
    queued_via_celery = False
    start_sms_batch_background(batch_id)

    progress = batch_progress(BATCH_PROCESSING, {RECIPIENT_PENDING: len(recipients)})
    return {
        "success": True,
        "message": "SMS batch is processing",
        "data": {
            "batch_id": batch_id,
            "batch_name": batch_name,
            "queued_via_celery": queued_via_celery,
            **progress,
        },
    }


def process_sms_batch(batch_id: int) -> None:
    """Send pending recipients one at a time. Already sent rows are left alone."""
    logger.info("Starting SMS batch processing for batch_id=%s", batch_id)
    SmsBatch, SmsBatchRecipient = _batch_models()
    session = _open_batch_session()
    try:
        batch = session.query(SmsBatch).filter(SmsBatch.id == batch_id).first()
        if not batch:
            logger.error("SMS batch %s not found", batch_id)
            return
        if batch.status != BATCH_PROCESSING:
            logger.warning("SMS batch %s is not processing (status=%s)", batch_id, batch.status)
            return

        while True:
            recipient = (
                session.query(SmsBatchRecipient)
                .filter(
                    SmsBatchRecipient.batch_id == batch_id,
                    SmsBatchRecipient.status == RECIPIENT_PENDING,
                )
                .order_by(SmsBatchRecipient.id)
                .first()
            )
            if not recipient:
                break
            claimed = (
                session.query(SmsBatchRecipient)
                .filter(
                    SmsBatchRecipient.id == recipient.id,
                    SmsBatchRecipient.status == RECIPIENT_PENDING,
                )
                .update(
                    {
                        SmsBatchRecipient.status: RECIPIENT_SENDING,
                        SmsBatchRecipient.updated_at: datetime.utcnow(),
                    },
                    synchronize_session=False,
                )
            )
            session.commit()
            if claimed != 1:
                continue
            try:
                result = _send_recipient(recipient, batch)
            except Exception as exc:
                logger.exception("SMS batch %s recipient %s raised", batch_id, recipient.id)
                result = {"success": False, "message": str(exc)}
            _apply_send_result(recipient, result)
            session.commit()
            logger.info(
                "SMS batch %s recipient %s (%s): %s",
                batch_id, recipient.id, recipient.phone, recipient.status,
            )

        still_open = (
            session.query(SmsBatchRecipient)
            .filter(
                SmsBatchRecipient.batch_id == batch_id,
                SmsBatchRecipient.status.in_((RECIPIENT_PENDING, RECIPIENT_SENDING)),
            )
            .count()
        )
        if still_open:
            logger.info("SMS batch %s still has %s open recipients", batch_id, still_open)
            return
        batch.status = BATCH_COMPLETED
        batch.completed_at = datetime.utcnow()
        batch.updated_at = datetime.utcnow()
        session.commit()
        logger.info("SMS batch %s completed", batch_id)
    except Exception:
        session.rollback()
        logger.exception("SMS batch %s processing failed", batch_id)
        raise
    finally:
        session.close()


def _run_sms_batch_safe(batch_id: int) -> None:
    try:
        process_sms_batch(batch_id)
    except Exception:
        logger.exception("Background SMS batch %s terminated with error", batch_id)
    finally:
        with _active_batches_lock:
            _active_batch_ids.discard(batch_id)


def resume_sms_batch_if_pending(batch_id: int) -> bool:
    """Start sending for a batch whose queued worker never picked it up."""
    return start_sms_batch_background(batch_id)


def start_sms_batch_background(batch_id: int) -> bool:
    """Run sending on a non-daemon thread so the request worker can finish first."""
    with _active_batches_lock:
        if batch_id in _active_batch_ids:
            logger.warning("SMS batch %s is already processing in this worker", batch_id)
            return False
        _active_batch_ids.add(batch_id)

    thread = threading.Thread(
        target=_run_sms_batch_safe,
        args=(batch_id,),
        daemon=False,
        name=f"sms-batch-{batch_id}",
    )
    thread.start()
    logger.info("SMS batch %s background thread started (tid=%s)", batch_id, thread.ident)
    return True
