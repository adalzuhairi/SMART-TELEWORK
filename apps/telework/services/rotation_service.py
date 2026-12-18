from datetime import date, datetime, time, timedelta
from django.conf import settings
from django.db import IntegrityError, transaction

from apps.accounts.models import Employee
from apps.audit.models import AuditLog, Notification
from apps.audit.services import notify_employees, record_audit
from apps.telework.models import (
    Absence,
    DailyCapacityLock,
    Reservation,
    RotationConfiguration,
    RotationOrderEntry,
    WeeklyRotation,
)

from .exceptions import BusinessRuleError
from .time_utils import (
    BRUSSELS_TZ,
    compute_week_priority_window,
    format_date_fr,
    get_now,
    get_today,
    get_week_start,
)


def get_or_create_active_config() -> RotationConfiguration:
    """Retourne la configuration active, ou en initialise une par défaut."""
    config = RotationConfiguration.objects.filter(is_active=True).order_by("-id").first()
    if config is not None:
        return config

    with transaction.atomic():
        config = RotationConfiguration.objects.filter(is_active=True).order_by("-id").first()
        if config is not None:
            return config
        config = RotationConfiguration.objects.create(
            name="Configuration active",
            rotation_start_date=get_week_start(get_today()),
            max_days_per_week=getattr(settings, "DEFAULT_MAX_DAYS_PER_WEEK", 2),
            max_employees_per_day=getattr(settings, "DEFAULT_MAX_EMPLOYEES_PER_DAY", 3),
            priority_deadline_weekday=0,
            priority_deadline_time=time(
                getattr(settings, "DEFAULT_PRIORITY_DEADLINE_HOUR", 12),
                getattr(settings, "DEFAULT_PRIORITY_DEADLINE_MINUTE", 0),
            ),
            is_active=True,
        )
        employees = Employee.objects.filter(is_active=True, is_in_rotation=True).order_by(
            "rotation_order", "display_name", "id"
        )
        for idx, emp in enumerate(employees, start=1):
            RotationOrderEntry.objects.create(
                configuration=config,
                employee=emp,
                position=idx,
            )
    return config


def get_rotation_order(config: RotationConfiguration | None = None) -> list[Employee]:
    """Retourne la liste ordonnée des collaborateurs participants à la rotation."""
    if config is None:
        config = get_or_create_active_config()

    entries = list(
        RotationOrderEntry.objects.filter(
            configuration=config,
            employee__is_active=True,
            employee__is_in_rotation=True,
        )
        .select_related("employee")
        .order_by("position", "id")
    )
    if entries:
        return [entry.employee for entry in entries]

    return list(
        Employee.objects.filter(is_active=True, is_in_rotation=True).order_by(
            "rotation_order", "display_name", "id"
        )
    )


