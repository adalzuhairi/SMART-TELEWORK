from datetime import date, timedelta

from django.db.models import Q

from apps.accounts.models import Employee
from apps.audit.models import AuditLog
from apps.telework.models import Reservation

from .rotation_service import (
    ensure_weekly_rotation,
    get_or_create_active_config,
    get_rotation_order,
)
from .time_utils import FRENCH_WEEKDAYS, format_date_fr, get_today, get_week_start


def compute_employee_equity_metrics(
    employee: Employee,
    target_date: date,
    *,
    rotation_order_ids: list[int] | None = None,
    week_priority_employee_id: int | None = None,
) -> dict:
    """
    Calcule les métriques d'équité d'un collaborateur pour une date cible donnée,
    en ne prenant en compte que les réservations confirmées (jamais annulées).
    """
    target_week_start = get_week_start(target_date)
    prev_week_start = target_week_start - timedelta(days=7)
    prev_week_end = target_week_start - timedelta(days=1)
    four_weeks_start = target_week_start - timedelta(days=28)

    confirmed_qs = Reservation.objects.filter(
        employee=employee,
        status=Reservation.Status.CONFIRMED,
        date__lt=target_week_start,
    )

    confirmed_all = list(confirmed_qs.values_list("date", flat=True))
    last_4_weeks_dates = [d for d in confirmed_all if four_weeks_start <= d <= prev_week_end]
    prev_week_dates = sorted(d for d in confirmed_all if prev_week_start <= d <= prev_week_end)

    target_weekday = target_date.weekday()
    same_weekday_4w_count = sum(1 for d in last_4_weeks_dates if d.weekday() == target_weekday)
    same_weekday_total_count = sum(1 for d in confirmed_all if d.weekday() == target_weekday)
    had_same_weekday_last_week = (target_date - timedelta(days=7)) in prev_week_dates

    weekday_counts = {idx: 0 for idx in range(5)}
    for d in confirmed_all:
        if d.weekday() in weekday_counts:
            weekday_counts[d.weekday()] += 1

    # Demandes refusées pour manque de capacité sur les 4 dernières semaines
    rejected_capacity_count = AuditLog.objects.filter(
        action=AuditLog.Action.RESERVATION_REJECTED,
        target_employee=employee,
        created_at__date__gte=four_weeks_start,
    ).filter(
        Q(details__icontains="sont déjà en télétravail")
        | Q(details__icontains="capacité")
    ).count()

    # Distance dans la rotation hebdomadaire existante comme critère de départage
    rotation_distance = 999
    if rotation_order_ids and employee.pk in rotation_order_ids:
        emp_idx = rotation_order_ids.index(employee.pk)
        if week_priority_employee_id in rotation_order_ids:
            prio_idx = rotation_order_ids.index(week_priority_employee_id)
            rotation_distance = (emp_idx - prio_idx) % len(rotation_order_ids)
        else:
            rotation_distance = emp_idx

    score_key = (
        same_weekday_4w_count,
        len(last_4_weeks_dates),
        1 if had_same_weekday_last_week else 0,
        len(confirmed_all),
        -rejected_capacity_count,
        rotation_distance,
        employee.pk,
    )

    weekday_label = FRENCH_WEEKDAYS[target_weekday]
    reasons = [
        f"{same_weekday_4w_count} {weekday_label}(s) sur 4 sem.",
        f"{len(last_4_weeks_dates)} jour(s) total sur 4 sem.",
    ]
    if had_same_weekday_last_week:
        reasons.append(f"a déjà obtenu {weekday_label} la semaine précédente (priorité réduite)")
    else:
        reasons.append(f"n'a pas obtenu {weekday_label} la semaine précédente")
    if rejected_capacity_count:
        reasons.append(f"{rejected_capacity_count} refus antérieur(s) par manque de place")
    reasons.append(f"distance rotation : #{rotation_distance + 1 if rotation_distance < 999 else '-'}")

    return {
        "employee": employee,
        "target_date": target_date,
        "target_weekday": target_weekday,
        "target_weekday_label": weekday_label.capitalize(),
        "prev_week_dates": prev_week_dates,
        "prev_week_labels": [f"{FRENCH_WEEKDAYS[d.weekday()].capitalize()} ({format_date_fr(d)})" for d in prev_week_dates],
        "same_weekday_4w_count": same_weekday_4w_count,
        "same_weekday_total_count": same_weekday_total_count,
        "last_4_weeks_total": len(last_4_weeks_dates),
        "total_confirmed": len(confirmed_all),
        "had_same_weekday_last_week": had_same_weekday_last_week,
        "weekday_counts": weekday_counts,
        "rejected_capacity_count": rejected_capacity_count,
        "rotation_distance": rotation_distance,
        "score_key": score_key,
        "explanation": " · ".join(reasons),
    }


