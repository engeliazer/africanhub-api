"""Shared Mastercodes SMS gateway service and audited HTTP endpoints.

Configure MASTERCODES_SMS_SENDER_KEY and MASTERCODES_SMS_SENDER_SECRET.
Sender identity is selected by gateway credentials; sender arguments are audit labels.
"""

from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity
import uuid
from urllib.parse import urlparse
from time import sleep
import re
import os
import logging
import requests
from datetime import datetime, time
from typing import List, Dict, Any, Optional
from dotenv import load_dotenv
from public.services.sms_batch_processor import (
    batch_progress,
    create_and_start_sms_batch,
    resume_sms_batch_if_pending,
)

load_dotenv()

sms_bp = Blueprint('sms', __name__)
logger = logging.getLogger(__name__)

# Lazy imports for DB (avoid circular imports / import at module load)
def _get_session_and_model():
    from database.db_connector import SessionLocal
    from applications.models.models import SmsLog
    return SessionLocal, SmsLog


def _log_sms(
    *,
    sender_id: str,
    recipient: str,
    message: str,
    message_length: int,
    process_name: str,
    status: str,
    provider: str = "mastercodes",
    recipient_name: Optional[str] = None,
    category: str = "single",
    batch_name: Optional[str] = None,
    external_id: Optional[str] = None,
    api_response_raw: Optional[str] = None,
    error_message: Optional[str] = None,
    created_by: Optional[int] = None,
) -> None:
    """Write audit log for an SMS. Uses a dedicated session; swallows errors so logging never breaks SMS flow."""
    try:
        SessionLocal, SmsLog = _get_session_and_model()
        session = SessionLocal()
        try:
            sms_count = _sms_count_from_length(message_length)
            row = SmsLog(
                sender_id=sender_id,
                recipient=recipient,
                recipient_name=recipient_name,
                category=category,
                batch_name=batch_name,
                message=message,
                message_length=message_length,
                sms_count=sms_count,
                process_name=process_name,
                status=status,
                provider=provider,
                external_id=external_id,
                api_response_raw=api_response_raw,
                error_message=error_message,
                created_by=created_by,
            )
            session.add(row)
            session.commit()
        finally:
            session.close()
    except Exception as e:
        logger.warning("SMS audit log write failed: %s", e)

SMS_CHARS_PER_SEGMENT = 160


