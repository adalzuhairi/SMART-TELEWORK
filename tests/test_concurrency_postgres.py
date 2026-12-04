from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
import pytest
from django.db import close_old_connections, connection, connections

from apps.telework.models import Reservation
from apps.telework.services import (
    BusinessRuleError,
    create_reservation,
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

    # Libère la priorité et occupe 2 places sur 3 -> reste 1 seule place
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
