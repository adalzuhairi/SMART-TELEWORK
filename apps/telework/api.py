from datetime import date, timedelta
import hmac
import os

from django.db import connection
from django.http import JsonResponse
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from apps.accounts.models import Employee
from apps.telework.models import Absence, PublicHoliday, Reservation
from apps.telework.services import (
    BusinessRuleError,
    cancel_reservation,
    create_reservation,
    get_week_overview,
    release_priority_manually,
    settle_pending_reservations_for_date,
)
from apps.telework.services.time_utils import BRUSSELS_TZ, format_date_fr, get_now, get_today, get_week_start


@api_view(["GET"])
@permission_classes([AllowAny])
def health_check(request):
    """Point de terminaison Health Check pour Render."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        return JsonResponse({"status": "ok", "database": "connected"}, status=200)
    except Exception as exc:
        return JsonResponse({"status": "error", "detail": str(exc)}, status=503)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def calendar_events_api(request):
    """Retourne les événements FullCalendar (réservations, jours fériés, absences)."""
    start_str = request.GET.get("start", "")[:10]
    end_str = request.GET.get("end", "")[:10]
    try:
        start_date = date.fromisoformat(start_str) if start_str else get_week_start(get_today())
        end_date = date.fromisoformat(end_str) if end_str else (start_date + timedelta(days=30))
    except ValueError:
        return Response({"detail": "Plage de dates invalide."}, status=status.HTTP_400_BAD_REQUEST)

    events = []
    reservations = (
        Reservation.objects.filter(
            date__gte=start_date,
            date__lte=end_date,
            status__in=[Reservation.Status.CONFIRMED, Reservation.Status.PENDING],
        )
        .select_related("employee")
        .order_by("date", "status", "employee__rotation_order")
    )
    for res in reservations:
        is_pending = res.status == Reservation.Status.PENDING
        events.append(
            {
                "id": f"res-{res.pk}",
                "title": (
                    f"{res.employee.get_display_name()} (En attente)"
                    if is_pending
                    else f"{res.employee.get_display_name()} (Télétravail)"
                ),
                "start": res.date.isoformat(),
                "allDay": True,
                "backgroundColor": "#F59E0B" if is_pending else res.employee.color_hex,
                "borderColor": "#D97706" if is_pending else res.employee.color_hex,
                "textColor": "#FFFFFF",
                "extendedProps": {
                    "type": "reservation",
                    "status": res.status,
                    "reservationId": res.pk,
                    "employeeId": res.employee_id,
                    "employeeName": res.employee.get_display_name(),
                    "dateFr": format_date_fr(res.date),
                },
            }
        )

    holidays = PublicHoliday.objects.filter(date__gte=start_date, date__lte=end_date)
    for h in holidays:
        events.append(
            {
                "id": f"hol-{h.pk}",
                "title": f"Férié : {h.name}",
                "start": h.date.isoformat(),
                "allDay": True,
                "backgroundColor": "#EF4444",
                "borderColor": "#DC2626",
                "textColor": "#FFFFFF",
                "extendedProps": {"type": "holiday", "dateFr": format_date_fr(h.date)},
            }
        )

    absences = Absence.objects.filter(
        is_active=True,
        start_date__lte=end_date,
        end_date__gte=start_date,
    ).select_related("employee")
    for ab in absences:
        # FullCalendar end date for allDay is exclusive -> +1 day
        from datetime import timedelta

        events.append(
            {
                "id": f"abs-{ab.pk}",
                "title": f"Absent : {ab.employee.get_display_name()}",
                "start": ab.start_date.isoformat(),
                "end": (ab.end_date + timedelta(days=1)).isoformat(),
                "allDay": True,
                "backgroundColor": "#F59E0B",
                "borderColor": "#D97706",
                "textColor": "#1E293B",
                "extendedProps": {"type": "absence"},
            }
        )

    return Response(events)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_reservation_api(request):
    """API de création de réservation validée côté serveur et protégée par PostgreSQL."""
    date_str = request.data.get("date", "")
    employee_id = request.data.get("employee_id")
    notes = request.data.get("notes", "")

    try:
        target_date = date.fromisoformat(date_str)
    except (TypeError, ValueError):
        return Response(
            {"detail": "Format de date invalide (attendu YYYY-MM-DD)."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if employee_id:
        employee = Employee.objects.filter(pk=employee_id).first()
        if not employee:
            return Response({"detail": "Collaborateur introuvable."}, status=status.HTTP_404_NOT_FOUND)
    else:
        employee = request.user

    try:
        res = create_reservation(
            employee=employee,
            target_date=target_date,
            actor=request.user,
            notes=notes,
        )
    except BusinessRuleError as exc:
        code_status = status.HTTP_403_FORBIDDEN if exc.code == "UNAUTHORIZED" else status.HTTP_400_BAD_REQUEST
        return Response({"code": exc.code, "detail": exc.message}, status=code_status)

    cutoff_str = (
        res.arbitration_cutoff_at.astimezone(BRUSSELS_TZ).strftime("%d/%m/%Y %H:%M")
        if res.arbitration_cutoff_at
        else None
    )
    detail_msg = (
        f"Demande mise en attente d'arbitrage pour le {format_date_fr(res.date)} (clôture le {cutoff_str})."
        if res.status == Reservation.Status.PENDING
        else f"Réservation confirmée pour le {format_date_fr(res.date)}."
    )
    return Response(
        {
            "id": res.pk,
            "date": res.date.isoformat(),
            "date_fr": format_date_fr(res.date),
            "employee": res.employee.get_display_name(),
            "status": res.status,
            "arbitration_cutoff_at": cutoff_str,
            "detail": detail_msg,
        },
        status=status.HTTP_201_CREATED,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def cancel_reservation_api(request, pk: int):
    reason = request.data.get("reason", "")
    try:
        res = cancel_reservation(reservation_id=pk, actor=request.user, reason=reason)
    except BusinessRuleError as exc:
        code_status = status.HTTP_403_FORBIDDEN if exc.code == "UNAUTHORIZED" else status.HTTP_400_BAD_REQUEST
        return Response({"code": exc.code, "detail": exc.message}, status=code_status)

    return Response(
        {
            "id": res.pk,
            "status": res.status,
            "detail": f"La réservation du {format_date_fr(res.date)} a été annulée.",
        }
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def release_priority_api(request, week_start: str):
    try:
        target_week = date.fromisoformat(week_start)
    except ValueError:
        return Response({"detail": "Date de semaine invalide."}, status=status.HTTP_400_BAD_REQUEST)

    reason = request.data.get("reason", "")
    try:
        rotation = release_priority_manually(
            week_start=target_week,
            actor=request.user,
            reason=reason,
        )
    except BusinessRuleError as exc:
        code_status = status.HTTP_403_FORBIDDEN if exc.code == "UNAUTHORIZED" else status.HTTP_400_BAD_REQUEST
        return Response({"code": exc.code, "detail": exc.message}, status=code_status)

    return Response(
        {
            "week_start": rotation.week_start_date.isoformat(),
            "status": rotation.status,
            "detail": "La priorité hebdomadaire a été libérée.",
        }
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def week_overview_api(request, week_start: str):
    try:
        target_week = date.fromisoformat(week_start)
    except ValueError:
        return Response({"detail": "Date de semaine invalide."}, status=status.HTTP_400_BAD_REQUEST)

    try:
        overview = get_week_overview(target_week)
    except BusinessRuleError as exc:
        return Response({"code": exc.code, "detail": exc.message}, status=status.HTTP_400_BAD_REQUEST)

    return Response(
        {
            "week_start": overview["week_start"].isoformat(),
            "iso_week": overview["iso_week"],
            "iso_year": overview["iso_year"],
            "priority_employee": overview["rotation"].priority_employee.get_display_name(),
            "priority_status": overview["effective_status"],
            "priority_status_label": overview["effective_status_label"],
            "deadline": overview["deadline_local"].strftime("%d/%m/%Y %H:%M"),
            "booking_opens_at": overview["booking_opens_at_local"].strftime("%d/%m/%Y %H:%M"),
            "booking_closes_at": overview["booking_closes_at_local"].strftime("%d/%m/%Y %H:%M"),
            "is_booking_window_open": overview["is_booking_window_open"],
            "holiday_quota_policy": overview["config"].holiday_quota_policy,
            "days": [
                {
                    "date": d["date"].isoformat(),
                    "date_fr": format_date_fr(d["date"]),
                    "weekday": d["weekday_name"],
                    "occupied": d["occupied"],
                    "max_capacity": d["max_capacity"],
                    "remaining": d["remaining"],
                    "is_blocked": d["is_blocked"],
                    "is_full": d["is_full"],
                    "pending_count": d["pending_count"],
                    "requires_arbitration": d["requires_arbitration"],
                    "employees": [
                        {
                            "id": r.employee_id,
                            "name": r.employee.get_display_name(),
                            "color": r.employee.color_hex,
                        }
                        for r in d["reservations"]
                    ],
                }
                for d in overview["days"]
            ],
        }
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def cron_settle_pending_api(request):
    """
    Point de terminaison optionnel sécurisé par CRON_SECRET permettant de déclencher
    le règlement d'arbitrage PENDING à heure fixe (ex. J-1 14:00 via cron externe).
    """
    expected_secret = os.environ.get("CRON_SECRET", "").strip()
    if not expected_secret:
        return Response(
            {"detail": "CRON_SECRET non configuré sur le serveur."},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    auth_header = request.META.get("HTTP_AUTHORIZATION", "").strip()
    provided_token = (
        auth_header[7:].strip()
        if auth_header.lower().startswith("bearer ")
        else request.META.get("HTTP_X_CRON_SECRET", "").strip()
    )
    if not provided_token or not hmac.compare_digest(provided_token, expected_secret):
        return Response({"detail": "Jeton invalide."}, status=status.HTTP_403_FORBIDDEN)

    now = get_now()
    pending_dates = list(
        Reservation.objects.filter(status=Reservation.Status.PENDING)
        .values_list("date", flat=True)
        .distinct()
        .order_by("date")
    )
    settled = []
    for d in pending_dates:
        res = settle_pending_reservations_for_date(d, now=now)
        if res["settled"]:
            settled.append(
                {
                    "date": d.isoformat(),
                    "promoted": [r.employee.get_display_name() for r in res["promoted"]],
                    "rejected": [r.employee.get_display_name() for r in res["rejected"]],
                }
            )
    return Response({"checked_dates": len(pending_dates), "settled": settled}, status=status.HTTP_200_OK)
