import base64
import csv
import hmac
import io
import json
import logging
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

import qrcode
from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.views import LoginView
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import IntegrityError, connection, transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.templatetags.static import static
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from .aggregator_service import (
    compute_flw_processing_fee,
    initiate_ug_mobile_money_split,
    reconcile_pending_topups,
    verify_and_credit_flw_topup,
)
from .import_service import (
    build_pin_slip,
    format_4digit_pin,
    import_students_csv,
    mint_pin,
    preview_students_csv,
)
from .kyc_service import (
    approve_onboarding_request,
    decline_onboarding_request,
    normalize_nin,
    read_stage2_token,
    verify_uganda_nin,
)
from .models import (
    AuditLog,
    BursarCashTopUp,
    CanteenMenuItem,
    CanteenOrder,
    CanteenRefund,
    Notification,
    School,
    SchoolOnboardingRequest,
    SmsDeliveryLog,
    StaffProfile,
    Student,
    WalletTopUp,
)
from .notification_service import (
    mark_notifications_read,
    notify_platform_admins,
    notify_school,
    unread_notifications_for_user,
    visible_notifications_for_user,
)
from .sms_service import (
    is_at_configured,
    is_live_sms_configured,
    is_valid_phone,
    send_canteen_purchase_sms,
    send_low_balance_alert_sms,
    send_pin_lockout_alert_sms,
    send_school_otp_sms,
    send_wallet_control_sms,
    send_welcome_pin_sms,
)

logger = logging.getLogger(__name__)

PIN_MAX_ATTEMPTS = 5
PIN_LOCKOUT_MINUTES = 15
DOUBLE_TAP_WINDOW_SECONDS = 10
LOOKUP_RATE_LIMIT = 20
LOOKUP_RATE_WINDOW_SECONDS = 60


def _client_ip(request) -> str:
    xff = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if xff:
        return xff.split(",")[0].strip() or "unknown"
    return (request.META.get("REMOTE_ADDR") or "").strip() or "unknown"


def _log_audit(request, action: str, *, school=None, target_ref: str = "", details: str = ""):
    """Records an immutable compliance audit entry without blocking primary flows."""
    actor = request.user if getattr(request.user, "is_authenticated", False) else None
    AuditLog.objects.create(
        actor=actor,
        school=school,
        action=action,
        target_ref=target_ref[:80],
        details=details,
        ip_address=_client_ip(request)[:64],
    )


def _user_scoped_school(user):
    """
    Returns the assigned School for school-scoped staff accounts,
    or None for superusers / unscoped staff accounts (preserving global access).
    """
    if (
        not user
        or not getattr(user, "is_authenticated", False)
        or getattr(user, "is_superuser", False)
    ):
        return None
    try:
        profile = user.staff_profile
    except (StaffProfile.DoesNotExist, AttributeError):
        return None
    return profile.school if profile.school_id else None


def _staff_role(user) -> str:
    """Returns 'SUPERUSER', the StaffProfile role, or '' if unscoped."""
    if not user or not getattr(user, "is_authenticated", False):
        return ""
    if getattr(user, "is_superuser", False):
        return "SUPERUSER"
    try:
        return user.staff_profile.role
    except (StaffProfile.DoesNotExist, AttributeError):
        return ""


def _can_manage_school_students(user) -> bool:
    """Allows superusers, bursars, headteachers, or legacy unscoped staff."""
    return _staff_role(user) in {"SUPERUSER", "BURSAR", "HEADTEACHER", ""}


def _can_manage_school_settings(user) -> bool:
    """Allows superusers, headteachers, or legacy unscoped staff."""
    return _staff_role(user) in {"SUPERUSER", "HEADTEACHER", ""}


class StaffLoginView(LoginView):
    """Routes each staff role straight to its primary workspace after login."""

    template_name = "wallet/staff_login.html"
    redirect_authenticated_user = True

    def get_default_redirect_url(self):
        role = _staff_role(self.request.user)
        if role == "SUPERUSER":
            return "/platform/onboarding/"
        if role in {"BURSAR", "HEADTEACHER"}:
            return "/report/daily/"
        return "/pos/"


def _parse_optional_ugx(raw_value: str, *, allow_zero: bool = False):
    """Parses a whole-UGX string or returns (None, None) when blank."""
    cleaned = (raw_value or "").replace(",", "").strip()
    if not cleaned:
        return None, None
    try:
        dec = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None, "Enter a valid whole UGX amount."
    if dec != dec.to_integral_value() or (dec < 0 if allow_zero else dec <= 0):
        return None, (
            "Amount must be 0 or higher in whole UGX."
            if allow_zero
            else "Amount must be greater than 0 in whole UGX."
        )
    return dec, None


def normalize_ug_phone(phone: str) -> str:
    """
    Converts local formats like 0772123456 or +256772123456 into 256772123456.
    """
    cleaned = phone.strip().replace("+", "").replace(" ", "")
    if cleaned.startswith("0") and len(cleaned) == 10:
        return "256" + cleaned[1:]
    return cleaned


# Valid Uganda MNO prefixes (after leading 0 → 256): MTN 077/078/076/039, Airtel 070/074/075
_UG_VALID_PREFIX_RE = re.compile(r"^256(70|74|75|76|77|78|39)\d{7}$")
_STRICT_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,63}$")


def detect_ug_network(normalized_phone: str) -> str:
    """Returns 'MTN' or 'Airtel' for a normalized 256XXXXXXXXX Uganda number."""
    if len(normalized_phone) == 12 and normalized_phone.startswith("256"):
        prefix = normalized_phone[3:5]
        if prefix in {"77", "78", "76", "39"}:
            return "MTN"
        if prefix in {"70", "74", "75"}:
            return "Airtel"
    return ""


def _validate_ug_phone(raw_phone: str) -> tuple:
    """
    Returns (normalized_number, None) on success or (None, error_message) on failure.
    Accepts: 07XXXXXXXX (10 digits), 256XXXXXXXXX (12 digits), +256XXXXXXXXX (13 chars).
    """
    cleaned = re.sub(r"[\s+\-()]", "", (raw_phone or "").strip())
    if not cleaned:
        return None, "Enter a Uganda phone number (e.g. 0772123456 or +256772123456)."
    if not cleaned.isdigit():
        return None, "Phone number must contain digits only (e.g. 0772123456)."

    if cleaned.startswith("0"):
        if len(cleaned) < 10:
            return None, "Phone number is too short — Uganda numbers have 10 digits (e.g. 0772123456)."
        if len(cleaned) > 10:
            return None, "Phone number is too long — Uganda numbers have 10 digits (e.g. 0772123456)."
        normalized = "256" + cleaned[1:]
    elif cleaned.startswith("256"):
        if len(cleaned) != 12:
            return None, "Invalid Uganda international format — expected +256XXXXXXXXX (12 digits)."
        normalized = cleaned
    else:
        return None, "Enter a Uganda phone number starting with 07… or +256… (e.g. 0772123456)."

    if not _UG_VALID_PREFIX_RE.match(normalized):
        return None, (
            "Unrecognised network — enter an MTN (077/078/076/039) or Airtel (070/074/075) Uganda number."
        )
    if len(set(normalized[5:])) == 1:
        return None, "Enter a real active Uganda mobile number (repeated identical digits are not accepted)."
    return normalized, None


def _validate_professional_email(raw_email: str, *, required: bool = False) -> tuple[str, str | None]:
    """Validates email syntax including real domain + TLD and rejects consecutive dots."""
    email = (raw_email or "").strip().lower()
    if not email:
        if required:
            return "", "Official email address is required."
        return "", None
    if len(email) > 254 or ".." in email or email.startswith(".") or email.endswith("."):
        return email, "Enter a valid email address (e.g. bursar@school.ac.ug)."
    if not _STRICT_EMAIL_RE.fullmatch(email):
        return email, "Enter a valid email address with a domain suffix (e.g. name@school.ac.ug)."
    try:
        validate_email(email)
    except ValidationError:
        return email, "Enter a valid email address (e.g. bursar@school.ac.ug)."
    return email, None


