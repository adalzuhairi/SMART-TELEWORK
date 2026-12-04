from datetime import date, datetime, timedelta
from django.db import IntegrityError, transaction

from apps.accounts.models import Employee
from apps.audit.models import AuditLog, Notification
from apps.audit.services import create_notification, notify_employees, record_audit
from apps.telework.models import (
    Absence,
    DailyCapacityLock,
    PublicHoliday,
    Reservation,
    WeeklyRotation,
)

from .exceptions import AbsenceConflictError, BusinessRuleError
from .rotation_service import (
    ensure_weekly_rotation,
    get_effective_rotation_status,
    get_or_create_active_config,
    get_rotation_order,
    sync_rotation_status_locked,
)
from .time_utils import (
    BRUSSELS_TZ,
    FRENCH_WEEKDAYS,
    format_date_fr,
    get_now,
    get_week_days,
    get_week_start,
    number_word_fr,
)


def _get_or_create_locked_daily_capacity(
    target_date: date,
    default_capacity: int,
) -> DailyCapacityLock:
    """Acquiert un verrou PostgreSQL sur la ligne DailyCapacityLock de la date cible."""
    try:
        return DailyCapacityLock.objects.select_for_update().get(date=target_date)
    except DailyCapacityLock.DoesNotExist:
        try:
            with transaction.atomic():
                DailyCapacityLock.objects.create(
                    date=target_date,
                    max_capacity=default_capacity,
                    confirmed_count=Reservation.objects.filter(
                        date=target_date, status=Reservation.Status.CONFIRMED
                    ).count(),
                )
        except IntegrityError:
            pass
        return DailyCapacityLock.objects.select_for_update().get(date=target_date)


def _record_rejection(
    *,
    actor: Employee,
    employee: Employee,
    target_date: date,
    reason: str,
):
    """Journalise un refus de réservation en dehors d'une transaction annulée."""
    week_start = get_week_start(target_date)
    record_audit(
        actor=actor,
        action=AuditLog.Action.RESERVATION_REJECTED,
        target_type="Reservation",
        target_employee=employee,
        target_date=target_date,
        week_start_date=week_start,
        new_status="REJECTED",
        details=reason,
    )
    if employee.is_active:
        create_notification(
            recipient=employee,
            category=Notification.Category.RESERVATION_REJECTED,
            title="Réservation refusée",
            message=f"{format_date_fr(target_date)} : {reason}",
            link_url="/reservations/",
        )


