from datetime import timedelta
import re
import pytest
from django.urls import reverse

from apps.accounts.models import Employee
from apps.audit.models import Notification
from apps.telework.models import PublicHoliday, Reservation, WeeklyRotation
from apps.telework.services import create_reservation


@pytest.mark.django_db
def test_admin_invite_link_password_setup_flow(client, team_setup):
    """L'administrateur crée un collaborateur sans mot de passe codé en dur ; le lien unique permet de le définir."""
    client.force_login(team_setup["admin"])
    resp = client.post(
        reverse("telework:admin_employee_create"),
        {
            "username": "nouveau",
            "display_name": "Nouveau",
            "first_name": "Nouveau",
            "last_name": "Membre",
            "email": "",
            "job_title": "Développeur",
            "role": Employee.Role.EMPLOYEE,
            "color_hex": "#0EA5E9",
            "rotation_order": 5,
            "is_in_rotation": True,
            "is_active": True,
            "initial_password": "",
        },
        follow=True,
    )
    assert resp.status_code == 200
    invite = resp.context["generated_invite"]
    assert invite is not None
    assert invite["username"] == "nouveau"

    match = re.search(r"(/compte/reinitialisation/[^/]+/[^/]+/)", invite["link"])
    assert match is not None
    setup_url = match.group(1)

    # Le collaborateur suit le lien et définit son propre mot de passe
    client.logout()
    get_form = client.get(setup_url, follow=True)
    assert get_form.status_code == 200

    # Récupère l'URL finale après la redirection token de Django PasswordResetConfirmView
    final_path = get_form.redirect_chain[-1][0] if get_form.redirect_chain else setup_url
    post_pwd = client.post(
        final_path,
        {
            "new_password1": "PersonalSecretPass987!",
            "new_password2": "PersonalSecretPass987!",
        },
        follow=True,
    )
    assert post_pwd.status_code == 200

    new_user = Employee.objects.get(username="nouveau")
    assert new_user.check_password("PersonalSecretPass987!")
    assert new_user.must_change_password is False


@pytest.mark.django_db
def test_force_password_change_middleware(client, team_setup):
    """Un compte créé avec mot de passe temporaire doit changer son mot de passe à la première connexion."""
    temp_user = Employee.objects.create_user(
        username="tempuser",
        password="TempPassword123!",
        display_name="Temp",
        must_change_password=True,
    )
    client.force_login(temp_user)
    resp = client.get(reverse("telework:dashboard"))
    assert resp.status_code == 302
    assert reverse("accounts:password_change") in resp.url

    change_resp = client.post(
        reverse("accounts:password_change"),
        {
            "old_password": "TempPassword123!",
            "new_password1": "NewPersonalPass456!",
            "new_password2": "NewPersonalPass456!",
        },
    )
    assert change_resp.status_code == 302
    temp_user.refresh_from_db()
    assert temp_user.must_change_password is False
    assert client.get(reverse("telework:dashboard")).status_code == 200


@pytest.mark.django_db
def test_admin_absence_conflict_ui_and_holiday_override_flows(client, team_setup):
    """Vérifie le workflow complet UI d'absence avec conflit, jour férié et correction de rotation."""
    admin = team_setup["admin"]
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    w1 = team_setup["week1_monday"]

    create_reservation(employee=adem, target_date=w1, actor=adem)

    client.force_login(admin)
    # 1. Absence sans décision explicite -> alerte conflit, réservation conservée
    resp = client.post(
        reverse("telework:admin_declare_absence"),
        {
            "employee": adem.pk,
            "start_date": w1.isoformat(),
            "end_date": (w1 + timedelta(days=4)).isoformat(),
            "reason": "Congé",
            "existing_reservation_action": "",
        },
        follow=True,
    )
    assert resp.status_code == 200
    assert resp.context["absence_conflict"] is not None
    assert Reservation.objects.filter(employee=adem, date=w1, status=Reservation.Status.CONFIRMED).exists()

    # 2. Confirmation explicite d'annulation
    resp2 = client.post(
        reverse("telework:admin_declare_absence"),
        {
            "employee": adem.pk,
            "start_date": w1.isoformat(),
            "end_date": (w1 + timedelta(days=4)).isoformat(),
            "reason": "Congé",
            "existing_reservation_action": "CANCEL",
        },
        follow=True,
    )
    assert resp2.status_code == 200
    assert not Reservation.objects.filter(employee=adem, date=w1, status=Reservation.Status.CONFIRMED).exists()

    # 3. Ajout et suppression de jour férié
    hol_date = w1 + timedelta(days=9)
    client.post(
        reverse("telework:admin_add_holiday"),
        {"date": hol_date.isoformat(), "name": "Fête nationale", "is_blocking": True},
    )
    hol = PublicHoliday.objects.get(date=hol_date)
    client.post(reverse("telework:admin_delete_holiday", args=[hol.pk]))
    assert not PublicHoliday.objects.filter(pk=hol.pk).exists()

    # 4. Correction exceptionnelle de rotation
    w2 = team_setup["week2_monday"]
    client.post(
        reverse("telework:admin_override_rotation"),
        {
            "week_start_date": w2.isoformat(),
            "priority_employee": adem.pk,
            "status": WeeklyRotation.Status.ACTIVE,
            "reason": "Permutation validée",
        },
    )
    rot2 = WeeklyRotation.objects.get(week_start_date=w2)
    assert rot2.priority_employee == adem
    assert rot2.is_manual_override is True


@pytest.mark.django_db
def test_notifications_created_and_marked_read(client, team_setup):
    """Vérifie la génération des notifications applicatives et leur lecture."""
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]
    create_reservation(employee=adem, target_date=w1, actor=adem)

    assert Notification.objects.filter(
        recipient=adem,
        category=Notification.Category.RESERVATION_CONFIRMED,
        is_read=False,
    ).exists()

    client.force_login(adem)
    resp = client.post(reverse("audit:notifications_read_all"), follow=True)
    assert resp.status_code == 200
    assert Notification.objects.filter(recipient=adem, is_read=False).count() == 0
