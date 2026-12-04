from apps.audit.models import Notification
from apps.telework.services.time_utils import format_day_full_fr, get_now


def navigation_context(request):
    """Fournit la date du jour (Europe/Brussels) et les notifications non lues à toutes les vues."""
    now = get_now()
    unread_count = 0
    recent_notifications = []
    if getattr(request, "user", None) and request.user.is_authenticated:
        unread_qs = Notification.objects.filter(recipient=request.user, is_read=False)
        unread_count = unread_qs.count()
        recent_notifications = list(
            Notification.objects.filter(recipient=request.user)[:5]
        )
    return {
        "current_now_brussels": now,
        "current_date_fr": f"{now:%d/%m/%Y}",
        "current_date_full_fr": format_day_full_fr(now.date()),
        "unread_notifications_count": unread_count,
        "recent_notifications": recent_notifications,
    }