def create_reservation(
    *,
    employee: Employee,
    target_date: date,
    actor: Employee,
    notes: str = "",
    now: datetime | None = None,
) -> Reservation:
    """
    Crée une réservation de télétravail de façon atomique et sûre en concurrence.

    Ordre strict des verrous (sans interblocage possible) :
    1. Employee
    2. WeeklyRotation
    3. DailyCapacityLock
    """
    current_now = get_now(now)
    today = current_now.date()

    try:
        if actor.pk != employee.pk and not actor.is_admin_role:
            raise BusinessRuleError(
                "UNAUTHORIZED",
                "Action non autorisée : vous ne pouvez réserver que pour votre propre compte.",
            )

        if not employee.is_active:
            raise BusinessRuleError(
                "INACTIVE_EMPLOYEE",
                "Réservation refusée : ce compte collaborateur est désactivé.",
            )

        if target_date < today:
            raise BusinessRuleError(
                "PAST_DATE",
                "Réservation refusée : vous ne pouvez pas réserver une date passée.",
            )

        if target_date.weekday() >= 5:
            raise BusinessRuleError(
                "WEEKEND",
                "Réservation refusée : les réservations ne sont pas autorisées le week-end.",
            )

        holiday = PublicHoliday.objects.filter(date=target_date, is_blocking=True).first()
        if holiday is not None:
            raise BusinessRuleError(
                "PUBLIC_HOLIDAY",
                f"Réservation refusée : la journée du {format_date_fr(target_date)} est fériée ou indisponible ({holiday.name}).",
            )

        week_start = get_week_start(target_date)
        config = get_or_create_active_config()

        with transaction.atomic():
            # 1. Verrou collaborateur
            locked_employee = Employee.objects.select_for_update().get(pk=employee.pk)

            # 2. Verrou rotation hebdomadaire + synchronisation d'échéance
            rotation = ensure_weekly_rotation(week_start, lock=True, now=current_now)
            rotation = sync_rotation_status_locked(rotation, now=current_now)

            # 3. Verrou capacité journalière
            daily_lock = _get_or_create_locked_daily_capacity(
                target_date, config.max_employees_per_day
            )

            # Validation absence
            if Absence.objects.filter(
                employee=locked_employee,
                is_active=True,
                start_date__lte=target_date,
                end_date__gte=target_date,
            ).exists():
                raise BusinessRuleError(
                    "EMPLOYEE_ABSENT",
                    "Réservation refusée : une absence est déclarée pour cette date.",
                )

            # Validation doublon
            if Reservation.objects.filter(
                employee=locked_employee,
                date=target_date,
                status=Reservation.Status.CONFIRMED,
            ).exists():
                raise BusinessRuleError(
                    "DUPLICATE_RESERVATION",
                    "Réservation refusée : vous avez déjà une réservation confirmée pour cette date.",
                )

            # Validation fenêtre de priorité
            if not rotation.is_priority_released and locked_employee.pk != rotation.priority_employee_id:
                prio_name = rotation.priority_employee.get_display_name()
                raise BusinessRuleError(
                    "PRIORITY_ACTIVE",
                    f"Réservation impossible : {prio_name} bénéficie actuellement de la priorité de réservation.",
                )

            # Validation quota hebdomadaire
            weekly_limit = rotation.max_days_per_week_snapshot or config.max_days_per_week
            confirmed_week_count = Reservation.objects.filter(
                employee=locked_employee,
                week_start_date=week_start,
                status=Reservation.Status.CONFIRMED,
            ).count()
            if confirmed_week_count >= weekly_limit:
                raise BusinessRuleError(
                    "WEEKLY_LIMIT_REACHED",
                    f"Réservation refusée : vous avez déjà atteint votre limite de {number_word_fr(weekly_limit)} jours cette semaine.",
                )

            # Validation capacité journalière
            daily_limit = daily_lock.max_capacity or config.max_employees_per_day
            confirmed_day_count = Reservation.objects.filter(
                date=target_date,
                status=Reservation.Status.CONFIRMED,
            ).count()
            if confirmed_day_count >= daily_limit:
                day_name = FRENCH_WEEKDAYS[target_date.weekday()]
                raise BusinessRuleError(
                    "DAILY_CAPACITY_FULL",
                    f"Réservation refusée : {number_word_fr(daily_limit)} collaborateurs sont déjà en télétravail ce {day_name}.",
                )

            # Création effective
            reservation = Reservation.objects.create(
                employee=locked_employee,
                date=target_date,
                week_start_date=week_start,
                weekly_rotation=rotation,
                status=Reservation.Status.CONFIRMED,
                created_by=actor,
                notes=notes.strip(),
            )

            daily_lock.confirmed_count = confirmed_day_count + 1
            daily_lock.save(update_fields=["confirmed_count", "updated_at"])

            # Libération automatique de la priorité si le collaborateur prioritaire atteint son quota hebdo
            new_week_count = confirmed_week_count + 1
            if (
                locked_employee.pk == rotation.priority_employee_id
                and not rotation.is_priority_released
                and new_week_count >= weekly_limit
            ):
                prev_rot_status = rotation.status
                rotation.status = WeeklyRotation.Status.COMPLETED
                rotation.released_at = current_now
                rotation.released_by = locked_employee
                rotation.release_reason = "Quota hebdomadaire atteint par le collaborateur prioritaire"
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
                    action=AuditLog.Action.PRIORITY_COMPLETED,
                    target_type="WeeklyRotation",
                    target_id=str(rotation.pk),
                    target_employee=locked_employee,
                    week_start_date=week_start,
                    previous_status=prev_rot_status,
                    new_status=rotation.status,
                    details="Priorité automatiquement libérée après réservation du quota hebdomadaire.",
                )
                others = Employee.objects.filter(
                    is_active=True, is_in_rotation=True
                ).exclude(pk=locked_employee.pk)
                notify_employees(
                    others,
                    category=Notification.Category.PRIORITY_RELEASED,
                    title="Priorité libérée",
                    message=(
                        f"{locked_employee.get_display_name()} a réservé ses {number_word_fr(weekly_limit)} jours "
                        f"pour la semaine du {format_date_fr(week_start)}. Vous pouvez désormais réserver."
                    ),
                    link_url="/reservations/",
                )

            record_audit(
                actor=actor,
                action=AuditLog.Action.RESERVATION_CREATED,
                target_type="Reservation",
                target_id=str(reservation.pk),
                target_employee=locked_employee,
                target_date=target_date,
                week_start_date=week_start,
                previous_status="",
                new_status=Reservation.Status.CONFIRMED,
                new_data={"date": target_date.isoformat(), "employee": locked_employee.get_display_name()},
                details=f"Réservation confirmée pour {locked_employee.get_display_name()} le {format_date_fr(target_date)}.",
            )
            create_notification(
                recipient=locked_employee,
                category=Notification.Category.RESERVATION_CONFIRMED,
                title="Réservation confirmée",
                message=f"Votre journée de télétravail du {format_date_fr(target_date)} est confirmée.",
                link_url="/planning/",
            )

            return reservation

    except BusinessRuleError as exc:
        _record_rejection(
            actor=actor,
            employee=employee,
            target_date=target_date,
            reason=exc.message,
        )
        raise