def _priority_unavailable_reason(
    employee: Employee,
    week_start: date,
    starts_at: datetime,
    deadline_at: datetime,
    config: RotationConfiguration,
) -> tuple[str, str] | None:
    """
    Détermine si le collaborateur prioritaire ne peut pas exercer ou n'a plus besoin de sa priorité
    (inactif, absent/en congé durant la fenêtre de priorité, aucun droit TT sur la semaine cible,
    ou quota adapté déjà atteint) afin de ne jamais bloquer les autres collaborateurs.
    """
    if not employee.is_active or not employee.is_in_rotation:
        return (
            WeeklyRotation.Status.SKIPPED,
            "Collaborateur désactivé ou retiré de la rotation",
        )

    if _employee_absent_full_week(employee, week_start):
        return (
            WeeklyRotation.Status.SKIPPED,
            "Absence ou congé couvrant la semaine cible",
        )

    # Absence / congé actif pendant la fenêtre d'exercice de la priorité (ex. lundi d'ouverture 00:00–12:00)
    win_start_date = starts_at.astimezone(BRUSSELS_TZ).date()
    win_end_date = deadline_at.astimezone(BRUSSELS_TZ).date()
    win_weekdays: list[date] = []
    cur = win_start_date
    while cur <= win_end_date:
        if cur.weekday() < 5:
            win_weekdays.append(cur)
        cur += timedelta(days=1)

    if win_weekdays:
        win_absences = list(
            Absence.objects.filter(
                employee=employee,
                is_active=True,
                start_date__lte=win_weekdays[-1],
                end_date__gte=win_weekdays[0],
            ).values_list("start_date", "end_date")
        )
        if win_absences and all(
            any(s_d <= wd <= e_d for s_d, e_d in win_absences)
            for wd in win_weekdays
        ):
            return (
                WeeklyRotation.Status.SKIPPED,
                "Collaborateur prioritaire absent ou en congé pendant la fenêtre de priorité",
            )

    from .leave_service import get_employee_week_leave_profile

    profile = get_employee_week_leave_profile(
        employee,
        week_start,
        config_max_days=config.max_days_per_week,
        holiday_quota_policy=config.holiday_quota_policy,
    )
    if profile["allowed_weekly_quota"] == 0 or not profile["allowed_days"]:
        if profile["leave_count"] > 0:
            return (
                WeeklyRotation.Status.SKIPPED,
                "Collaborateur prioritaire en congé sans droit au télétravail cette semaine",
            )
        return (
            WeeklyRotation.Status.COMPLETED,
            "Aucun droit au télétravail cette semaine (jours fériés)",
        )

    confirmed_count = Reservation.objects.filter(
        employee=employee,
        week_start_date=week_start,
        status=Reservation.Status.CONFIRMED,
    ).count()
    if confirmed_count >= profile["allowed_weekly_quota"]:
        return (
            WeeklyRotation.Status.COMPLETED,
            "Quota hebdomadaire du collaborateur prioritaire déjà atteint",
        )

    return None


def _employee_absent_full_week(employee: Employee, week_start: date) -> bool:
    """Vérifie si le collaborateur a une absence active couvrant toute la semaine ouvrable."""
    week_end = week_start + timedelta(days=4)
    return Absence.objects.filter(
        employee=employee,
        is_active=True,
        start_date__lte=week_start,
        end_date__gte=week_end,
    ).exists() or Absence.objects.filter(
        employee=employee,
        is_active=True,
        week_start_date=week_start,
    ).exists()


def _compute_priority_employee_for_week(
    config: RotationConfiguration, week_start: date
) -> Employee:
    order = get_rotation_order(config)
    if not order:
        raise BusinessRuleError(
            "NO_ROTATION_EMPLOYEES",
            "Aucun collaborateur actif n'est configuré dans la rotation hebdomadaire.",
        )
    base_monday = get_week_start(config.rotation_start_date)
    delta_weeks = (week_start - base_monday).days // 7
    index = delta_weeks % len(order)
    return order[index]


def ensure_weekly_rotation(
    week_start: date,
    *,
    lock: bool = False,
    now: datetime | None = None,
) -> WeeklyRotation:
    """
    Récupère ou persiste l'enregistrement WeeklyRotation pour une semaine donnée.
    Ne recalcule jamais un enregistrement déjà persisté afin de préserver l'historique.
    """
    monday = get_week_start(week_start)
    qs = WeeklyRotation.objects.select_related("priority_employee")
    if lock:
        qs = qs.select_for_update()

    try:
        return qs.get(week_start_date=monday)
    except WeeklyRotation.DoesNotExist:
        pass

    config = get_or_create_active_config()
    priority_employee = _compute_priority_employee_for_week(config, monday)
    starts_at, deadline_at = compute_week_priority_window(
        monday,
        config.booking_open_days_before,
        config.priority_deadline_weekday,
        config.priority_deadline_time,
    )
    current_now = get_now(now)
    iso_year, iso_week, _ = monday.isocalendar()

    unavail = _priority_unavailable_reason(
        priority_employee,
        monday,
        starts_at,
        deadline_at,
        config,
    )
    if unavail is not None:
        initial_status, release_reason = unavail
        released_at = current_now
    elif current_now >= deadline_at:
        initial_status = WeeklyRotation.Status.EXPIRED
        released_at = deadline_at
        release_reason = "Échéance de priorité dépassée"
    elif current_now >= starts_at:
        initial_status = WeeklyRotation.Status.ACTIVE
        released_at = None
        release_reason = ""
    else:
        initial_status = WeeklyRotation.Status.UPCOMING
        released_at = None
        release_reason = ""

    try:
        with transaction.atomic():
            rotation = WeeklyRotation.objects.create(
                week_start_date=monday,
                iso_year=iso_year,
                iso_week=iso_week,
                priority_employee=priority_employee,
                status=initial_status,
                priority_starts_at=starts_at,
                priority_deadline_at=deadline_at,
                max_days_per_week_snapshot=config.max_days_per_week,
                released_at=released_at,
                release_reason=release_reason,
            )
            if initial_status == WeeklyRotation.Status.ACTIVE:
                record_audit(
                    action=AuditLog.Action.PRIORITY_ACTIVATED,
                    target_type="WeeklyRotation",
                    target_id=str(rotation.pk),
                    target_employee=priority_employee,
                    week_start_date=monday,
                    new_status=initial_status,
                    details=f"Priorité hebdomadaire activée pour {priority_employee.get_display_name()} (semaine du {format_date_fr(monday)}).",
                )
    except IntegrityError:
        pass

    qs = WeeklyRotation.objects.select_related("priority_employee")
    if lock:
        qs = qs.select_for_update()
    return qs.get(week_start_date=monday)


