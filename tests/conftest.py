from datetime import date, time, timedelta
import pytest

from apps.accounts.models import Employee
from apps.telework.models import RotationConfiguration, RotationOrderEntry
from apps.telework.services.time_utils import get_week_start


@pytest.fixture
def team_setup(db):
    """Crée l'administrateur et les 4 collaborateurs (Adem, Ahmed, Julien, Karim) pour les tests."""
    admin = Employee.objects.create_user(
        username="admin",
        password="AdminStrongPassword123!",
        display_name="Administrateur",
        role=Employee.Role.ADMIN,
        is_in_rotation=False,
        is_staff=True,
        is_superuser=True,
    )
    adem = Employee.objects.create_user(
        username="adem",
        password="AdemStrongPassword123!",
        display_name="Adem",
        role=Employee.Role.EMPLOYEE,
        color_hex="#2563EB",
        rotation_order=1,
        is_in_rotation=True,
    )
    ahmed = Employee.objects.create_user(
        username="ahmed",
        password="AhmedStrongPassword123!",
        display_name="Ahmed",
        role=Employee.Role.EMPLOYEE,
        color_hex="#059669",
        rotation_order=2,
        is_in_rotation=True,
    )
    julien = Employee.objects.create_user(
        username="julien",
        password="JulienStrongPassword123!",
        display_name="Julien",
        role=Employee.Role.EMPLOYEE,
        color_hex="#D97706",
        rotation_order=3,
        is_in_rotation=True,
    )
    karim = Employee.objects.create_user(
        username="karim",
        password="KarimStrongPassword123!",
        display_name="Karim",
        role=Employee.Role.EMPLOYEE,
        color_hex="#7C3AED",
        rotation_order=4,
        is_in_rotation=True,
    )

    # Semaine de départ = lundi de la semaine prochaine pour éviter les dates passées
    next_monday = get_week_start(date.today() + timedelta(days=7))
    config = RotationConfiguration.objects.create(
        name="Configuration de test",
        rotation_start_date=next_monday,
        max_days_per_week=2,
        max_employees_per_day=3,
        priority_deadline_weekday=0,
        priority_deadline_time=time(12, 0),
        is_active=True,
        updated_by=admin,
    )
    for pos, emp in enumerate([adem, ahmed, julien, karim], start=1):
        RotationOrderEntry.objects.create(configuration=config, employee=emp, position=pos)

    return {
        "admin": admin,
        "adem": adem,
        "ahmed": ahmed,
        "julien": julien,
        "karim": karim,
        "config": config,
        "week1_monday": next_monday,
        "week2_monday": next_monday + timedelta(days=7),
        "week3_monday": next_monday + timedelta(days=14),
        "week4_monday": next_monday + timedelta(days=21),
        "week5_monday": next_monday + timedelta(days=28),
    }
