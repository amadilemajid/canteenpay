import logging
import re
import requests
from django.conf import settings
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner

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