def cancel_reservation(
    *,
    reservation_id: int,
    actor: Employee,
    reason: str = "",
    now: datetime | None = None,
) -> Reservation:
    """Annule une réservation confirmée avec mise à jour atomique de la capacité."""
    current_now = get_now(now)
    today = current_now.date()

    reservation_preview = Reservation.objects.select_related("employee").filter(pk=reservation_id).first()
    if reservation_preview is None:
        raise BusinessRuleError("NOT_FOUND", "Réservation introuvable.")

    if actor.pk != reservation_preview.employee_id and not actor.is_admin_role:
        raise BusinessRuleError(
            "UNAUTHORIZED",
            "Action non autorisée : vous ne pouvez pas annuler la réservation d'un autre collaborateur.",
        )

    config = get_or_create_active_config()

    with transaction.atomic():
        # Ordre canonique des verrous : Employee -> WeeklyRotation -> DailyCapacityLock
        Employee.objects.select_for_update().get(pk=reservation_preview.employee_id)
        ensure_weekly_rotation(reservation_preview.week_start_date, lock=True, now=current_now)
        daily_lock = _get_or_create_locked_daily_capacity(
            reservation_preview.date, config.max_employees_per_day
        )

        reservation = Reservation.objects.select_for_update().get(pk=reservation_id)
        if reservation.status == Reservation.Status.CANCELLED:
            raise BusinessRuleError(
                "ALREADY_CANCELLED",
                "Cette réservation a déjà été annulée.",
            )

        if reservation.date < today and not actor.is_admin_role:
            raise BusinessRuleError(
                "PAST_CANCELLATION",
                "Impossible d'annuler une réservation pour une date passée.",
            )

        prev_status = reservation.status
        reservation.status = Reservation.Status.CANCELLED
        reservation.cancelled_by = actor
        reservation.cancelled_at = current_now
        reservation.cancellation_reason = reason.strip() or "Annulée par l'utilisateur"
        reservation.save(
            update_fields=[
                "status",
                "cancelled_by",
                "cancelled_at",
                "cancellation_reason",
                "updated_at",
            ]
        )

        daily_lock.confirmed_count = Reservation.objects.filter(
            date=reservation.date,
            status=Reservation.Status.CONFIRMED,
        ).count()
        daily_lock.save(update_fields=["confirmed_count", "updated_at"])

        record_audit(
            actor=actor,
            action=AuditLog.Action.RESERVATION_CANCELLED,
            target_type="Reservation",
            target_id=str(reservation.pk),
            target_employee=reservation.employee,
            target_date=reservation.date,
            week_start_date=reservation.week_start_date,
            previous_status=prev_status,
            new_status=Reservation.Status.CANCELLED,
            details=(
                f"Réservation du {format_date_fr(reservation.date)} annulée par "
                f"{actor.get_display_name()} ({reservation.cancellation_reason})."
            ),
        )
        create_notification(
            recipient=reservation.employee,
            category=Notification.Category.RESERVATION_CANCELLED,
            title="Réservation annulée",
            message=f"Votre télétravail du {format_date_fr(reservation.date)} a été annulé.",
            link_url="/planning/",
        )

    return reservation


