from datetime import date, datetime, timedelta

from django.db import transaction

from apps.accounts.models import Employee
from apps.audit.models import AuditLog, Notification
from apps.audit.services import create_notification, notify_employees, record_audit
from apps.telework.models import Absence, PublicHoliday, Reservation, WeeklyRotation

from .exceptions import AbsenceConflictError, BusinessRuleError
from .rotation_service import ensure_weekly_rotation, get_or_create_active_config
from .time_utils import (
    FRENCH_WEEKDAYS,
    format_date_fr,
    get_now,
    get_week_days,
    get_week_start,
)


def previous_working_day(target_date: date) -> date:
    """Retourne le jour ouvrable (lundi–vendredi) précédant immédiatement target_date."""
    cursor = target_date - timedelta(days=1)
    while cursor.weekday() >= 5:
        cursor -= timedelta(days=1)
    return cursor


def next_working_day(target_date: date) -> date:
    """Retourne le jour ouvrable (lundi–vendredi) suivant immédiatement target_date."""
    cursor = target_date + timedelta(days=1)
    while cursor.weekday() >= 5:
        cursor += timedelta(days=1)
    return cursor


def _iter_working_days(start_date: date, end_date: date, blocking_holidays: set[date]) -> list[date]:
    days = []
    cursor = start_date
    while cursor <= end_date:
        if cursor.weekday() < 5 and cursor not in blocking_holidays:
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _group_contiguous_working_blocks(working_days: set[date]) -> list[tuple[date, date]]:
    """Regroupe les jours ouvrables de congé contigus (week-ends ignorés)."""
    if not working_days:
        return []
    ordered = sorted(working_days)
    blocks: list[tuple[date, date]] = []
    block_start = ordered[0]
    block_end = ordered[0]
    for d in ordered[1:]:
        if next_working_day(block_end) == d:
            block_end = d
        else:
            blocks.append((block_start, block_end))
            block_start = d
            block_end = d
    blocks.append((block_start, block_end))
    return blocks


def compute_leave_calendar_state(
    employee: Employee,
    *,
    range_start: date,
    range_end: date,
    exclude_absence_id: int | None = None,
    extra_ranges: list[tuple[date, date]] | None = None,
) -> tuple[set[date], set[date]]:
    """
    Calcule :
    - `leave_days`: ensemble des jours ouvrables de congé autour de [range_start, range_end]
    - `adjacent_forbidden_days`: ensemble des jours ouvrables immédiatement avant/après chaque bloc continu de congé
    """
    # Fenêtre élargie de 7 jours de chaque côté pour détecter les blocs contigus à cheval sur deux semaines
    query_start = range_start - timedelta(days=7)
    query_end = range_end + timedelta(days=7)

    blocking_holidays = set(
        PublicHoliday.objects.filter(
            date__gte=query_start - timedelta(days=7),
            date__lte=query_end + timedelta(days=7),
            is_blocking=True,
        ).values_list("date", flat=True)
    )

    qs = Absence.objects.filter(
        employee=employee,
        is_active=True,
        start_date__lte=query_end,
        end_date__gte=query_start,
    )
    if exclude_absence_id is not None:
        qs = qs.exclude(pk=exclude_absence_id)

    leave_days: set[date] = set()
    for ab in qs:
        leave_days.update(_iter_working_days(ab.start_date, ab.end_date, blocking_holidays))

    if extra_ranges:
        for s_d, e_d in extra_ranges:
            leave_days.update(_iter_working_days(s_d, e_d, blocking_holidays))

    adjacent_forbidden: set[date] = set()
    for block_start, block_end in _group_contiguous_working_blocks(leave_days):
        prev_day = previous_working_day(block_start)
        next_day = next_working_day(block_end)
        if prev_day not in leave_days:
            adjacent_forbidden.add(prev_day)
        if next_day not in leave_days:
            adjacent_forbidden.add(next_day)

    return leave_days, adjacent_forbidden


