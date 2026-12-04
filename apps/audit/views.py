from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from apps.accounts.models import Employee

from .models import AuditLog, Notification


@login_required
def history_view(request):
    """Historique filtrable des réservations et actions d'audit."""
    qs = AuditLog.objects.select_related("actor", "target_employee")
    if not request.user.is_admin_role:
        qs = qs.filter(Q(target_employee=request.user) | Q(actor=request.user))

    query = request.GET.get("q", "").strip()
    action_filter = request.GET.get("action", "").strip()
    employee_filter = request.GET.get("employee", "").strip()
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()

    if query:
        qs = qs.filter(
            Q(details__icontains=query)
            | Q(actor_username__icontains=query)
            | Q(target_employee__display_name__icontains=query)
            | Q(target_employee__username__icontains=query)
        )
    if action_filter:
        qs = qs.filter(action=action_filter)
    if employee_filter and request.user.is_admin_role:
        qs = qs.filter(Q(target_employee_id=employee_filter) | Q(actor_id=employee_filter))
    if date_from:
        qs = qs.filter(created_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(created_at__date__lte=date_to)

    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    context = {
        "page_obj": page_obj,
        "action_choices": AuditLog.Action.choices,
        "employees": Employee.objects.filter(is_active=True).order_by("rotation_order", "display_name"),
        "filters": {
            "q": query,
            "action": action_filter,
            "employee": employee_filter,
            "date_from": date_from,
            "date_to": date_to,
        },
        "active_nav": "history",
    }
    return render(request, "audit/history.html", context)


@login_required
def notifications_view(request):
    """Liste des notifications de l'utilisateur connecté."""
    notifications = Notification.objects.filter(recipient=request.user)
    return render(
        request,
        "audit/notifications.html",
        {"notifications": notifications, "active_nav": "notifications"},
    )


@login_required
@require_POST
def mark_notification_read(request, pk):
    notif = get_object_or_404(Notification, pk=pk, recipient=request.user)
    notif.is_read = True
    notif.save(update_fields=["is_read"])
    raw_next = request.POST.get("next", "")
    if raw_next and url_has_allowed_host_and_scheme(
        raw_next,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(raw_next)
    return redirect("audit:notifications")


@login_required
@require_POST
def mark_all_notifications_read(request):
    Notification.objects.filter(recipient=request.user, is_read=False).update(is_read=True)
    messages.success(request, "Toutes vos notifications ont été marquées comme lues.")
    return redirect("audit:notifications")
