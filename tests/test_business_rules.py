from datetime import date, datetime, time, timedelta
import pytest

from apps.audit.models import AuditLog
from apps.telework.models import PublicHoliday, Reservation, WeeklyRotation
from apps.telework.services import (
    AbsenceConflictError,
    BusinessRuleError,
    cancel_reservation,
    create_reservation,
    declare_absence,
    ensure_weekly_rotation,
    release_priority_manually,
    update_rotation_configuration,
)
from apps.telework.services.time_utils import BRUSSELS_TZ, compute_priority_window


@pytest.mark.django_db
def test_01_weekly_rotation_cycle(team_setup):
    """TEST 1 – Rotation : Adem -> Ahmed -> Julien -> Karim -> Adem."""
    r1 = ensure_weekly_rotation(team_setup["week1_monday"])
    r2 = ensure_weekly_rotation(team_setup["week2_monday"])
    r3 = ensure_weekly_rotation(team_setup["week3_monday"])
    r4 = ensure_weekly_rotation(team_setup["week4_monday"])
    r5 = ensure_weekly_rotation(team_setup["week5_monday"])

    assert r1.priority_employee == team_setup["adem"]
    assert r2.priority_employee == team_setup["ahmed"]
    assert r3.priority_employee == team_setup["julien"]
    assert r4.priority_employee == team_setup["karim"]
    assert r5.priority_employee == team_setup["adem"]


@pytest.mark.django_db
def test_02_weekly_limit_enforced(team_setup):
    """TEST 2 – Limite hebdomadaire : Adem réserve lundi et mardi, un 3e jour est refusé."""
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]

    create_reservation(employee=adem, target_date=w1, actor=adem)
    create_reservation(employee=adem, target_date=w1 + timedelta(days=1), actor=adem)

    with pytest.raises(BusinessRuleError) as exc:
        create_reservation(employee=adem, target_date=w1 + timedelta(days=2), actor=adem)

    assert exc.value.code == "WEEKLY_LIMIT_REACHED"
    assert "deux jours" in exc.value.message