def get_effective_rotation_status(
    rotation: WeeklyRotation,
    *,
    now: datetime | None = None,
) -> str:
    """Retourne le statut effectif en tenant compte de l'heure Europe/Brussels."""
    if rotation.is_priority_released:
        return rotation.status
    current_now = get_now(now)
    config = get_or_create_active_config()
    unavail = _priority_unavailable_reason(
        rotation.priority_employee,
        rotation.week_start_date,
        rotation.priority_starts_at,
        rotation.priority_deadline_at,
        config,
    )
    if unavail is not None:
        return unavail[0]
    if current_now >= rotation.priority_deadline_at.astimezone(BRUSSELS_TZ):
        return WeeklyRotation.Status.EXPIRED
    if current_now >= rotation.priority_starts_at.astimezone(BRUSSELS_TZ):
        return WeeklyRotation.Status.ACTIVE
    return WeeklyRotation.Status.UPCOMING


def sync_rotation_status_locked(
    rotation: WeeklyRotation,
    *,
    now: datetime | None = None,
) -> WeeklyRotation:
    """
    Met à jour de façon atomique (sur une ligne déjà verrouillée) le statut de priorité
    lorsque la fenêtre démarre ou expire, ou si le collaborateur prioritaire est indisponible.
    """
    if rotation.is_priority_released:
        return rotation

    current_now = get_now(now)
    deadline_local = rotation.priority_deadline_at.astimezone(BRUSSELS_TZ)
    starts_local = rotation.priority_starts_at.astimezone(BRUSSELS_TZ)
    config = get_or_create_active_config()

    unavail = _priority_unavailable_reason(
        rotation.priority_employee,
        rotation.week_start_date,
        starts_local,
        deadline_local,
        config,
    )
    if unavail is not None:
        prev_status = rotation.status
        new_status, release_reason = unavail
        rotation.status = new_status
        rotation.released_at = current_now
        rotation.release_reason = release_reason
        rotation.save(update_fields=["status", "released_at", "release_reason", "updated_at"])
        audit_action = (
            AuditLog.Action.PRIORITY_SKIPPED
            if new_status == WeeklyRotation.Status.SKIPPED
            else AuditLog.Action.PRIORITY_COMPLETED
        )
        record_audit(
            actor=None,
            action=audit_action,
            target_type="WeeklyRotation",
            target_id=str(rotation.pk),
            target_employee=rotation.priority_employee,
            week_start_date=rotation.week_start_date,
            previous_status=prev_status,
            new_status=rotation.status,
            details=f"{release_reason} ({rotation.priority_employee.get_display_name()}).",
        )
        return rotation

    if current_now >= deadline_local:
        prev_status = rotation.status
        rotation.status = WeeklyRotation.Status.EXPIRED
        rotation.released_at = deadline_local
        rotation.release_reason = "Échéance de priorité dépassée"
        rotation.save(update_fields=["status", "released_at", "release_reason", "updated_at"])
        record_audit(
            action=AuditLog.Action.PRIORITY_EXPIRED,
            target_type="WeeklyRotation",
            target_id=str(rotation.pk),
            target_employee=rotation.priority_employee,
            week_start_date=rotation.week_start_date,
            previous_status=prev_status,
            new_status=rotation.status,
            details=f"Priorité expirée automatiquement le {deadline_local:%d/%m/%Y à %H:%M}.",
        )
        other_employees = Employee.objects.filter(
            is_active=True, is_in_rotation=True
        ).exclude(pk=rotation.priority_employee_id)
        notify_employees(
            other_employees,
            category=Notification.Category.PRIORITY_RELEASED,
            title="Priorité hebdomadaire libérée",
            message=(
                f"L'échéance de priorité de {rotation.priority_employee.get_display_name()} "
                f"pour la semaine du {format_date_fr(rotation.week_start_date)} est dépassée. "
                "Les créneaux restants sont ouverts à toute l'équipe."
            ),
            link_url="/reservations/",
        )
        return rotation

    if rotation.status == WeeklyRotation.Status.UPCOMING and current_now >= starts_local:
        rotation.status = WeeklyRotation.Status.ACTIVE
        rotation.save(update_fields=["status", "updated_at"])
        record_audit(
            action=AuditLog.Action.PRIORITY_ACTIVATED,
            target_type="WeeklyRotation",
            target_id=str(rotation.pk),
            target_employee=rotation.priority_employee,
            week_start_date=rotation.week_start_date,
            previous_status=WeeklyRotation.Status.UPCOMING,
            new_status=WeeklyRotation.Status.ACTIVE,
            details=f"Priorité activée pour {rotation.priority_employee.get_display_name()}.",
        )
        notify_employees(
            [rotation.priority_employee],
            category=Notification.Category.PRIORITY_ACTIVE,
            title="C'est votre semaine prioritaire",
            message=(
                f"Vous bénéficiez de la priorité pour la semaine du {format_date_fr(rotation.week_start_date)} "
                f"jusqu'au {deadline_local:%d/%m/%Y à %H:%M}."
            ),
            link_url="/reservations/",
        )

    return rotation


