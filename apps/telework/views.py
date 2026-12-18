from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.tokens import default_token_generator
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import url_has_allowed_host_and_scheme, urlsafe_base64_encode
from django.views.decorators.http import require_POST

from apps.accounts.decorators import admin_required
from apps.accounts.forms import EmployeeAdminCreateForm, EmployeeAdminUpdateForm
from apps.accounts.models import Employee
from apps.accounts.services import (
    AccountRuleError,
    ensure_not_last_active_superuser_removed,
    invalidate_user_sessions,
    toggle_employee_active_status,
)
from apps.audit.models import AuditLog
from apps.audit.services import record_audit
from apps.telework.forms import (
    AbsenceDeclareForm,
    PublicHolidayForm,
    RotationConfigurationForm,
    RotationOverrideForm,
    SelfLeaveForm,
)
from apps.telework.models import Absence, PublicHoliday, Reservation, WeeklyRotation
from apps.telework.services import (
    AbsenceConflictError,
    BusinessRuleError,
    HolidayConflictError,
    cancel_own_leave,
    cancel_reservation,
    create_public_holiday,
    create_reservation,
    declare_absence,
    declare_own_leave,
    ensure_weekly_rotation,
    get_effective_rotation_status,
    get_employee_week_leave_profile,
    get_equity_dashboard_data,
    get_or_create_active_config,
    get_rotation_order,
    get_week_overview,
    modify_reservation,
    override_weekly_rotation,
    rank_candidates_for_date,
    release_priority_manually,
    remove_employee_from_rotation,
    settle_pending_reservations_for_date,
    sync_employee_rotation_membership,
    update_own_leave,
    update_rotation_configuration,
)
from apps.telework.services.leave_service import find_pending_leave_impacts
from apps.telework.services.export_service import (
    export_monthly_planning_pdf,
    export_reservations_excel,
    export_weekly_planning_pdf,
)
from apps.telework.services.time_utils import BRUSSELS_TZ, format_date_fr, get_now, get_today, get_week_start