def declare_absence(
    *,
    employee: Employee,
    start_date: date,
    end_date: date,
    actor: Employee,
    reason: str = "",
    existing_reservation_action: str | None = None,
    now: datetime | None = None,
) -> Absence:
    """
    Déclare une absence administrateur.
    - Si le collaborateur a déjà des réservations confirmées sur la période et qu'aucune décision
      ('KEEP' ou 'CANCEL') n'a été prise, lève AbsenceConflictError sans supprimer silencieusement.
    - Si le collaborateur était prioritaire sur une semaine couverte, marque le tour SKIPPED
      et libère immédiatement les réservations pour les autres collaborateurs.
    """
    if not actor.is_admin_role:
        raise BusinessRuleError("UNAUTHORIZED", "Action réservée aux administrateurs.")

    if start_date > end_date:
        raise BusinessRuleError(
            "INVALID_DATE_RANGE",
            "La date de début d'absence doit être antérieure ou égale à la date de fin.",
        )

    current_now = get_now(now)
    existing_reservations = list(
        Reservation.objects.filter(
            employee=employee,
            status=Reservation.Status.CONFIRMED,
            date__gte=start_date,
            date__lte=end_date,
        ).order_by("date")
    )

    if existing_reservations and existing_reservation_action not in {"KEEP", "CANCEL"}:
        dates_str = ", ".join(format_date_fr(r.date) for r in existing_reservations)
        raise AbsenceConflictError(
            f"{employee.get_display_name()} possède déjà {len(existing_reservations)} réservation(s) "
            f"confirmée(s) sur cette période ({dates_str}). Veuillez choisir si vous souhaitez les annuler ou les conserver.",
            existing_reservations=existing_reservations,
        )

    config = get_or_create_active_config()

    # Calcul de toutes les semaines touchées par l'absence
    affected_weeks: list[date] = []
    cursor = get_week_start(start_date)
    last_week = get_week_start(end_date)
    while cursor <= last_week:
        affected_weeks.append(cursor)
        cursor += timedelta(days=7)

    with transaction.atomic():
        # Ordre canonique : Employee -> WeeklyRotations (triées) -> DailyCapacityLocks (triés)
        locked_employee = Employee.objects.select_for_update().get(pk=employee.pk)

        locked_rotations = []
        for ws in affected_weeks:
            locked_rotations.append(ensure_weekly_rotation(ws, lock=True, now=current_now))

        if existing_reservations and existing_reservation_action == "CANCEL":
            unique_dates = sorted({r.date for r in existing_reservations})
            locks_by_date = {
                d: _get_or_create_locked_daily_capacity(d, config.max_employees_per_day)
                for d in unique_dates
            }
            for res in Reservation.objects.select_for_update().filter(
                pk__in=[r.pk for r in existing_reservations],
                status=Reservation.Status.CONFIRMED,
            ):
                res.status = Reservation.Status.CANCELLED
                res.cancelled_by = actor
                res.cancelled_at = current_now
                res.cancellation_reason = "Annulée suite à la déclaration d'absence par l'administrateur"
                res.save(
                    update_fields=[
                        "status",
                        "cancelled_by",
                        "cancelled_at",
                        "cancellation_reason",
                        "updated_at",
                    ]
                )
                d_lock = locks_by_date[res.date]
                d_lock.confirmed_count = Reservation.objects.filter(
                    date=res.date, status=Reservation.Status.CONFIRMED
                ).count()
                d_lock.save(update_fields=["confirmed_count", "updated_at"])

                record_audit(
                    actor=actor,
                    action=AuditLog.Action.RESERVATION_CANCELLED,
                    target_type="Reservation",
                    target_id=str(res.pk),
                    target_employee=locked_employee,
                    target_date=res.date,
                    week_start_date=res.week_start_date,
                    previous_status=Reservation.Status.CONFIRMED,
                    new_status=Reservation.Status.CANCELLED,
                    details=res.cancellation_reason,
                )

        week_span = affected_weeks[0] if len(affected_weeks) == 1 else None
        absence = Absence.objects.create(
            employee=locked_employee,
            start_date=start_date,
            end_date=end_date,
            week_start_date=week_span,
            reason=reason.strip(),
            is_active=True,
            declared_by=actor,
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
                "existing_reservation_action": existing_reservation_action or "NONE",
            },
            details=f"Absence déclarée du {format_date_fr(start_date)} au {format_date_fr(end_date)}. Motif : {reason or 'Non précisé'}.",
        )

        create_notification(
            recipient=locked_employee,
            category=Notification.Category.ABSENCE_DECLARED,
            title="Absence enregistrée",
            message=f"Une absence a été enregistrée du {format_date_fr(start_date)} au {format_date_fr(end_date)}.",
            link_url="/planning/",
        )

        for rotation in locked_rotations:
            if (
                rotation.priority_employee_id == locked_employee.pk
                and not rotation.is_priority_released
            ):
                prev_status = rotation.status
                rotation.status = WeeklyRotation.Status.SKIPPED
                rotation.released_at = current_now
                rotation.released_by = actor
                rotation.release_reason = reason.strip() or "Collaborateur déclaré absent"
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
                    target_employee=locked_employee,
                    week_start_date=rotation.week_start_date,
                    previous_status=prev_status,
                    new_status=WeeklyRotation.Status.SKIPPED,
                    details=(
                        f"Tour de priorité sauté pour {locked_employee.get_display_name()} "
                        f"(semaine du {format_date_fr(rotation.week_start_date)})."
                    ),
                )
                others = Employee.objects.filter(
                    is_active=True, is_in_rotation=True
                ).exclude(pk=locked_employee.pk)
                notify_employees(
                    others,
                    category=Notification.Category.PRIORITY_RELEASED,
                    title="Priorité libérée (absence)",
                    message=(
                        f"{locked_employee.get_display_name()} étant absent(e), la semaine du "
                        f"{format_date_fr(rotation.week_start_date)} est immédiatement ouverte aux réservations."
                    ),
                    link_url="/reservations/",
                )

    return absence