def get_employee_week_leave_profile(
    employee: Employee,
    week_start: date,
    *,
    config_max_days: int | None = None,
    exclude_absence_id: int | None = None,
    extra_ranges: list[tuple[date, date]] | None = None,
) -> dict:
    """
    Calcule le profil exact de droits au télétravail d'un collaborateur sur une semaine :
    - 0 jour de congé -> max normal (2 jours)
    - 1 jour de congé -> max 1 jour de télétravail, jours ouvrables avant/après interdits
    - 2+ jours de congé -> 0 jour de télétravail autorisé cette semaine
    """
    monday = get_week_start(week_start)
    week_days = get_week_days(monday)
    if config_max_days is None:
        config_max_days = get_or_create_active_config().max_days_per_week

    leave_days, adjacent_forbidden = compute_leave_calendar_state(
        employee,
        range_start=week_days[0],
        range_end=week_days[-1],
        exclude_absence_id=exclude_absence_id,
        extra_ranges=extra_ranges,
    )

    week_leave_days = [d for d in week_days if d in leave_days]
    leave_count = len(week_leave_days)

    if leave_count >= 2:
        allowed_weekly_quota = 0
    elif leave_count == 1:
        allowed_weekly_quota = min(1, config_max_days)
    else:
        allowed_weekly_quota = config_max_days

    week_adjacent_forbidden = [
        d for d in week_days if d in adjacent_forbidden and d not in leave_days
    ]
    if allowed_weekly_quota == 0:
        forbidden_days = set(week_days)
    else:
        forbidden_days = set(week_leave_days) | set(week_adjacent_forbidden)

    allowed_days = [d for d in week_days if d not in forbidden_days]

    warnings: list[str] = []
    if leave_count >= 2:
        warnings.append(
            "Vous avez déclaré au moins deux jours de congé cette semaine. "
            "Vous ne disposez donc d'aucun droit au télétravail cette semaine."
        )
    elif leave_count == 1:
        warnings.append(
            "Vous avez déjà un jour de congé cette semaine. "
            "Vous êtes limité à un seul jour de télétravail."
        )
        leave_day = week_leave_days[0]
        adj_names = [FRENCH_WEEKDAYS[d.weekday()] for d in week_adjacent_forbidden]
        if len(adj_names) == 2:
            warnings.append(
                f"Attention : vous avez déclaré un congé le {FRENCH_WEEKDAYS[leave_day.weekday()]}. "
                f"Le {adj_names[0]} et le {adj_names[1]} sont interdits au télétravail car ils sont directement adjacents à votre congé."
            )
        elif len(adj_names) == 1:
            warnings.append(
                f"Attention : vous avez déclaré un congé le {FRENCH_WEEKDAYS[leave_day.weekday()]}. "
                f"Le {adj_names[0]} est interdit au télétravail car il est directement adjacent à votre congé."
            )
    elif week_adjacent_forbidden:
        adj_str = " et le ".join(FRENCH_WEEKDAYS[d.weekday()] for d in week_adjacent_forbidden)
        warnings.append(
            f"Attention : le {adj_str} est interdit au télétravail car il est directement adjacent à votre congé."
        )

    return {
        "week_start": monday,
        "week_days": week_days,
        "leave_days": week_leave_days,
        "leave_count": leave_count,
        "allowed_weekly_quota": allowed_weekly_quota,
        "adjacent_forbidden_days": week_adjacent_forbidden,
        "forbidden_days": forbidden_days,
        "allowed_days": allowed_days,
        "warnings": warnings,
    }