@pytest.mark.django_db
def test_03_daily_capacity_enforced(team_setup):
    """TEST 3 – Capacité journalière : 3 collaborateurs réservent jeudi, le 4e est refusé."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    thursday = w1 + timedelta(days=3)
    cfg = team_setup["config"]
    cfg.arbitration_days_before = 4
    cfg.save(update_fields=["arbitration_days_before"])
    now_open_mon = datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)
    # Après clôture d'arbitrage (dimanche J-4 14h05, avant début de S1), 3e confirmée et 4e bloquée
    now_post_cutoff = datetime.combine(w1 - timedelta(days=1), time(14, 5), tzinfo=BRUSSELS_TZ)

    # Adem (prioritaire) libère d'abord la priorité après 1 réservation le jeudi
    create_reservation(employee=adem, target_date=thursday, actor=adem, now=now_open_mon)
    release_priority_manually(week_start=w1, actor=adem, now=now_open_mon)

    create_reservation(employee=ahmed, target_date=thursday, actor=ahmed, now=now_post_cutoff)
    create_reservation(employee=julien, target_date=thursday, actor=julien, now=now_post_cutoff)

    with pytest.raises(BusinessRuleError) as exc:
        create_reservation(employee=karim, target_date=thursday, actor=karim, now=now_post_cutoff)

    assert exc.value.code == "DAILY_CAPACITY_FULL"
    assert "jeudi" in exc.value.message


@pytest.mark.django_db
def test_04_priority_blocks_others_before_release(team_setup):
    """TEST 4 – Priorité : Ahmed est prioritaire en semaine 2, Julien ne peut pas réserver avant libération."""
    julien = team_setup["julien"]
    w2 = team_setup["week2_monday"]
    now_in_window = datetime.combine(w2 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)

    with pytest.raises(BusinessRuleError) as exc:
        create_reservation(employee=julien, target_date=w2, actor=julien, now=now_in_window)

    assert exc.value.code == "PRIORITY_ACTIVE"
    assert "Ahmed" in exc.value.message


@pytest.mark.django_db
def test_05_priority_auto_released_after_two_days(team_setup):
    """TEST 5 – Libération auto : Ahmed réserve 2 jours, les autres peuvent ensuite réserver."""
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    w2 = team_setup["week2_monday"]
    now_in_window = datetime.combine(w2 - timedelta(days=7), time(9, 30), tzinfo=BRUSSELS_TZ)

    create_reservation(employee=ahmed, target_date=w2, actor=ahmed, now=now_in_window)
    create_reservation(employee=ahmed, target_date=w2 + timedelta(days=1), actor=ahmed, now=now_in_window)

    rotation = WeeklyRotation.objects.get(week_start_date=w2)
    assert rotation.status == WeeklyRotation.Status.COMPLETED

    res_julien = create_reservation(
        employee=julien,
        target_date=w2 + timedelta(days=2),
        actor=julien,
        now=now_in_window,
    )
    assert res_julien.status == Reservation.Status.CONFIRMED


@pytest.mark.django_db
def test_06_manual_priority_release_after_one_day(team_setup):
    """TEST 6 – Libération manuelle : Ahmed réserve 1 jour et libère ; il conserve 1 slot et les autres peuvent réserver."""
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    w2 = team_setup["week2_monday"]
    now_in_window = datetime.combine(w2 - timedelta(days=7), time(9, 30), tzinfo=BRUSSELS_TZ)

    create_reservation(employee=ahmed, target_date=w2, actor=ahmed, now=now_in_window)
    rotation = release_priority_manually(week_start=w2, actor=ahmed, now=now_in_window)
    assert rotation.status == WeeklyRotation.Status.RELEASED

    # Les autres peuvent réserver
    res_julien = create_reservation(
        employee=julien,
        target_date=w2 + timedelta(days=1),
        actor=julien,
        now=now_in_window,
    )
    assert res_julien.status == Reservation.Status.CONFIRMED

    # Ahmed conserve son 2e créneau hebdomadaire
    res_ahmed2 = create_reservation(
        employee=ahmed,
        target_date=w2 + timedelta(days=2),
        actor=ahmed,
        now=now_in_window,
    )
    assert res_ahmed2.status == Reservation.Status.CONFIRMED


@pytest.mark.django_db
def test_07_priority_deadline_expiration(team_setup):
    """TEST 7 – Échéance : une fois lundi 12:00 passé, les autres collaborateurs peuvent réserver."""
    julien = team_setup["julien"]
    w2 = team_setup["week2_monday"]
    after_deadline = datetime.combine(w2 - timedelta(days=7), time(12, 1), tzinfo=BRUSSELS_TZ)

    res = create_reservation(
        employee=julien,
        target_date=w2 + timedelta(days=2),
        actor=julien,
        now=after_deadline,
    )
    rotation = WeeklyRotation.objects.get(week_start_date=w2)
    assert rotation.status == WeeklyRotation.Status.EXPIRED
    assert res.status == Reservation.Status.CONFIRMED


@pytest.mark.django_db
def test_08_absence_skips_priority_and_preserves_cycle(team_setup):
    """TEST 8 – Absence : Julien absent en semaine 3 -> tour sauté, autres libérés, Karim prioritaire en S4."""
    admin = team_setup["admin"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    adem = team_setup["adem"]
    w3 = team_setup["week3_monday"]
    w4 = team_setup["week4_monday"]
    now_w3 = datetime.combine(w3 - timedelta(days=7), time(8, 30), tzinfo=BRUSSELS_TZ)

    declare_absence(
        employee=julien,
        start_date=w3,
        end_date=w3 + timedelta(days=4),
        actor=admin,
        reason="Congé annuel",
        now=now_w3,
    )

    rot3 = WeeklyRotation.objects.get(week_start_date=w3)
    assert rot3.status == WeeklyRotation.Status.SKIPPED

    # Les autres peuvent réserver immédiatement en S3
    res_adem = create_reservation(employee=adem, target_date=w3, actor=adem, now=now_w3)
    assert res_adem.status == Reservation.Status.CONFIRMED

    # Aucun report automatique : Karim reste prioritaire en S4
    rot4 = ensure_weekly_rotation(w4)
    assert rot4.priority_employee == karim


@pytest.mark.django_db
def test_08b_absence_requires_decision_when_reservations_exist(team_setup):
    """Vérifie qu'une absence ne supprime jamais silencieusement des réservations existantes."""
    admin = team_setup["admin"]
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]

    create_reservation(employee=adem, target_date=w1, actor=adem)

    with pytest.raises(AbsenceConflictError) as exc:
        declare_absence(
            employee=adem,
            start_date=w1,
            end_date=w1 + timedelta(days=4),
            actor=admin,
            reason="Formation",
        )
    assert len(exc.value.existing_reservations) == 1
    assert Reservation.objects.filter(employee=adem, date=w1, status=Reservation.Status.CONFIRMED).exists()

    # Décision explicite CANCEL
    declare_absence(
        employee=adem,
        start_date=w1,
        end_date=w1 + timedelta(days=4),
        actor=admin,
        reason="Formation",
        existing_reservation_action="CANCEL",
    )
    assert not Reservation.objects.filter(employee=adem, date=w1, status=Reservation.Status.CONFIRMED).exists()


