import logging
import re
import uuid
import requests
from django.conf import settings
from django.core.mail import send_mail
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.utils import timezone

logger = logging.getLogger(__name__)

# Official Uganda NIN: 14 alphanumeric chars, e.g. CM90012104ABCD or CF85021901XYZW
_UG_STRICT_NIN_RE = re.compile(r"^[CP][MF]\d{2}[0-9A-Z]{10}$")
_STAGE2_SIGNER = TimestampSigner(salt="canteenpay-kyc-stage2")
STAGE2_TOKEN_MAX_AGE_SECONDS = 14 * 24 * 60 * 60


def make_stage2_token(onboarding_id) -> str:
    """Signs a time-limited token for post-approval Stage 2 KYC submission."""
    return _STAGE2_SIGNER.sign(str(onboarding_id))


def read_stage2_token(token: str, max_age: int = STAGE2_TOKEN_MAX_AGE_SECONDS):
    """Verifies a Stage 2 KYC token and returns the onboarding UUID string, or None."""
    try:
        return _STAGE2_SIGNER.unsign(token, max_age=max_age)
    except (BadSignature, SignatureExpired, TypeError):
        return None


def normalize_nin(raw_nin: str) -> str:
    return re.sub(r"[\s-]+", "", (raw_nin or "")).upper()


def verify_uganda_nin(raw_nin: str, full_name: str = "") -> dict:
    """
    Validates Uganda NIN format and, when NIRA / licensed KYC aggregator
    credentials are configured, verifies identity against the NIRA gateway.
    Never fabricates a live NIRA pass when credentials are absent.
    """
    nin = normalize_nin(raw_nin)
    if not _UG_STRICT_NIN_RE.fullmatch(nin):
        return {
            "ok": False,
            "verified": False,
            "status": "REJECTED",
            "nin": nin,
            "message": (
                "Invalid Uganda NIN format. Enter a 14-character NIN starting with "
                "CM, CF, PM, or PF and your 2-digit birth year (e.g. CM90012104ABCD)."
            ),
        }

    api_url = (getattr(settings, "NIRA_API_URL", "") or "").strip()
    api_key = (getattr(settings, "NIRA_API_KEY", "") or "").strip()
    if api_url and api_key:
        try:
            resp = requests.post(
                api_url,
                json={"nin": nin, "full_name": (full_name or "").strip()},
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                timeout=12,
            )
            data = resp.json() if resp.content else {}
            matched = bool(data.get("verified") or data.get("match"))
            if resp.ok and matched:
                return {
                    "ok": True,
                    "verified": True,
                    "status": "NIRA_VERIFIED",
                    "nin": nin,
                    "message": "NIN verified against NIRA register.",
                }
            return {
                "ok": False,
                "verified": False,
                "status": "REJECTED",
                "nin": nin,
                "message": data.get("message") or "NIN did not match NIRA records. Check the number and name.",
            }
        except Exception:
            logger.exception("NIRA verification lookup failed for NIN %s...", nin[:4])
            return {
                "ok": True,
                "verified": False,
                "status": "FORMAT_VALID",
                "nin": nin,
                "message": (
                    "NIN format valid, but NIRA gateway could not be reached right now. "
                    "Saved for manual Stage 2 ID review."
                ),
            }

    return {
        "ok": True,
        "verified": False,
        "status": "FORMAT_VALID",
        "nin": nin,
        "message": (
            "NIN format valid (14-char Uganda NIN). Automated NIRA lookup requires corporate "
            "API onboarding — your National ID will be verified manually during Stage 2 review."
        ),
    }


def allocate_school_prefix(school_name: str) -> str:
    """Allocates a unique 3-character uppercase prefix (e.g. ARI) for a new School."""
    from .models import School

    letters = "".join(ch for ch in (school_name or "").upper() if ch.isalpha())
    base = (letters[:3] or "SCH").ljust(3, "X")
    if not School.objects.filter(code_prefix=base).exists():
        return base
    for idx in range(1, 100):
        candidate = f"{base[:2]}{idx % 10}" if idx < 10 else f"{base[0]}{idx:02d}"
        if not School.objects.filter(code_prefix=candidate).exists():
            return candidate
    return f"S{uuid.uuid4().hex[:4].upper()}"