def rank_candidates_for_date(
    target_date: date,
    candidates: list[Employee] | None = None,
) -> list[dict]:
    """
    Classe de manière déterministe les collaborateurs selon les critères d'équité
    pour une date donnée. Priorité réduite ne signifie jamais interdiction.
    """
    config = get_or_create_active_config()
    order = get_rotation_order(config)
    rotation_order_ids = [emp.pk for emp in order]
    if candidates is None:
        candidates = order

    week_start = get_week_start(target_date)
    week_priority_id = None
    if rotation_order_ids:
        weekly_rotation = ensure_weekly_rotation(week_start, lock=False)
        week_priority_id = weekly_rotation.priority_employee_id

    entries = [
        compute_employee_equity_metrics(
            emp,
            target_date,
            rotation_order_ids=rotation_order_ids,
            week_priority_employee_id=week_priority_id,
        )
        for emp in candidates
    ]
    entries.sort(key=lambda item: item["score_key"])

    total = len(entries)
    for rank, item in enumerate(entries, start=1):
        item["rank"] = rank
        if rank == 1:
            item["priority_level"] = "Priorité élevée"
            item["priority_badge"] = "bg-success-subtle text-success"
        elif rank == total and total > 1:
            item["priority_level"] = "Priorité réduite"
            item["priority_badge"] = "bg-warning-subtle text-warning-emphasis"
        else:
            item["priority_level"] = "Priorité standard"
            item["priority_badge"] = "bg-primary-subtle text-primary"

    return entries


def get_equity_dashboard_data(
    *,
    reference_date: date | None = None,
    weekday: int | None = None,
) -> dict:
    """
    Prépare les données complètes de la section « Équité et historique des télétravails »
    pour l'administration.
    """
    today = reference_date or get_today()
    week_start = get_week_start(today)
    target_weekday = weekday if weekday in {0, 1, 2, 3, 4} else min(today.weekday(), 4)
    target_date = week_start + timedelta(days=target_weekday)

    ranked = rank_candidates_for_date(target_date)
    return {
        "target_date": target_date,
        "target_weekday": target_weekday,
        "target_weekday_label": FRENCH_WEEKDAYS[target_weekday].capitalize(),
        "entries": ranked,
        "weekday_choices": [
            (idx, FRENCH_WEEKDAYS[idx].capitalize()) for idx in range(5)
        ],
    }


def resolve_slot_contention(
    *,
    target_date: date,
    candidates: list[Employee],
    actor: Employee | None = None,
    notes: str = "",
    now=None,
) -> dict:
    """
    Arbitre de façon déterministe et sûre en concurrence l'attribution des places restantes
    sur une date lorsque plusieurs collaborateurs demandent simultanément les mêmes créneaux.
    Classe les candidats par équité puis tente create_reservation dans l'ordre du classement.
    """
    from .exceptions import BusinessRuleError
    from .reservation_service import create_reservation

    ranked = rank_candidates_for_date(target_date, candidates=candidates)
    allocated = []
    rejected = []

    for item in ranked:
        emp = item["employee"]
        acting_user = actor if actor is not None else emp
        try:
            res = create_reservation(
                employee=emp,
                target_date=target_date,
                actor=acting_user,
                notes=notes,
                now=now,
            )
            allocated.append({"employee": emp, "reservation": res, "rank": item["rank"]})
        except BusinessRuleError as exc:
            rejected.append(
                {
                    "employee": emp,
                    "rank": item["rank"],
                    "code": exc.code,
                    "message": exc.message,
                }
            )

    return {
        "target_date": target_date,
        "ranked": ranked,
        "allocated": allocated,
        "rejected": rejected,
    }
