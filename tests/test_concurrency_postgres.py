from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from threading import Barrier
import pytest
from django.db import close_old_connections, connection, connections

from apps.telework.models import Absence, PublicHoliday, Reservation, WeeklyRotation
from apps.telework.services import (
    AbsenceConflictError,
    BusinessRuleError,
    cancel_reservation,
    create_reservation,
    declare_own_leave,
    ensure_weekly_rotation,
    release_priority_manually,
    settle_pending_reservations_for_date,
)
from apps.telework.services.time_utils import BRUSSELS_TZ


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="TEST 14 exige PostgreSQL pour valider le verrouillage concurrent select_for_update().",
)
def test_14_concurrent_last_slot_postgresql(team_setup):
    """
    TEST 14 – Concurrence PostgreSQL :
    Après clôture d'arbitrage, deux collaborateurs tentent simultanément de réserver la dernière place disponible.
    Une seule réservation doit réussir, l'autre doit être refusée proprement.
    """
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    thursday = w1 + timedelta(days=3)
    cfg = team_setup["config"]
    cfg.arbitration_days_before = 4
    cfg.save(update_fields=["arbitration_days_before"])
    now_mon = datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)
    now_post_cutoff = datetime.combine(w1 - timedelta(days=1), time(14, 5), tzinfo=BRUSSELS_TZ)

    release_priority_manually(week_start=w1, actor=adem, now=now_mon)
    create_reservation(employee=adem, target_date=thursday, actor=adem, now=now_post_cutoff)
    create_reservation(employee=ahmed, target_date=thursday, actor=ahmed, now=now_post_cutoff)

    barrier = Barrier(2)

    def attempt_booking(emp):
        close_old_connections()
        barrier.wait(timeout=5)
        try:
            create_reservation(employee=emp, target_date=thursday, actor=emp, now=now_post_cutoff)
            return ("SUCCESS", emp.username)
        except BusinessRuleError as exc:
            return ("REJECTED", exc.code)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(attempt_booking, julien)
        f2 = pool.submit(attempt_booking, karim)
        results = [f1.result(), f2.result()]

    successes = [r for r in results if r[0] == "SUCCESS"]
    rejections = [r for r in results if r[0] == "REJECTED"]

    assert len(successes) == 1
    assert len(rejections) == 1
    assert rejections[0][1] == "DAILY_CAPACITY_FULL"
    assert (
        Reservation.objects.filter(
            date=thursday, status=Reservation.Status.CONFIRMED
        ).count()
        == 3
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="Exige PostgreSQL pour valider le verrouillage concurrent par collaborateur.",
)
def test_concurrent_weekly_limit_same_employee_postgresql(team_setup):
    """Deux requêtes simultanées du même collaborateur ne peuvent jamais dépasser le quota de 2 jours/semaine."""
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]

    create_reservation(employee=adem, target_date=w1, actor=adem)
    barrier = Barrier(2)

    def attempt_day(target_date):
        close_old_connections()
        barrier.wait(timeout=5)
        try:
            create_reservation(employee=adem, target_date=target_date, actor=adem)
            return ("SUCCESS", target_date.isoformat())
        except BusinessRuleError as exc:
            return ("REJECTED", exc.code)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(attempt_day, w1 + timedelta(days=1))
        f2 = pool.submit(attempt_day, w1 + timedelta(days=2))
        results = [f1.result(), f2.result()]

    assert len([r for r in results if r[0] == "SUCCESS"]) == 1
    assert len([r for r in results if r[0] == "REJECTED" and r[1] == "WEEKLY_LIMIT_REACHED"]) == 1
    assert (
        Reservation.objects.filter(
            employee=adem, week_start_date=w1, status=Reservation.Status.CONFIRMED
        ).count()
        == 2
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="Exige PostgreSQL pour valider les annulations et réservations simultanées.",
)
def test_concurrent_cancel_and_book_postgresql(team_setup):
    """Annulation et réservation simultanées sur la même journée conservent une capacité cohérente."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    friday = w1 + timedelta(days=4)
    cfg = team_setup["config"]
    cfg.arbitration_days_before = 5
    cfg.save(update_fields=["arbitration_days_before"])
    now_mon = datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)
    now_post_cutoff = datetime.combine(w1 - timedelta(days=1), time(14, 5), tzinfo=BRUSSELS_TZ)

    release_priority_manually(week_start=w1, actor=adem, now=now_mon)
    create_reservation(employee=adem, target_date=friday, actor=adem, now=now_post_cutoff)
    create_reservation(employee=ahmed, target_date=friday, actor=ahmed, now=now_post_cutoff)
    res_julien = create_reservation(employee=julien, target_date=friday, actor=julien, now=now_post_cutoff)

    barrier = Barrier(2)

    def do_cancel():
        close_old_connections()
        barrier.wait(timeout=5)
        try:
            cancel_reservation(reservation_id=res_julien.pk, actor=julien, now=now_post_cutoff)
            return "CANCELLED"
        finally:
            connections.close_all()

    def do_book():
        close_old_connections()
        barrier.wait(timeout=5)
        try:
            create_reservation(employee=karim, target_date=friday, actor=karim, now=now_post_cutoff)
            return "BOOKED"
        except BusinessRuleError as exc:
            return exc.code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        c_res = pool.submit(do_cancel)
        b_res = pool.submit(do_book)
        c_out = c_res.result()
        b_out = b_res.result()

    assert c_out == "CANCELLED"
    assert b_out in {"BOOKED", "DAILY_CAPACITY_FULL"}
    confirmed_count = Reservation.objects.filter(
        date=friday, status=Reservation.Status.CONFIRMED
    ).count()
    assert confirmed_count <= 3


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="Exige PostgreSQL pour valider la création concurrente de WeeklyRotation.",
)
def test_concurrent_weekly_rotation_creation_postgresql(team_setup):
    """Quatre accès simultanés à une semaine non encore persistée ne créent qu'un seul WeeklyRotation."""
    w4 = team_setup["week4_monday"]
    barrier = Barrier(4)

    def ensure_rot():
        close_old_connections()
        barrier.wait(timeout=5)
        try:
            rot = ensure_weekly_rotation(w4)
            return rot.pk
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(ensure_rot) for _ in range(4)]
        ids = [f.result() for f in futures]

    assert len(set(ids)) == 1
    assert WeeklyRotation.objects.filter(week_start_date=w4).count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="TEST 26 exige PostgreSQL pour valider la concurrence congé + réservation.",
)
def test_26_concurrent_leave_and_adjacent_reservation_postgresql(team_setup):
    """
    TEST 26 – Concurrence PostgreSQL :
    Déclaration simultanée d'un congé le jeudi et d'une réservation le vendredi adjacent.
    Le système ne doit jamais finir dans un état incohérent (congé + réservation adjacente actifs ensemble).
    """
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]
    thu = w1 + timedelta(days=3)
    fri = w1 + timedelta(days=4)
    barrier = Barrier(2)

    def book_friday():
        close_old_connections()
        barrier.wait(timeout=5)
        try:
            create_reservation(employee=adem, target_date=fri, actor=adem)
            return "BOOKED"
        except BusinessRuleError as exc:
            return exc.code
        finally:
            connections.close_all()

    def declare_thursday_leave():
        close_old_connections()
        barrier.wait(timeout=5)
        try:
            declare_own_leave(employee=adem, start_date=thu, end_date=thu, actor=adem)
            return "LEAVE_SAVED"
        except AbsenceConflictError:
            return "LEAVE_CONFLICT"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_book = pool.submit(book_friday)
        f_leave = pool.submit(declare_thursday_leave)
        book_out = f_book.result()
        leave_out = f_leave.result()

    has_leave = Absence.objects.filter(employee=adem, start_date=thu, is_active=True).exists()
    has_fri_res = Reservation.objects.filter(employee=adem, date=fri, status=Reservation.Status.CONFIRMED).exists()

    # Jamais les deux en même temps !
    assert not (has_leave and has_fri_res)
    assert (has_leave and book_out == "LEAVE_ADJACENT_FORBIDDEN") or (
        has_fri_res and leave_out == "LEAVE_CONFLICT"
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="TEST 27 exige PostgreSQL pour valider l'atomicité des règles de congés.",
)
def test_27_concurrent_reservations_cannot_bypass_single_leave_limit_postgresql(team_setup):
    """
    TEST 27 – Concurrence PostgreSQL :
    Avec 1 jour de congé le jeudi (quota = 1 jour TT), deux réservations simultanées lundi et mardi
    ne peuvent jamais aboutir à 2 jours réservés.
    """
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]
    declare_own_leave(employee=adem, start_date=w1 + timedelta(days=3), end_date=w1 + timedelta(days=3), actor=adem)
    barrier = Barrier(2)

    def attempt(target_date):
        close_old_connections()
        barrier.wait(timeout=5)
        try:
            create_reservation(employee=adem, target_date=target_date, actor=adem)
            return "SUCCESS"
        except BusinessRuleError as exc:
            return exc.code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1 = pool.submit(attempt, w1)
        r2 = pool.submit(attempt, w1 + timedelta(days=1))
        outcomes = [r1.result(), r2.result()]

    assert outcomes.count("SUCCESS") == 1
    assert outcomes.count("WEEKLY_LIMIT_WITH_LEAVE_REACHED") == 1
    assert Reservation.objects.filter(employee=adem, week_start_date=w1, status=Reservation.Status.CONFIRMED).count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="Exige PostgreSQL pour valider la concurrence sur la file d'arbitrage PENDING.",
)
def test_concurrent_pending_submissions_and_settlement_postgresql(team_setup):
    """
    Concurrence PostgreSQL – File PENDING :
    - Deux collaborateurs soumettent simultanément la 3e place avant J-1 14:00 -> tous deux entrent en PENDING.
    - Deux règlements simultanés d'arbitrage à J-1 14:00 ne promeuvent qu'un seul gagnant selon l'équité
      et ne dépassent jamais la capacité de 3.
    """
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    thursday = w1 + timedelta(days=3)
    now_mon = datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)
    now_before = datetime.combine(w1 - timedelta(days=3), time(11, 0), tzinfo=BRUSSELS_TZ)
    now_after = datetime.combine(thursday - timedelta(days=1), time(14, 0), tzinfo=BRUSSELS_TZ)

    # Seed : Ahmed avait jeudi la semaine précédente, donc Julien est mieux classé pour l'équité
    prev_w = w1 - timedelta(days=7)
    rot_prev = WeeklyRotation.objects.create(
        week_start_date=prev_w,
        iso_year=prev_w.isocalendar()[0],
        iso_week=prev_w.isocalendar()[1],
        priority_employee=adem,
        status=WeeklyRotation.Status.COMPLETED,
        priority_starts_at=datetime.combine(prev_w, time(0, 0), tzinfo=BRUSSELS_TZ),
        priority_deadline_at=datetime.combine(prev_w, time(12, 0), tzinfo=BRUSSELS_TZ),
    )
    Reservation.objects.create(
        employee=ahmed,
        date=prev_w + timedelta(days=3),
        week_start_date=prev_w,
        weekly_rotation=rot_prev,
        status=Reservation.Status.CONFIRMED,
        created_by=ahmed,
    )

    release_priority_manually(week_start=w1, actor=adem, now=now_mon)
    create_reservation(employee=adem, target_date=thursday, actor=adem, now=now_before)
    create_reservation(employee=karim, target_date=thursday, actor=karim, now=now_before)

    barrier_submit = Barrier(2)

    def submit_pending(emp):
        close_old_connections()
        barrier_submit.wait(timeout=5)
        try:
            res = create_reservation(employee=emp, target_date=thursday, actor=emp, now=now_before)
            return (emp.username, res.status)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        s1 = pool.submit(submit_pending, ahmed)
        s2 = pool.submit(submit_pending, julien)
        sub_results = [s1.result(), s2.result()]

    assert sorted(sub_results) == [
        ("ahmed", Reservation.Status.PENDING),
        ("julien", Reservation.Status.PENDING),
    ]
    assert Reservation.objects.filter(date=thursday, status=Reservation.Status.CONFIRMED).count() == 2

    # Deux arbitrages simultanés -> un seul doit promouvoir Julien et rejeter Ahmed
    barrier_settle = Barrier(2)

    def run_settle():
        close_old_connections()
        barrier_settle.wait(timeout=5)
        try:
            return settle_pending_reservations_for_date(thursday, now=now_after)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        t1 = pool.submit(run_settle)
        t2 = pool.submit(run_settle)
        settle_results = [t1.result(), t2.result()]

    promoted_total = sum(len(r["promoted"]) for r in settle_results)
    assert promoted_total == 1
    assert Reservation.objects.filter(date=thursday, status=Reservation.Status.CONFIRMED).count() == 3
    assert Reservation.objects.filter(date=thursday, status=Reservation.Status.PENDING).count() == 0
    assert Reservation.objects.get(employee=julien, date=thursday).status == Reservation.Status.CONFIRMED
    assert (
        Reservation.objects.filter(employee=ahmed, date=thursday, status=Reservation.Status.CONFIRMED).exists()
        is False
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="Exige PostgreSQL pour valider le verrouillage du quota adapté en semaine fériée.",
)
def test_concurrent_holiday_quota_enforced_postgresql(team_setup):
    """
    Concurrence PostgreSQL – Semaine avec 1 jour férié (quota = 1) :
    Deux requêtes simultanées du même collaborateur ne peuvent jamais aboutir à 2 réservations confirmées.
    """
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]
    PublicHoliday.objects.create(date=w1 + timedelta(days=4), name="Jour férié", is_blocking=True)
    now_open = datetime.combine(w1 - timedelta(days=6), time(10, 0), tzinfo=BRUSSELS_TZ)
    barrier = Barrier(2)

    def attempt(target_date):
        close_old_connections()
        barrier.wait(timeout=5)
        try:
            create_reservation(employee=adem, target_date=target_date, actor=adem, now=now_open)
            return "SUCCESS"
        except BusinessRuleError as exc:
            return exc.code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1 = pool.submit(attempt, w1)
        r2 = pool.submit(attempt, w1 + timedelta(days=1))
        outcomes = [r1.result(), r2.result()]

    assert outcomes.count("SUCCESS") == 1
    assert outcomes.count("WEEKLY_LIMIT_WITH_HOLIDAY_REACHED") == 1
    assert Reservation.objects.filter(employee=adem, week_start_date=w1, status=Reservation.Status.CONFIRMED).count() == 1