def find_leave_conflicts(
    employee: Employee,
    *,
    start_date: date,
    end_date: date,
    today: date,
    exclude_absence_id: int | None = None,
) -> list[dict]:
    """
    Détecte toutes les réservations confirmées (>= today) qui deviennent incompatibles
    si l'on applique le congé [start_date, end_date].
    """
    config = get_or_create_active_config()
    prev_adj = previous_working_day(start_date)
    next_adj = next_working_day(end_date)

    first_week = get_week_start(min(start_date, prev_adj))
    last_week = get_week_start(max(end_date, next_adj))

    affected_weeks: list[date] = []
    cursor = first_week
    while cursor <= last_week:
        affected_weeks.append(cursor)
        cursor += timedelta(days=7)

    reservations = list(
        Reservation.objects.filter(
            employee=employee,
            status=Reservation.Status.CONFIRMED,
            week_start_date__in=affected_weeks,
            date__gte=today,
        ).order_by("date")
    )
    if not reservations:
        return []

    conflicts: list[dict] = []
    by_week: dict[date, list[Reservation]] = {}
    for res in reservations:
        by_week.setdefault(res.week_start_date, []).append(res)

    for ws, week_res in by_week.items():
        profile = get_employee_week_leave_profile(
            employee,
            ws,
            config_max_days=config.max_days_per_week,
            exclude_absence_id=exclude_absence_id,
            extra_ranges=[(start_date, end_date)],
        )
        leave_set = set(profile["leave_days"])
        adj_set = set(profile["adjacent_forbidden_days"])
        quota = profile["allowed_weekly_quota"]

        total_confirmed_in_week = Reservation.objects.filter(
            employee=employee,
            status=Reservation.Status.CONFIRMED,
            week_start_date=ws,
        ).count()

        for res in week_res:
            reasons: list[str] = []
            if res.date in leave_set:
                reasons.append("jour de congé")
            elif res.date in adj_set:
                reasons.append("jour directement adjacent à votre congé")
            if quota == 0:
                reasons.append("aucun droit au télétravail avec 2 jours de congé ou plus")
            elif total_confirmed_in_week > quota:
                reasons.append(f"dépasse la limite de {quota} jour de télétravail avec 1 jour de congé")

            if reasons:
                conflicts.append({"reservation": res, "reasons": reasons})

    return conflicts


def _validate_leave_dates(
    employee: Employee,
    start_date: date,
    end_date: date,
    *,
    exclude_absence_id: int | None = None,
) -> list[date]:
    if start_date > end_date:
        raise BusinessRuleError(
            "INVALID_DATE_RANGE",
            "La date de début du congé doit être antérieure ou égale à la date de fin.",
        )

    blocking_holidays = set(
        PublicHoliday.objects.filter(
            date__gte=start_date, date__lte=end_date, is_blocking=True
        ).values_list("date", flat=True)
    )
    working_days = _iter_working_days(start_date, end_date, blocking_holidays)
    if not working_days:
        raise BusinessRuleError(
            "NO_WORKING_DAYS_IN_LEAVE",
            "La période sélectionnée ne contient aucun jour ouvrable (lundi à vendredi hors jours fériés).",
        )

    overlap_qs = Absence.objects.filter(
        employee=employee,
        is_active=True,
        start_date__lte=end_date,
        end_date__gte=start_date,
    )
    if exclude_absence_id is not None:
        overlap_qs = overlap_qs.exclude(pk=exclude_absence_id)
    existing = overlap_qs.first()
    if existing is not None:
        raise BusinessRuleError(
            "OVERLAPPING_LEAVE",
            f"Cette période chevauche déjà un congé enregistré du {format_date_fr(existing.start_date)} au {format_date_fr(existing.end_date)}. Modifiez ou annulez ce congé existant.",
        )
    return working_days


def _build_conflict_error(start_date: date, end_date: date, conflicts: list[dict]) -> AbsenceConflictError:
    dates_str = ", ".join(
        f"{FRENCH_WEEKDAYS[c['reservation'].date.weekday()]} ({format_date_fr(c['reservation'].date)})"
        for c in conflicts
    )
    if start_date == end_date:
        leave_label = f"du {FRENCH_WEEKDAYS[start_date.weekday()]} ({format_date_fr(start_date)})"
    else:
        leave_label = f"du {format_date_fr(start_date)} au {format_date_fr(end_date)}"

    message = (
        f"Votre déclaration de congé {leave_label} entre en conflit avec vos réservations de télétravail : "
        f"{dates_str}. Ces journées sont interdites ou incompatibles conformément aux règles de l'entreprise. "
        "Veuillez modifier ou annuler vos réservations avant de confirmer votre congé."
    )
    return AbsenceConflictError(message, existing_reservations=[c["reservation"] for c in conflicts])