@pytest.mark.django_db
def test_09_cancellation_frees_slot_and_logs_audit(team_setup):
    """TEST 9 – Annulation : Karim annule jeudi, la place redevient libre et reste tracée dans AuditLog."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    thursday = w1 + timedelta(days=3)
    cfg = team_setup["config"]
    cfg.arbitration_days_before = 4
    cfg.save(update_fields=["arbitration_days_before"])
    now_open_mon = datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)
    now_post_cutoff = datetime.combine(w1 - timedelta(days=1), time(14, 5), tzinfo=BRUSSELS_TZ)

    release_priority_manually(week_start=w1, actor=adem, now=now_open_mon)
    create_reservation(employee=adem, target_date=thursday, actor=adem, now=now_post_cutoff)
    create_reservation(employee=ahmed, target_date=thursday, actor=ahmed, now=now_post_cutoff)
    res_karim = create_reservation(employee=karim, target_date=thursday, actor=karim, now=now_post_cutoff)

    cancel_reservation(reservation_id=res_karim.pk, actor=karim, reason="Réunion client sur site", now=now_post_cutoff)

    assert AuditLog.objects.filter(
        action=AuditLog.Action.RESERVATION_CANCELLED,
        target_employee=karim,
        target_date=thursday,
    ).exists()

    # Julien peut maintenant prendre le créneau libéré après clôture
    res_julien = create_reservation(employee=julien, target_date=thursday, actor=julien, now=now_post_cutoff)
    assert res_julien.status == Reservation.Status.CONFIRMED


@pytest.mark.django_db
def test_10_duplicate_reservation_rejected(team_setup):
    """TEST 10 – Doublon : le même collaborateur ne peut pas réserver deux fois la même date."""
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]

    create_reservation(employee=adem, target_date=w1, actor=adem)
    with pytest.raises(BusinessRuleError) as exc:
        create_reservation(employee=adem, target_date=w1, actor=adem)

    assert exc.value.code == "DUPLICATE_RESERVATION"


@pytest.mark.django_db
def test_11_past_date_and_weekend_rejected(team_setup):
    """TEST 11 – Date passée (et week-end) refusées."""
    adem = team_setup["adem"]
    yesterday = date.today() - timedelta(days=1)

    with pytest.raises(BusinessRuleError) as exc:
        create_reservation(employee=adem, target_date=yesterday, actor=adem)
    assert exc.value.code == "PAST_DATE"

    saturday = team_setup["week1_monday"] + timedelta(days=5)
    with pytest.raises(BusinessRuleError) as exc_we:
        create_reservation(employee=adem, target_date=saturday, actor=adem)
    assert exc_we.value.code == "WEEKEND"


@pytest.mark.django_db
def test_12_public_holiday_rejected(team_setup):
    """TEST 12 – Jour férié : réservation refusée sur une journée fériée bloquante."""
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]
    holiday_date = w1 + timedelta(days=2)
    PublicHoliday.objects.create(date=holiday_date, name="Jour férié test", is_blocking=True)

    with pytest.raises(BusinessRuleError) as exc:
        create_reservation(employee=adem, target_date=holiday_date, actor=adem)

    assert exc.value.code == "PUBLIC_HOLIDAY"


@pytest.mark.django_db
def test_13_authorization_prevents_cancelling_others_reservation(team_setup):
    """TEST 13 – Autorisation : un collaborateur ne peut pas modifier/annuler la réservation d'un autre."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    w1 = team_setup["week1_monday"]

    res_adem = create_reservation(employee=adem, target_date=w1, actor=adem)
    with pytest.raises(BusinessRuleError) as exc:
        cancel_reservation(reservation_id=res_adem.pk, actor=ahmed)
    assert exc.value.code == "UNAUTHORIZED"

    with pytest.raises(BusinessRuleError) as exc_create:
        create_reservation(employee=adem, target_date=w1 + timedelta(days=1), actor=ahmed)
    assert exc_create.value.code == "UNAUTHORIZED"


