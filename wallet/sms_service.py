import json
import logging
from decimal import Decimal
from django.conf import settings
from africastalking.SMS import SMSService

logger = logging.getLogger(__name__)

_PLACEHOLDER_PHONES = {"n/a", "-", "none"}


def is_valid_phone(phone) -> bool:
    """False for missing, blank, or placeholder numbers such as N/A, -, or none."""
    if phone is None:
        return False
    cleaned = str(phone).strip()
    if not cleaned or cleaned.lower() in _PLACEHOLDER_PHONES:
        return False
    return True


def send_welcome_pin_sms(
    parent_phone: str,
    student_name: str,
    class_stream: str,
    code: str,
    pin: str,
    *,
    school=None,
    student=None,
):
    """
    One-time PIN delivery. The plaintext PIN is not stored; callers pass it
    only for this send and the take-home slip.
    """
    if not is_valid_phone(parent_phone):
        return None

    message = (
        f"CanteenPay: {student_name}"
        f"{f' ({class_stream})' if class_stream else ''}. "
        f"Canteen code {code}. One-time PIN {pin}. "
        f"Give this to the student. Do not file this message."
    )
    return _send_sms(
        parent_phone,
        message,
        event_type="WELCOME_PIN",
        school=school or getattr(student, "school", None),
        student=student,
    )


def send_topup_receipt_sms(
    parent_phone: str,
    student_name: str,
    amount_credited: str,
    new_balance: str,
    tx_ref: str = "",
    *,
    school=None,
    student=None,
):
    """
    Sends an instant SMS receipt to the parent once payment is confirmed.
    Skips quietly when the student has no usable parent phone.
    """
    if not is_valid_phone(parent_phone):
        return None

    amount_int = int(Decimal(str(amount_credited)))
    balance_int = int(Decimal(str(new_balance)))
    ref_part = f" Ref: {tx_ref}." if tx_ref else ""
    message = (
        f"CanteenPay Receipt: UGX {amount_int:,} has been credited "
        f"to {student_name}'s canteen wallet. New Balance: UGX {balance_int:,}.{ref_part} "
        f"Thank you!"
    )
    return _send_sms(
        parent_phone,
        message,
        event_type="TOPUP_RECEIPT",
        school=school or getattr(student, "school", None),
        student=student,
    )


def send_refund_receipt_sms(
    parent_phone: str,
    student_name: str,
    amount_refunded: str,
    new_balance: str,
    reason: str = "",
    order_ref: str = "",
    *,
    school=None,
    student=None,
):
    """Notifies the parent when a canteen order is refunded to the student's wallet."""
    if not is_valid_phone(parent_phone):
        return None

    amount_int = int(Decimal(str(amount_refunded)))
    balance_int = int(Decimal(str(new_balance)))
    reason_part = f" Reason: {reason.strip()}." if reason and reason.strip() else ""
    ref_part = f" Order Ref: {order_ref}." if order_ref else ""
    message = (
        f"CanteenPay Refund: UGX {amount_int:,} refunded to {student_name}'s "
        f"canteen wallet.{reason_part} New Balance: UGX {balance_int:,}.{ref_part}"
    )
    return _send_sms(
        parent_phone,
        message,
        event_type="REFUND_RECEIPT",
        school=school or getattr(student, "school", None),
        student=student,
    )


def send_canteen_purchase_sms(
    parent_phone: str,
    student_name: str,
    amount_spent: str,
    items_note: str,
    new_balance: str,
    order_ref: str = "",
    *,
    school=None,
    student=None,
):
    """Notifies the parent immediately when a student makes a canteen purchase."""
    if not is_valid_phone(parent_phone):
        return None

    amount_int = int(Decimal(str(amount_spent)))
    balance_int = int(Decimal(str(new_balance)))
    item_part = f" ({items_note.strip()})" if items_note and items_note.strip() else ""
    ref_part = f" Ref: {order_ref}." if order_ref else ""
    message = (
        f"CanteenPay Purchase: UGX {amount_int:,} spent by {student_name}{item_part}. "
        f"New Balance: UGX {balance_int:,}.{ref_part}"
    )
    return _send_sms(
        parent_phone,
        message,
        event_type="PURCHASE_RECEIPT",
        school=school or getattr(student, "school", None),
        student=student,
    )