def _parse_json_body(request):
    try:
        data = json.loads(request.body or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _is_placeholder_flw_key(secret_key: str) -> bool:
    key = (secret_key or "").strip().upper()
    return (
        not key
        or "TEST" in key
        or "YOUR-SECRET-KEY" in key
        or "PLACEHOLDER" in key
    )


def _student_net_spent_today(student, today) -> Decimal:
    spent_today = (
        CanteenOrder.objects.filter(student=student, created_at__date=today).aggregate(
            total=Sum("amount")
        )["total"]
        or Decimal("0.00")
    )
    refunded_today = (
        CanteenRefund.objects.filter(
            order__student=student, order__created_at__date=today
        ).aggregate(total=Sum("amount"))["total"]
        or Decimal("0.00")
    )
    return max(spent_today - refunded_today, Decimal("0.00"))


def _verify_pin_or_lockout(student: Student, raw_pin: str):
    """
    Shared 5-attempt PIN check and 15-minute lockout across POS endpoints.
    Must be called inside transaction.atomic() with the student row locked.
    Returns None when valid, or a JsonResponse on failure/lockout.
    """
    now = timezone.now()
    if student.pin_locked_until and student.pin_locked_until > now:
        return JsonResponse(
            {"error": "PIN locked after 5 wrong attempts. Try again in 15 minutes."},
            status=423,
        )

    if not raw_pin or not student.verify_pin(raw_pin):
        student.failed_pin_attempts += 1
        if student.failed_pin_attempts >= PIN_MAX_ATTEMPTS:
            student.pin_locked_until = now + timedelta(minutes=PIN_LOCKOUT_MINUTES)
            student.failed_pin_attempts = 0
            student.save(update_fields=["failed_pin_attempts", "pin_locked_until"])

            parent_phone = student.parent_phone
            student_name = student.full_name
            code = student.student_reg_no
            school_obj = student.school

            def _after_pin_lockout():
                send_pin_lockout_alert_sms(
                    parent_phone,
                    student_name,
                    code,
                    school=school_obj,
                    student=student,
                )
                notify_school(
                    school_obj,
                    category="PIN_LOCKOUT",
                    title=f"PIN Locked: {student_name} ({code})",
                    body=(
                        f"{student_name} ({code}) reached 5 failed PIN attempts "
                        f"and is locked for 15 minutes."
                    ),
                    link_url=f"/report/cards/?q={code}",
                    target_role="BURSAR_HEAD",
                )

            transaction.on_commit(_after_pin_lockout)
            return JsonResponse(
                {"error": "PIN locked after 5 wrong attempts. Try again in 15 minutes."},
                status=423,
            )

        student.save(update_fields=["failed_pin_attempts"])
        return JsonResponse({"error": "Incorrect student PIN."}, status=401)

    if student.failed_pin_attempts != 0 or student.pin_locked_until is not None:
        student.failed_pin_attempts = 0
        student.pin_locked_until = None
        student.save(update_fields=["failed_pin_attempts", "pin_locked_until"])
    return None


@login_required(login_url="/staff/login/")
@require_POST
def canteen_checkout(request):
    """
    Called by the canteen tablet after scanning the student's QR code
    and entering the purchase amount + student's 4-digit PIN.
    """
    data = _parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request payload."}, status=400)

    reg_no = str(data.get("student_reg_no", "")).strip()
    raw_pin = str(data.get("pin", "")).strip()
    items_note = str(data.get("items_note", "")).strip()[:255]
    raw_idem = str(data.get("idempotency_key") or "").strip()[:64]
    idempotency_key = raw_idem or None

    if not reg_no:
        return JsonResponse({"error": "CanteenPay code is required."}, status=400)

    try:
        amount = Decimal(str(data.get("amount", "0")))
    except (InvalidOperation, ValueError, TypeError):
        return JsonResponse({"error": "Invalid purchase amount."}, status=400)

    if amount <= 0:
        return JsonResponse({"error": "Invalid purchase amount."}, status=400)
    if amount != amount.to_integral_value():
        return JsonResponse(
            {"error": "Enter a whole UGX purchase amount (no decimals)."},
            status=400,
        )

    try:
        scoped_school = _user_scoped_school(request.user)
        with transaction.atomic():
            student = (
                Student.objects.select_for_update()
                .select_related("school")
                .get(student_reg_no__iexact=reg_no, is_active=True)
            )
            if scoped_school is not None and student.school_id != scoped_school.id:
                return JsonResponse(
                    {"error": "This student belongs to another school."},
                    status=403,
                )

            pin_error = _verify_pin_or_lockout(student, raw_pin)
            if pin_error is not None:
                return pin_error

            if student.parent_frozen:
                return JsonResponse(
                    {
                        "error": (
                            "Card frozen by parent. Unfreeze on the Parent Portal "
                            "or contact the school bursar."
                        )
                    },
                    status=403,
                )

            if idempotency_key:
                existing_order = CanteenOrder.objects.filter(
                    idempotency_key=idempotency_key
                ).first()
                if existing_order is not None:
                    if existing_order.student_id == student.id:
                        return JsonResponse(
                            {
                                "status": "APPROVED",
                                "order_id": str(existing_order.id),
                                "order_ref": str(existing_order.id)[:8].upper(),
                                "student_name": student.full_name,
                                "student_reg_no": student.student_reg_no,
                                "amount": str(existing_order.amount),
                                "items_note": existing_order.items_note,
                                "new_balance": str(student.wallet_balance),
                                "duplicate": True,
                            },
                            status=200,
                        )
                    return JsonResponse(
                        {"error": "Duplicate transaction key."}, status=409
                    )

            recent_cutoff = timezone.now() - timedelta(seconds=DOUBLE_TAP_WINDOW_SECONDS)
            if CanteenOrder.objects.filter(
                student=student, amount=amount, created_at__gte=recent_cutoff
            ).exists():
                return JsonResponse(
                    {
                        "error": (
                            "Duplicate purchase detected. Wait 10 seconds before "
                            "charging the same amount again."
                        )
                    },
                    status=409,
                )

            if student.wallet_balance < amount:
                return JsonResponse(
                    {
                        "error": "Insufficient wallet balance.",
                        "current_balance": str(student.wallet_balance),
                    },
                    status=400,
                )

            today = timezone.localdate()
            spent_today = _student_net_spent_today(student, today)
            daily_limit = student.effective_daily_spend_limit()
            if (spent_today + amount) > daily_limit:
                remaining = daily_limit - spent_today
                return JsonResponse(
                    {
                        "error": "Daily spending limit exceeded.",
                        "remaining_daily_limit": str(max(remaining, Decimal("0.00"))),
                    },
                    status=400,
                )

            student.wallet_balance -= amount
            threshold = student.effective_low_balance_threshold()
            update_fields = ["wallet_balance"]
            send_low_bal = False
            if (
                threshold > 0
                and student.wallet_balance <= threshold
                and not student.low_balance_alert_sent
            ):
                student.low_balance_alert_sent = True
                update_fields.append("low_balance_alert_sent")
                send_low_bal = True
            student.save(update_fields=update_fields)

            order = CanteenOrder.objects.create(
                student=student,
                attendant=request.user,
                idempotency_key=idempotency_key,
                amount=amount,
                items_note=items_note,
            )

            parent_phone = student.parent_phone
            student_name = student.full_name
            student_code = student.student_reg_no
            school_obj = student.school
            send_purchase_sms = bool(
                school_obj.sms_on_purchase
                and order.amount >= (school_obj.sms_purchase_min_amount or Decimal("0.00"))
            )
            amount_str = str(order.amount)
            items_copy = order.items_note
            new_balance_str = str(student.wallet_balance)
            order_ref = str(order.id)[:8].upper()
            threshold_str = str(threshold)

            def _after_checkout_sms():
                if send_purchase_sms:
                    send_canteen_purchase_sms(
                        parent_phone=parent_phone,
                        student_name=student_name,
                        amount_spent=amount_str,
                        items_note=items_copy,
                        new_balance=new_balance_str,
                        order_ref=order_ref,
                        school=school_obj,
                        student=student,
                    )
                if send_low_bal:
                    send_low_balance_alert_sms(
                        parent_phone=parent_phone,
                        student_name=student_name,
                        code=student_code,
                        current_balance=new_balance_str,
                        threshold=threshold_str,
                        school=school_obj,
                        student=student,
                    )

            transaction.on_commit(_after_checkout_sms)

        return JsonResponse(
            {
                "status": "APPROVED",
                "order_id": str(order.id),
                "order_ref": str(order.id)[:8].upper(),
                "student_name": student.full_name,
                "student_reg_no": student.student_reg_no,
                "amount": str(order.amount),
                "items_note": order.items_note,
                "new_balance": str(student.wallet_balance),
                "low_balance_alert": send_low_bal,
            },
            status=200,
        )

    except Student.DoesNotExist:
        return JsonResponse({"error": "Student ID not found or inactive."}, status=404)
    except IntegrityError:
        return JsonResponse({"error": "Duplicate purchase submission."}, status=409)
    except Exception:
        logger.exception("Unexpected error during canteen_checkout for %s", reg_no)
        return JsonResponse(
            {"error": "Unable to complete checkout right now. Please try again."},
            status=500,
        )


@require_POST
def initiate_parent_topup(request):
    """
    Triggers a Flutterwave Split-Payment Mobile Money prompt on the parent's phone.
    Direct unsplit MTN/Airtel fallback routes are disabled so funds always route
    to a school's verified Flutterwave subaccount.
    """
    if settings.LIVE_PAYMENTS_ENABLED and _is_placeholder_flw_key(
        settings.FLW_SECRET_KEY
    ):
        return JsonResponse(
            {"error": "Online payments are temporarily unavailable."},
            status=503,
        )

    data = _parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request payload."}, status=400)

    reg_no = str(data.get("student_reg_no", "")).strip()
    raw_phone = str(data.get("payer_phone", "")).strip()

    if not reg_no or not raw_phone:
        return JsonResponse(
            {"error": "CanteenPay code and Mobile Money number are required."},
            status=400,
        )

    try:
        amount = Decimal(str(data.get("amount", "0")))
    except (InvalidOperation, ValueError, TypeError):
        return JsonResponse({"error": "Invalid top-up amount."}, status=400)

    if amount < Decimal("1000"):
        return JsonResponse(
            {"error": "Minimum pocket money top-up is UGX 1,000."}, status=400
        )
    if amount != amount.to_integral_value():
        return JsonResponse(
            {"error": "Enter a whole UGX top-up amount (no decimals)."}, status=400
        )

    try:
        student = Student.objects.select_related("school").get(
            student_reg_no__iexact=reg_no, is_active=True
        )

        subaccount_id = (student.school.subaccount_id or "").strip()
        if not subaccount_id:
            return JsonResponse(
                {"error": "This school is not yet accepting online pocket money."},
                status=400,
            )

        payer_phone, phone_error = _validate_ug_phone(raw_phone)
        if phone_error:
            return JsonResponse({"error": phone_error}, status=400)
        platform_fee = Decimal("500.00")
        processing_fee = compute_flw_processing_fee(amount)
        total_charged = int(amount) + int(platform_fee) + processing_fee
        momo_ref_id = uuid.uuid4()

        topup = WalletTopUp.objects.create(
            student=student,
            momo_reference_id=momo_ref_id,
            payer_phone=payer_phone,
            amount=amount,
            platform_fee=platform_fee,
            status="PENDING",
        )

        return_url = request.build_absolute_uri(f"/?ref={momo_ref_id}")
        flw_res = initiate_ug_mobile_money_split(
            tx_ref=str(momo_ref_id),
            payer_phone=payer_phone,
            student_amount=int(amount),
            platform_fee=int(platform_fee),
            school_subaccount_id=subaccount_id,
            student_name=student.full_name,
            redirect_url=return_url,
            processing_fee=processing_fee,
        )

        if flw_res.get("status") == "success":
            redirect_url = (
                flw_res.get("meta", {})
                .get("authorization", {})
                .get("redirect")
            )
            return JsonResponse(
                {
                    "status": "PROMPT_SENT",
                    "message": (
                        f"Click the authorization button below to complete your "
                        f"UGX {int(amount):,} top-up for {student.school.name} "
                        f"(Total charge: UGX {total_charged:,} incl. UGX {int(platform_fee):,} "
                        f"fee + UGX {processing_fee:,} MoMo processing)."
                    ),
                    "redirect_url": redirect_url,
                    "reference_id": str(momo_ref_id),
                    "student_name": student.full_name,
                    "school": student.school.name,
                    "processing_fee": processing_fee,
                    "platform_fee": int(platform_fee),
                    "total_charged": total_charged,
                },
                status=202,
            )

        topup.status = "FAILED"
        topup.save(update_fields=["status"])
        logger.error("Flutterwave rejected top-up %s (reg_no=%s): %s", momo_ref_id, reg_no, flw_res)

        # Try message at top level, then nested under data (Flutterwave sometimes nests it)
        gateway_msg = (
            str(flw_res.get("message") or "").strip()
            or str((flw_res.get("data") or {}).get("message") or "").strip()
        )
        if gateway_msg:
            user_err = f"Payment gateway: {gateway_msg}"
        else:
            raw_status = flw_res.get("status", "unknown")
            user_err = f"Payment gateway error ({raw_status})."
        return JsonResponse({"error": user_err}, status=502)

    except Student.DoesNotExist:
        return JsonResponse(
            {"error": "Student registration number not found."}, status=404
        )
    except Exception:
        logger.exception("Unexpected error in initiate_parent_topup for %s", reg_no)
        return JsonResponse(
            {"error": "Unable to start payment right now. Please try again."},
            status=500,
        )


def _topup_receipt_payload(topup: WalletTopUp, student: Student, message: str) -> dict:
    """Shared digital receipt payload returned for credited parent top-ups."""
    return {
        "status": "SUCCESSFUL",
        "message": message,
        "new_balance": str(student.wallet_balance),
        "reference_id": str(topup.momo_reference_id),
        "short_ref": str(topup.momo_reference_id)[:8].upper(),
        "student_name": student.full_name,
        "class_stream": student.class_stream,
        "student_reg_no": student.student_reg_no,
        "school": student.school.name,
        "amount": str(topup.amount),
        "platform_fee": str(topup.platform_fee),
        "total_paid": str(topup.amount + topup.platform_fee),
        "paid_at": timezone.localtime(topup.created_at).strftime("%d %b %Y, %H:%M"),
    }


@require_POST
def verify_parent_topup(request):
    """
    Called when the parent clicks 'Verify & Credit Wallet' (or during auto-poll)
    to verify the transaction server-side with Flutterwave and credit the wallet.
    """
    data = _parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request payload."}, status=400)

    reference_id = str(data.get("reference_id", "")).strip()
    if not reference_id:
        return JsonResponse({"error": "Transaction reference is required."}, status=400)

    try:
        outcome, topup, student = verify_and_credit_flw_topup(reference_id)

        if outcome == "ALREADY_PROCESSED":
            msg = f"Confirmed! UGX {int(topup.amount):,} credited to {student.full_name}."
            return JsonResponse(_topup_receipt_payload(topup, student, msg), status=200)

        if outcome == "CREDITED":
            msg = f"Payment Verified! UGX {int(topup.amount):,} added to {student.full_name}'s wallet."
            return JsonResponse(_topup_receipt_payload(topup, student, msg), status=200)

        if outcome in ("FAILED", "NOT_PENDING"):
            return JsonResponse(
                {
                    "status": "FAILED",
                    "error": "Payment was not completed on Mobile Money.",
                },
                status=400,
            )

        return JsonResponse(
            {
                "status": "PENDING",
                "message": "Payment is still awaiting PIN/OTP approval on Flutterwave.",
            },
            status=202,
        )

    except (WalletTopUp.DoesNotExist, ValidationError, ValueError):
        return JsonResponse({"error": "Transaction reference not found."}, status=404)
    except Exception:
        logger.exception("Unexpected error verifying top-up %s", reference_id)
        return JsonResponse(
            {"error": "Unable to verify payment right now. Please try again."},
            status=500,
        )


@login_required(login_url="/staff/login/")
@require_POST
def check_student_balance(request):
    """
    Allows an authenticated canteen attendant to check a student's balance
    and remaining daily limit after the student enters their 4-digit PIN.
    """
    data = _parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request payload."}, status=400)

    reg_no = str(data.get("student_reg_no", "")).strip()
    raw_pin = str(data.get("pin", "")).strip()
    if not reg_no:
        return JsonResponse({"error": "CanteenPay code is required."}, status=400)

    try:
        scoped_school = _user_scoped_school(request.user)
        with transaction.atomic():
            student = (
                Student.objects.select_for_update()
                .select_related("school")
                .get(student_reg_no__iexact=reg_no, is_active=True)
            )
            if scoped_school is not None and student.school_id != scoped_school.id:
                return JsonResponse(
                    {"error": "This student belongs to another school."},
                    status=403,
                )

            pin_error = _verify_pin_or_lockout(student, raw_pin)
            if pin_error is not None:
                return pin_error

            if student.parent_frozen:
                return JsonResponse(
                    {
                        "error": (
                            "Card frozen by parent. Unfreeze on the Parent Portal "
                            "or contact the school bursar."
                        )
                    },
                    status=403,
                )

            today = timezone.localdate()
            spent_today = _student_net_spent_today(student, today)
            remaining_daily = max(
                student.effective_daily_spend_limit() - spent_today, Decimal("0.00")
            )

        return JsonResponse(
            {
                "student_name": student.full_name,
                "school": student.school.name,
                "wallet_balance": str(student.wallet_balance),
                "remaining_daily_limit": str(remaining_daily),
                "eligible": student.wallet_balance > 0 and remaining_daily > 0,
            },
            status=200,
        )

    except Student.DoesNotExist:
        return JsonResponse({"error": "Student ID not found or inactive."}, status=404)
    except Exception:
        logger.exception("Unexpected error in check_student_balance for %s", reg_no)
        return JsonResponse(
            {"error": "Unable to check balance right now. Please try again."},
            status=500,
        )


@ensure_csrf_cookie
@never_cache
def parent_topup_page(request):
    return render(request, "wallet/parent_topup.html")


@ensure_csrf_cookie
@never_cache
@login_required(login_url="/staff/login/")
def canteen_pos_page(request):
    today = timezone.localdate()
    scoped_school = _user_scoped_school(request.user)
    shift_qs = CanteenOrder.objects.filter(
        attendant=request.user, created_at__date=today
    )
    if scoped_school is not None:
        shift_qs = shift_qs.filter(student__school=scoped_school)
    shift_agg = shift_qs.aggregate(total=Sum("amount"), count=Count("id"))
    recent_orders = [
        {
            "order_ref": str(order.id)[:8].upper(),
            "student_name": order.student.full_name,
            "student_reg_no": order.student.student_reg_no,
            "amount": int(order.amount),
            "items_note": order.items_note,
            "time": timezone.localtime(order.created_at).strftime("%H:%M"),
        }
        for order in shift_qs.select_related("student").order_by("-created_at")[:5]
    ]
    # School-configured menu items; fall back to empty so template shows defaults
    menu_items = (
        list(
            CanteenMenuItem.objects.filter(
                school=scoped_school, is_active=True
            ).values("name", "default_price")
        )
        if scoped_school is not None
        else []
    )
    formatted_menu_items = [
        {
            "name": m["name"],
            "price": int(m["default_price"]) if m["default_price"] else None,
        }
        for m in menu_items
    ]
    return render(
        request,
        "wallet/canteen_pos.html",
        {
            "scoped_school": scoped_school,
            "shift_total": int(shift_agg["total"] or 0),
            "shift_count": shift_agg["count"] or 0,
            "recent_orders_json": json.dumps(recent_orders),
            "menu_items": formatted_menu_items,
            "has_custom_menu": bool(formatted_menu_items),
        },
    )


@require_GET
@never_cache
def pos_manifest(request):
    """Web App Manifest so Android Chrome / Play Store TWA installs /pos/ as a standalone PWA."""
    manifest = {
        "name": "CanteenPay POS",
        "short_name": "CanteenPay",
        "description": "CanteenPay Uganda QR Scanner POS for School Canteens",
        "id": "/pos/",
        "start_url": "/pos/",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#111827",
        "theme_color": "#0f172a",
        "categories": ["finance", "business", "education"],
        "prefer_related_applications": False,
        "icons": [
            {
                "src": static("wallet/icons/icon-192.png"),
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": static("wallet/icons/icon-512.png"),
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": static("wallet/icons/icon-512-maskable.png"),
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
    }
    return JsonResponse(manifest, content_type="application/manifest+json")


@require_GET
@never_cache
def assetlinks_json(request):
    """Digital Asset Links verification endpoint for Android Play Store TWA packaging."""
    raw = (getattr(settings, "ASSETLINKS_JSON", "") or "").strip()
    if raw:
        try:
            payload = json.loads(raw)
            return JsonResponse(payload, safe=False)
        except json.JSONDecodeError:
            pass
    return JsonResponse([], safe=False)


@require_GET
@never_cache
def pos_service_worker(request):
    """
    Minimal Service Worker for PWA installability.
    Caches only immutable static POS assets (QR scanner JS + app icons) so
    HTML/CSRF tokens, authentication redirects, and /api/ calls always hit the server.
    """
    precache_urls = json.dumps(
        [
            static("wallet/js/html5-qrcode.min.js"),
            static("wallet/icons/icon-192.png"),
            static("wallet/icons/icon-512.png"),
        ]
    )
    sw_js = f"""const CACHE_NAME = "canteenpay-pos-static-v1";
const PRECACHE_URLS = {precache_urls};

self.addEventListener("install", (event) => {{
    event.waitUntil(
        caches.open(CACHE_NAME).then((cache) => cache.addAll(PRECACHE_URLS))
    );
    self.skipWaiting();
}});

self.addEventListener("activate", (event) => {{
    event.waitUntil(
        caches.keys().then((keys) =>
            Promise.all(
                keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))
            )
        )
    );
    self.clients.claim();
}});

self.addEventListener("fetch", (event) => {{
    if (event.request.method !== "GET") return;
    const url = new URL(event.request.url);
    if (url.origin !== self.location.origin) return;
    if (!url.pathname.startsWith("/static/wallet/")) return;

    event.respondWith(
        caches.match(event.request).then(
            (cached) =>
                cached ||
                fetch(event.request).then((res) => {{
                    if (res && res.ok) {{
                        const copy = res.clone();
                        caches.open(CACHE_NAME).then((cache) => cache.put(event.request, copy));
                    }}
                    return res;
                }})
        )
    );
}});
"""
    return HttpResponse(sw_js, content_type="application/javascript")


@login_required(login_url="/staff/login/")
@require_GET
def pos_student_search(request):
    """
    Logged-in till lookup by wallet code or student name.
    Respects school scoping when the staff account is bound to a school.
    """
    query = (request.GET.get("q") or "").strip()
    if len(query) < 2:
        return JsonResponse({"results": []})

    students = Student.objects.filter(is_active=True)
    scoped_school = _user_scoped_school(request.user)
    if scoped_school is not None:
        students = students.filter(school=scoped_school)
    students = (
        students.filter(Q(student_reg_no__icontains=query) | Q(full_name__icontains=query))
        .select_related("school")
        .order_by("full_name")[:15]
    )
    return JsonResponse(
        {
            "results": [
                {
                    "student_reg_no": student.student_reg_no,
                    "full_name": student.full_name,
                    "class_stream": student.class_stream,
                    "school__name": student.school.name,
                }
                for student in students
            ]
        }
    )


def wallet_card_pages(students, page_size=8):
    """A4 sheets of 8 laminated wallet cards. QR payload is the wallet code only."""
    cards = []
    for student in students:
        qr = qrcode.QRCode(box_size=8, border=1)
        qr.add_data(student.student_reg_no)
        qr.make(fit=True)
        image = qr.make_image(fill_color="black", back_color="white")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        cards.append(
            {
                "school_name": student.school.name,
                "full_name": student.full_name,
                "class_stream": student.class_stream,
                "student_reg_no": student.student_reg_no,
                "qr_base64": base64.b64encode(buffer.getvalue()).decode("utf-8"),
            }
        )
    return [cards[index : index + page_size] for index in range(0, len(cards), page_size)]


def _handle_manage_students_post(request, scoped_school):
    """Handles create_student, reset_pin, and update_student from /report/cards/."""
    action = (request.POST.get("action") or "").strip()

    if action == "create_student":
        target_school = scoped_school or School.objects.filter(
            pk=(request.POST.get("target_school") or "").strip()
        ).first()
        full_name = (request.POST.get("full_name") or "").strip()[:120]
        class_stream = (request.POST.get("class_stream") or "").strip()[:40]
        raw_phone = (request.POST.get("parent_phone") or "").strip()
        raw_pin = (request.POST.get("pin") or "").strip()
        limit_val, limit_err = _parse_optional_ugx(request.POST.get("daily_spend_limit") or "")

        if target_school is None:
            messages.error(request, "Please select a valid school.")
            return redirect("/report/cards/")
        if not full_name or not class_stream:
            messages.error(request, "Student full name and class/stream are required.")
            return redirect("/report/cards/")

        normalized_phone = ""
        if raw_phone:
            normalized_phone, phone_err = _validate_ug_phone(raw_phone)
            if phone_err:
                messages.error(request, phone_err)
                return redirect("/report/cards/")

        if raw_pin:
            pin = format_4digit_pin(raw_pin)
            if not (pin.isdigit() and len(pin) == 4):
                messages.error(request, "PIN must be exactly 4 digits (or leave blank to auto-generate).")
                return redirect("/report/cards/")
        else:
            pin = mint_pin()

        if limit_err:
            messages.error(request, f"Daily spend limit: {limit_err}")
            return redirect("/report/cards/")

        student = Student(
            school=target_school,
            full_name=full_name,
            class_stream=class_stream,
            parent_phone=normalized_phone,
            daily_spend_limit=limit_val,
        )
        student.set_pin(pin)
        student.save()
        if is_valid_phone(normalized_phone):
            send_welcome_pin_sms(
                parent_phone=normalized_phone,
                student_name=student.full_name,
                class_stream=student.class_stream,
                code=student.student_reg_no,
                pin=pin,
                school=target_school,
                student=student,
            )
        _log_audit(
            request,
            "STUDENT_CREATED",
            school=target_school,
            target_ref=student.student_reg_no,
            details=f"Created student {student.full_name} ({student.class_stream}).",
        )
        return render(
            request,
            "wallet/pin_slip.html",
            {
                "title": "Student Wallet & PIN Slip",
                "slips": [build_pin_slip(student, pin)],
                "errors": [],
                "created_count": 1,
                "updated_count": 0,
                "single": True,
                "back_url": "/report/cards/",
                "back_label": "Back to Manage Students",
            },
        )

    student_pk = (request.POST.get("student_pk") or "").strip()
    student = Student.objects.select_related("school").filter(pk=student_pk).first()
    if student is None:
        messages.error(request, "Student record was not found.")
        return redirect("/report/cards/")
    if scoped_school is not None and student.school_id != scoped_school.id:
        messages.error(request, "You cannot modify students from another school.")
        return redirect("/report/cards/")

    if action == "reset_pin":
        new_pin = mint_pin()
        student.set_pin(new_pin)
        student.failed_pin_attempts = 0
        student.pin_locked_until = None
        student.save(update_fields=["pin_hash", "failed_pin_attempts", "pin_locked_until"])
        if is_valid_phone(student.parent_phone):
            send_welcome_pin_sms(
                parent_phone=student.parent_phone,
                student_name=student.full_name,
                class_stream=student.class_stream,
                code=student.student_reg_no,
                pin=new_pin,
                school=student.school,
                student=student,
            )
        _log_audit(
            request,
            "STUDENT_PIN_RESET",
            school=student.school,
            target_ref=student.student_reg_no,
            details=f"Reset PIN for {student.full_name}.",
        )
        return render(
            request,
            "wallet/pin_slip.html",
            {
                "title": "Reset Student PIN Slip",
                "slips": [build_pin_slip(student, new_pin)],
                "errors": [],
                "created_count": 0,
                "updated_count": 1,
                "single": True,
                "back_url": "/report/cards/",
                "back_label": "Back to Manage Students",
            },
        )

    if action == "update_student":
        full_name = (request.POST.get("full_name") or "").strip()[:120]
        class_stream = (request.POST.get("class_stream") or "").strip()[:40]
        raw_phone = (request.POST.get("parent_phone") or "").strip()
        limit_val, limit_err = _parse_optional_ugx(request.POST.get("daily_spend_limit") or "")
        if not full_name or not class_stream:
            messages.error(request, "Student name and class/stream cannot be empty.")
            return redirect("/report/cards/")
        normalized_phone = ""
        if raw_phone:
            normalized_phone, phone_err = _validate_ug_phone(raw_phone)
            if phone_err:
                messages.error(request, phone_err)
                return redirect("/report/cards/")
        if limit_err:
            messages.error(request, f"Daily spend limit: {limit_err}")
            return redirect("/report/cards/")

        prev_frozen = student.parent_frozen
        student.full_name = full_name
        student.class_stream = class_stream
        student.parent_phone = normalized_phone
        student.daily_spend_limit = limit_val
        student.is_active = (request.POST.get("is_active") or "").strip().lower() in {"on", "true", "1"}
        student.parent_frozen = (request.POST.get("parent_frozen") or "").strip().lower() in {"on", "true", "1"}
        if (request.POST.get("unlock_pin") or "").strip().lower() in {"on", "true", "1"}:
            student.failed_pin_attempts = 0
            student.pin_locked_until = None
        student.save()
        if prev_frozen != student.parent_frozen and is_valid_phone(student.parent_phone):
            state_txt = "FROZEN by school bursar" if student.parent_frozen else "UNFROZEN by school bursar"
            send_wallet_control_sms(
                student.parent_phone,
                student.full_name,
                student.student_reg_no,
                state_txt,
                school=student.school,
                student=student,
            )
        _log_audit(
            request,
            "STUDENT_UPDATED",
            school=student.school,
            target_ref=student.student_reg_no,
            details=f"Updated {student.full_name} ({student.class_stream}), active={student.is_active}.",
        )
        messages.success(request, f"Updated student {student.full_name} ({student.student_reg_no}).")
        return redirect("/report/cards/")

    messages.error(request, "Unknown student management action.")
    return redirect("/report/cards/")


@staff_member_required(login_url="/staff/login/")
def wallet_cards_page(request):
    if not _can_manage_school_students(request.user):
        return HttpResponse("Forbidden: bursar or headteacher role required.", status=403)
    scoped_school = _user_scoped_school(request.user)
    if request.method == "POST":
        return _handle_manage_students_post(request, scoped_school)

    base_qs = Student.objects.select_related("school").order_by(
        "school__name", "class_stream", "full_name"
    )
    if scoped_school is not None:
        base_qs = base_qs.filter(school=scoped_school)
    else:
        school_filter = (request.GET.get("school") or "").strip()
        if school_filter:
            base_qs = base_qs.filter(school_id=school_filter)

    query = (request.GET.get("q") or "").strip()
    stream_filter = (request.GET.get("stream") or "").strip()
    status_filter = (request.GET.get("status") or "active").strip().lower()
    single_student_pk = (request.GET.get("student") or "").strip()

    directory_qs = base_qs
    if status_filter == "active":
        directory_qs = directory_qs.filter(is_active=True)
    elif status_filter == "inactive":
        directory_qs = directory_qs.filter(is_active=False)
    elif status_filter == "frozen":
        directory_qs = directory_qs.filter(parent_frozen=True)

    if stream_filter:
        directory_qs = directory_qs.filter(class_stream__iexact=stream_filter)
    if query:
        directory_qs = directory_qs.filter(
            Q(full_name__icontains=query)
            | Q(student_reg_no__icontains=query)
            | Q(class_stream__icontains=query)
            | Q(parent_phone__icontains=query)
        )

    if (request.GET.get("export") or "").strip().lower() == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "CanteenPay Code",
            "Full Name",
            "Class / Stream",
            "School",
            "Parent Phone",
            "Daily Spend Limit (UGX)",
            "Status",
            "Card Freeze",
        ])
        for stu in directory_qs:
            writer.writerow([
                stu.student_reg_no,
                stu.full_name,
                stu.class_stream,
                stu.school.name,
                stu.parent_phone,
                int(stu.effective_daily_spend_limit()),
                "Active" if stu.is_active else "Inactive",
                "Frozen" if stu.parent_frozen else "Active",
            ])
        prefix_slug = scoped_school.code_prefix.lower() if scoped_school is not None else "all"
        res = HttpResponse(buf.getvalue(), content_type="text/csv; charset=utf-8")
        res["Content-Disposition"] = f'attachment; filename="canteenpay-students-{prefix_slug}.csv"'
        return res

    printable_qs = directory_qs.filter(is_active=True)
    if single_student_pk:
        printable_qs = base_qs.filter(pk=single_student_pk, is_active=True)

    streams = (
        base_qs.exclude(class_stream="")
        .values_list("class_stream", flat=True)
        .distinct()
        .order_by("class_stream")
    )
    schools = (
        School.objects.filter(pk=scoped_school.pk)
        if scoped_school is not None
        else School.objects.order_by("name")
    )
    directory_students = list(directory_qs[:150])
    now = timezone.now()
    for stu in directory_students:
        stu.is_pin_locked = bool(stu.pin_locked_until and stu.pin_locked_until > now)

    return render(
        request,
        "wallet/wallet_cards.html",
        {
            "pages": wallet_card_pages(printable_qs),
            "scoped_school": scoped_school,
            "schools": schools,
            "directory_students": directory_students,
            "streams": streams,
            "query": query,
            "stream_filter": stream_filter,
            "status_filter": status_filter,
            "single_student_pk": single_student_pk,
            "can_manage": _can_manage_school_students(request.user),
        },
    )


@never_cache
def policies_page(request):
    return render(request, "wallet/policies.html")


def _is_ip_rate_limited(request, prefix: str) -> bool:
    """Shared IP rate-limiter using Django cache across public lookup endpoints."""
    ip = _client_ip(request)
    cache_key = f"{prefix}:{ip}"
    if cache.add(cache_key, 1, timeout=LOOKUP_RATE_WINDOW_SECONDS):
        attempts = 1
    else:
        try:
            attempts = cache.incr(cache_key)
        except ValueError:
            cache.set(cache_key, 1, timeout=LOOKUP_RATE_WINDOW_SECONDS)
            attempts = 1
    return attempts > LOOKUP_RATE_LIMIT


@ensure_csrf_cookie
@never_cache
def parent_balance_page(request):
    return render(request, "wallet/parent_balance.html")


@require_POST
def parent_balance_lookup(request):
    """
    Allows parents (rate-limited, with 5-attempt PIN lockout) to check their child's
    wallet balance, daily spend allowance, and last 5 wallet activities using Code + 4-digit PIN.
    """
    if _is_ip_rate_limited(request, "parent_bal_rl"):
        return JsonResponse(
            {"error": "Too many balance attempts. Please wait a minute."},
            status=429,
        )

    data = _parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request payload."}, status=400)

    reg_no = str(data.get("student_reg_no", "")).strip()
    raw_pin = str(data.get("pin", "")).strip()
    if not reg_no or not raw_pin:
        return JsonResponse(
            {"error": "CanteenPay code and 4-digit PIN are required."},
            status=400,
        )

    try:
        with transaction.atomic():
            student = (
                Student.objects.select_for_update()
                .select_related("school")
                .get(student_reg_no__iexact=reg_no, is_active=True)
            )
            pin_error = _verify_pin_or_lockout(student, raw_pin)
            if pin_error is not None:
                return pin_error

            today = timezone.localdate()
            spent_today = _student_net_spent_today(student, today)
            daily_limit = student.effective_daily_spend_limit()
            remaining_daily = max(daily_limit - spent_today, Decimal("0.00"))

        activity = []
        for order in CanteenOrder.objects.filter(student=student).order_by("-created_at")[:50]:
            activity.append(
                (
                    order.created_at,
                    {
                        "kind": "PURCHASE",
                        "title": order.items_note or "Canteen Purchase",
                        "amount": f"-{int(order.amount):,}",
                        "time": timezone.localtime(order.created_at).strftime("%d %b %H:%M"),
                        "ref": str(order.id)[:8].upper(),
                    },
                )
            )
        for refund in CanteenRefund.objects.filter(order__student=student).order_by("-created_at")[:50]:
            activity.append(
                (
                    refund.created_at,
                    {
                        "kind": "REFUND",
                        "title": f"Refund: {refund.reason}" if refund.reason else "Order Refund",
                        "amount": f"+{int(refund.amount):,}",
                        "time": timezone.localtime(refund.created_at).strftime("%d %b %H:%M"),
                        "ref": str(refund.order_id)[:8].upper(),
                    },
                )
            )
        for topup in WalletTopUp.objects.filter(student=student, status="SUCCESSFUL").order_by("-created_at")[:50]:
            activity.append(
                (
                    topup.created_at,
                    {
                        "kind": "TOPUP",
                        "title": "Mobile Money Top-Up",
                        "amount": f"+{int(topup.amount):,}",
                        "time": timezone.localtime(topup.created_at).strftime("%d %b %H:%M"),
                        "ref": str(topup.momo_reference_id)[:8].upper(),
                    },
                )
            )
        for cash in BursarCashTopUp.objects.filter(student=student).order_by("-created_at")[:50]:
            activity.append(
                (
                    cash.created_at,
                    {
                        "kind": "CASH",
                        "title": cash.receipt_note or "Bursar Cash Deposit",
                        "amount": f"+{int(cash.amount):,}",
                        "time": timezone.localtime(cash.created_at).strftime("%d %b %H:%M"),
                        "ref": f"CASH-{str(cash.id)[:6].upper()}",
                    },
                )
            )
        activity.sort(key=lambda pair: pair[0], reverse=True)

        return JsonResponse(
            {
                "student_name": student.full_name,
                "class_stream": student.class_stream,
                "student_reg_no": student.student_reg_no,
                "school": student.school.name,
                "wallet_balance": str(student.wallet_balance),
                "daily_limit": str(daily_limit),
                "daily_spend_limit_custom": (
                    int(student.daily_spend_limit) if student.daily_spend_limit is not None else None
                ),
                "school_daily_limit": int(student.school.daily_spend_limit),
                "low_balance_threshold": int(student.effective_low_balance_threshold()),
                "low_balance_threshold_custom": (
                    int(student.low_balance_threshold)
                    if student.low_balance_threshold is not None
                    else None
                ),
                "school_low_balance_threshold": int(student.school.low_balance_threshold),
                "parent_frozen": student.parent_frozen,
                "spent_today": str(spent_today),
                "remaining_daily_limit": str(remaining_daily),
                "recent_activity": [item for _, item in activity[:10]],
                "full_activity": [item for _, item in activity[:50]],
            },
            status=200,
        )
    except Student.DoesNotExist:
        return JsonResponse({"error": "Student ID not found or inactive."}, status=404)
    except Exception:
        logger.exception("Unexpected error in parent_balance_lookup for %s", reg_no)
        return JsonResponse(
            {"error": "Unable to check balance right now. Please try again."},
            status=500,
        )


def _parse_optional_ugx_setting(raw_val, min_val: int, max_val: int, label: str):
    """Returns (Decimal_or_None, error_message_or_None)."""
    if raw_val is None or str(raw_val).strip() == "":
        return None, None
    try:
        dec = Decimal(str(raw_val).replace(",", "").strip())
    except (InvalidOperation, ValueError, TypeError):
        return None, f"Invalid {label}."
    if dec != dec.to_integral_value() or dec < min_val or dec > max_val:
        return None, f"{label} must be a whole UGX amount between {min_val:,} and {max_val:,}."
    return dec, None


@require_POST
def parent_wallet_settings(request):
    """
    Allows PIN-authenticated parents to configure daily spending cap, low-balance
    SMS threshold, freeze/unfreeze card, or change their child's 4-digit PIN.
    """
    if _is_ip_rate_limited(request, "parent_set_rl"):
        return JsonResponse(
            {"error": "Too many attempts. Please wait a minute."},
            status=429,
        )

    data = _parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request payload."}, status=400)

    reg_no = str(data.get("student_reg_no", "")).strip()
    raw_pin = str(data.get("pin", "")).strip()
    if not reg_no or not raw_pin:
        return JsonResponse(
            {"error": "CanteenPay code and current 4-digit PIN are required."},
            status=400,
        )

    daily_limit_val, daily_err = (None, None)
    if "daily_spend_limit" in data:
        daily_limit_val, daily_err = _parse_optional_ugx_setting(
            data.get("daily_spend_limit"), 500, 500000, "daily spending limit"
        )
        if daily_err:
            return JsonResponse({"error": daily_err}, status=400)

    low_bal_val, low_bal_err = (None, None)
    if "low_balance_threshold" in data:
        low_bal_val, low_bal_err = _parse_optional_ugx_setting(
            data.get("low_balance_threshold"), 0, 200000, "low-balance alert threshold"
        )
        if low_bal_err:
            return JsonResponse({"error": low_bal_err}, status=400)

    new_pin = str(data.get("new_pin") or "").strip()
    if new_pin and (not new_pin.isdigit() or len(new_pin) != 4):
        return JsonResponse(
            {"error": "New PIN must be exactly 4 digits (e.g. 4820)."},
            status=400,
        )

    try:
        with transaction.atomic():
            student = (
                Student.objects.select_for_update()
                .select_related("school")
                .get(student_reg_no__iexact=reg_no, is_active=True)
            )
            pin_error = _verify_pin_or_lockout(student, raw_pin)
            if pin_error is not None:
                return pin_error

            update_fields = []
            changes_summary = []
            if "daily_spend_limit" in data:
                student.daily_spend_limit = daily_limit_val
                update_fields.append("daily_spend_limit")
                changes_summary.append(
                    f"Daily limit: UGX {int(daily_limit_val):,}" if daily_limit_val is not None else "Daily limit: School default"
                )
            if "low_balance_threshold" in data:
                student.low_balance_threshold = low_bal_val
                update_fields.append("low_balance_threshold")
                if student.maybe_reset_low_balance_flag():
                    update_fields.append("low_balance_alert_sent")
            if "parent_frozen" in data:
                new_frozen = bool(data.get("parent_frozen"))
                if new_frozen != student.parent_frozen:
                    changes_summary.append("Wallet FROZEN" if new_frozen else "Wallet UNFROZEN")
                student.parent_frozen = new_frozen
                update_fields.append("parent_frozen")
            if new_pin:
                student.set_pin(new_pin)
                update_fields.append("pin_hash")
                changes_summary.append("PIN changed")

            if update_fields:
                student.save(update_fields=update_fields)
                _log_audit(
                    request,
                    "PARENT_SETTINGS_UPDATE",
                    school=student.school,
                    target_ref=student.student_reg_no,
                    details=f"Updated fields: {', '.join(update_fields)}",
                )
                if changes_summary:
                    summary_txt = ", ".join(changes_summary)
                    p_phone = student.parent_phone
                    s_name = student.full_name
                    s_code = student.student_reg_no
                    s_school = student.school

                    def _after_parent_ctrl():
                        notify_school(
                            s_school,
                            category="WALLET_CONTROL",
                            title=f"Parent Wallet Control: {s_name} ({s_code})",
                            body=f"Parent updated wallet via portal: {summary_txt}.",
                            link_url=f"/report/cards/?q={s_code}",
                            target_role="ALL_SCHOOL",
                        )
                        if is_valid_phone(p_phone):
                            send_wallet_control_sms(
                                p_phone,
                                s_name,
                                s_code,
                                summary_txt,
                                school=s_school,
                                student=student,
                            )

                    transaction.on_commit(_after_parent_ctrl)

            today = timezone.localdate()
            spent_today = _student_net_spent_today(student, today)
            effective_limit = student.effective_daily_spend_limit()
            remaining_daily = max(effective_limit - spent_today, Decimal("0.00"))

        return JsonResponse(
            {
                "status": "UPDATED",
                "message": "Wallet settings saved.",
                "daily_limit": str(effective_limit),
                "remaining_daily_limit": str(remaining_daily),
                "low_balance_threshold": int(student.effective_low_balance_threshold()),
                "parent_frozen": student.parent_frozen,
                "pin_changed": bool(new_pin),
            },
            status=200,
        )
    except Student.DoesNotExist:
        return JsonResponse({"error": "Student ID not found or inactive."}, status=404)
    except Exception:
        logger.exception("Unexpected error in parent_wallet_settings for %s", reg_no)
        return JsonResponse(
            {"error": "Unable to save settings right now. Please try again."},
            status=500,
        )


UGANDA_DISTRICTS = [
    "Kampala", "Wakiso", "Mukono", "Yumbe", "Arua", "Gulu", "Lira", "Mbale",
    "Jinja", "Mbarara", "Masaka", "Entebbe", "Fort Portal", "Hoima", "Soroti",
    "Tororo", "Kabale", "Kasese", "Iganga", "Koboko", "Moyo", "Adjumani", "Other",
]

STUDENT_COUNT_BANDS = [
    ("150", "Under 200 students"),
    ("350", "200 – 500 students"),
    ("750", "500 – 1,000 students"),
    ("1500", "1,000+ students"),
]


SCHOOL_OTP_TTL_SECONDS = 600
SCHOOL_OTP_MAX_ATTEMPTS = 3
SCHOOL_OTP_COOLDOWN_SECONDS = 45
_MOE_REG_RE = re.compile(r"^[A-Za-z0-9/\-.\s]{3,60}$")
_UG_NIN_RE = re.compile(r"^[A-Z0-9]{10,20}$")


def _school_otp_cache_keys(normalized_phone: str) -> tuple[str, str]:
    return f"school_otp:{normalized_phone}", f"school_otp_cd:{normalized_phone}"


def _verify_school_otp_code(normalized_phone: str, otp_code: str, *, consume: bool) -> str | None:
    """
    Checks a 6-digit SMS OTP against cache for `normalized_phone`.
    Returns None when valid, or an error string on failure/lockout.
    When `consume=True`, deletes the OTP & cooldown cache keys on success.
    """
    otp_key, cooldown_key = _school_otp_cache_keys(normalized_phone)
    otp_record = cache.get(otp_key)
    if not otp_record:
        return "Step 4: Please request a 6-digit SMS verification code and enter it below."
    if otp_record.get("attempts", 0) >= SCHOOL_OTP_MAX_ATTEMPTS:
        cache.delete(otp_key)
        return "Step 4: Too many incorrect OTP attempts. Please request a new SMS code."
    if not (otp_code.isdigit() and len(otp_code) == 6 and check_password(otp_code, otp_record["otp_hash"])):
        attempts = otp_record.get("attempts", 0) + 1
        if attempts >= SCHOOL_OTP_MAX_ATTEMPTS:
            cache.delete(otp_key)
            return "Step 4: Too many incorrect OTP attempts. Please request a new SMS code."
        otp_record["attempts"] = attempts
        cache.set(otp_key, otp_record, timeout=SCHOOL_OTP_TTL_SECONDS)
        return (
            f"Step 4: Incorrect 6-digit SMS verification code "
            f"({SCHOOL_OTP_MAX_ATTEMPTS - attempts} attempt(s) remaining)."
        )
    if consume:
        cache.delete(otp_key)
        cache.delete(cooldown_key)
    else:
        otp_record["verified"] = True
        cache.set(otp_key, otp_record, timeout=SCHOOL_OTP_TTL_SECONDS)
    return None


@require_POST
def verify_school_registration_otp(request):
    """Auto-verifies the 6-digit school onboarding OTP as soon as all 6 digits are entered."""
    data = _parse_json_body(request) or {}
    raw_phone = str(data.get("contact_phone", "") or request.POST.get("contact_phone", "")).strip()
    otp_code = str(data.get("otp_code", "") or request.POST.get("otp_code", "")).strip()
    normalized_phone, phone_err = _validate_ug_phone(raw_phone)
    if phone_err:
        return JsonResponse({"ok": False, "error": phone_err}, status=400)
    if not (otp_code.isdigit() and len(otp_code) == 6):
        return JsonResponse({"ok": False, "error": "Enter all 6 digits of your SMS code."}, status=400)

    otp_err = _verify_school_otp_code(normalized_phone, otp_code, consume=False)
    if otp_err:
        return JsonResponse({"ok": False, "error": otp_err}, status=400)
    return JsonResponse({"ok": True, "message": "Phone number verified ✓"}, status=200)


@require_POST
def send_school_registration_otp(request):
    """Sends a 6-digit SMS verification OTP to the school contact phone for KYC Stage 1."""
    if _is_ip_rate_limited(request, "school_otp_ip"):
        return JsonResponse(
            {"error": "Too many OTP requests. Please wait a minute and try again."},
            status=429,
        )

    data = _parse_json_body(request)
    raw_phone = (
        str(data.get("contact_phone", ""))
        if data is not None
        else str(request.POST.get("contact_phone", ""))
    ).strip()
    if not raw_phone:
        return JsonResponse({"error": "Enter your Uganda phone number first."}, status=400)

    normalized_phone, phone_err = _validate_ug_phone(raw_phone)
    if phone_err:
        return JsonResponse({"error": phone_err}, status=400)

    otp_key, cooldown_key = _school_otp_cache_keys(normalized_phone)
    if not cache.add(cooldown_key, 1, timeout=SCHOOL_OTP_COOLDOWN_SECONDS):
        return JsonResponse(
            {"error": "Verification code already sent. Wait 45 seconds before resending."},
            status=429,
        )

    otp_code = f"{secrets.randbelow(900000) + 100000}"
    cache.set(
        otp_key,
        {"otp_hash": make_password(otp_code), "attempts": 0},
        timeout=SCHOOL_OTP_TTL_SECONDS,
    )
    delivery = send_school_otp_sms(normalized_phone, otp_code)
    network = detect_ug_network(normalized_phone)

    if is_live_sms_configured():
        if not delivery:
            cache.delete(otp_key)
            cache.delete(cooldown_key)
            return JsonResponse(
                {"error": "SMS gateway could not deliver the verification code. Please check your phone number and try again."},
                status=502,
            )
        return JsonResponse(
            {
                "status": "OTP_SENT",
                "mode": "LIVE",
                "network": network,
                "message": f"6-digit verification code sent via SMS ({network}) to {raw_phone}. Valid for 10 minutes.",
            },
            status=200,
        )

    if is_at_configured():
        if getattr(settings, "LIVE_PAYMENTS_ENABLED", False):
            cache.delete(otp_key)
            cache.delete(cooldown_key)
            return JsonResponse(
                {"error": "Live SMS username (non-sandbox AT_USERNAME) is required when live payments are enabled."},
                status=503,
            )
        if not delivery:
            cache.delete(otp_key)
            cache.delete(cooldown_key)
            last_fail = (
                SmsDeliveryLog.objects.filter(
                    event_type="SCHOOL_OTP", status="FAILED"
                )
                .values_list("provider_response", flat=True)
                .first()
                or ""
            )
            detail_hint = ""
            low_fail = last_fail.lower()
            if "proxy" in low_fail or "tunnel connection failed" in low_fail or "403" in low_fail:
                detail_hint = " Outbound connection to api.sandbox.africastalking.com was blocked by the hosting proxy."
            elif "401" in low_fail or "authentication" in low_fail or "invalid" in low_fail:
                detail_hint = f" Gateway response: {last_fail[:160]}"
            elif last_fail:
                detail_hint = f" Details: {last_fail[:160]}"
            return JsonResponse(
                {
                    "error": (
                        "Africa's Talking Sandbox could not send the verification SMS."
                        f"{detail_hint or ' Verify AT_API_KEY and AT Sandbox Simulator.'}"
                    )
                },
                status=502,
            )
        return JsonResponse(
            {
                "status": "OTP_SENT",
                "mode": "AT_SANDBOX",
                "network": network,
                "message": f"6-digit verification code dispatched via Africa's Talking Sandbox ({network}) to {raw_phone}. Check your Africa's Talking Simulator.",
            },
            status=200,
        )

    if getattr(settings, "LIVE_PAYMENTS_ENABLED", False):
        cache.delete(otp_key)
        cache.delete(cooldown_key)
        return JsonResponse(
            {"error": "Live SMS gateway (AT_USERNAME / AT_API_KEY) is not configured yet. Contact CanteenPay support."},
            status=503,
        )

    return JsonResponse(
        {
            "status": "OTP_SENT",
            "mode": "SANDBOX",
            "network": network,
            "sandbox_otp": otp_code,
            "message": f"Local Dev Mode (AT_API_KEY not set): enter verification code {otp_code} below.",
        },
        status=200,
    )


@require_POST
def verify_school_nin_api(request):
    """Validates Uganda NIN format and queries NIRA gateway when configured."""
    if _is_ip_rate_limited(request, "school_nin_ip"):
        return JsonResponse(
            {"error": "Too many NIN verification checks. Please wait a minute."},
            status=429,
        )
    data = _parse_json_body(request)
    raw_nin = (
        str(data.get("contact_nid", ""))
        if data is not None
        else str(request.POST.get("contact_nid", ""))
    ).strip()
    full_name = (
        str(data.get("contact_name", ""))
        if data is not None
        else str(request.POST.get("contact_name", ""))
    ).strip()
    result = verify_uganda_nin(raw_nin, full_name)
    return JsonResponse(result, status=200 if result["ok"] else 400)


@ensure_csrf_cookie
@never_cache
def school_register_page(request):
    """Public multi-step school onboarding form with KYC Stage 1, NIRA NIN check, PDPA consent & SMS OTP."""
    submitted_ref = None
    form_error = None
    form_data = {}
    initial_step = 1
    valid_school_types = {choice[0] for choice in SchoolOnboardingRequest.SCHOOL_TYPE_CHOICES}

    if request.method == "POST":
        raw_nid = (request.POST.get("contact_nid") or "").strip()
        cleaned_nid = normalize_nin(raw_nid)[:30]
        consent_raw = (request.POST.get("consent_accepted") or "").strip().lower()
        consent_accepted = consent_raw in {"on", "true", "1", "yes"}
        form_data = {
            "school_name": (request.POST.get("school_name") or "").strip()[:150],
            "school_type": (request.POST.get("school_type") or "PRIVATE").strip().upper(),
            "moe_reg_no": (request.POST.get("moe_reg_no") or "").strip().upper()[:60],
            "district": (request.POST.get("district") or "").strip()[:80],
            "approx_students": (request.POST.get("approx_students") or "350").strip(),
            "contact_name": (request.POST.get("contact_name") or "").strip()[:120],
            "contact_role": (request.POST.get("contact_role") or "School Bursar").strip()[:60],
            "contact_nid": cleaned_nid,
            "contact_phone": (request.POST.get("contact_phone") or "").strip(),
            "contact_email": (request.POST.get("contact_email") or "").strip(),
            "otp_code": (request.POST.get("otp_code") or "").strip(),
            "consent_accepted": consent_accepted,
            "notes": (request.POST.get("notes") or "").strip()[:1000],
        }
        normalized_phone, phone_err = _validate_ug_phone(form_data["contact_phone"])
        normalized_email, email_err = _validate_professional_email(
            form_data["contact_email"], required=False
        )
        form_data["contact_email"] = normalized_email
        if not form_data["school_name"] or not form_data["district"]:
            initial_step = 1
            form_error = "Step 1: Please enter the school name and district."
        elif form_data["school_type"] not in valid_school_types:
            initial_step = 1
            form_error = "Step 1: Please select a valid school type."
        elif not _MOE_REG_RE.fullmatch(form_data["moe_reg_no"]):
            initial_step = 1
            form_error = "Step 1: Please enter your Ministry of Education registration / EMIS number (e.g. ME/22/1045)."
        elif not form_data["contact_name"]:
            initial_step = 2
            form_error = "Step 2: Please enter the authorized contact person's full name."
        else:
            nin_result = verify_uganda_nin(cleaned_nid, form_data["contact_name"])
            if not nin_result["ok"]:
                initial_step = 2
                form_error = f"Step 2: {nin_result['message']}"
            elif phone_err:
                initial_step = 3
                form_error = f"Step 3: {phone_err}"
            elif email_err:
                initial_step = 3
                form_error = f"Step 3: {email_err}"
            elif not consent_accepted:
                initial_step = 3
                form_error = "Step 3: Please accept the CanteenPay Uganda Terms, PDPA Privacy Notice & KYC verification consent."
            else:
                otp_code = form_data["otp_code"]
                otp_err = _verify_school_otp_code(normalized_phone, otp_code, consume=True)
                if otp_err:
                    initial_step = 4
                    form_error = otp_err
                else:
                    try:
                        approx_num = max(1, int(form_data["approx_students"]))
                    except ValueError:
                        approx_num = 300
                    req_obj = SchoolOnboardingRequest.objects.create(
                        school_name=form_data["school_name"],
                        school_type=form_data["school_type"],
                        moe_reg_no=form_data["moe_reg_no"],
                        district=form_data["district"],
                        approx_students=approx_num,
                        contact_name=form_data["contact_name"],
                        contact_role=form_data["contact_role"],
                        contact_nid=nin_result["nin"],
                        nin_verification_status=nin_result["status"],
                        contact_phone=normalized_phone,
                        phone_verified=True,
                        contact_email=form_data["contact_email"],
                        consent_accepted_at=timezone.now(),
                        consent_version="2026-v1",
                        notes=form_data["notes"],
                    )
                    submitted_ref = str(req_obj.id)[:8].upper()
                    _log_audit(
                        request,
                        "KYC_SUBMITTED",
                        target_ref=submitted_ref,
                        details=(
                            f"School: {req_obj.school_name}, MoE: {req_obj.moe_reg_no}, "
                            f"NIN status: {req_obj.nin_verification_status}"
                        ),
                    )
                    notify_platform_admins(
                        category="KYC_SUBMITTED",
                        title=f"New School KYC: {req_obj.school_name} ({req_obj.district})",
                        body=(
                            f"{req_obj.contact_name} ({req_obj.contact_role}) submitted Stage 1 KYC. "
                            f"MoE: {req_obj.moe_reg_no}, Phone: {req_obj.contact_phone} (Ref: {submitted_ref})."
                        ),
                        link_url="/platform/onboarding/?status=PENDING",
                        email_subject=f"CanteenPay KYC Alert: {req_obj.school_name} Applied",
                        email_body=(
                            f"A new school onboarding request was submitted.\n\n"
                            f"School: {req_obj.school_name} ({req_obj.district})\n"
                            f"MoE/EMIS: {req_obj.moe_reg_no}\n"
                            f"Contact: {req_obj.contact_name} ({req_obj.contact_phone})\n"
                            f"Reference: {submitted_ref}\n\n"
                            f"Review at: {request.build_absolute_uri('/platform/onboarding/?status=PENDING')}"
                        ),
                    )
                    form_data = {}

    return render(
        request,
        "wallet/school_register.html",
        {
            "districts": UGANDA_DISTRICTS,
            "student_bands": STUDENT_COUNT_BANDS,
            "school_types": SchoolOnboardingRequest.SCHOOL_TYPE_CHOICES,
            "submitted_ref": submitted_ref,
            "form_error": form_error,
            "form_data": form_data,
            "initial_step": initial_step,
        },
    )


@require_GET
def lookup_student(request):
    if not request.user.is_authenticated and _is_ip_rate_limited(request, "lookup_rl"):
        return JsonResponse(
            {"error": "Too many lookup attempts. Please wait a minute."},
            status=429,
        )

    reg_no = request.GET.get("reg_no", "").strip()
    scoped_school = _user_scoped_school(request.user)
    try:
        qs = Student.objects.select_related("school").filter(
            student_reg_no__iexact=reg_no, is_active=True
        )
        if scoped_school is not None:
            qs = qs.filter(school=scoped_school)
        student = qs.get()
        return JsonResponse(
            {
                "full_name": student.full_name,
                "class_stream": student.class_stream,
                "school": student.school.name,
            },
            status=200,
        )
    except Student.DoesNotExist:
        return JsonResponse({"error": "Student ID not found."}, status=404)


def _parse_report_date(date_str):
    if date_str:
        try:
            return datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
        except ValueError:
            pass
    return timezone.localdate()


def _run_inline_reconciliation(view_name: str):
    """Best-effort reconciliation pass on page load (bounded for free-tier hosting)."""
    try:
        reconcile_pending_topups(max_batch=10)
    except Exception:
        logger.warning("Inline reconcile failed on %s load", view_name, exc_info=True)


def _build_settlement_csv(
    report_date, schools_data, attendant_breakdown, top_items, recent_cash_topups
) -> HttpResponse:
    """Builds a downloadable CSV settlement export for school auditors."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([f"CanteenPay Daily Settlement Report - {report_date:%Y-%m-%d}"])
    writer.writerow([])
    writer.writerow(
        [
            "School Name",
            "Online Top-Ups (UGX)",
            "Online Txn Count",
            "Bursar Cash Top-Ups (UGX)",
            "Cash Receipt Count",
            "Net Canteen Sales (UGX)",
            "Sale Count",
            "Refunds (UGX)",
            "Platform Fees (UGX)",
        ]
    )
    for row in schools_data:
        writer.writerow(
            [
                row["school_name"],
                int(row["online_topups"]),
                row["online_topup_count"],
                int(row["cash_topups"]),
                row["cash_topup_count"],
                int(row["canteen_sales"]),
                row["order_count"],
                int(row["refund_total"]),
                int(row["platform_revenue"]),
            ]
        )

    writer.writerow([])
    writer.writerow(["Per-Attendant Canteen Sales Breakdown"])
    writer.writerow(["Attendant", "Sales Count", "Gross Sales (UGX)"])
    for att in attendant_breakdown:
        writer.writerow([att["username"], att["order_count"], int(att["total_sales"])])

    writer.writerow([])
    writer.writerow(["Top-Selling Canteen Items"])
    writer.writerow(["Item", "Orders", "Gross Total (UGX)"])
    for item in top_items:
        writer.writerow([item["item_name"], item["order_count"], int(item["total_amount"])])

    writer.writerow([])
    writer.writerow(["Bursar Cash-In Log"])
    writer.writerow(
        ["Time", "Code", "Student", "School", "Amount (UGX)", "Receipt Note", "Received By"]
    )
    for cash in recent_cash_topups:
        writer.writerow(
            [
                timezone.localtime(cash.created_at).strftime("%H:%M"),
                cash.student.student_reg_no,
                cash.student.full_name,
                cash.student.school.name,
                int(cash.amount),
                cash.receipt_note or "",
                cash.received_by.username if cash.received_by else "staff",
            ]
        )

    response = HttpResponse(buffer.getvalue(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="canteenpay-settlement-{report_date:%Y-%m-%d}.csv"'
    )
    return response


def _handle_bursar_refund_post(request, report_date, scoped_school=None):
    """Processes an audited in-page full order refund from the Bursar Daily Report."""
    order_id = (request.POST.get("order_id") or "").strip()
    reason = (request.POST.get("refund_reason") or "").strip()[:255]
    if not order_id or not reason:
        messages.error(request, "Provide a refund reason before issuing a refund.")
        return redirect(f"{request.path}?date={report_date:%Y-%m-%d}")

    with transaction.atomic():
        order = (
            CanteenOrder.objects.select_for_update()
            .select_related("student")
            .filter(pk=order_id)
            .first()
        )
        if order is None:
            messages.error(request, "Canteen order not found.")
            return redirect(f"{request.path}?date={report_date:%Y-%m-%d}")
        if scoped_school is not None and order.student.school_id != scoped_school.id:
            messages.error(request, "You cannot refund an order from another school.")
            return redirect(f"{request.path}?date={report_date:%Y-%m-%d}")
        if CanteenRefund.objects.filter(order=order).exists():
            messages.error(request, "This canteen order has already been refunded.")
            return redirect(f"{request.path}?date={report_date:%Y-%m-%d}")

        CanteenRefund.objects.create(
            order=order,
            amount=order.amount,
            reason=reason,
            refunded_by=request.user,
        )
        order.student.refresh_from_db()
        _log_audit(
            request,
            "ORDER_REFUND",
            school=order.student.school,
            target_ref=str(order.id)[:8].upper(),
            details=f"Refunded UGX {int(order.amount)} to {order.student.student_reg_no}: {reason}",
        )
    messages.success(
        request,
        (
            f"Refunded UGX {int(order.amount):,} to {order.student.full_name} "
            f"({order.student.student_reg_no}). New Balance: UGX {int(order.student.wallet_balance):,}."
        ),
    )
    return redirect(f"{request.path}?date={report_date:%Y-%m-%d}")


@staff_member_required(login_url="/staff/login/")
def bursar_daily_report(request):
    """
    Displays today's online top-ups, bursar desk cash top-ups, and canteen sales,
    and processes audited physical cash-in deposits or in-page refunds from the bursar desk.
    Runs a lightweight reconciliation pass on PENDING top-ups each GET load.
    Respects school scoping when the staff account is bound to a school.
    Supports optional ?from_date=&to_date= for a date-range term reconciliation summary.
    """
    if not _can_manage_school_students(request.user):
        return HttpResponse("Forbidden: bursar or headteacher role required.", status=403)
    report_date = _parse_report_date(
        request.GET.get("date") or request.POST.get("report_date")
    )
    scoped_school = _user_scoped_school(request.user)

    if request.method == "POST":
        if (request.POST.get("action") or "").strip() == "refund_order":
            return _handle_bursar_refund_post(request, report_date, scoped_school=scoped_school)

        reg_no = (request.POST.get("student_reg_no") or "").strip()
        receipt_note = (request.POST.get("receipt_note") or "").strip()[:255]
        raw_amount = (request.POST.get("amount") or "").replace(",", "").strip()

        try:
            amount = Decimal(raw_amount)
        except (InvalidOperation, ValueError):
            amount = Decimal("0")

        if not reg_no or amount <= 0 or amount != amount.to_integral_value():
            messages.error(
                request, "Enter a valid CanteenPay code and a whole UGX cash amount above 0."
            )
            return redirect(f"{request.path}?date={report_date:%Y-%m-%d}")

        with transaction.atomic():
            student = (
                Student.objects.select_for_update()
                .filter(student_reg_no__iexact=reg_no, is_active=True)
                .first()
            )
            if student is None:
                messages.error(request, f"Active student '{reg_no}' was not found.")
                return redirect(f"{request.path}?date={report_date:%Y-%m-%d}")
            if scoped_school is not None and student.school_id != scoped_school.id:
                messages.error(request, "You cannot record cash deposits for another school.")
                return redirect(f"{request.path}?date={report_date:%Y-%m-%d}")

            recent_cutoff = timezone.now() - timedelta(seconds=DOUBLE_TAP_WINDOW_SECONDS)
            if BursarCashTopUp.objects.filter(
                student=student, amount=amount, created_at__gte=recent_cutoff
            ).exists():
                messages.error(
                    request,
                    "Duplicate cash deposit detected. Wait 10 seconds before recording the same amount again.",
                )
                return redirect(f"{request.path}?date={report_date:%Y-%m-%d}")

            cash_topup = BursarCashTopUp.objects.create(
                student=student,
                amount=amount,
                receipt_note=receipt_note,
                received_by=request.user,
            )
            student.refresh_from_db()
            _log_audit(
                request,
                "CASH_TOPUP",
                school=student.school,
                target_ref=student.student_reg_no,
                details=f"Cash top-up UGX {int(cash_topup.amount)} ({receipt_note or 'desk'})",
            )
        messages.success(
            request,
            (
                f"Cash top-up recorded: UGX {int(cash_topup.amount):,} credited to "
                f"{student.full_name} ({student.student_reg_no}). "
                f"New Balance: UGX {int(student.wallet_balance):,}."
            ),
        )
        return redirect(f"{request.path}?date={report_date:%Y-%m-%d}")

    _run_inline_reconciliation("bursar_daily_report")

    schools_qs = (
        School.objects.filter(pk=scoped_school.pk)
        if scoped_school is not None
        else School.objects.all()
    )
    schools_data = []
    for school in schools_qs:
        orders_qs = CanteenOrder.objects.filter(
            student__school=school, created_at__date=report_date
        )
        canteen_summary = orders_qs.aggregate(
            total_sales=Sum("amount"), order_count=Count("id")
        )
        refund_total = (
            CanteenRefund.objects.filter(
                order__student__school=school, order__created_at__date=report_date
            ).aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )
        gross_sales = canteen_summary["total_sales"] or Decimal("0.00")
        net_sales = max(gross_sales - refund_total, Decimal("0.00"))

        topups_qs = WalletTopUp.objects.filter(
            student__school=school, status="SUCCESSFUL", created_at__date=report_date
        )
        topup_summary = topups_qs.aggregate(
            total_topups=Sum("amount"),
            total_fees=Sum("platform_fee"),
            topup_count=Count("id"),
        )

        cash_qs = BursarCashTopUp.objects.filter(
            student__school=school, created_at__date=report_date
        )
        cash_summary = cash_qs.aggregate(
            total_cash=Sum("amount"), cash_count=Count("id")
        )

        schools_data.append(
            {
                "school_name": school.name,
                "online_topups": topup_summary["total_topups"] or 0,
                "online_topup_count": topup_summary["topup_count"] or 0,
                "cash_topups": cash_summary["total_cash"] or 0,
                "cash_topup_count": cash_summary["cash_count"] or 0,
                "canteen_sales": net_sales,
                "order_count": canteen_summary["order_count"] or 0,
                "refund_total": refund_total,
                "platform_revenue": topup_summary["total_fees"] or 0,
            }
        )

    cash_filter_qs = BursarCashTopUp.objects.filter(created_at__date=report_date)
    orders_filter_qs = CanteenOrder.objects.filter(created_at__date=report_date)
    if scoped_school is not None:
        cash_filter_qs = cash_filter_qs.filter(student__school=scoped_school)
        orders_filter_qs = orders_filter_qs.filter(student__school=scoped_school)

    recent_cash_topups = (
        cash_filter_qs.select_related("student", "student__school", "received_by")
        .order_by("-created_at")[:50]
    )
    total_cash_collected = cash_filter_qs.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")

    attendant_rows = (
        orders_filter_qs.values("attendant__username")
        .annotate(total_sales=Sum("amount"), order_count=Count("id"))
        .order_by("-total_sales")
    )
    attendant_breakdown = [
        {
            "username": row["attendant__username"] or "Unassigned",
            "total_sales": row["total_sales"] or Decimal("0.00"),
            "order_count": row["order_count"] or 0,
        }
        for row in attendant_rows
    ]

    item_rows = (
        orders_filter_qs.values("items_note")
        .annotate(total_amount=Sum("amount"), order_count=Count("id"))
        .order_by("-total_amount")[:15]
    )
    top_items = [
        {
            "item_name": (row["items_note"] or "").strip() or "Unspecified Item",
            "total_amount": row["total_amount"] or Decimal("0.00"),
            "order_count": row["order_count"] or 0,
        }
        for row in item_rows
    ]

    daily_orders = (
        orders_filter_qs.select_related("student", "student__school", "attendant", "refund")
        .order_by("-created_at")[:50]
    )

    if (request.GET.get("export") or "").strip().lower() == "csv":
        return _build_settlement_csv(
            report_date, schools_data, attendant_breakdown, top_items, recent_cash_topups
        )

    # ── Optional date-range term reconciliation ──────────────────────────────
    today = timezone.localdate()
    range_from = _parse_date_param(request.GET.get("from_date"), None)
    range_to = _parse_date_param(request.GET.get("to_date"), None)
    range_mode = range_from is not None and range_to is not None
    if range_mode and range_to < range_from:
        range_to = range_from

    range_data = []
    if range_mode:
        range_schools_qs = (
            School.objects.filter(pk=scoped_school.pk)
            if scoped_school is not None
            else School.objects.all()
        )
        for school in range_schools_qs:
            ro = CanteenOrder.objects.filter(
                student__school=school,
                created_at__date__gte=range_from,
                created_at__date__lte=range_to,
            ).aggregate(total_sales=Sum("amount"), order_count=Count("id"))
            rr = (
                CanteenRefund.objects.filter(
                    order__student__school=school,
                    order__created_at__date__gte=range_from,
                    order__created_at__date__lte=range_to,
                ).aggregate(total=Sum("amount"))["total"]
                or Decimal("0.00")
            )
            rt = WalletTopUp.objects.filter(
                student__school=school,
                status="SUCCESSFUL",
                created_at__date__gte=range_from,
                created_at__date__lte=range_to,
            ).aggregate(total_topups=Sum("amount"), total_fees=Sum("platform_fee"), topup_count=Count("id"))
            rc = BursarCashTopUp.objects.filter(
                student__school=school,
                created_at__date__gte=range_from,
                created_at__date__lte=range_to,
            ).aggregate(total_cash=Sum("amount"), cash_count=Count("id"))

            gross_sales = ro["total_sales"] or Decimal("0.00")
            range_data.append(
                {
                    "school_name": school.name,
                    "online_topups": rt["total_topups"] or 0,
                    "online_topup_count": rt["topup_count"] or 0,
                    "cash_topups": rc["total_cash"] or 0,
                    "cash_topup_count": rc["cash_count"] or 0,
                    "canteen_sales": max(gross_sales - rr, Decimal("0.00")),
                    "order_count": ro["order_count"] or 0,
                    "refund_total": rr,
                    "platform_revenue": rt["total_fees"] or 0,
                }
            )

    if (request.GET.get("export") or "").strip().lower() == "range_csv" and range_mode:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "School", "Online Top-Ups (UGX)", "Top-Up Count",
            "Cash Top-Ups (UGX)", "Cash Count",
            "Net Canteen Sales (UGX)", "Order Count",
            "Refunds (UGX)", "Platform Revenue (UGX)",
        ])
        for row in range_data:
            writer.writerow([
                row["school_name"],
                int(row["online_topups"]),
                row["online_topup_count"],
                int(row["cash_topups"]),
                row["cash_topup_count"],
                int(row["canteen_sales"]),
                row["order_count"],
                int(row["refund_total"]),
                int(row["platform_revenue"]),
            ])
        res = HttpResponse(buf.getvalue(), content_type="text/csv; charset=utf-8")
        res["Content-Disposition"] = (
            f'attachment; filename="canteenpay-reconciliation-{range_from:%Y-%m-%d}-to-{range_to:%Y-%m-%d}.csv"'
        )
        return res

    return render(
        request,
        "wallet/bursar_report.html",
        {
            "scoped_school": scoped_school,
            "report_date": report_date,
            "schools_data": schools_data,
            "attendant_breakdown": attendant_breakdown,
            "top_items": top_items,
            "daily_orders": daily_orders,
            "recent_cash_topups": recent_cash_topups,
            "total_cash_collected": total_cash_collected,
            "range_mode": range_mode,
            "range_from": range_from,
            "range_to": range_to,
            "range_data": range_data,
            "today": today,
        },
    )


@staff_member_required(login_url="/staff/login/")
def bursar_import_students(request):
    """
    In-app bulk CSV student onboarding for bursars without needing Django Admin.
    Respects school scoping when StaffProfile assigns a school.
    """
    if not _can_manage_school_students(request.user):
        return HttpResponse("Forbidden: bursar or headteacher role required.", status=403)
    if (request.GET.get("template") or "").strip().lower() == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["full_name", "class_stream", "parent_phone", "pin"])
        writer.writerow(["Namukasa Grace", "S.2 East", "0772111222", ""])
        writer.writerow(["Okello Peter", "S.1 West", "0752333444", "4820"])
        res = HttpResponse(buf.getvalue(), content_type="text/csv; charset=utf-8")
        res["Content-Disposition"] = 'attachment; filename="canteenpay-students-template.csv"'
        return res

    scoped_school = _user_scoped_school(request.user)
    schools = (
        School.objects.filter(pk=scoped_school.pk)
        if scoped_school is not None
        else School.objects.order_by("name")
    )

    preview_result = None
    preview_csv_payload = ""
    preview_school_id = ""

    if request.method == "POST":
        action = (request.POST.get("action") or "import").strip().lower()
        school_id = (request.POST.get("school_id") or "").strip()
        school = scoped_school or School.objects.filter(pk=school_id).first()
        csv_upload = request.FILES.get("csv_file")
        raw_csv_text = request.POST.get("csv_payload") or ""
        if school is None:
            messages.error(request, "Please select a valid school.")
        elif csv_upload is None and not raw_csv_text:
            messages.error(request, "Please choose a CSV file to upload.")
        else:
            decoded = None
            if csv_upload is not None:
                try:
                    decoded = csv_upload.read().decode("utf-8-sig")
                except UnicodeDecodeError:
                    messages.error(request, "Could not read file as UTF-8 CSV.")
            else:
                decoded = raw_csv_text

            if decoded is not None:
                if action == "preview":
                    preview = preview_students_csv(
                        school,
                        decoded,
                        phone_validator=_validate_ug_phone,
                        network_detector=detect_ug_network,
                    )
                    if preview["header_error"]:
                        messages.error(request, preview["header_error"])
                    else:
                        preview_result = preview
                        preview_csv_payload = decoded
                        preview_school_id = str(school.pk)
                else:
                    result = import_students_csv(
                        school, decoded, send_sms_fn=send_welcome_pin_sms
                    )
                    if result["header_error"]:
                        messages.error(request, result["header_error"])
                    else:
                        return render(
                            request,
                            "wallet/pin_slip.html",
                            {
                                "title": "One-Time Take-Home PIN Slips",
                                "slips": result["slips"],
                                "errors": result["errors"],
                                "created_count": result["created_count"],
                                "updated_count": result["updated_count"],
                                "single": False,
                                "back_url": "/report/import-students/",
                                "back_label": "Back to Bursar CSV Import",
                            },
                        )

    return render(
        request,
        "wallet/bursar_import.html",
        {
            "scoped_school": scoped_school,
            "schools": schools,
            "preview_result": preview_result,
            "preview_csv_payload": preview_csv_payload,
            "preview_school_id": preview_school_id,
        },
    )


@staff_member_required(login_url="/staff/login/")
def daily_topup_noticeboard(request):
    """
    Generates a privacy-safe morning noticeboard list of students whose
    parents topped up their wallets (online or bursar cash) on the selected date.
    Runs a lightweight reconciliation pass each time the page loads so PENDING
    top-ups get credited automatically even on PythonAnywhere free tier.
    """
    _run_inline_reconciliation("daily_topup_noticeboard")
    report_date = _parse_report_date(request.GET.get("date"))
    scoped_school = _user_scoped_school(request.user)

    online_student_ids = WalletTopUp.objects.filter(
        status="SUCCESSFUL", created_at__date=report_date
    ).values_list("student_id", flat=True)

    cash_student_ids = BursarCashTopUp.objects.filter(
        created_at__date=report_date
    ).values_list("student_id", flat=True)

    credited_students = Student.objects.filter(
        Q(id__in=online_student_ids) | Q(id__in=cash_student_ids),
        is_active=True,
    )
    if scoped_school is not None:
        credited_students = credited_students.filter(school=scoped_school)
    credited_students = (
        credited_students.select_related("school")
        .distinct()
        .order_by("school__name", "full_name")
    )

    return render(
        request,
        "wallet/topup_noticeboard.html",
        {
            "scoped_school": scoped_school,
            "report_date": report_date,
            "credited_students": credited_students,
        },
    )


@require_GET
@never_cache
def healthz(request):
    """Lightweight health-check endpoint verifying app & database readiness."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return JsonResponse({"status": "ok", "database": "ok"}, status=200)
    except Exception:
        logger.exception("Health check database query failed")
        return JsonResponse({"status": "error", "database": "unavailable"}, status=503)


@csrf_exempt
@require_POST
def aggregator_callback_webhook(request):
    """
    Receives payment notifications from Flutterwave and verifies the transaction
    server-side before crediting the student's wallet.
    """
    signature = request.headers.get("verif-hash") or ""
    expected_hash = settings.FLW_WEBHOOK_HASH or ""
    if not signature or not expected_hash or not hmac.compare_digest(
        signature, expected_hash
    ):
        return JsonResponse({"error": "Unauthorized webhook signature"}, status=401)

    payload = _parse_json_body(request)
    if payload is None:
        return JsonResponse({"error": "Invalid JSON payload"}, status=400)

    event_data = payload.get("data") or {}

    if (
        payload.get("event") == "charge.completed"
        and event_data.get("status") == "successful"
    ):
        reference_id = event_data.get("tx_ref")
        if not reference_id:
            return JsonResponse({"error": "Missing transaction reference"}, status=400)

        try:
            outcome, _, _ = verify_and_credit_flw_topup(reference_id)
            if outcome in ("ALREADY_PROCESSED", "NOT_PENDING"):
                return JsonResponse({"message": "Already processed"}, status=200)
            return JsonResponse({"status": "ok"}, status=200)
        except (WalletTopUp.DoesNotExist, ValidationError, ValueError):
            return JsonResponse({"error": "TopUp reference not found"}, status=404)

    return JsonResponse({"status": "ok"}, status=200)


_ALLOWED_KYC_EXTS = {".pdf", ".jpg", ".jpeg", ".png"}
_MAX_KYC_FILE_BYTES = 5 * 1024 * 1024


def _validate_kyc_upload(uploaded_file, label: str):
    """Validates KYC document extension and file size (<= 5 MB)."""
    if uploaded_file is None:
        return None
    ext = os.path.splitext(uploaded_file.name or "")[1].lower()
    if ext not in _ALLOWED_KYC_EXTS:
        return f"{label}: Upload a PDF, JPG, or PNG file."
    if uploaded_file.size > _MAX_KYC_FILE_BYTES:
        return f"{label}: File size must be 5 MB or less."
    return None


@never_cache
def school_stage2_page(request, token: str):
    """Secure, time-limited post-approval link for school settlement bank details & KYC documents."""
    onboarding_id = read_stage2_token(token)
    req_obj = (
        SchoolOnboardingRequest.objects.filter(pk=onboarding_id, status="APPROVED").first()
        if onboarding_id
        else None
    )
    if req_obj is None:
        return render(
            request,
            "wallet/school_stage2.html",
            {"invalid_token": True},
            status=400,
        )

    form_error = None
    completed = bool(req_obj.stage2_completed_at)
    if request.method == "POST" and not completed:
        bank_name = (request.POST.get("bank_name") or "").strip()[:100]
        bank_account_name = (request.POST.get("bank_account_name") or "").strip()[:150]
        bank_account_number = (request.POST.get("bank_account_number") or "").strip()[:60]
        bank_branch = (request.POST.get("bank_branch") or "").strip()[:100]
        momo_merchant_code = (request.POST.get("momo_merchant_code") or "").strip()[:50]
        licence_doc = request.FILES.get("licence_doc")
        bank_proof_doc = request.FILES.get("bank_proof_doc")

        file_err = _validate_kyc_upload(licence_doc, "School Licence") or _validate_kyc_upload(
            bank_proof_doc, "Bank Proof"
        )
        if not bank_name or not bank_account_name or not bank_account_number:
            form_error = "Please enter the school Bank Name, Account Name, and Account Number."
        elif file_err:
            form_error = file_err
        else:
            req_obj.bank_name = bank_name
            req_obj.bank_account_name = bank_account_name
            req_obj.bank_account_number = bank_account_number
            req_obj.bank_branch = bank_branch
            req_obj.momo_merchant_code = momo_merchant_code
            if licence_doc is not None:
                req_obj.licence_doc = licence_doc
            if bank_proof_doc is not None:
                req_obj.bank_proof_doc = bank_proof_doc
            req_obj.stage2_completed_at = timezone.now()
            req_obj.save()

            school = School.objects.filter(name__iexact=req_obj.school_name).first()
            if school is not None:
                branch_part = f" ({bank_branch})" if bank_branch else ""
                school.settlement_account_details = (
                    f"{bank_name}{branch_part} - {bank_account_number} ({bank_account_name})"
                )[:200]
                if momo_merchant_code:
                    school.momo_merchant_code = momo_merchant_code
                school.save(update_fields=["settlement_account_details", "momo_merchant_code"])

            _log_audit(
                request,
                "KYC_STAGE2_SUBMITTED",
                school=school,
                target_ref=str(req_obj.id)[:8].upper(),
                details=f"Submitted Stage 2 settlement bank details ({bank_name}) for {req_obj.school_name}.",
            )
            notify_platform_admins(
                category="KYC_STAGE2",
                title=f"Stage 2 KYC Ready: {req_obj.school_name}",
                body=(
                    f"{req_obj.school_name} uploaded bank/licence documents "
                    f"({bank_name} — {bank_account_number}). Ready to configure Flutterwave subaccount."
                ),
                link_url="/platform/onboarding/?status=APPROVED",
                email_subject=f"CanteenPay Stage 2 KYC Submitted: {req_obj.school_name}",
                email_body=(
                    f"{req_obj.school_name} completed Stage 2 bank & licence submission.\n\n"
                    f"Bank: {bank_name} ({bank_branch or 'Main'})\n"
                    f"Account: {bank_account_name} / {bank_account_number}\n"
                    f"Review at: {request.build_absolute_uri('/platform/onboarding/?status=APPROVED')}"
                ),
            )
            if req_obj.contact_email:
                send_mail(
                    subject=f"CanteenPay Uganda — Stage 2 Documents Received ({req_obj.school_name})",
                    message=(
                        f"Hello {req_obj.contact_name},\n\n"
                        f"We have received your Stage 2 settlement bank details ({bank_name} — {bank_account_number}) "
                        f"and KYC documents for {req_obj.school_name}.\n\n"
                        f"Our team is finalizing your Flutterwave split settlement subaccount and will confirm once live.\n\n"
                        f"Thank you,\nCanteenPay Uganda"
                    ),
                    from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@canteenpay.ug"),
                    recipient_list=[req_obj.contact_email],
                    fail_silently=True,
                )
            completed = True

    return render(
        request,
        "wallet/school_stage2.html",
        {
            "invalid_token": False,
            "req_obj": req_obj,
            "completed": completed,
            "form_error": form_error,
        },
    )


@staff_member_required(login_url="/staff/login/")
def school_settings_page(request):
    """In-app Headteacher/Admin portal for school limits & school-scoped staff accounts."""
    if not _can_manage_school_settings(request.user):
        return HttpResponse("Forbidden: headteacher or platform admin role required.", status=403)

    scoped_school = _user_scoped_school(request.user)
    schools = (
        School.objects.filter(pk=scoped_school.pk)
        if scoped_school is not None
        else School.objects.order_by("name")
    )
    selected_school_id = (
        request.POST.get("school_id") or request.GET.get("school") or ""
    ).strip()
    target_school = scoped_school or (
        School.objects.filter(pk=selected_school_id).first()
        if selected_school_id
        else schools.first()
    )

    if request.method == "POST":
        if target_school is None:
            messages.error(request, "No school selected.")
            return redirect("/school/settings/")

        action = (request.POST.get("action") or "").strip()
        redirect_url = f"/school/settings/?school={target_school.pk}" if scoped_school is None else "/school/settings/"

        if action == "update_school":
            daily_val, daily_err = _parse_optional_ugx(
                request.POST.get("daily_spend_limit") or "", allow_zero=False
            )
            low_val, low_err = _parse_optional_ugx(
                request.POST.get("low_balance_threshold") or "", allow_zero=True
            )
            sms_min_val, sms_min_err = _parse_optional_ugx(
                request.POST.get("sms_purchase_min_amount") or "0", allow_zero=True
            )
            sms_on_purchase = (request.POST.get("sms_on_purchase") or "").strip().lower() in {
                "on",
                "true",
                "1",
            }
            settlement = (request.POST.get("settlement_account_details") or "").strip()[:200]
            momo_code = (request.POST.get("momo_merchant_code") or "").strip()[:50]

            if daily_val is None or daily_err:
                messages.error(request, daily_err or "Enter a valid school daily spend limit.")
            elif low_val is None or low_err:
                messages.error(request, low_err or "Enter a valid low-balance threshold (0 disables).")
            elif sms_min_val is None or sms_min_err:
                messages.error(request, sms_min_err or "Enter a valid minimum UGX for purchase SMS (0 = all).")
            else:
                target_school.daily_spend_limit = daily_val
                target_school.low_balance_threshold = low_val
                target_school.sms_on_purchase = sms_on_purchase
                target_school.sms_purchase_min_amount = sms_min_val
                target_school.settlement_account_details = settlement
                target_school.momo_merchant_code = momo_code
                target_school.save(
                    update_fields=[
                        "daily_spend_limit",
                        "low_balance_threshold",
                        "sms_on_purchase",
                        "sms_purchase_min_amount",
                        "settlement_account_details",
                        "momo_merchant_code",
                    ]
                )
                _log_audit(
                    request,
                    "SCHOOL_SETTINGS_UPDATED",
                    school=target_school,
                    target_ref=target_school.code_prefix,
                    details=(
                        f"Daily limit UGX {int(daily_val)}, low-bal UGX {int(low_val)}, "
                        f"purchase SMS={sms_on_purchase} (min UGX {int(sms_min_val)})."
                    ),
                )
                messages.success(request, f"Saved settings for {target_school.name}.")
            return redirect(redirect_url)

        if action == "create_staff":
            UserModel = get_user_model()
            username = (request.POST.get("username") or "").strip()
            first_name = (request.POST.get("first_name") or "").strip()[:80]
            last_name = (request.POST.get("last_name") or "").strip()[:80]
            email, email_err = _validate_professional_email(
                request.POST.get("email") or "", required=False
            )
            role = (request.POST.get("role") or "CANTEEN").strip().upper()
            password = request.POST.get("password") or ""
            valid_roles = {choice[0] for choice in StaffProfile.ROLE_CHOICES}

            if not username or len(username) < 3:
                messages.error(request, "Username must be at least 3 characters.")
            elif email_err:
                messages.error(request, email_err)
            elif role not in valid_roles:
                messages.error(request, "Select a valid staff role.")
            elif len(password) < 8:
                messages.error(request, "Temporary password must be at least 8 characters.")
            elif UserModel.objects.filter(username__iexact=username).exists():
                messages.error(request, f"Username '{username}' is already taken.")
            else:
                with transaction.atomic():
                    staff_user = UserModel.objects.create_user(
                        username=username,
                        email=email,
                        password=password,
                        first_name=first_name,
                        last_name=last_name,
                        is_staff=True,
                    )
                    StaffProfile.objects.create(
                        user=staff_user,
                        school=target_school,
                        role=role,
                    )
                _log_audit(
                    request,
                    "STAFF_CREATED",
                    school=target_school,
                    target_ref=username,
                    details=f"Created {role} account '{username}' for {target_school.name}.",
                )
                messages.success(
                    request,
                    f"Created staff account '{username}' ({dict(StaffProfile.ROLE_CHOICES)[role]}).",
                )
            return redirect(redirect_url)

        if action == "toggle_staff":
            profile_id = (request.POST.get("profile_id") or "").strip()
            profile = (
                StaffProfile.objects.select_related("user", "school")
                .filter(pk=profile_id, school=target_school)
                .first()
            )
            new_role = (request.POST.get("role") or "").strip().upper()
            valid_roles = {choice[0] for choice in StaffProfile.ROLE_CHOICES}
            if profile is None:
                messages.error(request, "Staff member not found for this school.")
            elif profile.user.is_superuser:
                messages.error(request, "Platform superuser accounts cannot be modified here.")
            else:
                desired_active = (request.POST.get("is_active") or "").strip().lower() in {
                    "on",
                    "true",
                    "1",
                }
                if profile.user_id == request.user.id and not desired_active:
                    messages.error(request, "You cannot deactivate your own account.")
                else:
                    if new_role in valid_roles and new_role != profile.role:
                        profile.role = new_role
                        profile.save(update_fields=["role"])
                    if profile.user.is_active != desired_active:
                        profile.user.is_active = desired_active
                        profile.user.save(update_fields=["is_active"])
                    _log_audit(
                        request,
                        "STAFF_UPDATED",
                        school=target_school,
                        target_ref=profile.user.username,
                        details=f"role={profile.role}, active={profile.user.is_active}",
                    )
                    messages.success(request, f"Updated access for {profile.user.username}.")
            return redirect(redirect_url)

        if action == "update_staff_profile":
            profile_id = (request.POST.get("profile_id") or "").strip()
            profile = (
                StaffProfile.objects.select_related("user", "school")
                .filter(pk=profile_id, school=target_school)
                .first()
            )
            if profile is None:
                messages.error(request, "Staff member not found for this school.")
            elif profile.user.is_superuser:
                messages.error(request, "Platform superuser accounts cannot be modified here.")
            else:
                first_name = (request.POST.get("first_name") or "").strip()[:80]
                last_name = (request.POST.get("last_name") or "").strip()[:80]
                email, email_err = _validate_professional_email(
                    request.POST.get("email") or "", required=False
                )
                new_password = request.POST.get("new_password") or ""
                if email_err:
                    messages.error(request, email_err)
                elif new_password and len(new_password) < 8:
                    messages.error(request, "New temporary password must be at least 8 characters.")
                else:
                    user_obj = profile.user
                    user_obj.first_name = first_name
                    user_obj.last_name = last_name
                    user_obj.email = email
                    update_fields = ["first_name", "last_name", "email"]
                    if new_password:
                        user_obj.set_password(new_password)
                        update_fields.append("password")
                    user_obj.save(update_fields=update_fields)
                    _log_audit(
                        request,
                        "STAFF_PROFILE_UPDATED",
                        school=target_school,
                        target_ref=user_obj.username,
                        details=(
                            f"Updated profile for '{user_obj.username}'"
                            + (" (password reset)." if new_password else ".")
                        ),
                    )
                    messages.success(
                        request,
                        f"Updated details for {user_obj.username}"
                        + (" and set new temporary password." if new_password else "."),
                    )
            return redirect(redirect_url)

        if action == "add_menu_item":
            item_name = (request.POST.get("item_name") or "").strip()[:100]
            raw_price = (request.POST.get("default_price") or "").replace(",", "").strip()
            sort_raw = (request.POST.get("sort_order") or "0").strip()
            try:
                sort_order = max(0, int(sort_raw))
            except ValueError:
                sort_order = 0
            price = None
            price_err = None
            if raw_price:
                price, price_err = _parse_optional_ugx(raw_price, allow_zero=False)
            if not item_name:
                messages.error(request, "Item name is required.")
            elif price_err:
                messages.error(request, f"Default price: {price_err}")
            elif CanteenMenuItem.objects.filter(school=target_school, name__iexact=item_name).exists():
                messages.error(request, f"Item '{item_name}' already exists in this school's menu.")
            else:
                CanteenMenuItem.objects.create(
                    school=target_school,
                    name=item_name,
                    default_price=price,
                    sort_order=sort_order,
                )
                _log_audit(
                    request,
                    "MENU_ITEM_ADDED",
                    school=target_school,
                    target_ref=target_school.code_prefix,
                    details=f"Added menu item '{item_name}' (price={price}) to {target_school.name}.",
                )
                messages.success(request, f"Menu item '{item_name}' added.")
            return redirect(redirect_url)

        if action == "toggle_menu_item":
            item_id = (request.POST.get("item_id") or "").strip()
            item = CanteenMenuItem.objects.filter(pk=item_id, school=target_school).first()
            if item is None:
                messages.error(request, "Menu item not found.")
            else:
                item.is_active = not item.is_active
                item.save(update_fields=["is_active"])
                state = "enabled" if item.is_active else "disabled"
                _log_audit(
                    request,
                    "MENU_ITEM_TOGGLED",
                    school=target_school,
                    target_ref=target_school.code_prefix,
                    details=f"Menu item '{item.name}' {state} for {target_school.name}.",
                )
                messages.success(request, f"Menu item '{item.name}' {state}.")
            return redirect(redirect_url)

        if action == "edit_menu_item":
            item_id = (request.POST.get("item_id") or "").strip()
            item = CanteenMenuItem.objects.filter(pk=item_id, school=target_school).first()
            item_name = (request.POST.get("item_name") or "").strip()[:100]
            raw_price = (request.POST.get("default_price") or "").replace(",", "").strip()
            sort_raw = (request.POST.get("sort_order") or "0").strip()
            try:
                sort_order = max(0, int(sort_raw))
            except ValueError:
                sort_order = 0
            price = None
            price_err = None
            if raw_price:
                price, price_err = _parse_optional_ugx(raw_price, allow_zero=False)
            if item is None:
                messages.error(request, "Menu item not found.")
            elif not item_name:
                messages.error(request, "Item name is required.")
            elif price_err:
                messages.error(request, f"Default price: {price_err}")
            elif (
                CanteenMenuItem.objects.filter(school=target_school, name__iexact=item_name)
                .exclude(pk=item.pk)
                .exists()
            ):
                messages.error(request, f"Item '{item_name}' already exists in this school's menu.")
            else:
                item.name = item_name
                item.default_price = price
                item.sort_order = sort_order
                item.save(update_fields=["name", "default_price", "sort_order"])
                _log_audit(
                    request,
                    "MENU_ITEM_UPDATED",
                    school=target_school,
                    target_ref=target_school.code_prefix,
                    details=f"Updated menu item '{item_name}' (price={price}, sort={sort_order}) for {target_school.name}.",
                )
                messages.success(request, f"Updated menu item '{item_name}'.")
            return redirect(redirect_url)

        if action == "delete_menu_item":
            item_id = (request.POST.get("item_id") or "").strip()
            item = CanteenMenuItem.objects.filter(pk=item_id, school=target_school).first()
            if item is None:
                messages.error(request, "Menu item not found.")
            else:
                name_bk = item.name
                item.delete()
                _log_audit(
                    request,
                    "MENU_ITEM_DELETED",
                    school=target_school,
                    target_ref=target_school.code_prefix,
                    details=f"Deleted menu item '{name_bk}' from {target_school.name}.",
                )
                messages.success(request, f"Menu item '{name_bk}' deleted.")
            return redirect(redirect_url)

        messages.error(request, "Unknown settings action.")
        return redirect(redirect_url)

    staff_profiles = (
        StaffProfile.objects.filter(school=target_school)
        .select_related("user")
        .order_by("role", "user__username")
        if target_school is not None
        else StaffProfile.objects.none()
    )
    menu_items = (
        CanteenMenuItem.objects.filter(school=target_school)
        if target_school is not None
        else CanteenMenuItem.objects.none()
    )
    return render(
        request,
        "wallet/school_settings.html",
        {
            "scoped_school": scoped_school,
            "schools": schools,
            "target_school": target_school,
            "staff_profiles": staff_profiles,
            "role_choices": StaffProfile.ROLE_CHOICES,
            "menu_items": menu_items,
        },
    )


# ─── Date-range helper ───────────────────────────────────────────────────────

def _parse_date_param(raw: str | None, fallback):
    """Parse a YYYY-MM-DD date string; return fallback on failure."""
    if not raw:
        return fallback
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d").date()
    except ValueError:
        return fallback


# ─── Audit Log viewer ─────────────────────────────────────────────────────────

@staff_member_required(login_url="/staff/login/")
def audit_log_page(request):
    """In-app audit log viewer for headteachers and platform admins."""
    if not _can_manage_school_settings(request.user):
        return HttpResponse("Forbidden: headteacher or platform admin role required.", status=403)

    scoped_school = _user_scoped_school(request.user)
    today = timezone.localdate()

    # Filter params
    action_filter = (request.GET.get("action_filter") or "").strip()
    from_date = _parse_date_param(request.GET.get("from_date"), today)
    to_date = _parse_date_param(request.GET.get("to_date"), today)
    if to_date < from_date:
        to_date = from_date

    qs = AuditLog.objects.filter(created_at__date__gte=from_date, created_at__date__lte=to_date)
    if scoped_school is not None:
        qs = qs.filter(school=scoped_school)
    if action_filter:
        qs = qs.filter(action__iexact=action_filter)
    qs = qs.select_related("actor", "school").order_by("-created_at")

    # CSV export
    if (request.GET.get("export") or "").strip().lower() == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["Date/Time", "Action", "Actor", "School", "Target Ref", "Details", "IP Address"])
        for entry in qs:
            writer.writerow([
                timezone.localtime(entry.created_at).strftime("%Y-%m-%d %H:%M:%S"),
                entry.action,
                entry.actor.username if entry.actor else "",
                entry.school.name if entry.school else "",
                entry.target_ref,
                entry.details,
                entry.ip_address,
            ])
        res = HttpResponse(buf.getvalue(), content_type="text/csv; charset=utf-8")
        res["Content-Disposition"] = (
            f'attachment; filename="audit-log-{from_date:%Y-%m-%d}-to-{to_date:%Y-%m-%d}.csv"'
        )
        return res

    # Pagination — 50 per page
    paginator = Paginator(qs, 50)
    page_num = request.GET.get("page") or "1"
    try:
        page_obj = paginator.page(int(page_num))
    except Exception:
        page_obj = paginator.page(1)

    # Distinct action choices for the filter dropdown
    action_choices = (
        AuditLog.objects.filter(school=scoped_school)
        if scoped_school is not None
        else AuditLog.objects
    ).values_list("action", flat=True).order_by("action").distinct()

    return render(
        request,
        "wallet/audit_log.html",
        {
            "scoped_school": scoped_school,
            "page_obj": page_obj,
            "from_date": from_date,
            "to_date": to_date,
            "action_filter": action_filter,
            "action_choices": action_choices,
            "total_count": qs.count(),
        },
    )


