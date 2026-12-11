from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
import pytest
from django.db import close_old_connections, connection, connections

from apps.telework.models import Absence, Reservation, WeeklyRotation
from apps.telework.services import (
    AbsenceConflictError,
    BusinessRuleError,
    cancel_reservation,
    create_reservation,
    declare_own_leave,
    ensure_weekly_rotation,
    release_priority_manually,
)


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="TEST 14 exige PostgreSQL pour valider le verrouillage concurrent select_for_update().",
)
def test_14_concurrent_last_slot_postgresql(team_setup):
    """
    TEST 14 – Concurrence PostgreSQL :
    Deux collaborateurs tentent simultanément de réserver la dernière place disponible.
    Une seule réservation doit réussir, l'autre doit être refusée proprement.
    """
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    thursday = w1 + timedelta(days=3)

    release_priority_manually(week_start=w1, actor=adem)
    create_reservation(employee=adem, target_date=thursday, actor=adem)
    create_reservation(employee=ahmed, target_date=thursday, actor=ahmed)

    barrier = Barrier(2)

    def attempt_booking(emp):
        close_old_connections()
        barrier.wait(timeout=5)
        try:
            create_reservation(employee=emp, target_date=thursday, actor=emp)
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

    release_priority_manually(week_start=w1, actor=adem)
    create_reservation(employee=adem, target_date=friday, actor=adem)
    create_reservation(employee=ahmed, target_date=friday, actor=ahmed)
    res_julien = create_reservation(employee=julien, target_date=friday, actor=julien)

    barrier = Barrier(2)

    def do_cancel():
        close_old_connections()
        barrier.wait(timeout=5)
        try:
            cancel_reservation(reservation_id=res_julien.pk, actor=julien)
            return "CANCELLED"
        finally:
            connections.close_all()

    def do_book():
        close_old_connections()
        barrier.wait(timeout=5)
        try:
            create_reservation(employee=karim, target_date=friday, actor=karim)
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
