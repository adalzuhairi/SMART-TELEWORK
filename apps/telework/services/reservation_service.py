from datetime import date, datetime, timedelta
from django.db import IntegrityError, connection, transaction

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

from .exceptions import AbsenceConflictError, BusinessRuleError, HolidayConflictError
from .leave_service import (
    find_leave_conflicts,
    get_employee_week_leave_profile,
)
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
    compute_arbitration_cutoff,
    compute_booking_window,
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


def settle_pending_reservations_for_date(
    target_date: date,
    *,
    now: datetime | None = None,
    force: bool = False,
) -> dict:
    """
    Arbitre de façon atomique et sûre en concurrence les demandes PENDING d'une date donnée
    une fois l'échéance d'arbitrage atteinte (ou si force=True).

    Ordre canonique des verrous :
    0. Verrou consultatif PostgreSQL par date (pg_advisory_xact_lock)
    1. Employees candidats triés par pk croissant
    2. WeeklyRotation
    3. DailyCapacityLock
    4. Reservations PENDING triées par pk croissant
    """
    from .equity_service import rank_candidates_for_date

    current_now = get_now(now)
    if not Reservation.objects.filter(
        date=target_date, status=Reservation.Status.PENDING
    ).exists():
        return {"settled": False, "promoted": [], "rejected": []}

    config = get_or_create_active_config()
    default_cutoff = compute_arbitration_cutoff(
        target_date,
        config.arbitration_days_before,
        config.arbitration_cutoff_time,
    )
    week_start = get_week_start(target_date)
    is_blocked_holiday = PublicHoliday.objects.filter(
        date=target_date, is_blocking=True
    ).exists()

    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    [91000000 + target_date.toordinal()],
                )

        pending_preview = list(
            Reservation.objects.filter(
                date=target_date, status=Reservation.Status.PENDING
            ).values_list("pk", "employee_id", "arbitration_cutoff_at")
        )
        if not pending_preview:
            return {"settled": False, "promoted": [], "rejected": []}

        cutoffs = [c for _, _, c in pending_preview if c is not None]
        effective_cutoff = min(cutoffs) if cutoffs else default_cutoff
        if not force and current_now < effective_cutoff:
            return {"settled": False, "promoted": [], "rejected": []}

        # 1. Employees triés par pk croissant
        emp_ids = sorted({emp_id for _, emp_id, _ in pending_preview})
        locked_employees = {
            e.pk: e
            for e in Employee.objects.select_for_update()
            .filter(pk__in=emp_ids)
            .order_by("pk")
        }

        # 2. WeeklyRotation
        rotation = ensure_weekly_rotation(week_start, lock=True, now=current_now)
        rotation = sync_rotation_status_locked(rotation, now=current_now)

        # 3. DailyCapacityLock
        daily_lock = _get_or_create_locked_daily_capacity(
            target_date, config.max_employees_per_day
        )

        # 4. Reservations PENDING triées par pk croissant
        pending_reservations = list(
            Reservation.objects.select_for_update()
            .filter(date=target_date, status=Reservation.Status.PENDING)
            .order_by("pk")
        )
        if not pending_reservations:
            return {"settled": False, "promoted": [], "rejected": []}

        candidates = [
            locked_employees[r.employee_id]
            for r in pending_reservations
            if r.employee_id in locked_employees
        ]
        ranked = rank_candidates_for_date(target_date, candidates=candidates)
        res_by_emp = {r.employee_id: r for r in pending_reservations}

        daily_limit = daily_lock.max_capacity or config.max_employees_per_day
        confirmed_day_count = Reservation.objects.filter(
            date=target_date, status=Reservation.Status.CONFIRMED
        ).count()
        remaining_slots = max(0, daily_limit - confirmed_day_count)
        base_weekly_limit = rotation.max_days_per_week_snapshot or config.max_days_per_week

        promoted = []
        rejected = []
        winners_names = []

        for item in ranked:
            emp = locked_employees[item["employee"].pk]
            res = res_by_emp[emp.pk]

            ineligible_reason = ""
            if not emp.is_active:
                ineligible_reason = "Compte désactivé avant la clôture d'arbitrage."
            elif is_blocked_holiday or target_date < current_now.date() or target_date.weekday() >= 5:
                ineligible_reason = "Date non réservable à l'échéance d'arbitrage."
            elif Reservation.objects.filter(
                employee=emp, date=target_date, status=Reservation.Status.CONFIRMED
            ).exists():
                ineligible_reason = "Vous avez déjà une réservation confirmée pour cette date."
            elif not rotation.is_priority_released and emp.pk != rotation.priority_employee_id:
                ineligible_reason = (
                    f"{rotation.priority_employee.get_display_name()} détient encore la priorité hebdomadaire."
                )
            else:
                leave_profile = get_employee_week_leave_profile(
                    emp,
                    week_start,
                    config_max_days=base_weekly_limit,
                    holiday_quota_policy=config.holiday_quota_policy,
                )
                weekly_limit = min(base_weekly_limit, leave_profile["allowed_weekly_quota"])
                confirmed_week_count = Reservation.objects.filter(
                    employee=emp,
                    week_start_date=week_start,
                    status=Reservation.Status.CONFIRMED,
                ).count()
                if target_date in leave_profile["leave_days"] or Absence.objects.filter(
                    employee=emp,
                    is_active=True,
                    start_date__lte=target_date,
                    end_date__gte=target_date,
                ).exists():
                    ineligible_reason = "Congé ou absence déclaré(e) sur cette journée."
                elif leave_profile["allowed_weekly_quota"] == 0:
                    if leave_profile["leave_count"] >= 2:
                        ineligible_reason = "Aucun droit au télétravail (2 jours de congé ou plus cette semaine)."
                    else:
                        ineligible_reason = "Aucun droit au télétravail cette semaine (jours fériés)."
                elif target_date in leave_profile["adjacent_forbidden_days"]:
                    ineligible_reason = "Journée devenue interdite car adjacente à un congé."
                elif confirmed_week_count >= weekly_limit:
                    ineligible_reason = "Quota hebdomadaire déjà atteint au moment de l'arbitrage."

            if not ineligible_reason and remaining_slots > 0:
                res.status = Reservation.Status.CONFIRMED
                res.arbitration_cutoff_at = None
                res.save(update_fields=["status", "arbitration_cutoff_at", "updated_at"])
                remaining_slots -= 1
                confirmed_day_count += 1
                daily_lock.confirmed_count = confirmed_day_count
                daily_lock.save(update_fields=["confirmed_count", "updated_at"])

                new_week_count = confirmed_week_count + 1
                if (
                    emp.pk == rotation.priority_employee_id
                    and not rotation.is_priority_released
                    and new_week_count >= weekly_limit
                ):
                    prev_rot = rotation.status
                    rotation.status = WeeklyRotation.Status.COMPLETED
                    rotation.released_at = current_now
                    rotation.released_by = emp
                    rotation.release_reason = "Quota hebdomadaire atteint après arbitrage"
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
                        actor=emp,
                        action=AuditLog.Action.PRIORITY_COMPLETED,
                        target_type="WeeklyRotation",
                        target_id=str(rotation.pk),
                        target_employee=emp,
                        week_start_date=week_start,
                        previous_status=prev_rot,
                        new_status=rotation.status,
                        details="Priorité libérée suite à la confirmation par arbitrage.",
                    )

                record_audit(
                    actor=None,
                    action=AuditLog.Action.ARBITRATION_PROMOTED,
                    target_type="Reservation",
                    target_id=str(res.pk),
                    target_employee=emp,
                    target_date=target_date,
                    week_start_date=week_start,
                    previous_status=Reservation.Status.PENDING,
                    new_status=Reservation.Status.CONFIRMED,
                    details=(
                        f"Demande confirmée par arbitrage d'équité (rang #{item['rank']} : {item['explanation']})."
                    ),
                )
                create_notification(
                    recipient=emp,
                    category=Notification.Category.RESERVATION_CONFIRMED,
                    title="Réservation confirmée par arbitrage",
                    message=f"Votre demande pour le {format_date_fr(target_date)} a été retenue et confirmée.",
                    link_url="/planning/",
                )
                winners_names.append(emp.get_display_name())
                promoted.append(res)
            else:
                reason = ineligible_reason or (
                    f"Place attribuée à {', '.join(winners_names)} selon le classement d'équité."
                    if winners_names
                    else "Capacité journalière complète lors de l'arbitrage."
                )
                res.status = Reservation.Status.CANCELLED
                res.cancelled_at = current_now
                res.cancellation_reason = reason
                res.save(
                    update_fields=[
                        "status",
                        "cancelled_at",
                        "cancellation_reason",
                        "updated_at",
                    ]
                )
                record_audit(
                    actor=None,
                    action=AuditLog.Action.ARBITRATION_REJECTED,
                    target_type="Reservation",
                    target_id=str(res.pk),
                    target_employee=emp,
                    target_date=target_date,
                    week_start_date=week_start,
                    previous_status=Reservation.Status.PENDING,
                    new_status=Reservation.Status.CANCELLED,
                    details=reason,
                )
                if emp.is_active:
                    create_notification(
                        recipient=emp,
                        category=Notification.Category.RESERVATION_REJECTED,
                        title="Demande non retenue à l'arbitrage",
                        message=f"{format_date_fr(target_date)} : {reason}",
                        link_url="/reservations/",
                    )
                rejected.append(res)

        return {"settled": True, "promoted": promoted, "rejected": rejected}