# ─── In-App Platform Operations: School KYC Onboarding & Subaccounts ─────────

@staff_member_required(login_url="/staff/login/")
def platform_onboarding_page(request):
    """Branded in-app superuser portal replacing Django Admin for KYC approvals & school subaccounts."""
    if not request.user.is_superuser:
        return HttpResponse("Forbidden: platform superuser access required.", status=403)

    status_filter = (request.GET.get("status") or "PENDING").strip().upper()
    if status_filter not in {"PENDING", "APPROVED", "DECLINED", "CONTACTED", "ALL"}:
        status_filter = "PENDING"

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        req_id = (request.POST.get("req_id") or "").strip()
        redirect_status = (request.POST.get("status_filter") or status_filter).strip().upper()

        if action == "approve_request":
            req_obj = SchoolOnboardingRequest.objects.filter(pk=req_id).first()
            if req_obj is None:
                messages.error(request, "Onboarding request not found.")
            else:
                notes = (request.POST.get("review_notes") or "").strip()[:1000]
                school, created, stage2_url = approve_onboarding_request(
                    req_obj, request.user, request=request, review_notes=notes
                )
                verb = "created" if created else "linked"
                messages.success(
                    request,
                    f"Approved {req_obj.school_name} ({verb} school prefix {school.code_prefix}). Stage 2 KYC link: {stage2_url}",
                )
            return redirect(f"/platform/onboarding/?status={redirect_status}")

        if action == "decline_request":
            req_obj = SchoolOnboardingRequest.objects.filter(pk=req_id).first()
            if req_obj is None:
                messages.error(request, "Onboarding request not found.")
            else:
                notes = (request.POST.get("review_notes") or "").strip()[:1000]
                decline_onboarding_request(req_obj, request.user, review_notes=notes)
                messages.warning(request, f"Declined onboarding request for {req_obj.school_name}.")
            return redirect(f"/platform/onboarding/?status={redirect_status}")

        if action == "update_subaccount":
            school_id = (request.POST.get("school_id") or "").strip()
            school = School.objects.filter(pk=school_id).first()
            if school is None:
                messages.error(request, "School record not found.")
            else:
                subaccount_id = (request.POST.get("subaccount_id") or "").strip()[:100]
                settlement = (request.POST.get("settlement_account_details") or "").strip()[:200]
                school.subaccount_id = subaccount_id
                school.settlement_account_details = settlement
                school.save(update_fields=["subaccount_id", "settlement_account_details"])
                _log_audit(
                    request,
                    "SCHOOL_SUBACCOUNT_UPDATED",
                    school=school,
                    target_ref=school.code_prefix,
                    details=f"Updated subaccount_id='{subaccount_id or '(blank)'}' for {school.name}.",
                )
                messages.success(request, f"Saved Flutterwave subaccount settings for {school.name}.")
            return redirect(f"/platform/onboarding/?status={redirect_status}")

        messages.error(request, "Unknown platform action.")
        return redirect(f"/platform/onboarding/?status={redirect_status}")

    req_qs = SchoolOnboardingRequest.objects.select_related("reviewed_by").order_by("-created_at")
    if status_filter != "ALL":
        req_qs = req_qs.filter(status=status_filter)

    onboarding_rows = []
    for req_obj in req_qs[:100]:
        stage2_url = ""
        if req_obj.status == "APPROVED":
            from .kyc_service import make_stage2_token

            token = make_stage2_token(req_obj.id)
            stage2_url = request.build_absolute_uri(f"/schools/onboarding/stage2/{token}/")
        onboarding_rows.append({"req": req_obj, "stage2_url": stage2_url})

    schools = School.objects.annotate(student_count=Count("students")).order_by("name")
    counts = {
        "PENDING": SchoolOnboardingRequest.objects.filter(status="PENDING").count(),
        "APPROVED": SchoolOnboardingRequest.objects.filter(status="APPROVED").count(),
        "DECLINED": SchoolOnboardingRequest.objects.filter(status="DECLINED").count(),
        "ALL": SchoolOnboardingRequest.objects.count(),
    }

    return render(
        request,
        "wallet/platform_onboarding.html",
        {
            "status_filter": status_filter,
            "onboarding_rows": onboarding_rows,
            "schools": schools,
            "counts": counts,
        },
    )