def send_cash_topup_receipt_sms(
    parent_phone: str,
    student_name: str,
    amount_deposited: str,
    receipt_note: str,
    new_balance: str,
    recorded_by: str = "",
    tx_ref: str = "",
    *,
    school=None,
    student=None,
):
    """Notifies the parent when physical cash is deposited at the school bursar desk."""
    if not is_valid_phone(parent_phone):
        return None

    amount_int = int(Decimal(str(amount_deposited)))
    balance_int = int(Decimal(str(new_balance)))
    note_part = f" ({receipt_note.strip()})" if receipt_note and receipt_note.strip() else ""
    by_part = f" Recorded by: {recorded_by}." if recorded_by else ""
    ref_part = f" Ref: {tx_ref}." if tx_ref else ""
    message = (
        f"CanteenPay Cash Deposit: UGX {amount_int:,} credited to {student_name}'s "
        f"canteen wallet{note_part}. New Balance: UGX {balance_int:,}.{by_part}{ref_part}"
    )
    return _send_sms(
        parent_phone,
        message,
        event_type="CASH_TOPUP",
        school=school or getattr(student, "school", None),
        student=student,
    )


def send_pin_lockout_alert_sms(
    parent_phone: str, student_name: str, code: str, *, school=None, student=None
):
    """Alerts the parent if a student's PIN is temporarily locked after 5 failed attempts."""
    if not is_valid_phone(parent_phone):
        return None

    message = (
        f"CanteenPay Security Alert: Wallet {code} ({student_name}) was locked for 15 minutes "
        f"after 5 incorrect PIN attempts. Contact the school bursar if needed."
    )
    return _send_sms(
        parent_phone,
        message,
        event_type="PIN_LOCKOUT",
        school=school or getattr(student, "school", None),
        student=student,
    )


def send_low_balance_alert_sms(
    parent_phone: str,
    student_name: str,
    code: str,
    current_balance: str,
    threshold: str,
    *,
    school=None,
    student=None,
):
    """Proactively alerts a parent when their child's canteen wallet balance runs low."""
    if not is_valid_phone(parent_phone):
        return None

    balance_int = int(Decimal(str(current_balance)))
    threshold_int = int(Decimal(str(threshold)))
    message = (
        f"CanteenPay Low Balance Alert: {student_name} ({code}) now has UGX {balance_int:,} left "
        f"(below UGX {threshold_int:,}). Top up via Mobile Money anytime using code {code}."
    )
    return _send_sms(
        parent_phone,
        message,
        event_type="LOW_BALANCE",
        school=school or getattr(student, "school", None),
        student=student,
    )


def send_wallet_control_sms(
    parent_phone: str,
    student_name: str,
    code: str,
    summary: str,
    *,
    school=None,
    student=None,
):
    """Notifies the parent when wallet freeze status, daily spend cap, or PIN changes."""
    if not is_valid_phone(parent_phone):
        return None

    message = f"CanteenPay Security: Wallet {code} ({student_name}) updated — {summary}."
    return _send_sms(
        parent_phone,
        message,
        event_type="WALLET_CONTROL",
        school=school or getattr(student, "school", None),
        student=student,
    )


def is_at_configured() -> bool:
    """True whenever Africa's Talking credentials (sandbox or live) are configured."""
    username = (getattr(settings, "AT_USERNAME", "") or "").strip()
    api_key = (getattr(settings, "AT_API_KEY", "") or "").strip()
    return bool(api_key and username)


def is_live_sms_configured() -> bool:
    """True only when non-sandbox Africa's Talking credentials are configured."""
    username = (getattr(settings, "AT_USERNAME", "") or "").strip().lower()
    api_key = (getattr(settings, "AT_API_KEY", "") or "").strip()
    return bool(api_key and username and username != "sandbox")


