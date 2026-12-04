import logging
from django.conf import settings
from django.core.mail import send_mail

from .models import AuditLog, Notification

logger = logging.getLogger(__name__)


def record_audit(
    *,
    action: str,
    target_type: str,
    actor=None,
    target_id: str = "",
    target_employee=None,
    target_date=None,
    week_start_date=None,
    previous_status: str = "",
    new_status: str = "",
    previous_data: dict | None = None,
    new_data: dict | None = None,
    details: str = "",
) -> AuditLog:
    """Enregistre de manière immuable un événement dans le journal d'audit."""
    actor_username = ""
    if actor is not None and getattr(actor, "is_authenticated", True):
        actor_username = getattr(actor, "username", str(actor))
    else:
        actor = None

    return AuditLog.objects.create(
        actor=actor,
        actor_username=actor_username,
        action=action,
        target_type=target_type,
        target_id=str(target_id) if target_id else "",
        target_employee=target_employee,
        target_date=target_date,
        week_start_date=week_start_date,
        previous_status=previous_status or "",
        new_status=new_status or "",
        previous_data=previous_data or {},
        new_data=new_data or {},
        details=details or "",
    )


def create_notification(
    *,
    recipient,
    category: str,
    title: str,
    message: str,
    link_url: str = "",
) -> Notification:
    """Crée une notification applicative et envoie optionnellement un e-mail non bloquant."""
    notif = Notification.objects.create(
        recipient=recipient,
        category=category,
        title=title,
        message=message,
        link_url=link_url,
    )
    if (
        getattr(settings, "EMAIL_NOTIFICATIONS_ENABLED", False)
        and getattr(recipient, "email", "")
        and getattr(recipient, "email_notifications", False)
    ):
        try:
            send_mail(
                subject=f"[Smart Telework] {title}",
                message=message,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[recipient.email],
                fail_silently=True,
            )
        except Exception:
            logger.exception("Échec d'envoi d'e-mail de notification à %s", recipient.username)
    return notif


def notify_employees(
    recipients,
    *,
    category: str,
    title: str,
    message: str,
    link_url: str = "",
) -> list[Notification]:
    """Envoie une notification applicative à plusieurs collaborateurs."""
    created = []
    for recipient in recipients:
        if getattr(recipient, "is_active", True):
            created.append(
                create_notification(
                    recipient=recipient,
                    category=category,
                    title=title,
                    message=message,
                    link_url=link_url,
                )
            )
    return created