def release_priority_manually(
    *,
    week_start: date,
    actor: Employee,
    reason: str = "",
    now: datetime | None = None,
) -> WeeklyRotation:
    """Libère manuellement la priorité hebdomadaire (collaborateur prioritaire ou administrateur)."""
    monday = get_week_start(week_start)
    current_now = get_now(now)

    with transaction.atomic():
        rotation = ensure_weekly_rotation(monday, lock=True, now=current_now)
        rotation = sync_rotation_status_locked(rotation, now=current_now)

        if actor.pk != rotation.priority_employee_id and not actor.is_admin_role:
            raise BusinessRuleError(
                "UNAUTHORIZED",
                "Action non autorisée : seul le collaborateur prioritaire ou un administrateur peut libérer cette priorité.",
            )

        if rotation.is_priority_released:
            raise BusinessRuleError(
                "ALREADY_RELEASED",
                "La priorité de cette semaine est déjà libérée.",
            )

        prev_status = rotation.status
        rotation.status = WeeklyRotation.Status.RELEASED
        rotation.released_at = current_now
        rotation.released_by = actor
        rotation.release_reason = reason.strip() or "Libération manuelle de la priorité"
        rotation.save(
            update_fields=["status", "released_at", "released_by", "release_reason", "updated_at"]
        )

        record_audit(
            actor=actor,
            action=AuditLog.Action.PRIORITY_RELEASED,
            target_type="WeeklyRotation",
            target_id=str(rotation.pk),
            target_employee=rotation.priority_employee,
            week_start_date=monday,
            previous_status=prev_status,
            new_status=rotation.status,
            details=rotation.release_reason,
        )

        other_employees = Employee.objects.filter(
            is_active=True, is_in_rotation=True
        ).exclude(pk=rotation.priority_employee_id)
        notify_employees(
            other_employees,
            category=Notification.Category.PRIORITY_RELEASED,
            title="Priorité libérée",
            message=(
                f"{rotation.priority_employee.get_display_name()} a libéré sa priorité pour la semaine "
                f"du {format_date_fr(monday)}. Vous pouvez réserver les places disponibles."
            ),
            link_url="/reservations/",
        )

    return rotation