def _skip_priority_weeks_if_full_leave(
    *,
    employee: Employee,
    start_date: date,
    end_date: date,
    actor: Employee,
    reason: str,
    now: datetime,
):
    """Si un collaborateur est en congé toute la semaine (ou 0 droit TT), libère son éventuelle priorité active."""
    cursor = get_week_start(start_date)
    last_week = get_week_start(end_date)
    affected_weeks: list[date] = []
    while cursor <= last_week:
        affected_weeks.append(cursor)
        cursor += timedelta(days=7)

    for ws in affected_weeks:
        rotation = ensure_weekly_rotation(ws, lock=True, now=now)
        week_end = ws + timedelta(days=4)
        is_full_week = start_date <= ws and end_date >= week_end
        if (
            rotation.priority_employee_id == employee.pk
            and not rotation.is_priority_released
            and is_full_week
        ):
            prev_status = rotation.status
            rotation.status = WeeklyRotation.Status.SKIPPED
            rotation.released_at = now
            rotation.released_by = actor
            rotation.release_reason = reason.strip() or "Congé déclaré pour cette semaine"
            rotation.save(
                update_fields=[
                    "status",
                    "released_at",
                    "released_by",
                    "release_reason",
                    "updated_at",
                ]
            )
            record_audit(
                actor=actor,
                action=AuditLog.Action.PRIORITY_SKIPPED,
                target_type="WeeklyRotation",
                target_id=str(rotation.pk),
                target_employee=employee,
                week_start_date=ws,
                previous_status=prev_status,
                new_status=WeeklyRotation.Status.SKIPPED,
                details=f"Tour de priorité sauté suite à un congé du {format_date_fr(start_date)} au {format_date_fr(end_date)}.",
            )
            others = Employee.objects.filter(
                is_active=True, is_in_rotation=True
            ).exclude(pk=employee.pk)
            notify_employees(
                others,
                category=Notification.Category.PRIORITY_RELEASED,
                title="Priorité libérée (congé)",
                message=(
                    f"{employee.get_display_name()} étant en congé la semaine du {format_date_fr(ws)}, "
                    "les réservations sont ouvertes à l'équipe."
                ),
                link_url="/reservations/",
            )


def declare_own_leave(
    *,
    employee: Employee,
    start_date: date,
    end_date: date,
    actor: Employee,
    reason: str = "",
    now: datetime | None = None,
) -> Absence:
    """
    Permet à un collaborateur de déclarer lui-même son congé avec validation automatique
    et détection stricte des conflits (sans jamais supprimer automatiquement une réservation).
    """
    if actor.pk != employee.pk and not actor.is_admin_role:
        raise BusinessRuleError(
            "UNAUTHORIZED",
            "Action non autorisée : vous ne pouvez déclarer que vos propres congés.",
        )

    current_now = get_now(now)
    today = current_now.date()

    with transaction.atomic():
        locked_employee = Employee.objects.select_for_update().get(pk=employee.pk)
        _validate_leave_dates(locked_employee, start_date, end_date)
        conflicts = find_leave_conflicts(
            locked_employee,
            start_date=start_date,
            end_date=end_date,
            today=today,
        )
        if conflicts:
            raise _build_conflict_error(start_date, end_date, conflicts)

        ws = get_week_start(start_date)
        last_ws = get_week_start(end_date)
        week_span = ws if ws == last_ws else None

        absence = Absence.objects.create(
            employee=locked_employee,
            start_date=start_date,
            end_date=end_date,
            week_start_date=week_span,
            reason=reason.strip(),
            is_active=True,
            declared_by=actor,
        )

        _skip_priority_weeks_if_full_leave(
            employee=locked_employee,
            start_date=start_date,
            end_date=end_date,
            actor=actor,
            reason=reason,
            now=current_now,
        )

        record_audit(
            actor=actor,
            action=AuditLog.Action.ABSENCE_DECLARED,
            target_type="Absence",
            target_id=str(absence.pk),
            target_employee=locked_employee,
            target_date=start_date,
            week_start_date=week_span,
            new_status="ACTIVE",
            new_data={
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "autonomous": actor.pk == locked_employee.pk,
            },
            details=f"Congé déclaré du {format_date_fr(start_date)} au {format_date_fr(end_date)}.",
        )
        create_notification(
            recipient=locked_employee,
            category=Notification.Category.ABSENCE_DECLARED,
            title="Congé enregistré",
            message=f"Votre congé du {format_date_fr(start_date)} au {format_date_fr(end_date)} a été validé automatiquement.",
            link_url="/mes-conges/",
        )
        return absence