def send_school_otp_sms(phone: str, otp_code: str):
    """Sends a 6-digit SMS verification OTP for school onboarding KYC."""
    if not is_valid_phone(phone):
        return None

    message = (
        f"CanteenPay Verification: Your school onboarding OTP is {otp_code}. "
        f"Valid for 10 minutes. Do not share this code."
    )
    return _send_sms(phone, message, event_type="SCHOOL_OTP")


def _record_sms_log(
    *,
    recipient_phone: str,
    message: str,
    event_type: str,
    mode: str,
    status: str,
    provider_response: str = "",
    school=None,
    student=None,
):
    """Persists an SmsDeliveryLog entry without breaking caller flows on logging errors."""
    try:
        from .models import SmsDeliveryLog

        SmsDeliveryLog.objects.create(
            school=school,
            student=student,
            event_type=event_type[:40],
            recipient_phone=recipient_phone[:32],
            message=message,
            mode=mode[:20],
            status=status[:20],
            provider_response=(provider_response or "")[:1000],
        )
    except Exception:
        logger.debug("Could not persist SmsDeliveryLog entry", exc_info=True)


def _send_sms(
    parent_phone: str,
    message: str,
    *,
    event_type: str = "GENERAL",
    school=None,
    student=None,
):
    if not is_valid_phone(parent_phone):
        return None
    api_key = (getattr(settings, "AT_API_KEY", "") or "").strip()
    raw_username = (getattr(settings, "AT_USERNAME", "") or "").strip() or "sandbox"
    is_sandbox = raw_username.lower() == "sandbox"
    username = "sandbox" if is_sandbox else raw_username
    mode = "LOCAL" if not api_key else ("AT_SANDBOX" if is_sandbox else "LIVE")

    # Normalize phone to +256XXXXXXXXX
    cleaned = parent_phone.strip().replace(" ", "").replace("-", "")
    if cleaned.startswith("+"):
        formatted_phone = cleaned
    elif cleaned.startswith("256"):
        formatted_phone = f"+{cleaned}"
    elif cleaned.startswith("0") and len(cleaned) == 10:
        formatted_phone = f"+256{cleaned[1:]}"
    else:
        formatted_phone = f"+{cleaned}"

    if not api_key:
        logger.warning("AT_API_KEY is not configured; skipping SMS delivery.")
        _record_sms_log(
            recipient_phone=formatted_phone,
            message=message,
            event_type=event_type,
            mode="LOCAL",
            status="SKIPPED",
            provider_response="AT_API_KEY not configured",
            school=school,
            student=student,
        )
        return None

    # Instantiate directly to avoid stale global state from africastalking.initialize()
    sms = SMSService(username, api_key)
    sender_id = (
        (getattr(settings, "AT_SENDER_ID", "") or "").strip() or None
        if mode == "LIVE"
        else None
    )

    try:
        response = sms.send(message, [formatted_phone], sender_id=sender_id)
        if isinstance(response, str) and response.strip().startswith("{"):
            try:
                response = json.loads(response)
            except json.JSONDecodeError:
                pass
        recipients = (
            (response or {}).get("SMSMessageData", {}).get("Recipients") or []
            if isinstance(response, dict)
            else []
        )
        if recipients and not any(
            r.get("statusCode") in {100, 101, 102} for r in recipients if isinstance(r, dict)
        ):
            logger.error("Africa's Talking rejected SMS to %s: %s", formatted_phone, response)
            _record_sms_log(
                recipient_phone=formatted_phone,
                message=message,
                event_type=event_type,
                mode=mode,
                status="FAILED",
                provider_response=str(response),
                school=school,
                student=student,
            )
            return None
        _record_sms_log(
            recipient_phone=formatted_phone,
            message=message,
            event_type=event_type,
            mode=mode,
            status="SENT",
            provider_response=str(response or ""),
            school=school,
            student=student,
        )
        return response
    except Exception as exc:
        logger.exception("SMS delivery failed for %s", formatted_phone)
        _record_sms_log(
            recipient_phone=formatted_phone,
            message=message,
            event_type=event_type,
            mode=mode,
            status="FAILED",
            provider_response=str(exc),
            school=school,
            student=student,
        )
        return None