@pytest.mark.django_db
def test_15_timezone_brussels_dst_transitions():
    """TEST 15 – Fuseau Europe/Brussels : calcul exact lors des transitions été/hiver."""
    # Semaine de transition printemps Europe/Brussels : dimanche 29/03/2026 -> lundi 30/03/2026 (CEST +02:00)
    winter_monday = date(2026, 3, 23)  # CET (+01:00)
    summer_monday = date(2026, 3, 30)  # CEST (+02:00)
    autumn_monday = date(2026, 10, 26)  # CET (+01:00) après dimanche 25/10/2026

    start_w, end_w = compute_priority_window(winter_monday, 0, time(12, 0))
    start_s, end_s = compute_priority_window(summer_monday, 0, time(12, 0))
    start_a, end_a = compute_priority_window(autumn_monday, 0, time(12, 0))

    assert start_w.utcoffset() == timedelta(hours=1)
    assert end_w.utcoffset() == timedelta(hours=1)
    assert start_s.utcoffset() == timedelta(hours=2)
    assert end_s.utcoffset() == timedelta(hours=2)
    assert start_a.utcoffset() == timedelta(hours=1)
    assert end_a.utcoffset() == timedelta(hours=1)
    assert end_s.hour == 12 and end_s.minute == 0


@pytest.mark.django_db
def test_16_historical_integrity_preserved_on_config_change(team_setup):
    """TEST 16 – Intégrité historique : modifier la rotation future ne modifie ni le passé ni les réservations."""
    admin = team_setup["admin"]
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]

    past_monday = date(2025, 1, 6)
    past_rot = WeeklyRotation.objects.create(
        week_start_date=past_monday,
        iso_year=2025,
        iso_week=2,
        priority_employee=adem,
        status=WeeklyRotation.Status.COMPLETED,
        priority_starts_at=datetime.combine(past_monday, time(0, 0), tzinfo=BRUSSELS_TZ),
        priority_deadline_at=datetime.combine(past_monday, time(12, 0), tzinfo=BRUSSELS_TZ),
        max_days_per_week_snapshot=2,
    )
    past_res = Reservation.objects.create(
        employee=adem,
        date=past_monday,
        week_start_date=past_monday,
        weekly_rotation=past_rot,
        status=Reservation.Status.CONFIRMED,
        created_by=adem,
    )

    # Inverse complètement l'ordre futur : Karim, Julien, Ahmed, Adem
    update_rotation_configuration(
        actor=admin,
        rotation_start_date=team_setup["week2_monday"],
        max_days_per_week=3,
        max_employees_per_day=4,
        priority_deadline_weekday=0,
        priority_deadline_time=time(14, 0),
        ordered_employee_ids=[karim.pk, julien.pk, ahmed.pk, adem.pk],
    )

    past_rot.refresh_from_db()
    past_res.refresh_from_db()
    assert past_rot.priority_employee == adem
    assert past_rot.status == WeeklyRotation.Status.COMPLETED
    assert past_rot.max_days_per_week_snapshot == 2
    assert past_res.status == Reservation.Status.CONFIRMED

    # La semaine future S2 reflète la nouvelle config
    w2_rot = ensure_weekly_rotation(team_setup["week2_monday"])
    assert w2_rot.priority_employee == karim