def _refresh_future_rotations_after_order_change(
    config: RotationConfiguration,
    current_monday: date,
    *,
    removed_employee: Employee | None = None,
) -> None:
    """
    Met à jour les semaines futures strictement à venir sans réservation ni correction manuelle.
    Si aucun collaborateur n'est plus dans la rotation, supprime les semaines vides générées
    pour le collaborateur retiré sans jamais toucher aux semaines passées ou réservées.
    """
    remaining_order = get_rotation_order(config)
    future_upcoming = (
        WeeklyRotation.objects.select_for_update()
        .filter(
            week_start_date__gt=current_monday,
            status=WeeklyRotation.Status.UPCOMING,
            is_manual_override=False,
        )
        .order_by("week_start_date")
    )
    for wr in future_upcoming:
        if wr.reservations.exists():
            continue
        if not remaining_order:
            if removed_employee and wr.priority_employee_id == removed_employee.pk:
                wr.delete()
            continue
        new_emp = _compute_priority_employee_for_week(config, wr.week_start_date)
        starts_at, deadline_at = compute_week_priority_window(
            wr.week_start_date,
            config.booking_open_days_before,
            config.priority_deadline_weekday,
            config.priority_deadline_time,
        )
        wr.priority_employee = new_emp
        wr.priority_starts_at = starts_at
        wr.priority_deadline_at = deadline_at
        wr.max_days_per_week_snapshot = config.max_days_per_week
        wr.save(
            update_fields=[
                "priority_employee",
                "priority_starts_at",
                "priority_deadline_at",
                "max_days_per_week_snapshot",
                "updated_at",
            ]
        )

    if removed_employee is not None:
        current_wr = (
            WeeklyRotation.objects.select_for_update()
            .filter(
                week_start_date=current_monday,
                priority_employee=removed_employee,
                is_manual_override=False,
            )
            .first()
        )
        if current_wr is not None and not current_wr.reservations.exists():
            if remaining_order:
                current_wr.priority_employee = _compute_priority_employee_for_week(
                    config, current_monday
                )
                current_wr.save(update_fields=["priority_employee", "updated_at"])
            else:
                current_wr.delete()


def remove_employee_from_rotation(
    *,
    employee: Employee,
    actor: Employee,
    now: datetime | None = None,
) -> None:
    """Retire un utilisateur de l'ordre de rotation (semaines futures uniquement)."""
    if not actor.is_admin_role:
        raise BusinessRuleError("UNAUTHORIZED", "Action réservée aux administrateurs.")

    current_now = get_now(now)
    current_monday = get_week_start(current_now.date())

    with transaction.atomic():
        locked_emp = Employee.objects.select_for_update().get(pk=employee.pk)
        config = get_or_create_active_config()
        prev_order = [e.get_display_name() for e in get_rotation_order(config)]
        had_entry = RotationOrderEntry.objects.filter(
            configuration=config, employee=locked_emp
        ).exists()

        locked_emp.is_in_rotation = False
        locked_emp.rotation_order = None
        locked_emp.save(update_fields=["is_in_rotation", "rotation_order"])

        RotationOrderEntry.objects.filter(configuration=config, employee=locked_emp).delete()
        remaining_entries = list(
            RotationOrderEntry.objects.filter(
                configuration=config,
                employee__is_active=True,
                employee__is_in_rotation=True,
            )
            .select_related("employee")
            .order_by("position", "id")
        )
        for pos, entry in enumerate(remaining_entries, start=1):
            if entry.position != pos:
                entry.position = pos
                entry.save(update_fields=["position"])
            if entry.employee.rotation_order != pos:
                entry.employee.rotation_order = pos
                entry.employee.save(update_fields=["rotation_order"])

        _refresh_future_rotations_after_order_change(
            config, current_monday, removed_employee=locked_emp
        )

        if had_entry:
            record_audit(
                actor=actor,
                action=AuditLog.Action.ROTATION_UPDATED,
                target_type="RotationOrderEntry",
                target_id=str(locked_emp.pk),
                target_employee=locked_emp,
                previous_data={"order": prev_order},
                new_data={"order": [e.employee.get_display_name() for e in remaining_entries]},
                details=f"{locked_emp.get_display_name()} retiré(e) de l'ordre de rotation.",
            )


