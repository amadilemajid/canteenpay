import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.db.models import Q

from .models import Notification, NotificationRead

logger = logging.getLogger(__name__)


def notify_school(
    school,
    *,
    category: str,
    title: str,
    body: str = "",
    link_url: str = "",
    target_role: str = "BURSAR_HEAD",
):
    """Creates an in-app notification scoped to a school's staff role."""
    if school is None:
        return None
    try:
        return Notification.objects.create(
            school=school,
            target_role=target_role,
            category=category,
            title=title[:140],
            body=body,
            link_url=link_url[:240],
        )
    except Exception:
        logger.exception("Failed creating school notification (%s)", category)
        return None


def notify_platform_admins(
    *,
    category: str,
    title: str,
    body: str = "",
    link_url: str = "",
    email_subject: str = "",
    email_body: str = "",
):
    """Creates a platform-admin notification and optionally emails active superusers."""
    notif = None
    try:
        notif = Notification.objects.create(
            school=None,
            target_role="PLATFORM_ADMIN",
            category=category,
            title=title[:140],
            body=body,
            link_url=link_url[:240],
        )
    except Exception:
        logger.exception("Failed creating platform admin notification (%s)", category)

    if email_subject:
        try:
            UserModel = get_user_model()
            recipients = list(
                UserModel.objects.filter(is_superuser=True, is_active=True)
                .exclude(email="")
                .values_list("email", flat=True)
            )
            if recipients:
                send_mail(
                    subject=email_subject,
                    message=email_body or body or title,
                    from_email=getattr(
                        settings, "DEFAULT_FROM_EMAIL", "noreply@canteenpay.ug"
                    ),
                    recipient_list=recipients,
                    fail_silently=True,
                )
        except Exception:
            logger.exception("Failed emailing platform admins (%s)", category)
    return notif


def visible_notifications_for_user(user):
    """Returns Notification queryset scoped strictly to the user's role and school."""
    if not user or not user.is_authenticated:
        return Notification.objects.none()

    profile = getattr(user, "staff_profile", None)
    if user.is_superuser:
        if profile is not None and profile.school_id is not None:
            return Notification.objects.filter(
                Q(school_id=profile.school_id) | Q(target_role="PLATFORM_ADMIN")
            )
        return Notification.objects.all()

    if not user.is_staff:
        return Notification.objects.none()

    if profile is not None and profile.school_id is not None:
        if profile.role == "CANTEEN":
            allowed_roles = ["ALL_SCHOOL"]
        elif profile.role == "BURSAR":
            allowed_roles = ["ALL_SCHOOL", "BURSAR_HEAD"]
        else:
            allowed_roles = ["ALL_SCHOOL", "BURSAR_HEAD", "HEADTEACHER"]
        return Notification.objects.filter(
            school_id=profile.school_id, target_role__in=allowed_roles
        )

    # Legacy staff account without StaffProfile: sees non-platform school alerts
    return Notification.objects.exclude(target_role="PLATFORM_ADMIN")


def unread_notifications_for_user(user):
    return visible_notifications_for_user(user).exclude(reads__user=user)


def mark_notifications_read(user, notification_ids=None) -> int:
    """Marks either specific notification IDs or all visible unread alerts as read for user."""
    if not user or not user.is_authenticated:
        return 0
    qs = unread_notifications_for_user(user)
    if notification_ids is not None:
        qs = qs.filter(pk__in=notification_ids)
    ids = list(qs.values_list("pk", flat=True)[:200])
    if not ids:
        return 0
    NotificationRead.objects.bulk_create(
        [NotificationRead(notification_id=nid, user=user) for nid in ids],
        ignore_conflicts=True,
    )
    return len(ids)