def approve_onboarding_request(req, reviewer, *, request=None, review_notes: str = ""):
    """
    Approves a KYC Stage 1 SchoolOnboardingRequest, creates its School record
    if missing, sends the signed 14-day Stage 2 KYC setup email, and logs audit trail.
    Returns (school, created_bool, stage2_url).
    """
    from .models import AuditLog, School

    now = timezone.now()
    school = School.objects.filter(name__iexact=req.school_name).first()
    created = False
    if school is None:
        school = School.objects.create(
            name=req.school_name,
            code_prefix=allocate_school_prefix(req.school_name),
        )
        created = True

    req.status = "APPROVED"
    req.reviewed_by = reviewer
    req.reviewed_at = now
    update_fields = ["status", "reviewed_by", "reviewed_at"]
    if review_notes:
        req.review_notes = review_notes[:1000]
        update_fields.append("review_notes")
    req.save(update_fields=update_fields)

    token = make_stage2_token(req.id)
    stage2_path = f"/schools/onboarding/stage2/{token}/"
    try:
        stage2_url = request.build_absolute_uri(stage2_path) if request is not None else stage2_path
    except Exception:
        stage2_url = stage2_path

    if req.contact_email:
        send_mail(
            subject=f"CanteenPay Uganda — {req.school_name} Approved (Complete Stage 2 Bank Setup)",
            message=(
                f"Hello {req.contact_name},\n\n"
                f"Your school onboarding request for {req.school_name} has been approved.\n"
                f"Assigned CanteenPay Code Prefix: {school.code_prefix}\n\n"
                f"Please complete Stage 2 KYC (settlement bank account & school licence upload) "
                f"within 14 days using this secure link:\n{stage2_url}\n\n"
                f"Thank you,\nCanteenPay Uganda Onboarding Team"
            ),
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@canteenpay.ug"),
            recipient_list=[req.contact_email],
            fail_silently=True,
        )

    AuditLog.objects.create(
        actor=reviewer,
        school=school,
        action="KYC_APPROVED",
        target_ref=str(req.id)[:8].upper(),
        details=f"Approved onboarding for {req.school_name} (MoE {req.moe_reg_no}, NIN {req.contact_nid}).",
    )
    return school, created, stage2_url


def decline_onboarding_request(req, reviewer, *, review_notes: str = ""):
    """Declines a SchoolOnboardingRequest with optional notes, emails contact, and logs AuditLog."""
    from .models import AuditLog

    req.status = "DECLINED"
    req.reviewed_by = reviewer
    req.reviewed_at = timezone.now()
    update_fields = ["status", "reviewed_by", "reviewed_at"]
    if review_notes:
        req.review_notes = review_notes[:1000]
        update_fields.append("review_notes")
    req.save(update_fields=update_fields)
    if req.contact_email:
        reason_line = f"\nReviewer Notes: {review_notes}\n" if review_notes else "\n"
        send_mail(
            subject=f"CanteenPay Uganda — Update on {req.school_name} Onboarding",
            message=(
                f"Hello {req.contact_name},\n\n"
                f"Your school onboarding application for {req.school_name} could not be approved at this stage.\n"
                f"{reason_line}\n"
                f"You may submit an updated application with verified details at any time.\n\n"
                f"Thank you,\nCanteenPay Uganda Onboarding Team"
            ),
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@canteenpay.ug"),
            recipient_list=[req.contact_email],
            fail_silently=True,
        )
    AuditLog.objects.create(
        actor=reviewer,
        action="KYC_DECLINED",
        target_ref=str(req.id)[:8].upper(),
        details=f"Declined onboarding for {req.school_name}. {review_notes}".strip(),
    )