def sync_employee_rotation_membership(
    *,
    employee: Employee,
    actor: Employee,
    now: datetime | None = None,
) -> None:
    """Synchronise automatiquement l'appartenance d'un utilisateur à la rotation active."""
    current_now = get_now(now)
    current_monday = get_week_start(current_now.date())

    if not employee.is_active or not employee.is_in_rotation:
        if (
            employee.rotation_order is not None
            or RotationOrderEntry.objects.filter(employee=employee).exists()
        ):
            remove_employee_from_rotation(employee=employee, actor=actor, now=current_now)
        return

    with transaction.atomic():
        config = get_or_create_active_config()
        if not RotationOrderEntry.objects.filter(configuration=config, employee=employee).exists():
            max_pos = (
                RotationOrderEntry.objects.filter(configuration=config)
                .order_by("-position")
                .values_list("position", flat=True)
                .first()
                or 0
            )
            new_pos = max_pos + 1
            RotationOrderEntry.objects.create(
                configuration=config,
                employee=employee,
                position=new_pos,
            )
            employee.rotation_order = new_pos
            employee.save(update_fields=["rotation_order"])
            _refresh_future_rotations_after_order_change(config, current_monday)


def update_rotation_configuration(
    *,
    actor: Employee,
    rotation_start_date: date,
    max_days_per_week: int,
    max_employees_per_day: int,
    priority_deadline_weekday: int,
    priority_deadline_time: time,
    ordered_employee_ids: list[int],
    arbitration_days_before: int | None = None,
    arbitration_cutoff_time: time | None = None,
    booking_open_days_before: int | None = None,
    holiday_quota_policy: str | None = None,
    now: datetime | None = None,
) -> RotationConfiguration:
    """
    Met à jour la configuration de rotation pour les semaines futures non encore engagées,
    sans jamais modifier les rotations passées ou les réservations existantes.
    """
    if not actor.is_admin_role:
        raise BusinessRuleError("UNAUTHORIZED", "Action réservée aux administrateurs.")

    start_monday = get_week_start(rotation_start_date)
    current_now = get_now(now)
    today = current_now.date()
    current_monday = get_week_start(today)

    with transaction.atomic():
        config = get_or_create_active_config()
        prev_order_names = [e.get_display_name() for e in get_rotation_order(config)]
        prev_data = {
            "rotation_start_date": config.rotation_start_date.isoformat(),
            "max_days_per_week": config.max_days_per_week,
            "max_employees_per_day": config.max_employees_per_day,
            "priority_deadline_weekday": config.priority_deadline_weekday,
            "priority_deadline_time": config.priority_deadline_time.strftime("%H:%M"),
            "arbitration_days_before": config.arbitration_days_before,
            "arbitration_cutoff_time": config.arbitration_cutoff_time.strftime("%H:%M"),
            "booking_open_days_before": config.booking_open_days_before,
            "holiday_quota_policy": config.holiday_quota_policy,
            "order": prev_order_names,
        }

        config.rotation_start_date = start_monday
        config.max_days_per_week = max_days_per_week
        config.max_employees_per_day = max_employees_per_day
        config.priority_deadline_weekday = priority_deadline_weekday
        config.priority_deadline_time = priority_deadline_time
        if arbitration_days_before is not None:
            config.arbitration_days_before = arbitration_days_before
        if arbitration_cutoff_time is not None:
            config.arbitration_cutoff_time = arbitration_cutoff_time
        if booking_open_days_before is not None:
            config.booking_open_days_before = booking_open_days_before
        if holiday_quota_policy is not None:
            config.holiday_quota_policy = holiday_quota_policy
        config.updated_by = actor
        config.save()

        RotationOrderEntry.objects.filter(configuration=config).delete()
        unique_ordered_ids = list(dict.fromkeys(ordered_employee_ids))
        valid_employees = list(
            Employee.objects.filter(
                pk__in=unique_ordered_ids, is_active=True, is_in_rotation=True
            )
        )
        emp_by_id = {e.pk: e for e in valid_employees}
        ordered_employees = [emp_by_id[eid] for eid in unique_ordered_ids if eid in emp_by_id]
        if not ordered_employees:
            raise BusinessRuleError(
                "NO_ROTATION_EMPLOYEES",
                "Vous devez inclure au moins un collaborateur actif dans l'ordre de rotation.",
            )

        for pos, emp in enumerate(ordered_employees, start=1):
            RotationOrderEntry.objects.create(
                configuration=config,
                employee=emp,
                position=pos,
            )
            emp.rotation_order = pos
            emp.save(update_fields=["rotation_order"])

        _refresh_future_rotations_after_order_change(config, current_monday)

        # Met à jour la capacité journalière maximale sur les verrous futurs uniquement
        DailyCapacityLock.objects.filter(date__gte=today).update(
            max_capacity=max_employees_per_day
        )

        new_data = {
            "rotation_start_date": start_monday.isoformat(),
            "max_days_per_week": max_days_per_week,
            "max_employees_per_day": max_employees_per_day,
            "priority_deadline_weekday": priority_deadline_weekday,
            "priority_deadline_time": priority_deadline_time.strftime("%H:%M"),
            "arbitration_days_before": config.arbitration_days_before,
            "arbitration_cutoff_time": config.arbitration_cutoff_time.strftime("%H:%M"),
            "booking_open_days_before": config.booking_open_days_before,
            "holiday_quota_policy": config.holiday_quota_policy,
            "order": [e.get_display_name() for e in ordered_employees],
        }
        record_audit(
            actor=actor,
            action=AuditLog.Action.ROTATION_UPDATED,
            target_type="RotationConfiguration",
            target_id=str(config.pk),
            previous_data=prev_data,
            new_data=new_data,
            details="Mise à jour de la configuration de rotation et des limites applicables aux semaines futures.",
        )

    return config