def _safe_redirect_target(request, fallback_url_name: str) -> str:
    raw = (request.POST.get("next") or "").strip()
    if raw and url_has_allowed_host_and_scheme(
        raw,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return raw
    return reverse(fallback_url_name)


def _parse_week_param(request) -> date:
    raw = request.GET.get("week", "").strip()
    if raw:
        try:
            return get_week_start(date.fromisoformat(raw))
        except ValueError:
            pass
    return get_week_start(get_today())


def _enrich_week_days(overview: dict, user: Employee, leave_profile: dict, *, include_equity: bool = False) -> dict:
    """Construit l'état enrichi par jour (droits, blocages, réservations confirmées/PENDING) sans dupliquer les règles."""
    user_week_reservations = [
        r for r in overview["reservations"] if r.employee_id == user.pk
    ]
    user_week_pending = [
        r for r in overview["pending_reservations"] if r.employee_id == user.pk
    ]
    user_booked_dates = {r.date for r in user_week_reservations}
    user_pending_dates = {r.date for r in user_week_pending}
    user_absent_dates = set(leave_profile["leave_days"])
    user_adjacent_forbidden_dates = set(leave_profile["adjacent_forbidden_days"])

    priority_blocks_user = (
        not overview["rotation"].is_priority_released
        and overview["effective_status"] == WeeklyRotation.Status.ACTIVE
        and user.pk != overview["rotation"].priority_employee_id
    )
    effective_weekly_limit = min(overview["weekly_limit"], leave_profile["allowed_weekly_quota"])
    weekly_limit_reached = len(user_week_reservations) >= effective_weekly_limit

    enriched_days = []
    for d in overview["days"]:
        reason = ""
        can_book = True
        if d["is_past"]:
            can_book = False
            reason = "Date passée"
        elif overview["is_week_already_started"]:
            can_book = False
            reason = "Semaine déjà commencée"
        elif overview["is_before_booking_open"]:
            can_book = False
            reason = f"Ouvre le {overview['booking_opens_at_local']:%d/%m/%Y}"
        elif d["is_blocked"]:
            can_book = False
            reason = f"Jour férié ({d['holiday'].name})"
        elif d["date"] in user_absent_dates:
            can_book = False
            reason = "Congé déclaré"
        elif leave_profile["allowed_weekly_quota"] == 0:
            can_book = False
            if leave_profile["leave_count"] >= 2:
                reason = "Aucun télétravail (2+ jours de congé)"
            else:
                reason = "Aucun télétravail (jours fériés)"
        elif d["date"] in user_adjacent_forbidden_dates:
            can_book = False
            reason = "Jour adjacent au congé (interdit)"
        elif d["date"] in user_booked_dates:
            can_book = False
            reason = "Déjà réservé"
        elif d["date"] in user_pending_dates:
            can_book = False
            reason = "En attente d'arbitrage"
        elif priority_blocks_user:
            can_book = False
            reason = f"Priorité active pour {overview['rotation'].priority_employee.get_display_name()}"
        elif weekly_limit_reached:
            can_book = False
            reason = "Limite hebdomadaire atteinte"
        elif d["is_full"]:
            can_book = False
            reason = "Complet"

        equity_info = None
        if include_equity and can_book and user.is_in_rotation:
            ranking = rank_candidates_for_date(d["date"], candidates=overview["team_employees"])
            equity_info = next((r for r in ranking if r["employee"].pk == user.pk), None)

        user_res = next((r for r in d["reservations"] if r.employee_id == user.pk), None)
        user_pending_res = next(
            (r for r in d["pending_reservations"] if r.employee_id == user.pk),
            None,
        )
        enriched_days.append(
            {
                **d,
                "can_book": can_book,
                "disabled_reason": reason,
                "user_reservation": user_res,
                "user_pending_reservation": user_pending_res,
                "equity_info": equity_info,
            }
        )

    return {
        "enriched_days": enriched_days,
        "user_week_reservations": user_week_reservations,
        "user_week_pending": user_week_pending,
        "user_booked_dates": user_booked_dates,
        "user_pending_dates": user_pending_dates,
        "priority_blocks_user": priority_blocks_user,
        "effective_weekly_limit": effective_weekly_limit,
        "user_booked_count": len(user_week_reservations),
        "user_pending_count": len(user_week_pending),
        "user_remaining_weekly": max(0, effective_weekly_limit - len(user_week_reservations)),
    }


@login_required
def dashboard_view(request):
    """Tableau de bord principal Smart Telework (semaine en cours + semaine ouverte à J-7)."""
    now = get_now()
    today = now.date()
    current_monday = get_week_start(today)
    open_monday = current_monday + timedelta(days=7)

    team_employees = get_rotation_order()
    if not team_employees:
        return render(
            request,
            "telework/dashboard.html",
            {
                "active_nav": "dashboard",
                "team_ready": False,
                "today": today,
            },
        )

    overview = get_week_overview(current_monday, now=now)
    leave_profile = get_employee_week_leave_profile(
        request.user,
        current_monday,
        config_max_days=overview["weekly_limit"],
        holiday_quota_policy=overview["config"].holiday_quota_policy,
    )
    user_week_reservations = [
        r for r in overview["reservations"] if r.employee_id == request.user.pk
    ]

    # Semaine ouverte à la réservation (1 semaine à l'avance)
    open_overview = get_week_overview(open_monday, now=now)
    open_leave_profile = get_employee_week_leave_profile(
        request.user,
        open_monday,
        config_max_days=open_overview["weekly_limit"],
        holiday_quota_policy=open_overview["config"].holiday_quota_policy,
    )
    open_state = _enrich_week_days(
        open_overview, request.user, open_leave_profile, include_equity=False
    )
    open_can_release_priority = (
        not open_overview["rotation"].is_priority_released
        and open_overview["is_booking_window_open"]
        and (
            request.user.pk == open_overview["rotation"].priority_employee_id
            or request.user.is_admin_role
        )
    )

    next_user_reservation = (
        Reservation.objects.filter(
            employee=request.user,
            status__in=[Reservation.Status.CONFIRMED, Reservation.Status.PENDING],
            date__gte=today,
        )
        .order_by("date", "status")
        .first()
    )

    priority_position = None
    for idx, emp in enumerate(team_employees, start=1):
        if emp.pk == request.user.pk:
            priority_position = idx
            break

    # Données Chart.js : jours réservés par collaborateur + occupation journalière
    chart_emp_labels = [emp.get_display_name() for emp in team_employees]
    chart_emp_counts = [overview["employee_counts"].get(emp.pk, 0) for emp in team_employees]
    chart_emp_colors = [emp.color_hex for emp in team_employees]
    chart_day_labels = [f"{d['weekday_name'][:3]} {d['date']:%d/%m}" for d in overview["days"]]
    chart_day_counts = [d["occupied"] for d in overview["days"]]

    can_release_priority = (
        not overview["rotation"].is_priority_released
        and (
            request.user.pk == overview["rotation"].priority_employee_id
            or request.user.is_admin_role
        )
    )

    effective_weekly_limit = min(overview["weekly_limit"], leave_profile["allowed_weekly_quota"])
    remaining_weekly = max(0, effective_weekly_limit - len(user_week_reservations))
    user_can_book_now = (
        request.user.is_active
        and overview["is_booking_window_open"]
        and remaining_weekly > 0
        and (
            overview["rotation"].is_priority_released
            or request.user.pk == overview["rotation"].priority_employee_id
        )
    )

    context = {
        "active_nav": "dashboard",
        "team_ready": True,
        "overview": overview,
        "open_overview": open_overview,
        "open_leave_profile": open_leave_profile,
        "open_enriched_days": open_state["enriched_days"],
        "open_user_booked_count": open_state["user_booked_count"],
        "open_user_pending_count": open_state["user_pending_count"],
        "open_effective_weekly_limit": open_state["effective_weekly_limit"],
        "open_user_remaining_weekly": open_state["user_remaining_weekly"],
        "open_priority_blocks_user": open_state["priority_blocks_user"],
        "open_can_release_priority": open_can_release_priority,
        "open_deadline_iso": open_overview["deadline_local"].isoformat(),
        "today": today,
        "user_week_reservations": user_week_reservations,
        "user_booked_dates": {r.date for r in user_week_reservations},
        "user_booked_count": len(user_week_reservations),
        "effective_weekly_limit": effective_weekly_limit,
        "user_remaining_weekly": remaining_weekly,
        "user_can_book_now": user_can_book_now,
        "next_user_reservation": next_user_reservation,
        "priority_position": priority_position,
        "team_size": len(team_employees),
        "can_release_priority": can_release_priority,
        "deadline_iso": overview["deadline_local"].isoformat(),
        "chart_data": {
            "employeeLabels": chart_emp_labels,
            "employeeCounts": chart_emp_counts,
            "employeeColors": chart_emp_colors,
            "dayLabels": chart_day_labels,
            "dayCounts": chart_day_counts,
            "maxDaily": overview["config"].max_employees_per_day,
            "maxWeekly": overview["weekly_limit"],
        },
    }
    return render(request, "telework/dashboard.html", context)


@login_required
def planning_view(request):
    """Planning hebdomadaire interactif (vue matrice équipe + FullCalendar)."""
    week_start = _parse_week_param(request)
    team_employees = get_rotation_order()
    if not team_employees:
        messages.info(request, "Configurez d'abord les collaborateurs de l'équipe dans l'administration.")
        if request.user.is_admin_role:
            return redirect("telework:admin_dashboard")
        return redirect("telework:dashboard")

    overview = get_week_overview(week_start)
    prev_week = week_start - timedelta(days=7)
    next_week = week_start + timedelta(days=7)
    current_week = get_week_start(get_today())

    # Matrice collaborateur x jour
    matrix_rows = []
    for emp in overview["team_employees"]:
        cells = []
        for day_info in overview["days"]:
            res = next((r for r in day_info["reservations"] if r.employee_id == emp.pk), None)
            pending_res = next(
                (r for r in day_info["pending_reservations"] if r.employee_id == emp.pk),
                None,
            )
            is_absent = any(a.employee_id == emp.pk for a in day_info["absences"])
            cells.append(
                {
                    "day": day_info,
                    "reservation": res,
                    "pending_reservation": pending_res,
                    "is_absent": is_absent,
                }
            )
        matrix_rows.append(
            {
                "employee": emp,
                "cells": cells,
                "week_count": overview["employee_counts"].get(emp.pk, 0),
                "is_priority": emp.pk == overview["rotation"].priority_employee_id,
            }
        )

    context = {
        "active_nav": "planning",
        "overview": overview,
        "matrix_rows": matrix_rows,
        "prev_week": prev_week,
        "next_week": next_week,
        "current_week": current_week,
        "is_current_week": week_start == current_week,
    }
    return render(request, "telework/planning.html", context)


@login_required
def reservations_view(request):
    """Interface de réservation guidée et gestion des réservations personnelles."""
    now = get_now()
    today = now.date()
    raw_week = request.GET.get("week", "").strip()
    if raw_week:
        week_start = _parse_week_param(request)
    else:
        # Par défaut, affiche la semaine ouverte à la réservation (1 semaine à l'avance)
        week_start = get_week_start(today) + timedelta(days=7)
    team_employees = get_rotation_order()
    if not team_employees:
        return redirect("telework:dashboard")

    overview = get_week_overview(week_start, now=now)
    leave_profile = get_employee_week_leave_profile(
        request.user,
        week_start,
        config_max_days=overview["weekly_limit"],
        holiday_quota_policy=overview["config"].holiday_quota_policy,
    )
    state = _enrich_week_days(overview, request.user, leave_profile, include_equity=True)

    upcoming_reservations = (
        Reservation.objects.filter(
            employee=request.user,
            status__in=[Reservation.Status.CONFIRMED, Reservation.Status.PENDING],
            date__gte=today,
        )
        .order_by("date", "status")
    )
    past_reservations = (
        Reservation.objects.filter(employee=request.user)
        .exclude(
            status__in=[Reservation.Status.CONFIRMED, Reservation.Status.PENDING],
            date__gte=today,
        )
        .order_by("-date")[:20]
    )

    context = {
        "active_nav": "reservations",
        "overview": overview,
        "leave_profile": leave_profile,
        "effective_weekly_limit": state["effective_weekly_limit"],
        "enriched_days": state["enriched_days"],
        "prev_week": week_start - timedelta(days=7),
        "next_week": week_start + timedelta(days=7),
        "current_week": get_week_start(today),
        "open_week": get_week_start(today) + timedelta(days=7),
        "user_booked_count": state["user_booked_count"],
        "user_pending_count": state["user_pending_count"],
        "user_remaining_weekly": state["user_remaining_weekly"],
        "priority_blocks_user": state["priority_blocks_user"],
        "can_release_priority": (
            not overview["rotation"].is_priority_released
            and (
                request.user.pk == overview["rotation"].priority_employee_id
                or request.user.is_admin_role
            )
        ),
        "upcoming_reservations": upcoming_reservations,
        "past_reservations": past_reservations,
    }
    return render(request, "telework/reservations.html", context)


@login_required
@require_POST
def create_reservation_action(request):
    date_str = request.POST.get("date", "")
    notes = request.POST.get("notes", "")
    employee_id = request.POST.get("employee_id")
    next_url = _safe_redirect_target(request, "telework:reservations")

    try:
        target_date = date.fromisoformat(date_str)
    except ValueError:
        messages.error(request, "Date de réservation invalide.")
        return redirect(next_url)

    employee = request.user
    if employee_id and request.user.is_admin_role:
        employee = get_object_or_404(Employee, pk=employee_id)

    try:
        res = create_reservation(
            employee=employee,
            target_date=target_date,
            actor=request.user,
            notes=notes,
        )
        if res.status == Reservation.Status.PENDING:
            cutoff_str = (
                res.arbitration_cutoff_at.astimezone(BRUSSELS_TZ).strftime("%d/%m/%Y à %H:%M")
                if res.arbitration_cutoff_at
                else ""
            )
            messages.info(
                request,
                (
                    f"Demande mise en attente d'arbitrage pour {res.employee.get_display_name()} "
                    f"le {format_date_fr(res.date)} (clôture le {cutoff_str})."
                ),
            )
        else:
            messages.success(
                request,
                f"Réservation confirmée pour {res.employee.get_display_name()} le {format_date_fr(res.date)}.",
            )
    except BusinessRuleError as exc:
        messages.error(request, exc.message)

    return redirect(next_url)


@login_required
@require_POST
def cancel_reservation_action(request, pk: int):
    reason = request.POST.get("reason", "")
    next_url = _safe_redirect_target(request, "telework:reservations")
    try:
        res = cancel_reservation(reservation_id=pk, actor=request.user, reason=reason)
        messages.success(
            request,
            f"La réservation du {format_date_fr(res.date)} a été annulée.",
        )
    except BusinessRuleError as exc:
        messages.error(request, exc.message)
    return redirect(next_url)


@login_required
@require_POST
def modify_reservation_action(request, pk: int):
    new_date_raw = request.POST.get("new_date", "").strip()
    notes = request.POST.get("notes", "")
    next_url = _safe_redirect_target(request, "telework:reservations")
    try:
        new_date = date.fromisoformat(new_date_raw)
    except ValueError:
        messages.error(request, "Nouvelle date invalide.")
        return redirect(next_url)

    try:
        res = modify_reservation(
            reservation_id=pk,
            new_date=new_date,
            actor=request.user,
            notes=notes,
        )
        if res.status == Reservation.Status.PENDING:
            messages.info(
                request,
                f"Réservation déplacée au {format_date_fr(res.date)} et placée en attente d'arbitrage.",
            )
        else:
            messages.success(
                request,
                f"Réservation déplacée au {format_date_fr(res.date)}.",
            )
    except BusinessRuleError as exc:
        messages.error(request, exc.message)
    return redirect(next_url)


@login_required
def my_leaves_view(request):
    """Espace personnel « Mes congés » : déclaration autonome, règles et suivi."""
    now = get_now()
    today = now.date()
    current_monday = get_week_start(today)
    next_monday = current_monday + timedelta(days=7)

    if request.method == "POST":
        form = SelfLeaveForm(request.POST)
        if form.is_valid():
            try:
                absence = declare_own_leave(
                    employee=request.user,
                    start_date=form.cleaned_data["start_date"],
                    end_date=form.cleaned_data["end_date"],
                    actor=request.user,
                    reason=form.cleaned_data["reason"],
                    now=now,
                )
                messages.success(
                    request,
                    f"Congé validé automatiquement du {format_date_fr(absence.start_date)} au {format_date_fr(absence.end_date)}.",
                )
                impacted_pending = find_pending_leave_impacts(
                    request.user,
                    start_date=absence.start_date,
                    end_date=absence.end_date,
                    today=today,
                    exclude_absence_id=absence.pk,
                )
                if impacted_pending:
                    dates_list = ", ".join(format_date_fr(r.date) for r in impacted_pending)
                    messages.warning(
                        request,
                        f"Attention : vos demandes en attente d'arbitrage du {dates_list} deviennent incompatibles avec ce congé et seront automatiquement écartées lors de l'arbitrage (vous pouvez aussi les retirer dans Réservations).",
                    )
                return redirect("telework:my_leaves")
            except AbsenceConflictError as exc:
                messages.error(request, exc.message)
            except BusinessRuleError as exc:
                messages.error(request, exc.message)
    else:
        form = SelfLeaveForm()

    active_leaves = list(
        Absence.objects.filter(employee=request.user, is_active=True).order_by("-start_date")
    )
    cancelled_leaves = list(
        Absence.objects.filter(employee=request.user, is_active=False).order_by("-start_date")[:10]
    )
    current_profile = get_employee_week_leave_profile(request.user, current_monday)
    next_profile = get_employee_week_leave_profile(request.user, next_monday)
    current_booked = Reservation.objects.filter(
        employee=request.user,
        week_start_date=current_monday,
        status=Reservation.Status.CONFIRMED,
    ).count()
    next_booked = Reservation.objects.filter(
        employee=request.user,
        week_start_date=next_monday,
        status=Reservation.Status.CONFIRMED,
    ).count()

    return render(
        request,
        "telework/my_leaves.html",
        {
            "active_nav": "my_leaves",
            "form": form,
            "active_leaves": active_leaves,
            "cancelled_leaves": cancelled_leaves,
            "current_profile": current_profile,
            "next_profile": next_profile,
            "current_remaining": max(0, current_profile["allowed_weekly_quota"] - current_booked),
            "next_remaining": max(0, next_profile["allowed_weekly_quota"] - next_booked),
            "today": today,
        },
    )


@login_required
def my_leave_edit_view(request, pk: int):
    """Modification d'un congé personnel par son propriétaire (ou un administrateur)."""
    absence = get_object_or_404(Absence, pk=pk)
    if absence.employee_id != request.user.pk and not request.user.is_admin_role:
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied("Vous ne pouvez modifier que vos propres congés.")

    if request.method == "POST":
        form = SelfLeaveForm(request.POST)
        if form.is_valid():
            try:
                updated = update_own_leave(
                    absence_id=absence.pk,
                    start_date=form.cleaned_data["start_date"],
                    end_date=form.cleaned_data["end_date"],
                    actor=request.user,
                    reason=form.cleaned_data["reason"],
                )
                messages.success(
                    request,
                    f"Congé mis à jour ({format_date_fr(updated.start_date)} → {format_date_fr(updated.end_date)}).",
                )
                impacted_pending = find_pending_leave_impacts(
                    updated.employee,
                    start_date=updated.start_date,
                    end_date=updated.end_date,
                    today=get_today(),
                    exclude_absence_id=updated.pk,
                )
                if impacted_pending:
                    dates_list = ", ".join(format_date_fr(r.date) for r in impacted_pending)
                    messages.warning(
                        request,
                        f"Attention : des demandes en attente d'arbitrage ({dates_list}) deviennent incompatibles avec ce congé et seront écartées lors de l'arbitrage.",
                    )
                return redirect("telework:my_leaves")
            except (AbsenceConflictError, BusinessRuleError) as exc:
                messages.error(request, exc.message)
    else:
        form = SelfLeaveForm(
            initial={
                "start_date": absence.start_date,
                "end_date": absence.end_date,
                "reason": absence.reason,
            }
        )

    return render(
        request,
        "telework/my_leave_edit.html",
        {"form": form, "absence": absence, "active_nav": "my_leaves"},
    )


@login_required
@require_POST
def my_leave_cancel_action(request, pk: int):
    try:
        absence = cancel_own_leave(absence_id=pk, actor=request.user)
        messages.success(
            request,
            f"Congé du {format_date_fr(absence.start_date)} au {format_date_fr(absence.end_date)} annulé.",
        )
    except BusinessRuleError as exc:
        if exc.code == "UNAUTHORIZED":
            from django.core.exceptions import PermissionDenied

            raise PermissionDenied(exc.message)
        messages.error(request, exc.message)
    return redirect("telework:my_leaves")


@login_required
@require_POST
def release_priority_action(request, week_start: str):
    next_url = _safe_redirect_target(request, "telework:dashboard")
    reason = request.POST.get("reason", "")
    try:
        target_week = date.fromisoformat(week_start)
        release_priority_manually(week_start=target_week, actor=request.user, reason=reason)
        messages.success(request, "La priorité hebdomadaire a bien été libérée pour toute l'équipe.")
    except (ValueError, BusinessRuleError) as exc:
        messages.error(request, getattr(exc, "message", str(exc)))
    return redirect(next_url)


@login_required
def rotation_view(request):
    """Page Rotation : ordre actuel, semaine en cours, tours passés, sautés et à venir."""
    now = get_now()
    today = now.date()
    current_monday = get_week_start(today)
    config = get_or_create_active_config()
    order = get_rotation_order(config)

    if not order:
        return render(
            request,
            "telework/rotation.html",
            {"active_nav": "rotation", "team_ready": False, "config": config},
        )

    current_rotation = ensure_weekly_rotation(current_monday, now=now)
    next_rotation = ensure_weekly_rotation(current_monday + timedelta(days=7), now=now)

    future_turns = []
    for offset in range(1, 9):
        ws = current_monday + timedelta(days=7 * offset)
        rot = ensure_weekly_rotation(ws, now=now)
        future_turns.append(
            {
                "rotation": rot,
                "effective_status": get_effective_rotation_status(rot, now=now),
                "effective_status_label": WeeklyRotation.Status(
                    get_effective_rotation_status(rot, now=now)
                ).label,
            }
        )

    past_turns = list(
        WeeklyRotation.objects.filter(week_start_date__lt=current_monday)
        .select_related("priority_employee", "released_by")
        .order_by("-week_start_date")[:12]
    )
    skipped_turns = list(
        WeeklyRotation.objects.filter(status=WeeklyRotation.Status.SKIPPED)
        .select_related("priority_employee")
        .order_by("-week_start_date")[:12]
    )

    context = {
        "active_nav": "rotation",
        "team_ready": True,
        "config": config,
        "order": order,
        "current_rotation": current_rotation,
        "current_status_label": WeeklyRotation.Status(
            get_effective_rotation_status(current_rotation, now=now)
        ).label,
        "next_rotation": next_rotation,
        "future_turns": future_turns,
        "past_turns": past_turns,
        "skipped_turns": skipped_turns,
    }
    return render(request, "telework/rotation.html", context)


@login_required
def help_view(request):
    """Centre d'aide et Foire Aux Questions (FAQ) reflétant la configuration active."""
    config = get_or_create_active_config()
    order = get_rotation_order(config)
    context = {
        "active_nav": "help",
        "config": config,
        "rotation_order_names": " → ".join(emp.get_display_name() for emp in order),
    }
    return render(request, "telework/help.html", context)


@admin_required
def admin_dashboard_view(request):
    """Espace complet d'administration Smart Telework."""
    now = get_now()
    today = now.date()
    config = get_or_create_active_config()
    employees = list(Employee.objects.all().order_by("rotation_order", "display_name", "username"))
    rotation_employees = get_rotation_order(config)
    holidays = list(PublicHoliday.objects.all().order_by("date"))
    absences = list(Absence.objects.select_related("employee", "declared_by").order_by("-start_date")[:20])
    recent_reservations = list(
        Reservation.objects.filter(
            status__in=[Reservation.Status.CONFIRMED, Reservation.Status.PENDING],
            date__gte=today - timedelta(days=7),
        )
        .select_related("employee")
        .order_by("date", "status", "employee__display_name")[:40]
    )
    upcoming_rotations = (
        [
            ensure_weekly_rotation(get_week_start(today) + timedelta(days=7 * i), now=now)
            for i in range(0, 6)
        ]
        if rotation_employees
        else []
    )

    # Liens d'invitation et conflits générés dans la session (affichage unique sécurisé)
    generated_invite = request.session.pop("generated_invite", None)
    absence_conflict = request.session.pop("absence_conflict", None)
    holiday_conflict = request.session.pop("holiday_conflict", None)

    pending_qs = (
        Reservation.objects.filter(status=Reservation.Status.PENDING)
        .select_related("employee")
        .order_by("date", "created_at")
    )
    pending_by_date: dict[date, list[Reservation]] = {}
    for pr in pending_qs:
        pending_by_date.setdefault(pr.date, []).append(pr)
    pending_arbitration_dates = [
        {
            "date": d,
            "count": len(items),
            "employees": [r.employee.get_display_name() for r in items],
            "cutoff": (
                items[0].arbitration_cutoff_at.astimezone(BRUSSELS_TZ)
                if items[0].arbitration_cutoff_at
                else None
            ),
        }
        for d, items in sorted(pending_by_date.items())
    ]

    config_form = RotationConfigurationForm(instance=config)
    holiday_form = PublicHolidayForm()
    absence_form = AbsenceDeclareForm()
    override_form = RotationOverrideForm(
        initial={"week_start_date": get_week_start(today)}
    )
    employee_create_form = EmployeeAdminCreateForm()

    equity_day_raw = request.GET.get("equity_day", "").strip()
    equity_day = int(equity_day_raw) if equity_day_raw in {"0", "1", "2", "3", "4"} else None
    equity_dashboard = get_equity_dashboard_data(reference_date=today, weekday=equity_day)

    context = {
        "active_nav": "admin",
        "config": config,
        "employees": employees,
        "rotation_employees": rotation_employees,
        "holidays": holidays,
        "absences": absences,
        "recent_reservations": recent_reservations,
        "upcoming_rotations": upcoming_rotations,
        "equity_dashboard": equity_dashboard,
        "config_form": config_form,
        "holiday_form": holiday_form,
        "absence_form": absence_form,
        "override_form": override_form,
        "employee_create_form": employee_create_form,
        "generated_invite": generated_invite,
        "absence_conflict": absence_conflict,
        "holiday_conflict": holiday_conflict,
        "pending_arbitration_dates": pending_arbitration_dates,
        "today": today,
    }
    return render(request, "telework/administration.html", context)


def _build_password_setup_link(request, user: Employee) -> str:
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    path = reverse("accounts:password_reset_confirm", kwargs={"uidb64": uid, "token": token})
    return request.build_absolute_uri(path)


@admin_required
@require_POST
def admin_employee_create(request):
    form = EmployeeAdminCreateForm(request.POST)
    if form.is_valid():
        user = form.save(commit=False)
        if user.role == Employee.Role.ADMIN:
            user.is_staff = True
            user.is_superuser = True
        else:
            user.is_staff = False
            user.is_superuser = False
        raw_pwd = form.cleaned_data.get("initial_password")
        if raw_pwd:
            user.set_password(raw_pwd)
            user.must_change_password = True
        else:
            user.set_unusable_password()
            user.must_change_password = True
        user.save()

        # Met à jour l'ordre de rotation actif si le collaborateur est inclus dans la rotation
        if user.is_in_rotation and user.is_active:
            config = get_or_create_active_config()
            current_ids = [e.pk for e in get_rotation_order(config)]
            if user.pk not in current_ids:
                current_ids.append(user.pk)
                update_rotation_configuration(
                    actor=request.user,
                    rotation_start_date=config.rotation_start_date,
                    max_days_per_week=config.max_days_per_week,
                    max_employees_per_day=config.max_employees_per_day,
                    priority_deadline_weekday=config.priority_deadline_weekday,
                    priority_deadline_time=config.priority_deadline_time,
                    ordered_employee_ids=current_ids,
                )

        record_audit(
            actor=request.user,
            action=AuditLog.Action.EMPLOYEE_CREATED,
            target_type="Employee",
            target_id=str(user.pk),
            target_employee=user,
            new_status="ACTIVE" if user.is_active else "INACTIVE",
            details=f"Compte collaborateur '{user.username}' ({user.get_display_name()}) créé.",
        )

        if not raw_pwd:
            link = _build_password_setup_link(request, user)
            request.session["generated_invite"] = {
                "username": user.username,
                "display_name": user.get_display_name(),
                "link": link,
            }
            messages.success(
                request,
                f"Collaborateur {user.get_display_name()} créé. Transmettez-lui son lien unique d'activation ci-dessous.",
            )
        else:
            messages.success(
                request,
                f"Collaborateur {user.get_display_name()} créé (changement de mot de passe requis à la première connexion).",
            )
    else:
        for field, errors in form.errors.items():
            for err in errors:
                messages.error(request, f"{field} : {err}")
    return redirect("telework:admin_dashboard")


@admin_required
def admin_employee_edit(request, pk: int):
    emp = get_object_or_404(Employee, pk=pk)
    if request.method == "POST":
        form = EmployeeAdminUpdateForm(request.POST, instance=emp)
        if form.is_valid():
            try:
                with transaction.atomic():
                    locked_emp = Employee.objects.select_for_update().get(pk=emp.pk)
                    prev_active = locked_emp.is_active
                    prev_superuser = locked_emp.is_superuser
                    prev_role = locked_emp.role
                    form = EmployeeAdminUpdateForm(request.POST, instance=locked_emp)
                    if not form.is_valid():
                        raise AccountRuleError("INVALID_FORM", "Données du formulaire invalides.")

                    updated = form.save(commit=False)
                    if updated.role == Employee.Role.ADMIN:
                        if not (updated.email or "").strip():
                            raise AccountRuleError(
                                "ADMIN_EMAIL_REQUIRED",
                                "Une adresse e-mail personnelle est requise pour un compte administrateur.",
                            )
                        updated.is_staff = True
                        updated.is_superuser = True
                        if prev_role != Employee.Role.ADMIN:
                            updated.is_in_rotation = False
                            updated.rotation_order = None
                    else:
                        updated.is_staff = False
                        updated.is_superuser = False

                    ensure_not_last_active_superuser_removed(
                        locked_emp,
                        new_is_active=updated.is_active,
                        new_is_superuser=updated.is_superuser,
                        was_active_superuser=(prev_active and prev_superuser),
                    )
                    updated.save()

                    sessions_removed = 0
                    if prev_active and not updated.is_active:
                        sessions_removed = invalidate_user_sessions(updated)

                    action = (
                        AuditLog.Action.EMPLOYEE_DEACTIVATED
                        if prev_active and not updated.is_active
                        else AuditLog.Action.EMPLOYEE_UPDATED
                    )
                    record_audit(
                        actor=request.user,
                        action=action,
                        target_type="Employee",
                        target_id=str(updated.pk),
                        target_employee=updated,
                        previous_status="ACTIVE" if prev_active else "INACTIVE",
                        new_status="ACTIVE" if updated.is_active else "INACTIVE",
                        details=(
                            f"Profil collaborateur '{updated.username}' mis à jour."
                            + (
                                f" ({sessions_removed} session(s) invalidée(s))."
                                if prev_active and not updated.is_active
                                else ""
                            )
                        ),
                    )
                sync_employee_rotation_membership(employee=updated, actor=request.user)
            except AccountRuleError as exc:
                messages.error(request, exc.message)
                return render(
                    request,
                    "telework/admin_employee_edit.html",
                    {"form": form, "employee": emp, "active_nav": "admin"},
                )

            messages.success(request, f"Collaborateur {updated.get_display_name()} mis à jour.")
            return redirect("telework:admin_dashboard")
    else:
        form = EmployeeAdminUpdateForm(instance=emp)
    return render(
        request,
        "telework/admin_employee_edit.html",
        {"form": form, "employee": emp, "active_nav": "admin"},
    )


@admin_required
@require_POST
def admin_employee_invite_link(request, pk: int):
    emp = get_object_or_404(Employee, pk=pk)
    link = _build_password_setup_link(request, emp)
    request.session["generated_invite"] = {
        "username": emp.username,
        "display_name": emp.get_display_name(),
        "link": link,
    }
    messages.info(request, f"Lien unique de définition du mot de passe généré pour {emp.get_display_name()}.")
    return redirect("telework:admin_dashboard")


@admin_required
@require_POST
def admin_employee_toggle_active(request, pk: int):
    emp = get_object_or_404(Employee, pk=pk)
    try:
        updated = toggle_employee_active_status(target_user=emp, actor=request.user)
        sync_employee_rotation_membership(employee=updated, actor=request.user)
        messages.success(
            request,
            f"Le compte de {updated.get_display_name()} a été {'activé' if updated.is_active else 'désactivé'}.",
        )
    except AccountRuleError as exc:
        messages.error(request, exc.message)
    return redirect("telework:admin_dashboard")


@admin_required
@require_POST
def admin_remove_from_rotation(request, pk: int):
    emp = get_object_or_404(Employee, pk=pk)
    try:
        remove_employee_from_rotation(employee=emp, actor=request.user)
        messages.success(
            request,
            f"{emp.get_display_name()} a été retiré(e) de l'ordre de rotation (semaines futures).",
        )
    except BusinessRuleError as exc:
        messages.error(request, exc.message)
    return redirect("telework:admin_dashboard")


@admin_required
@require_POST
def admin_update_config(request):
    config = get_or_create_active_config()
    form = RotationConfigurationForm(request.POST, instance=config)
    if form.is_valid():
        raw_order = request.POST.get("ordered_employee_ids", "").strip()
        if raw_order:
            ordered_ids = [int(x) for x in raw_order.split(",") if x.strip().isdigit()]
        else:
            ordered_ids = [e.pk for e in get_rotation_order(config)]

        try:
            update_rotation_configuration(
                actor=request.user,
                rotation_start_date=form.cleaned_data["rotation_start_date"],
                max_days_per_week=form.cleaned_data["max_days_per_week"],
                max_employees_per_day=form.cleaned_data["max_employees_per_day"],
                priority_deadline_weekday=int(form.cleaned_data["priority_deadline_weekday"]),
                priority_deadline_time=form.cleaned_data["priority_deadline_time"],
                ordered_employee_ids=ordered_ids,
                arbitration_days_before=form.cleaned_data["arbitration_days_before"],
                arbitration_cutoff_time=form.cleaned_data["arbitration_cutoff_time"],
                booking_open_days_before=form.cleaned_data["booking_open_days_before"],
                holiday_quota_policy=form.cleaned_data["holiday_quota_policy"],
            )
            messages.success(
                request,
                "Configuration de rotation enregistrée pour les semaines futures (historique préservé).",
            )
        except BusinessRuleError as exc:
            messages.error(request, exc.message)
    else:
        for field, errors in form.errors.items():
            for err in errors:
                messages.error(request, f"{field} : {err}")
    return redirect("telework:admin_dashboard")


@admin_required
@require_POST
def admin_override_rotation(request):
    form = RotationOverrideForm(request.POST)
    if form.is_valid():
        try:
            rot = override_weekly_rotation(
                actor=request.user,
                week_start=form.cleaned_data["week_start_date"],
                new_priority_employee=form.cleaned_data["priority_employee"],
                new_status=form.cleaned_data["status"],
                reason=form.cleaned_data["reason"],
            )
            messages.success(
                request,
                f"Rotation de la semaine du {format_date_fr(rot.week_start_date)} mise à jour ({rot.priority_employee.get_display_name()}).",
            )
        except BusinessRuleError as exc:
            messages.error(request, exc.message)
    else:
        for field, errors in form.errors.items():
            for err in errors:
                messages.error(request, f"{field} : {err}")
    return redirect("telework:admin_dashboard")


@admin_required
@require_POST
def admin_declare_absence(request):
    form = AbsenceDeclareForm(request.POST)
    if form.is_valid():
        emp = form.cleaned_data["employee"]
        start_d = form.cleaned_data["start_date"]
        end_d = form.cleaned_data["end_date"]
        reason = form.cleaned_data["reason"]
        decision = form.cleaned_data.get("existing_reservation_action") or None
        try:
            declare_absence(
                employee=emp,
                start_date=start_d,
                end_date=end_d,
                actor=request.user,
                reason=reason,
                existing_reservation_action=decision,
            )
            messages.success(
                request,
                f"Absence enregistrée pour {emp.get_display_name()} du {format_date_fr(start_d)} au {format_date_fr(end_d)}.",
            )
        except AbsenceConflictError as exc:
            request.session["absence_conflict"] = {
                "message": exc.message,
                "employee_id": emp.pk,
                "employee_name": emp.get_display_name(),
                "start_date": start_d.isoformat(),
                "end_date": end_d.isoformat(),
                "reason": reason,
                "reservations": [format_date_fr(r.date) for r in exc.existing_reservations],
            }
            messages.warning(request, exc.message)
        except BusinessRuleError as exc:
            messages.error(request, exc.message)
    else:
        for field, errors in form.errors.items():
            for err in errors:
                messages.error(request, f"{field} : {err}")
    return redirect("telework:admin_dashboard")


@admin_required
@require_POST
def admin_cancel_absence(request, pk: int):
    absence = get_object_or_404(Absence, pk=pk)
    if absence.is_active:
        absence.is_active = False
        absence.save(update_fields=["is_active"])
        record_audit(
            actor=request.user,
            action=AuditLog.Action.ABSENCE_CANCELLED,
            target_type="Absence",
            target_id=str(absence.pk),
            target_employee=absence.employee,
            target_date=absence.start_date,
            previous_status="ACTIVE",
            new_status="CANCELLED",
            details=f"Absence du {format_date_fr(absence.start_date)} au {format_date_fr(absence.end_date)} annulée.",
        )
        messages.success(request, "L'absence a été annulée.")
    return redirect("telework:admin_dashboard")


@admin_required
@require_POST
def admin_add_holiday(request):
    form = PublicHolidayForm(request.POST)
    if form.is_valid():
        h_date = form.cleaned_data["date"]
        name = form.cleaned_data["name"]
        is_blocking = form.cleaned_data["is_blocking"]
        decision = form.cleaned_data.get("existing_reservation_action") or None
        reason = form.cleaned_data.get("reason") or ""
        try:
            holiday = create_public_holiday(
                holiday_date=h_date,
                name=name,
                is_blocking=is_blocking,
                actor=request.user,
                existing_reservation_action=decision,
                reason=reason,
            )
            messages.success(request, f"Jour férié '{holiday.name}' ajouté.")
        except HolidayConflictError as exc:
            request.session["holiday_conflict"] = {
                "message": exc.message,
                "date": h_date.isoformat(),
                "date_fr": format_date_fr(h_date),
                "name": name,
                "is_blocking": is_blocking,
                "reservations": [
                    f"{r.employee.get_display_name()} ({r.get_status_display()})"
                    for r in exc.existing_reservations
                ],
            }
            messages.warning(request, exc.message)
        except BusinessRuleError as exc:
            messages.error(request, exc.message)
    else:
        for field, errors in form.errors.items():
            for err in errors:
                messages.error(request, f"{field} : {err}")
    return redirect("telework:admin_dashboard")


@admin_required
@require_POST
def admin_settle_pending(request, target_date: str):
    """Permet à l'administrateur de déclencher manuellement l'arbitrage PENDING pour une journée."""
    try:
        parsed_date = date.fromisoformat(target_date)
    except ValueError:
        messages.error(request, "Date d'arbitrage invalide.")
        return redirect("telework:admin_dashboard")

    outcome = settle_pending_reservations_for_date(parsed_date, force=True)
    if not outcome["settled"]:
        messages.info(
            request,
            f"Aucune demande en attente à arbitrer pour le {format_date_fr(parsed_date)}.",
        )
    else:
        promoted_names = ", ".join(r.employee.get_display_name() for r in outcome["promoted"]) or "aucune"
        record_audit(
            actor=request.user,
            action=AuditLog.Action.ADMIN_EXCEPTION,
            target_type="Arbitration",
            target_id=parsed_date.isoformat(),
            target_date=parsed_date,
            week_start_date=get_week_start(parsed_date),
            details=(
                f"Arbitrage déclenché manuellement par {request.user.get_display_name()} "
                f"pour le {format_date_fr(parsed_date)} ({len(outcome['promoted'])} confirmée(s) : {promoted_names})."
            ),
        )
        messages.success(
            request,
            f"Arbitrage exécuté pour le {format_date_fr(parsed_date)} : "
            f"{len(outcome['promoted'])} confirmée(s) ({promoted_names}), "
            f"{len(outcome['rejected'])} écartée(s).",
        )
    return redirect("telework:admin_dashboard")


@admin_required
@require_POST
def admin_delete_holiday(request, pk: int):
    holiday = get_object_or_404(PublicHoliday, pk=pk)
    name = holiday.name
    h_date = holiday.date
    holiday.delete()
    record_audit(
        actor=request.user,
        action=AuditLog.Action.HOLIDAY_DELETED,
        target_type="PublicHoliday",
        target_id=str(pk),
        target_date=h_date,
        previous_status="ACTIVE",
        new_status="DELETED",
        details=f"Jour férié supprimé : {name} ({format_date_fr(h_date)}).",
    )
    messages.success(request, f"Jour férié '{name}' supprimé.")
    return redirect("telework:admin_dashboard")


@login_required
def export_weekly_pdf_view(request):
    week_start = _parse_week_param(request)
    pdf_buf = export_weekly_planning_pdf(week_start)
    record_audit(
        actor=request.user,
        action=AuditLog.Action.EXPORT_GENERATED,
        target_type="PDFWeekly",
        week_start_date=week_start,
        details=f"Export PDF hebdomadaire généré pour la semaine du {format_date_fr(week_start)}.",
    )
    response = HttpResponse(pdf_buf.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="planning-hebdo-{week_start:%Y-%m-%d}.pdf"'
    return response


@login_required
def export_monthly_pdf_view(request):
    today = get_today()
    try:
        year = int(request.GET.get("year", today.year))
        month = int(request.GET.get("month", today.month))
        if not (1 <= month <= 12):
            raise ValueError
    except ValueError:
        year, month = today.year, today.month

    pdf_buf = export_monthly_planning_pdf(year, month)
    record_audit(
        actor=request.user,
        action=AuditLog.Action.EXPORT_GENERATED,
        target_type="PDFMonthly",
        details=f"Export PDF mensuel généré pour {month:02d}/{year}.",
    )
    response = HttpResponse(pdf_buf.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="planning-mensuel-{year}-{month:02d}.pdf"'
    return response


@login_required
def export_excel_view(request):
    date_from_raw = request.GET.get("date_from", "").strip()
    date_to_raw = request.GET.get("date_to", "").strip()
    employee_raw = request.GET.get("employee", "").strip()
    status_raw = request.GET.get("status", "").strip()

    try:
        date_from = date.fromisoformat(date_from_raw) if date_from_raw else None
        date_to = date.fromisoformat(date_to_raw) if date_to_raw else None
    except ValueError:
        messages.error(request, "Plage de dates invalide pour l'export Excel.")
        return redirect("audit:history")

    employee_id = int(employee_raw) if employee_raw.isdigit() else None
    if not request.user.is_admin_role:
        employee_id = request.user.pk if employee_id == request.user.pk else None

    excel_buf = export_reservations_excel(
        date_from=date_from,
        date_to=date_to,
        employee_id=employee_id,
        status=status_raw or None,
        requester=request.user,
    )
    record_audit(
        actor=request.user,
        action=AuditLog.Action.EXPORT_GENERATED,
        target_type="ExcelReport",
        details="Export Excel des réservations et statistiques généré.",
    )
    response = HttpResponse(
        excel_buf.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="smart-telework-rapport.xlsx"'
    return response