def _sms_count_from_length(message_length: int) -> int:
    return max(1, (max(0, int(message_length)) + 159) // 160)


def _normalize_phone(phone: str, use_last_nine: bool = True) -> str:
    """Normalize Tanzanian local numbers; preserve explicit international numbers.

    use_last_nine is retained for compatibility, without truncating destinations.
    """
    if not isinstance(phone, str):
        return ''
    value = phone.strip()
    digits = re.sub(r'\D', '', value)
    if value.startswith('+'):
        normalized = '+' + digits
    elif digits.startswith('00'):
        normalized = '+' + digits[2:]
    elif len(digits) == 10 and digits.startswith('0'):
        normalized = '+255' + digits[1:]
    elif len(digits) == 9:
        normalized = '+255' + digits
    else:
        normalized = '+' + digits
    return normalized if re.fullmatch(r'\+[1-9][0-9]{7,14}', normalized) else ''


def _config() -> Dict[str, str]:
    return {
        'key': os.getenv('MASTERCODES_SMS_SENDER_KEY', ''),
        'secret': os.getenv('MASTERCODES_SMS_SENDER_SECRET', ''),
        'sender': os.getenv('MASTERCODES_SMS_SENDER', 'AFRICANHUB'),
        'url': os.getenv('MASTERCODES_SMS_API_URL',
                         'https://api.mastercodes.co.tz/api/v1/gateway/sms').rstrip('/'),
    }


def _send_mastercodes(phone: str, message: str) -> Dict[str, Any]:
    cfg = _config()
    if not cfg['key'] or not cfg['secret']:
        return {'success': False, 'text': '', 'external_id': None,
                'error': 'Mastercodes sender credentials are not configured'}
    payload = {'request_id': str(uuid.uuid4()), 'recipient': phone, 'message': message}
    headers = {'X-Sender-Key': cfg['key'], 'X-Sender-Secret': cfg['secret'],
               'Accept': 'application/json', 'Content-Type': 'application/json'}
    for attempt in range(2):
        try:
            response = requests.post(cfg['url'] + '/send', json=payload,
                                     headers=headers, timeout=(5, 10), allow_redirects=False)
        except (requests.ConnectionError, requests.Timeout):
            if attempt == 0:
                sleep(0.2)
                continue
            return {'success': False, 'text': '', 'external_id': None,
                    'error': 'Mastercodes request outcome could not be confirmed'}
        except requests.RequestException:
            return {'success': False, 'text': '', 'external_id': None,
                    'error': 'Mastercodes request failed'}
        if response.status_code >= 500 and attempt == 0:
            sleep(0.2)
            continue
        break
    try:
        body = response.json()
        messages = body.get('data', {}).get('messages', [])
        entry = messages[0] if messages and isinstance(messages[0], dict) else {}
    except (ValueError, AttributeError, TypeError, KeyError):
        entry = {}
    accepted = 200 <= response.status_code < 300 and entry.get('status') == 'sent'
    external_id = entry.get('id') or entry.get('message_id')
    logger.info('Mastercodes SMS response: http=%s accepted=%s request_id=%s',
                response.status_code, accepted, payload['request_id'])
    return {'success': accepted, 'text': response.text,
            'external_id': str(external_id) if external_id is not None else None,
            'error': None if accepted else 'Mastercodes did not confirm SMS acceptance (HTTP %s)' % response.status_code}



def _safe_sms_url(value):
    if not isinstance(value, str):
        return False
    try:
        parsed = urlparse(value)
        return (parsed.scheme == 'https' and parsed.hostname in
                {'mastercodes.co.tz', 'www.mastercodes.co.tz'} and
                not parsed.username and not parsed.password and parsed.port in (None, 443))
    except ValueError:
        return False


def _sms_account_request(path):
    cfg = _config()
    if not cfg['key'] or not cfg['secret']:
        raise ValueError('Missing sender credentials')
    method = requests.get if path == '/balance' else requests.post
    response = method(cfg['url'] + path, headers={
        'X-Sender-Key': cfg['key'], 'X-Sender-Secret': cfg['secret'],
        'Accept': 'application/json'}, timeout=(5, 10), allow_redirects=False)
    if not 200 <= response.status_code < 300:
        raise ValueError('Gateway request failed')
    body = response.json()
    if not isinstance(body, dict) or body.get('success') is False or not isinstance(body.get('data'), dict):
        raise ValueError('Invalid gateway response')
    return body['data']


@sms_bp.route('/api/sms/sms-balance', methods=['GET'])
@jwt_required()
def get_sms_balance():
    try:
        data = _sms_account_request('/balance')
        units = data.get('available_units')
        if isinstance(units, bool) or not isinstance(units, (int, float)) or not 0 <= units < float('inf'):
            raise ValueError('Invalid available units')
        public = {key: data[key] for key in (
            'available_units', 'reserved_units', 'sender_name', 'service_provider',
            'sender_id_registration_id') if key in data}
        if _safe_sms_url(data.get('top_up_url')):
            public['top_up_url'] = data['top_up_url']
        response = jsonify(success=True, data=public, message='SMS balance retrieved')
        response.headers['Cache-Control'] = 'no-store, private'
        return response
    except (requests.RequestException, ValueError, TypeError):
        return jsonify(success=False, message='Unable to retrieve SMS balance'), 502


@sms_bp.route('/api/sms/portal-access', methods=['POST'])
@jwt_required()
def get_sms_portal_access():
    try:
        data = _sms_account_request('/portal-access')
        expiry = data.get('expires_in')
        if (not _safe_sms_url(data.get('url')) or type(expiry) is not int or expiry <= 0):
            raise ValueError('Invalid portal response')
        response = jsonify(success=True, data={'url': data['url'], 'expires_in': expiry},
                           message='Mastercodes portal access granted')
        status = 200
    except (requests.RequestException, ValueError, TypeError):
        response = jsonify(success=False, message='Unable to request Mastercodes portal access')
        status = 502
    response.headers['Cache-Control'] = 'no-store, private'
    return response, status


class SMSService:
    @staticmethod
    def send_message(
        phone: str, message: str, sender: Optional[str] = None,
        use_last_nine: bool = True, process_name: str = "unknown",
        created_by: Optional[int] = None,
        recipient_name: Optional[str] = None, category: str = "single",
        batch_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send and audit one message. Success means gateway acceptance, not delivery."""
        normalized = _normalize_phone(phone, use_last_nine)
        if not normalized or not isinstance(message, str) or not message.strip():
            out = {'success': False, 'text': '', 'external_id': None,
                   'error': 'Invalid phone number or empty message'}
        else:
            out = _send_mastercodes(normalized, message)
        _log_sms(sender_id=sender or _config()['sender'], recipient=normalized or phone or '',
                 message=message or '', message_length=len(message or ''),
                 process_name=process_name, status='sent' if out['success'] else 'failed',
                 external_id=out['external_id'], api_response_raw=out['text'],
                 error_message=out['error'], created_by=created_by,
                 recipient_name=recipient_name, category=category, batch_name=batch_name)
        return {'success': out['success'],
                'data': {'response': out['text']} if out['success'] else None,
                'message': 'SMS accepted by provider' if out['success'] else out['error']}

    @staticmethod
    def send_messages(
        recipients: List[Dict[str, str]], default_sender: Optional[str] = None,
        use_last_nine: bool = True, process_name: str = "batch",
        created_by: Optional[int] = None, batch_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send individually to retain per-recipient messages and acceptance logs."""
        results = [SMSService.send_message(
            phone=r.get('phone') or r.get('number'),
            message=r.get('message') or r.get('msg') or '',
            sender=r.get('sender') or default_sender, use_last_nine=use_last_nine,
            process_name=process_name, created_by=created_by,
            recipient_name=r.get("name"), category="bulk", batch_name=batch_name,
        ) for r in recipients]
        successful = sum(bool(r['success']) for r in results)
        return {'success': bool(results) and successful == len(results),
                'data': {'results': results, 'accepted': successful, 'failed': len(results) - successful},
                'message': 'SMS accepted by provider for %s of %s recipients' % (successful, len(results))}


@sms_bp.route('/api/sms/send', methods=['POST'])
def send_sms():
    """Send a single SMS. Body: { "phone": "...", "message": "...", "sender": "..." (optional) }."""
    data = request.get_json() or {}
    phone = data.get('phone')
    message = data.get('message')
    sender = data.get('sender')
    if data.get('name') is not None and (not isinstance(data['name'], str) or len(data['name']) > 255):
        return jsonify(success=False, message='name must be text up to 255 characters'), 400

    if not phone or not message:
        return jsonify({
            'success': False,
            'message': 'phone and message are required',
        }), 400

    result = SMSService.send_message(
        phone, message, sender=sender, process_name='api_send',
        recipient_name=data.get('name')
    )
    if not result['success']:
        return jsonify(result), 400
    return jsonify(result)


@sms_bp.route('/api/sms/send-batch', methods=['POST'])
def send_sms_batch():
    """
    Queue multiple SMS and return while sending continues in the background.
    Body: {
      "recipients": [ {"phone": "...", "message": "..."}, ... ],
      "sender": "..." (optional),
      "batch_name": "..." (optional)
    }
    A shared "message" template may use [NAME] with recipients of number and name.
    """
    data = request.get_json() or {}
    recipients = data.get('recipients', [])
    sender = data.get('sender')
    batch_name = data.get('batch_name')
    if batch_name is not None and (not isinstance(batch_name, str) or len(batch_name) > 255):
        return jsonify(success=False, message='batch_name must be text up to 255 characters'), 400
    batch_name = batch_name.strip() or None if batch_name is not None else None

    if not recipients or not isinstance(recipients, list):
        return jsonify({
            'success': False,
            'message': 'recipients must be a non-empty array',
        }), 400

    # A shared template with named recipients; retain legacy per-row messages.
    if 'message' in data:
        template = data.get('message')
        if not isinstance(template, str) or not template.strip():
            return jsonify(success=False, message='message must be non-empty text'), 400
        prepared = []
        for recipient in recipients:
            if not isinstance(recipient, dict):
                return jsonify(success=False, message='Each recipient requires number and name'), 400
            number = recipient.get('number')
            name = recipient.get('name')
            if (not isinstance(number, str) or not _normalize_phone(number) or
                    not isinstance(name, str) or not name.strip() or len(name) > 255):
                return jsonify(success=False, message='Each recipient requires a valid number and name'), 400
            prepared.append({'phone': number, 'name': name.strip(),
                             'message': template.replace('[NAME]', name.strip())})
        recipients = prepared
    elif any(not isinstance(recipient, dict) for recipient in recipients):
        return jsonify(success=False, message='Each recipient must be an object'), 400

    try:
        result = create_and_start_sms_batch(
            recipients, sender=sender, batch_name=batch_name,
        )
    except Exception:
        logger.exception("send_sms_batch")
        return jsonify(success=False, message='Unable to start SMS batch'), 500
    return jsonify(result), 202


@sms_bp.route('/api/sms/batches/<int:batch_id>', methods=['GET'])
def get_sms_batch_status(batch_id):
    """Return queued, sent, and failed counts for a background SMS batch."""
    from database.db_connector import get_db
    from applications.models.models import SmsBatch, SmsBatchRecipient
    from sqlalchemy import func

    db = None
    try:
        db = get_db()
        batch = db.query(SmsBatch).filter(SmsBatch.id == batch_id).first()
        if not batch:
            return jsonify(success=False, message='SMS batch not found'), 404
        grouped = (
            db.query(SmsBatchRecipient.status, func.count(SmsBatchRecipient.id))
            .filter(SmsBatchRecipient.batch_id == batch_id)
            .group_by(SmsBatchRecipient.status)
            .all()
        )
        progress = batch_progress(batch.status, {status: count for status, count in grouped})
        if batch.status == "processing" and progress["pending"] > 0:
            resume_sms_batch_if_pending(batch.id)
        return jsonify(success=True, data={
            'batch_id': batch.id,
            'batch_name': batch.batch_name,
            **progress,
        })
    except Exception:
        logger.exception("get_sms_batch_status")
        return jsonify(success=False, message='Unable to read SMS batch status'), 500
    finally:
        if db is not None:
            db.close()


# --- Custom / broadcast SMS helpers ---

BROADCAST_CATEGORIES = ("all_users", "active_subscribers", "inactive_no_application")


def _replace_message_placeholders(message: str, first_name: str, last_name: str) -> str:
    """Replace [FULLNAME] and [SINGLENAME] in message."""
    first = (first_name or "").strip()
    last = (last_name or "").strip()
    full = f"{first} {last}".strip() or " "
    out = (message or "").replace("[FULLNAME]", full).replace("[SINGLENAME]", first)
    return out


def _get_users_by_category(db, category: str):
    """
    Return list of User with non-empty phone, deleted_at IS NULL.
    category: all_users | active_subscribers | inactive_no_application
    """
    from auth.models.models import User
    from applications.models.models import Application, ApplicationStatus

    base = db.query(User).filter(
        User.deleted_at.is_(None),
        User.phone.isnot(None),
        User.phone != "",
    )
    if category == "all_users":
        return base.all()
    if category == "active_subscribers":
        subq = (
            db.query(Application.user_id)
            .filter(
                Application.status == ApplicationStatus.approved,
                Application.is_active == True,
                Application.deleted_at.is_(None),
            )
            .distinct()
        )
        return base.filter(User.id.in_(subq)).all()
    if category == "inactive_no_application":
        subq = (
            db.query(Application.user_id)
            .filter(Application.deleted_at.is_(None))
            .distinct()
        )
        return base.filter(~User.id.in_(subq)).all()
    return []


@sms_bp.route('/api/sms/send-broadcast', methods=['POST'])
@jwt_required()
def send_broadcast():
    """
    Send SMS to users by category. Body: {
      "category": "all_users" | "active_subscribers" | "inactive_no_application",
      "message": "Hi [FULLNAME], ..." or "Hi [SINGLENAME], ..."
    }
    [FULLNAME] → "First Last", [SINGLENAME] → "First".
    """
    try:
        from database.db_connector import get_db

        data = request.get_json() or {}
        batch_name = data.get('batch_name')
        if batch_name is not None and (not isinstance(batch_name, str) or len(batch_name) > 255):
            return jsonify(success=False, message='batch_name must be text up to 255 characters'), 400
        batch_name = batch_name.strip() or None if batch_name is not None else None
        category = (data.get("category") or "").strip()
        message = (data.get("message") or "").strip()

        if not category or category not in BROADCAST_CATEGORIES:
            return jsonify({
                "status": "error",
                "message": f"category is required and must be one of: {', '.join(BROADCAST_CATEGORIES)}",
            }), 400
        if not message:
            return jsonify({"status": "error", "message": "message is required"}), 400

        db = get_db()
        try:
            users = _get_users_by_category(db, category)
            current_user_id = get_jwt_identity()
            try:
                uid = int(current_user_id)
            except (TypeError, ValueError):
                uid = None

            sent, failed = 0, 0
            results = []

            for u in users:
                phone = (u.phone or "").strip()
                if not phone:
                    failed += 1
                    results.append({"user_id": u.id, "phone": None, "status": "skipped", "reason": "no phone"})
                    continue
                msg = _replace_message_placeholders(message, u.first_name or "", u.last_name or "")
                r = SMSService.send_message(
                    phone, msg,
                    process_name="broadcast",
                    created_by=uid, category="bulk",
                    recipient_name=" ".join(filter(None, [u.first_name, u.last_name])),
                    batch_name=batch_name,
                )
                if r.get("success"):
                    sent += 1
                    results.append({"user_id": u.id, "phone": phone, "status": "sent"})
                else:
                    failed += 1
                    results.append({
                        "user_id": u.id,
                        "phone": phone,
                        "status": "failed",
                        "reason": r.get("message", "unknown"),
                    })

            return jsonify({
                "status": "success",
                "message": f"Broadcast completed: {sent} sent, {failed} failed",
                "data": {
                    "category": category,
                    "total_recipients": len(users),
                    "sent": sent,
                    "failed": failed,
                    "results": results,
                },
            })
        finally:
            db.close()
    except Exception as e:
        logger.exception("send_broadcast: %s", e)
        return jsonify({"status": "error", "message": str(e)}), 500


def _looks_like_user_id(x) -> bool:
    """Treat as user ID only if int and in plausible range (e.g. < 10^9)."""
    try:
        n = int(x)
        return isinstance(n, int) and 0 < n < 10**9
    except (TypeError, ValueError):
        return False


@sms_bp.route('/api/sms/send-custom', methods=['POST'])
@jwt_required()
def send_custom():
    """
    Send custom SMS to recipients. Body: {
      "message": "Hi [FULLNAME], ..." or plain text,
      "recipients": [1, 2, 3]  (user IDs) and/or ["255755344162", "0717098911"]  (phone numbers)
    }
    - User IDs (small ints): lookup user, use phone, replace [FULLNAME]/[SINGLENAME].
    - Phone numbers (strings): send message as-is.
    """
    try:
        from database.db_connector import get_db
        from auth.models.models import User

        data = request.get_json() or {}
        batch_name = data.get('batch_name')
        if batch_name is not None and (not isinstance(batch_name, str) or len(batch_name) > 255):
            return jsonify(success=False, message='batch_name must be text up to 255 characters'), 400
        batch_name = batch_name.strip() or None if batch_name is not None else None
        message = (data.get("message") or "").strip()
        recipients = data.get("recipients")

        if not message:
            return jsonify({"status": "error", "message": "message is required"}), 400
        if not recipients or not isinstance(recipients, list):
            return jsonify({
                "status": "error",
                "message": "recipients is required (array of user IDs and/or phone numbers)",
            }), 400

        user_ids = []
        phones = []
        for x in recipients:
            if x is None:
                continue
            if _looks_like_user_id(x):
                user_ids.append(int(x))
            else:
                # Phone: string (e.g. "255755344162") or stringifiable
                raw = str(x).strip()
                digits = re.sub(r"\D", "", raw)
                if digits:
                    phones.append(raw)
        if not user_ids and not phones:
            return jsonify({
                "status": "error",
                "message": "recipients must contain at least one user ID or phone number",
            }), 400

        db = get_db()
        try:
            by_id = {}
            if user_ids:
                users = db.query(User).filter(
                    User.id.in_(user_ids),
                    User.deleted_at.is_(None),
                ).all()
                by_id = {u.id: u for u in users}

            current_user_id = get_jwt_identity()
            try:
                uid = int(current_user_id)
            except (TypeError, ValueError):
                uid = None

            sent, failed = 0, 0
            results = []

            for uid_key in user_ids:
                u = by_id.get(uid_key)
                if not u:
                    failed += 1
                    results.append({"user_id": uid_key, "status": "skipped", "reason": "user not found"})
                    continue
                phone = (u.phone or "").strip()
                if not phone:
                    failed += 1
                    results.append({"user_id": u.id, "phone": None, "status": "skipped", "reason": "no phone"})
                    continue
                msg = _replace_message_placeholders(message, u.first_name or "", u.last_name or "")
                r = SMSService.send_message(
                    phone, msg,
                    process_name="custom",
                    created_by=uid, category="bulk", batch_name=batch_name,
                    recipient_name=" ".join(filter(None, [u.first_name, u.last_name])),
                )
                if r.get("success"):
                    sent += 1
                    results.append({"user_id": u.id, "phone": phone, "status": "sent"})
                else:
                    failed += 1
                    results.append({
                        "user_id": u.id,
                        "phone": phone,
                        "status": "failed",
                        "reason": r.get("message", "unknown"),
                    })

            for phone in phones:
                r = SMSService.send_message(
                    phone, message,
                    process_name="custom",
                    created_by=uid, category="bulk", batch_name=batch_name,
                )
                if r.get("success"):
                    sent += 1
                    results.append({"phone": phone, "status": "sent"})
                else:
                    failed += 1
                    results.append({
                        "phone": phone,
                        "status": "failed",
                        "reason": r.get("message", "unknown"),
                    })

            total = len(user_ids) + len(phones)
            return jsonify({
                "status": "success",
                "message": f"Custom send completed: {sent} sent, {failed} failed",
                "data": {
                    "total_recipients": total,
                    "sent": sent,
                    "failed": failed,
                    "results": results,
                },
            })
        finally:
            db.close()
    except Exception as e:
        logger.exception("send_custom: %s", e)
        return jsonify({"status": "error", "message": str(e)}), 500


def _sms_log_to_dict(row) -> Dict[str, Any]:
    return {
        "id": row.id,
        "sender_id": row.sender_id,
        "recipient": row.recipient,
        "recipient_name": row.recipient_name,
        "category": row.category,
        "batch_name": row.batch_name,
        "message": row.message,
        "message_length": row.message_length,
        "sms_count": row.sms_count,
        "process_name": row.process_name,
        "status": row.status,
        "provider": row.provider,
        "external_id": row.external_id,
        "api_response_raw": row.api_response_raw,
        "error_message": row.error_message,
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def _parse_date(s: str) -> Optional[datetime]:
    """Parse YYYY-MM-DD to datetime. Returns None if empty/invalid."""
    s = (s or "").strip()
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return None


@sms_bp.route('/api/sms/logs', methods=['GET'])
@jwt_required()
def get_sms_logs():
    """
    Retrieve paginated SMS logs. Query params:
      - page (default 1)
      - per_page (default 20)
      - process_name: filter by process (e.g. registration, payment_approved)
      - status: filter by status (sent | failed)
      - recipient: filter by recipient number (partial match)
      - from_date: filter created_at >= this date (YYYY-MM-DD)
      - to_date: filter created_at <= this date (YYYY-MM-DD)
    """
    try:
        from database.db_connector import get_db
        from applications.models.models import SmsLog
        from sqlalchemy import func

        db = get_db()
        try:
            page = max(1, request.args.get('page', 1, type=int))
            per_page = min(100, max(1, request.args.get('per_page', 20, type=int)))
            process_name = request.args.get('process_name', '').strip() or None
            status = request.args.get('status', '').strip().lower() or None
            recipient = request.args.get('recipient', '').strip() or None
            category = request.args.get('category', '').strip() or None
            batch_name = request.args.get('batch_name', '').strip() or None
            if category and category not in ('single', 'bulk'):
                return jsonify(status='error', message='category must be single or bulk'), 400
            from_date = _parse_date(request.args.get('from_date', ''))
            to_date = _parse_date(request.args.get('to_date', ''))

            if request.args.get('from_date', '').strip() and from_date is None:
                return jsonify({
                    "status": "error",
                    "message": "from_date must be YYYY-MM-DD",
                }), 400
            if request.args.get('to_date', '').strip() and to_date is None:
                return jsonify({
                    "status": "error",
                    "message": "to_date must be YYYY-MM-DD",
                }), 400
            if from_date is not None and to_date is not None and from_date > to_date:
                return jsonify({
                    "status": "error",
                    "message": "from_date must be on or before to_date",
                }), 400

            def _apply_filters(q):
                if category:
                    q = q.filter(SmsLog.category == category)
                if batch_name:
                    q = q.filter(SmsLog.batch_name == batch_name)
                if process_name:
                    q = q.filter(SmsLog.process_name == process_name)
                if status:
                    q = q.filter(SmsLog.status == status)
                if recipient:
                    q = q.filter(SmsLog.recipient.contains(recipient))
                if from_date is not None:
                    q = q.filter(SmsLog.created_at >= from_date)
                if to_date is not None:
                    end_of_day = datetime.combine(to_date.date(), time.max)
                    q = q.filter(SmsLog.created_at <= end_of_day)
                return q

            q = _apply_filters(db.query(SmsLog))
            total_count = q.count()
            total_sms_count = _apply_filters(
                db.query(func.coalesce(func.sum(SmsLog.sms_count), 0))
            ).scalar() or 0
            total_sms_count = int(total_sms_count)

            offset = (page - 1) * per_page
            rows = (
                _apply_filters(db.query(SmsLog))
                .order_by(SmsLog.created_at.desc())
                .offset(offset)
                .limit(per_page)
                .all()
            )

            return jsonify({
                "status": "success",
                "message": "SMS logs retrieved successfully",
                "data": {
                    "logs": [_sms_log_to_dict(r) for r in rows],
                    "total_sms_count": total_sms_count,
                    "pagination": {
                        "total": total_count,
                        "page": page,
                        "per_page": per_page,
                        "total_pages": (total_count + per_page - 1) // per_page,
                    },
                },
            })
        finally:
            db.close()
    except Exception as e:
        logger.exception("get_sms_logs: %s", e)
        return jsonify({"status": "error", "message": str(e)}), 500


@sms_bp.route('/api/sms/reports', methods=['GET'])
@jwt_required()
def get_sms_report():
    """Filtered audit report with totals across all matching messages, not just the page."""
    from public.services.sms_report_service import parse_report_filters, build_sms_report
    try:
        filters = parse_report_filters(request.args)
    except ValueError as exc:
        return jsonify(status='error', message=str(exc)), 400
    try:
        SessionLocal, SmsLog = _get_session_and_model()
        db = SessionLocal()
        try:
            summary, rows, pagination = build_sms_report(db, SmsLog, filters)
            response = jsonify(status='success', message='SMS report retrieved successfully', data={
                'summary': summary, 'logs': [_sms_log_to_dict(row) for row in rows],
                'pagination': pagination,
            })
            response.headers['Cache-Control'] = 'no-store, private'
            return response
        finally:
            db.close()
    except Exception:
        logger.exception('SMS report retrieval failed')
        return jsonify(status='error', message='Unable to retrieve SMS report'), 500