def get_week_overview(week_start: date, *, now: datetime | None = None) -> dict:
    """Construit la vue complète d'une semaine (lundi à vendredi) pour l'interface et les exports."""
    monday = get_week_start(week_start)
    current_now = get_now(now)
    today = current_now.date()
    config = get_or_create_active_config()

    rotation = ensure_weekly_rotation(monday, lock=False, now=current_now)
    # Synchronisation si l'échéance est dépassée ou activée en temps réel
    effective_status = get_effective_rotation_status(rotation, now=current_now)
    if effective_status != rotation.status and not rotation.is_priority_released:
        with transaction.atomic():
            locked_rot = WeeklyRotation.objects.select_for_update().get(pk=rotation.pk)
            rotation = sync_rotation_status_locked(locked_rot, now=current_now)
            effective_status = rotation.status

    week_days = get_week_days(monday)
    holidays_map = {
        h.date: h
        for h in PublicHoliday.objects.filter(date__in=week_days)
    }
    reservations = list(
        Reservation.objects.filter(
            week_start_date=monday,
            status=Reservation.Status.CONFIRMED,
        )
        .select_related("employee")
        .order_by("date", "employee__rotation_order", "employee__display_name")
    )
    absences = list(
        Absence.objects.filter(
            is_active=True,
            start_date__lte=week_days[-1],
            end_date__gte=week_days[0],
        ).select_related("employee")
    )
    locks_map = {
        lock.date: lock
        for lock in DailyCapacityLock.objects.filter(date__in=week_days)
    }

    reservations_by_day: dict[date, list[Reservation]] = {d: [] for d in week_days}
    for res in reservations:
        if res.date in reservations_by_day:
            reservations_by_day[res.date].append(res)

    days_data = []
    total_confirmed = 0
    total_capacity = 0
    for d in week_days:
        holiday = holidays_map.get(d)
        day_reservations = reservations_by_day[d]
        lock_obj = locks_map.get(d)
        max_cap = lock_obj.max_capacity if lock_obj else config.max_employees_per_day
        occupied = len(day_reservations)
        is_blocked = bool(holiday and holiday.is_blocking)
        remaining = 0 if is_blocked else max(0, max_cap - occupied)
        if not is_blocked:
            total_confirmed += occupied
            total_capacity += max_cap

        day_absences = [
            a for a in absences if a.start_date <= d <= a.end_date
        ]
        days_data.append(
            {
                "date": d,
                "weekday_name": FRENCH_WEEKDAYS[d.weekday()].capitalize(),
                "is_today": d == today,
                "is_past": d < today,
                "holiday": holiday,
                "is_blocked": is_blocked,
                "reservations": day_reservations,
                "absences": day_absences,
                "occupied": occupied,
                "max_capacity": max_cap,
                "remaining": remaining,
                "is_full": not is_blocked and occupied >= max_cap,
            }
        )

    team_employees = get_rotation_order(config)
    employee_counts = {emp.pk: 0 for emp in team_employees}
    for res in reservations:
        employee_counts[res.employee_id] = employee_counts.get(res.employee_id, 0) + 1

    weekly_limit = rotation.max_days_per_week_snapshot or config.max_days_per_week
    next_week_monday = monday + timedelta(days=7)
    next_rotation = ensure_weekly_rotation(next_week_monday, lock=False, now=current_now)

    return {
        "week_start": monday,
        "week_end": week_days[-1],
        "iso_year": rotation.iso_year,
        "iso_week": rotation.iso_week,
        "rotation": rotation,
        "effective_status": effective_status,
        "effective_status_label": WeeklyRotation.Status(effective_status).label,
        "deadline_local": rotation.priority_deadline_at.astimezone(BRUSSELS_TZ),
        "next_rotation": next_rotation,
        "days": days_data,
        "reservations": reservations,
        "absences": absences,
        "team_employees": team_employees,
        "employee_counts": employee_counts,
        "weekly_limit": weekly_limit,
        "total_confirmed": total_confirmed,
        "total_capacity": total_capacity,
        "total_remaining": max(0, total_capacity - total_confirmed),
        "config": config,
    }