def update_own_leave(
    *,
    absence_id: int,
    start_date: date,
    end_date: date,
    actor: Employee,
    reason: str = "",
    now: datetime | None = None,
) -> Absence:
    """Modifie un congé existant en revalidant les conflits sans supprimer de réservation."""
    preview = Absence.objects.select_related("employee").filter(pk=absence_id).first()
    if preview is None:
        raise BusinessRuleError("NOT_FOUND", "Congé introuvable.")
    if actor.pk != preview.employee_id and not actor.is_admin_role:
        raise BusinessRuleError(
            "UNAUTHORIZED",
            "Action non autorisée : vous ne pouvez modifier que vos propres congés.",
        )

    current_now = get_now(now)
    today = current_now.date()

    with transaction.atomic():
        locked_employee = Employee.objects.select_for_update().get(pk=preview.employee_id)
        absence = Absence.objects.select_for_update().get(pk=absence_id)
        if not absence.is_active:
            raise BusinessRuleError("INACTIVE_LEAVE", "Impossible de modifier un congé déjà annulé.")

        _validate_leave_dates(
            locked_employee,
            start_date,
            end_date,
            exclude_absence_id=absence.pk,
        )
        conflicts = find_leave_conflicts(
            locked_employee,
            start_date=start_date,
            end_date=end_date,
            today=today,
            exclude_absence_id=absence.pk,
        )
        if conflicts:
            raise _build_conflict_error(start_date, end_date, conflicts)

        prev_data = {
            "start_date": absence.start_date.isoformat(),
            "end_date": absence.end_date.isoformat(),
        }
        ws = get_week_start(start_date)
        last_ws = get_week_start(end_date)
        absence.start_date = start_date
        absence.end_date = end_date
        absence.week_start_date = ws if ws == last_ws else None
        absence.reason = reason.strip()
        absence.save()

        _skip_priority_weeks_if_full_leave(
            employee=locked_employee,
            start_date=start_date,
            end_date=end_date,
            actor=actor,
            reason=reason,
            now=current_now,
        )

        record_audit(
            actor=actor,
            action=AuditLog.Action.ABSENCE_UPDATED,
            target_type="Absence",
            target_id=str(absence.pk),
            target_employee=locked_employee,
            target_date=start_date,
            week_start_date=absence.week_start_date,
            previous_status="ACTIVE",
            new_status="ACTIVE",
            previous_data=prev_data,
            new_data={
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
            },
            details=f"Congé modifié : nouvelle période du {format_date_fr(start_date)} au {format_date_fr(end_date)}.",
        )
        return absence


def cancel_own_leave(
    *,
    absence_id: int,
    actor: Employee,
    now: datetime | None = None,
) -> Absence:
    """Annule un congé et recalcule les droits sans jamais créer ou supprimer de réservation."""
    preview = Absence.objects.select_related("employee").filter(pk=absence_id).first()
    if preview is None:
        raise BusinessRuleError("NOT_FOUND", "Congé introuvable.")
    if actor.pk != preview.employee_id and not actor.is_admin_role:
        raise BusinessRuleError(
            "UNAUTHORIZED",
            "Action non autorisée : vous ne pouvez annuler que vos propres congés.",
        )

    with transaction.atomic():
        Employee.objects.select_for_update().get(pk=preview.employee_id)
        absence = Absence.objects.select_for_update().get(pk=absence_id)
        if not absence.is_active:
            raise BusinessRuleError("ALREADY_CANCELLED", "Ce congé est déjà annulé.")

        absence.is_active = False
        absence.save(update_fields=["is_active"])

        record_audit(
            actor=actor,
            action=AuditLog.Action.ABSENCE_CANCELLED,
            target_type="Absence",
            target_id=str(absence.pk),
            target_employee=absence.employee,
            target_date=absence.start_date,
            week_start_date=absence.week_start_date,
            previous_status="ACTIVE",
            new_status="CANCELLED",
            details=f"Congé du {format_date_fr(absence.start_date)} au {format_date_fr(absence.end_date)} annulé par {actor.get_display_name()}.",
        )
        return absence