def create_reservation(
    *,
    employee: Employee,
    target_date: date,
    actor: Employee,
    notes: str = "",
    now: datetime | None = None,
    admin_override: bool = False,
    override_reason: str = "",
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

        if admin_override:
            if not actor.is_admin_role:
                raise BusinessRuleError(
                    "UNAUTHORIZED",
                    "Seul un administrateur peut appliquer une exception explicite.",
                )
            if not override_reason.strip():
                raise BusinessRuleError(
                    "OVERRIDE_REASON_REQUIRED",
                    "Un motif obligatoire est requis pour toute exception administrative.",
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

        opens_at, closes_at = compute_booking_window(
            week_start, config.booking_open_days_before
        )
        if not admin_override:
            if current_now >= closes_at:
                raise BusinessRuleError(
                    "WEEK_ALREADY_STARTED",
                    f"Réservation refusée : la semaine du {format_date_fr(week_start)} a déjà commencé. Les nouvelles réservations ne sont plus possibles sans exception administrative.",
                )
            if current_now < opens_at:
                raise BusinessRuleError(
                    "BOOKING_WINDOW_NOT_OPEN",
                    f"Réservation refusée : les réservations pour la semaine du {format_date_fr(week_start)} n'ouvrent que le {opens_at:%d/%m/%Y à %H:%M}.",
                )

        # Si l'échéance d'arbitrage est déjà atteinte, arbitre d'abord les demandes PENDING en attente
        settle_pending_reservations_for_date(target_date, now=current_now)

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

            # Validation doublon confirmé ou en attente
            if Reservation.objects.filter(
                employee=locked_employee,
                date=target_date,
                status=Reservation.Status.CONFIRMED,
            ).exists():
                raise BusinessRuleError(
                    "DUPLICATE_RESERVATION",
                    "Réservation refusée : vous avez déjà une réservation confirmée pour cette date.",
                )
            if Reservation.objects.filter(
                employee=locked_employee,
                date=target_date,
                status=Reservation.Status.PENDING,
            ).exists():
                raise BusinessRuleError(
                    "DUPLICATE_PENDING",
                    "Vous avez déjà une demande en attente d'arbitrage pour cette date.",
                )

            # Validation absence directe + règles de congés et jours fériés
            base_weekly_limit = rotation.max_days_per_week_snapshot or config.max_days_per_week
            leave_profile = get_employee_week_leave_profile(
                locked_employee,
                week_start,
                config_max_days=base_weekly_limit,
                holiday_quota_policy=config.holiday_quota_policy,
            )
            if not admin_override:
                if (
                    target_date in leave_profile["leave_days"]
                    or Absence.objects.filter(
                        employee=locked_employee,
                        is_active=True,
                        start_date__lte=target_date,
                        end_date__gte=target_date,
                    ).exists()
                ):
                    raise BusinessRuleError(
                        "EMPLOYEE_ABSENT",
                        "Réservation refusée : une absence ou un congé est déclaré pour cette date.",
                    )

                if leave_profile["allowed_weekly_quota"] == 0:
                    if leave_profile["leave_count"] >= 2:
                        raise BusinessRuleError(
                            "LEAVE_ZERO_TELEWORK_WEEK",
                            "Réservation refusée : vous avez déclaré au moins deux jours de congé cette semaine. Vous ne disposez donc d'aucun droit au télétravail cette semaine.",
                        )
                    raise BusinessRuleError(
                        "HOLIDAY_ZERO_TELEWORK_WEEK",
                        "Réservation refusée : le nombre de jours fériés cette semaine ne permet aucun jour de télétravail.",
                    )

                if target_date in leave_profile["adjacent_forbidden_days"]:
                    day_name = FRENCH_WEEKDAYS[target_date.weekday()]
                    raise BusinessRuleError(
                        "LEAVE_ADJACENT_FORBIDDEN",
                        f"Réservation refusée : le {day_name} est interdit au télétravail car il est directement adjacent à un congé.",
                    )

                # Validation fenêtre de priorité hebdomadaire
                if not rotation.is_priority_released and locked_employee.pk != rotation.priority_employee_id:
                    prio_name = rotation.priority_employee.get_display_name()
                    raise BusinessRuleError(
                        "PRIORITY_ACTIVE",
                        f"Réservation impossible : {prio_name} bénéficie actuellement de la priorité de réservation.",
                    )

            # Validation quota hebdomadaire (adapté selon jours fériés et congés)
            weekly_limit = (
                base_weekly_limit
                if admin_override
                else min(base_weekly_limit, leave_profile["allowed_weekly_quota"])
            )
            confirmed_week_count = Reservation.objects.filter(
                employee=locked_employee,
                week_start_date=week_start,
                status=Reservation.Status.CONFIRMED,
            ).count()
            if not admin_override and confirmed_week_count >= weekly_limit:
                if (
                    leave_profile["holiday_count"] > 0
                    and leave_profile["holiday_adjusted_quota"] <= leave_profile["leave_adjusted_quota"]
                ):
                    word = number_word_fr(weekly_limit)
                    raise BusinessRuleError(
                        "WEEKLY_LIMIT_WITH_HOLIDAY_REACHED",
                        f"Réservation refusée : en raison des jours fériés cette semaine, vous êtes limité à {word} jour{'s' if weekly_limit > 1 else ''} de télétravail.",
                    )
                if leave_profile["leave_count"] == 1:
                    raise BusinessRuleError(
                        "WEEKLY_LIMIT_WITH_LEAVE_REACHED",
                        "Réservation refusée : vous avez déjà un jour de congé cette semaine et êtes limité à un seul jour de télétravail.",
                    )
                raise BusinessRuleError(
                    "WEEKLY_LIMIT_REACHED",
                    f"Réservation refusée : vous avez déjà atteint votre limite de {number_word_fr(weekly_limit)} jours cette semaine.",
                )

            # Validation capacité journalière (toujours absolue, même en cas d'exception administrative)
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

            # Dernière place disponible avant l'heure limite d'arbitrage -> file PENDING
            cutoff_at = compute_arbitration_cutoff(
                target_date,
                config.arbitration_days_before,
                config.arbitration_cutoff_time,
            )
            is_last_slot = daily_limit >= 1 and confirmed_day_count == (daily_limit - 1)
            if not admin_override and is_last_slot and current_now < cutoff_at:
                reservation = Reservation.objects.create(
                    employee=locked_employee,
                    date=target_date,
                    week_start_date=week_start,
                    weekly_rotation=rotation,
                    status=Reservation.Status.PENDING,
                    arbitration_cutoff_at=cutoff_at,
                    created_by=actor,
                    notes=notes.strip(),
                )
                record_audit(
                    actor=actor,
                    action=AuditLog.Action.RESERVATION_PENDING,
                    target_type="Reservation",
                    target_id=str(reservation.pk),
                    target_employee=locked_employee,
                    target_date=target_date,
                    week_start_date=week_start,
                    previous_status="",
                    new_status=Reservation.Status.PENDING,
                    new_data={
                        "date": target_date.isoformat(),
                        "arbitration_cutoff_at": cutoff_at.isoformat(),
                    },
                    details=(
                        f"Demande mise en attente d'arbitrage sur la dernière place pour le "
                        f"{format_date_fr(target_date)} (décision le {cutoff_at:%d/%m/%Y à %H:%M})."
                    ),
                )
                create_notification(
                    recipient=locked_employee,
                    category=Notification.Category.RESERVATION_PENDING,
                    title="Demande en attente d'arbitrage",
                    message=(
                        f"Votre demande pour la dernière place du {format_date_fr(target_date)} est enregistrée. "
                        f"L'attribution selon l'équité aura lieu le {cutoff_at:%d/%m/%Y à %H:%M}."
                    ),
                    link_url="/reservations/",
                )
                return reservation

            # Création effective (2 places ou moins occupées sur 3, ou après l'heure limite d'arbitrage)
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

            if admin_override:
                record_audit(
                    actor=actor,
                    action=AuditLog.Action.ADMIN_EXCEPTION,
                    target_type="Reservation",
                    target_id=str(reservation.pk),
                    target_employee=locked_employee,
                    target_date=target_date,
                    week_start_date=week_start,
                    new_status=Reservation.Status.CONFIRMED,
                    details=f"Exception administrative accordée pour le {format_date_fr(target_date)} : {override_reason.strip()}",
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


def modify_reservation(
    *,
    reservation_id: int,
    new_date: date,
    actor: Employee,
    notes: str = "",
    now: datetime | None = None,
) -> Reservation:
    """
    Déplace atomiquement une réservation confirmée vers une nouvelle date
    en appliquant toutes les règles (congés, priorité, quota, capacité, concurrence).
    """
    current_now = get_now(now)
    today = current_now.date()

    preview = Reservation.objects.select_related("employee").filter(pk=reservation_id).first()
    if preview is None:
        raise BusinessRuleError("NOT_FOUND", "Réservation introuvable.")

    if actor.pk != preview.employee_id and not actor.is_admin_role:
        raise BusinessRuleError(
            "UNAUTHORIZED",
            "Action non autorisée : vous ne pouvez pas modifier la réservation d'un autre collaborateur.",
        )

    if new_date < today:
        raise BusinessRuleError("PAST_DATE", "Impossible de déplacer une réservation vers une date passée.")
    if new_date.weekday() >= 5:
        raise BusinessRuleError("WEEKEND", "Les réservations ne sont pas autorisées le week-end.")
    holiday = PublicHoliday.objects.filter(date=new_date, is_blocking=True).first()
    if holiday is not None:
        raise BusinessRuleError(
            "PUBLIC_HOLIDAY",
            f"La journée du {format_date_fr(new_date)} est fériée ({holiday.name}).",
        )

    config = get_or_create_active_config()
    old_date = preview.date
    old_week_start = preview.week_start_date
    new_week_start = get_week_start(new_date)

    if old_date == new_date:
        return preview

    opens_at, closes_at = compute_booking_window(
        new_week_start, config.booking_open_days_before
    )
    if current_now >= closes_at:
        raise BusinessRuleError(
            "WEEK_ALREADY_STARTED",
            f"Réservation refusée : la semaine du {format_date_fr(new_week_start)} a déjà commencé.",
        )
    if current_now < opens_at:
        raise BusinessRuleError(
            "BOOKING_WINDOW_NOT_OPEN",
            f"Réservation refusée : les réservations pour la semaine du {format_date_fr(new_week_start)} n'ouvrent que le {opens_at:%d/%m/%Y à %H:%M}.",
        )

    settle_pending_reservations_for_date(new_date, now=current_now)

    with transaction.atomic():
        locked_employee = Employee.objects.select_for_update().get(pk=preview.employee_id)
        weeks_to_lock = sorted({old_week_start, new_week_start})
        rotations_by_week = {
            ws: sync_rotation_status_locked(
                ensure_weekly_rotation(ws, lock=True, now=current_now), now=current_now
            )
            for ws in weeks_to_lock
        }
        dates_to_lock = sorted({old_date, new_date})
        locks_by_date = {
            d: _get_or_create_locked_daily_capacity(d, config.max_employees_per_day)
            for d in dates_to_lock
        }

        reservation = Reservation.objects.select_for_update().get(pk=reservation_id)
        if reservation.status != Reservation.Status.CONFIRMED:
            raise BusinessRuleError("INVALID_STATUS", "Seule une réservation confirmée peut être modifiée.")

        if reservation.date < today and not actor.is_admin_role:
            raise BusinessRuleError("PAST_MODIFICATION", "Impossible de modifier une réservation passée.")

        if Reservation.objects.filter(
            employee=locked_employee,
            date=new_date,
            status__in=[Reservation.Status.CONFIRMED, Reservation.Status.PENDING],
        ).exclude(pk=reservation.pk).exists():
            raise BusinessRuleError(
                "DUPLICATE_RESERVATION",
                "Vous avez déjà une réservation confirmée ou en attente pour cette date.",
            )

        new_rotation = rotations_by_week[new_week_start]
        base_weekly_limit = new_rotation.max_days_per_week_snapshot or config.max_days_per_week
        leave_profile = get_employee_week_leave_profile(
            locked_employee,
            new_week_start,
            config_max_days=base_weekly_limit,
            holiday_quota_policy=config.holiday_quota_policy,
        )
        if new_date in leave_profile["leave_days"]:
            raise BusinessRuleError("EMPLOYEE_ABSENT", "Réservation refusée : vous êtes en congé à cette date.")
        if leave_profile["allowed_weekly_quota"] == 0:
            if leave_profile["leave_count"] >= 2:
                raise BusinessRuleError(
                    "LEAVE_ZERO_TELEWORK_WEEK",
                    "Réservation refusée : vous avez au moins deux jours de congé cette semaine.",
                )
            raise BusinessRuleError(
                "HOLIDAY_ZERO_TELEWORK_WEEK",
                "Réservation refusée : les jours fériés cette semaine ne permettent aucun télétravail.",
            )
        if new_date in leave_profile["adjacent_forbidden_days"]:
            raise BusinessRuleError(
                "LEAVE_ADJACENT_FORBIDDEN",
                f"Réservation refusée : le {FRENCH_WEEKDAYS[new_date.weekday()]} est adjacent à un congé.",
            )

        if not new_rotation.is_priority_released and locked_employee.pk != new_rotation.priority_employee_id:
            raise BusinessRuleError(
                "PRIORITY_ACTIVE",
                f"Réservation impossible : {new_rotation.priority_employee.get_display_name()} bénéficie actuellement de la priorité.",
            )

        weekly_limit = min(base_weekly_limit, leave_profile["allowed_weekly_quota"])
        other_week_count = (
            Reservation.objects.filter(
                employee=locked_employee,
                week_start_date=new_week_start,
                status=Reservation.Status.CONFIRMED,
            )
            .exclude(pk=reservation.pk)
            .count()
        )
        if other_week_count >= weekly_limit:
            raise BusinessRuleError(
                "WEEKLY_LIMIT_REACHED",
                "Réservation refusée : votre quota hebdomadaire pour cette semaine est atteint.",
            )

        new_lock = locks_by_date[new_date]
        daily_limit = new_lock.max_capacity or config.max_employees_per_day
        confirmed_on_new = Reservation.objects.filter(
            date=new_date, status=Reservation.Status.CONFIRMED
        ).count()
        if confirmed_on_new >= daily_limit:
            raise BusinessRuleError(
                "DAILY_CAPACITY_FULL",
                f"Réservation refusée : {number_word_fr(daily_limit)} collaborateurs sont déjà en télétravail ce {FRENCH_WEEKDAYS[new_date.weekday()]}.",
            )

        cutoff_at = compute_arbitration_cutoff(
            new_date,
            config.arbitration_days_before,
            config.arbitration_cutoff_time,
        )
        is_last_slot_new = daily_limit >= 1 and confirmed_on_new == (daily_limit - 1)
        new_status = (
            Reservation.Status.PENDING
            if (is_last_slot_new and current_now < cutoff_at)
            else Reservation.Status.CONFIRMED
        )

        reservation.date = new_date
        reservation.week_start_date = new_week_start
        reservation.weekly_rotation = new_rotation
        reservation.status = new_status
        reservation.arbitration_cutoff_at = cutoff_at if new_status == Reservation.Status.PENDING else None
        if notes.strip():
            reservation.notes = notes.strip()
        reservation.save(
            update_fields=[
                "date",
                "week_start_date",
                "weekly_rotation",
                "status",
                "arbitration_cutoff_at",
                "notes",
                "updated_at",
            ]
        )

        for d, lock_obj in locks_by_date.items():
            lock_obj.confirmed_count = Reservation.objects.filter(
                date=d, status=Reservation.Status.CONFIRMED
            ).count()
            lock_obj.save(update_fields=["confirmed_count", "updated_at"])

        record_audit(
            actor=actor,
            action=(
                AuditLog.Action.RESERVATION_PENDING
                if new_status == Reservation.Status.PENDING
                else AuditLog.Action.RESERVATION_UPDATED
            ),
            target_type="Reservation",
            target_id=str(reservation.pk),
            target_employee=locked_employee,
            target_date=new_date,
            week_start_date=new_week_start,
            previous_status=Reservation.Status.CONFIRMED,
            new_status=new_status,
            previous_data={"date": old_date.isoformat()},
            new_data={"date": new_date.isoformat()},
            details=f"Réservation déplacée du {format_date_fr(old_date)} au {format_date_fr(new_date)}.",
        )
        return reservation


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
        reservation.arbitration_cutoff_at = None
        reservation.cancellation_reason = reason.strip() or (
            "Demande en attente retirée par l'utilisateur"
            if prev_status == Reservation.Status.PENDING
            else "Annulée par l'utilisateur"
        )
        reservation.save(
            update_fields=[
                "status",
                "cancelled_by",
                "cancelled_at",
                "arbitration_cutoff_at",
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
    today = current_now.date()
    conflicts = find_leave_conflicts(
        employee,
        start_date=start_date,
        end_date=end_date,
        today=today,
    )
    existing_reservations = [c["reservation"] for c in conflicts]
    # Conserve aussi la détection sur la plage exacte si l'administrateur vise des dates passées/directes
    if not existing_reservations:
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
            f"confirmée(s) incompatible(s) ({dates_str}). Veuillez choisir si vous souhaitez les annuler ou les conserver.",
            existing_reservations=existing_reservations,
        )

    if existing_reservations and existing_reservation_action == "KEEP" and not reason.strip():
        raise BusinessRuleError(
            "OVERRIDE_REASON_REQUIRED",
            "Un motif obligatoire est requis pour conserver exceptionnellement des réservations incompatibles avec un congé.",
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
        if existing_reservations and existing_reservation_action == "KEEP":
            record_audit(
                actor=actor,
                action=AuditLog.Action.ADMIN_EXCEPTION,
                target_type="Absence",
                target_id=str(absence.pk),
                target_employee=locked_employee,
                target_date=start_date,
                week_start_date=week_span,
                new_status="ACTIVE",
                details=f"Exception administrative : réservations incompatibles conservées ({reason.strip()}).",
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


def create_public_holiday(
    *,
    holiday_date: date,
    name: str,
    is_blocking: bool,
    actor: Employee,
    existing_reservation_action: str | None = None,
    reason: str = "",
    now: datetime | None = None,
) -> PublicHoliday:
    """
    Crée un jour férié ou indisponible côté serveur.
    Si `is_blocking=True` et que des réservations CONFIRMED ou PENDING existent déjà
    pour cette date, exige une décision explicite ('CANCEL' ou 'KEEP') sans jamais
    supprimer silencieusement les réservations existantes.
    """
    if not actor.is_admin_role:
        raise BusinessRuleError("UNAUTHORIZED", "Action réservée aux administrateurs.")

    clean_name = (name or "").strip()
    if not clean_name:
        raise BusinessRuleError("INVALID_NAME", "L'intitulé du jour férié est obligatoire.")

    if PublicHoliday.objects.filter(date=holiday_date).exists():
        raise BusinessRuleError(
            "DUPLICATE_HOLIDAY",
            f"Un jour férié existe déjà pour le {format_date_fr(holiday_date)}.",
        )

    current_now = get_now(now)
    config = get_or_create_active_config()

    existing_reservations: list[Reservation] = []
    if is_blocking:
        existing_reservations = list(
            Reservation.objects.filter(
                date=holiday_date,
                status__in=[Reservation.Status.CONFIRMED, Reservation.Status.PENDING],
            )
            .select_related("employee")
            .order_by("status", "employee__display_name")
        )

    if existing_reservations and existing_reservation_action not in {"KEEP", "CANCEL"}:
        names_str = ", ".join(
            f"{r.employee.get_display_name()} ({r.get_status_display()})"
            for r in existing_reservations
        )
        raise HolidayConflictError(
            f"Le {format_date_fr(holiday_date)} comporte déjà {len(existing_reservations)} réservation(s) "
            f"ou demande(s) en attente ({names_str}). Choisissez si vous souhaitez les annuler ou conserver le jour férié exceptionnellement.",
            existing_reservations=existing_reservations,
        )

    if existing_reservations and existing_reservation_action == "KEEP" and not reason.strip():
        raise BusinessRuleError(
            "OVERRIDE_REASON_REQUIRED",
            "Un motif obligatoire est requis pour conserver exceptionnellement des réservations sur un jour férié bloquant.",
        )

    with transaction.atomic():
        daily_lock = _get_or_create_locked_daily_capacity(
            holiday_date, config.max_employees_per_day
        )

        if existing_reservations and existing_reservation_action == "CANCEL":
            locked_res = list(
                Reservation.objects.select_for_update()
                .filter(
                    pk__in=[r.pk for r in existing_reservations],
                    status__in=[Reservation.Status.CONFIRMED, Reservation.Status.PENDING],
                )
                .select_related("employee")
                .order_by("pk")
            )
            for res in locked_res:
                prev_status = res.status
                res.status = Reservation.Status.CANCELLED
                res.cancelled_by = actor
                res.cancelled_at = current_now
                res.arbitration_cutoff_at = None
                res.cancellation_reason = f"Annulée suite à l'ajout du jour férié '{clean_name}'"
                res.save(
                    update_fields=[
                        "status",
                        "cancelled_by",
                        "cancelled_at",
                        "arbitration_cutoff_at",
                        "cancellation_reason",
                        "updated_at",
                    ]
                )
                record_audit(
                    actor=actor,
                    action=AuditLog.Action.RESERVATION_CANCELLED,
                    target_type="Reservation",
                    target_id=str(res.pk),
                    target_employee=res.employee,
                    target_date=res.date,
                    week_start_date=res.week_start_date,
                    previous_status=prev_status,
                    new_status=Reservation.Status.CANCELLED,
                    details=res.cancellation_reason,
                )
                if res.employee.is_active:
                    create_notification(
                        recipient=res.employee,
                        category=Notification.Category.RESERVATION_CANCELLED,
                        title="Réservation annulée (jour férié)",
                        message=(
                            f"Votre créneau du {format_date_fr(res.date)} a été annulé suite à "
                            f"l'ajout du jour férié « {clean_name} »."
                        ),
                        link_url="/planning/",
                    )

            daily_lock.confirmed_count = Reservation.objects.filter(
                date=holiday_date, status=Reservation.Status.CONFIRMED
            ).count()
            daily_lock.save(update_fields=["confirmed_count", "updated_at"])

        holiday = PublicHoliday.objects.create(
            date=holiday_date,
            name=clean_name,
            is_blocking=is_blocking,
            created_by=actor,
        )
        record_audit(
            actor=actor,
            action=AuditLog.Action.HOLIDAY_CREATED,
            target_type="PublicHoliday",
            target_id=str(holiday.pk),
            target_date=holiday.date,
            new_status="BLOCKING" if holiday.is_blocking else "INFO",
            new_data={
                "date": holiday.date.isoformat(),
                "name": holiday.name,
                "existing_reservation_action": existing_reservation_action or "NONE",
            },
            details=f"Jour férié ajouté : {holiday.name} ({format_date_fr(holiday.date)}).",
        )
        if existing_reservations and existing_reservation_action == "KEEP":
            record_audit(
                actor=actor,
                action=AuditLog.Action.ADMIN_EXCEPTION,
                target_type="PublicHoliday",
                target_id=str(holiday.pk),
                target_date=holiday.date,
                new_status="BLOCKING",
                details=f"Exception administrative : réservations conservées sur jour férié ({reason.strip()}).",
            )

    return holiday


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
    for d in week_days:
        settle_pending_reservations_for_date(d, now=current_now)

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
    pending_reservations = list(
        Reservation.objects.filter(
            week_start_date=monday,
            status=Reservation.Status.PENDING,
        )
        .select_related("employee")
        .order_by("date", "created_at", "pk")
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

    pending_by_day: dict[date, list[Reservation]] = {d: [] for d in week_days}
    for res in pending_reservations:
        if res.date in pending_by_day:
            pending_by_day[res.date].append(res)

    days_data = []
    total_confirmed = 0
    total_capacity = 0
    for d in week_days:
        holiday = holidays_map.get(d)
        day_reservations = reservations_by_day[d]
        day_pending = pending_by_day[d]
        lock_obj = locks_map.get(d)
        max_cap = lock_obj.max_capacity if lock_obj else config.max_employees_per_day
        occupied = len(day_reservations)
        is_blocked = bool(holiday and holiday.is_blocking)
        remaining = 0 if is_blocked else max(0, max_cap - occupied)
        if not is_blocked:
            total_confirmed += occupied
            total_capacity += max_cap

        cutoff_local = compute_arbitration_cutoff(
            d, config.arbitration_days_before, config.arbitration_cutoff_time
        )
        requires_arbitration = (
            not is_blocked
            and max_cap >= 1
            and occupied == (max_cap - 1)
            and current_now < cutoff_local
        )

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
                "pending_reservations": day_pending,
                "pending_count": len(day_pending),
                "requires_arbitration": requires_arbitration,
                "arbitration_cutoff_local": cutoff_local,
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
    booking_opens_at, booking_closes_at = compute_booking_window(
        monday, config.booking_open_days_before
    )

    return {
        "week_start": monday,
        "week_end": week_days[-1],
        "iso_year": rotation.iso_year,
        "iso_week": rotation.iso_week,
        "rotation": rotation,
        "effective_status": effective_status,
        "effective_status_label": WeeklyRotation.Status(effective_status).label,
        "deadline_local": rotation.priority_deadline_at.astimezone(BRUSSELS_TZ),
        "booking_opens_at_local": booking_opens_at,
        "booking_closes_at_local": booking_closes_at,
        "is_booking_window_open": booking_opens_at <= current_now < booking_closes_at,
        "is_before_booking_open": current_now < booking_opens_at,
        "is_week_already_started": current_now >= booking_closes_at,
        "next_rotation": next_rotation,
        "days": days_data,
        "reservations": reservations,
        "pending_reservations": pending_reservations,
        "absences": absences,
        "team_employees": team_employees,
        "employee_counts": employee_counts,
        "weekly_limit": weekly_limit,
        "total_confirmed": total_confirmed,
        "total_capacity": total_capacity,
        "total_remaining": max(0, total_capacity - total_confirmed),
        "config": config,
    }