def override_weekly_rotation(
    *,
    actor: Employee,
    week_start: date,
    new_priority_employee: Employee,
    new_status: str | None = None,
    reason: str = "",
    now: datetime | None = None,
) -> WeeklyRotation:
    """Permet à l'administrateur de corriger exceptionnellement une semaine de rotation."""
    if not actor.is_admin_role:
        raise BusinessRuleError("UNAUTHORIZED", "Action réservée aux administrateurs.")

    monday = get_week_start(week_start)
    current_now = get_now(now)

    with transaction.atomic():
        rotation = ensure_weekly_rotation(monday, lock=True, now=current_now)
        prev_status = rotation.status
        prev_data = {
            "priority_employee": rotation.priority_employee.get_display_name(),
            "status": rotation.status,
        }

        rotation.priority_employee = new_priority_employee
        rotation.is_manual_override = True
        rotation.override_reason = reason.strip() or "Correction exceptionnelle par l'administrateur"
        if new_status and new_status in WeeklyRotation.Status.values:
            rotation.status = new_status
            if rotation.is_priority_released and not rotation.released_at:
                rotation.released_at = current_now
                rotation.released_by = actor
                rotation.release_reason = rotation.override_reason
            elif not rotation.is_priority_released:
                rotation.released_at = None
                rotation.released_by = None
                rotation.release_reason = ""
        rotation.save()

        record_audit(
            actor=actor,
            action=AuditLog.Action.ROTATION_OVERRIDDEN,
            target_type="WeeklyRotation",
            target_id=str(rotation.pk),
            target_employee=new_priority_employee,
            week_start_date=monday,
            previous_status=prev_status,
            new_status=rotation.status,
            previous_data=prev_data,
            new_data={
                "priority_employee": new_priority_employee.get_display_name(),
                "status": rotation.status,
            },
            details=rotation.override_reason,
        )

    return rotation
