from .notification_service import unread_notifications_for_user


def staff_notifications(request):
    """Injects unread notification count & top 6 alerts for authenticated staff topbar bell."""
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated or not (user.is_staff or user.is_superuser):
        return {
            "unread_notifications_count": 0,
            "recent_unread_notifications": [],
        }
    unread_qs = unread_notifications_for_user(user)
    return {
        "unread_notifications_count": unread_qs.count(),
        "recent_unread_notifications": list(unread_qs[:6]),
    }