# ─── In-App Notification Bell & SMS Delivery Log ─────────────────────────────

@staff_member_required(login_url="/staff/login/")
def notifications_page(request):
    """In-app notification inbox & SMS delivery log scoped to the logged-in staff account."""
    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action == "mark_all_read":
            count = mark_notifications_read(request.user)
            messages.success(request, f"Marked {count} notification(s) as read.")
        elif action == "mark_one_read":
            notif_id = (request.POST.get("notification_id") or "").strip()
            if notif_id:
                mark_notifications_read(request.user, [notif_id])
        next_url = (request.POST.get("next") or "/notifications/").strip()
        if not next_url.startswith("/"):
            next_url = "/notifications/"
        return redirect(next_url)

    active_tab = (request.GET.get("tab") or "alerts").strip().lower()
    if active_tab not in {"alerts", "sms"}:
        active_tab = "alerts"

    scoped_school = _user_scoped_school(request.user)
    can_view_sms = (
        request.user.is_superuser
        or (getattr(getattr(request.user, "staff_profile", None), "role", "") in {"BURSAR", "HEADTEACHER"})
        or getattr(request.user, "staff_profile", None) is None
    )
    if active_tab == "sms" and not can_view_sms:
        active_tab = "alerts"

    visible_qs = visible_notifications_for_user(request.user).select_related("school")
    unread_ids = set(
        unread_notifications_for_user(request.user).values_list("pk", flat=True)[:200]
    )
    alert_items = list(visible_qs[:60])
    for item in alert_items:
        item.is_unread = item.pk in unread_ids

    sms_logs = []
    if active_tab == "sms" and can_view_sms:
        sms_qs = SmsDeliveryLog.objects.select_related("school", "student")
        if scoped_school is not None:
            sms_qs = sms_qs.filter(school=scoped_school)
        sms_logs = list(sms_qs[:100])

    return render(
        request,
        "wallet/notifications.html",
        {
            "scoped_school": scoped_school,
            "active_tab": active_tab,
            "alert_items": alert_items,
            "can_view_sms": can_view_sms,
            "sms_logs": sms_logs,
        },
    )


@staff_member_required(login_url="/staff/login/")
@require_POST
def mark_notifications_read_api(request):
    """Marks one or all visible notifications read via AJAX from the topbar bell."""
    data = _parse_json_body(request) or {}
    notif_id = (data.get("notification_id") or "").strip()
    marked = mark_notifications_read(
        request.user, [notif_id] if notif_id else None
    )
    unread = unread_notifications_for_user(request.user).count()
    return JsonResponse({"marked": marked, "unread_count": unread}, status=200)


@staff_member_required(login_url="/staff/login/")
@require_GET
@never_cache
def notifications_unread_api(request):
    """Lightweight poll endpoint returning unread bell count & latest 6 unread items."""
    unread_qs = unread_notifications_for_user(request.user)
    items = [
        {
            "id": str(n.pk),
            "category": n.category,
            "title": n.title,
            "body": n.body,
            "link_url": n.link_url or "/notifications/",
            "time": timezone.localtime(n.created_at).strftime("%d %b %H:%M"),
        }
        for n in unread_qs[:6]
    ]
    return JsonResponse({"unread_count": unread_qs.count(), "items": items}, status=200)
