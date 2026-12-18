from datetime import timedelta
from io import BytesIO
import pytest
from django.urls import reverse
from openpyxl import load_workbook

from apps.accounts.models import Employee
from apps.telework.services import (
    cancel_reservation,
    create_reservation,
    ensure_weekly_rotation,
    release_priority_manually,
)


@pytest.mark.django_db
def test_open_redirect_prevented_on_post_actions(client, team_setup):
    """Vérifie qu'un paramètre `next` externe ne provoque jamais de redirection ouverte."""
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]

    client.force_login(adem)
    resp = client.post(
        reverse("telework:reservation_create"),
        {"date": w1.isoformat(), "next": "https://evil.example.com/phish"},
    )
    assert resp.status_code == 302
    assert resp.url == reverse("telework:reservations")


@pytest.mark.django_db
def test_dashboard_escapes_xss_in_employee_display_name(client, team_setup):
    """Vérifie l'échappement XSS via json_script dans le tableau de bord."""
    adem = team_setup["adem"]
    adem.display_name = '</script><script>alert("xss")</script>'
    adem.save(update_fields=["display_name"])

    client.force_login(adem)
    resp = client.get(reverse("telework:dashboard"))
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")
    assert '</script><script>alert("xss")</script>' not in body


@pytest.mark.django_db
def test_excel_export_masks_other_employees_private_cancellation_data(client, team_setup):
    """Un collaborateur non-admin ne doit pas voir les motifs d'annulation d'un collègue dans l'export Excel."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    w1 = team_setup["week1_monday"]

    if not ensure_weekly_rotation(w1).is_priority_released:
        release_priority_manually(week_start=w1, actor=adem)
    res_adem = create_reservation(employee=adem, target_date=w1, actor=adem)
    cancel_reservation(
        reservation_id=res_adem.pk,
        actor=adem,
        reason="Rendez-vous médical confidentiel",
    )

    client.force_login(ahmed)
    resp = client.get(reverse("telework:export_excel"))
    assert resp.status_code == 200
    wb = load_workbook(BytesIO(resp.content))
    ws = wb["Réservations"]
    sheet_text = " ".join(str(cell.value or "") for row in ws.iter_rows() for cell in row)
    assert "Rendez-vous médical confidentiel" not in sheet_text


@pytest.mark.django_db
def test_all_pages_render_cleanly_for_roles(client, team_setup):
    """Audit complet du rendu de chaque page de l'application (collaborateur et administrateur)."""
    # Page de connexion anonyme
    assert client.get(reverse("accounts:login")).status_code == 200
    assert client.get(reverse("accounts:password_reset")).status_code == 200

    # Pages collaborateur
    client.force_login(team_setup["adem"])
    for url_name in [
        "telework:dashboard",
        "telework:planning",
        "telework:reservations",
        "telework:my_leaves",
        "telework:rotation",
        "telework:help",
        "audit:history",
        "audit:notifications",
        "accounts:profile",
        "accounts:password_change",
    ]:
        assert client.get(reverse(url_name)).status_code == 200

    help_emp = client.get(reverse("telework:help"))
    help_emp_html = help_emp.content.decode("utf-8")
    assert "Aide &amp; Foire Aux Questions" in help_emp_html
    assert "data-category=\"admin\"" not in help_emp_html

    # Pages administrateur interdites aux collaborateurs
    assert client.get(reverse("telework:admin_dashboard")).status_code == 403
    assert client.get(reverse("telework:admin_employee_edit", args=[team_setup["adem"].pk])).status_code == 403

    # Pages administrateur autorisées pour l'admin
    client.force_login(team_setup["admin"])
    assert client.get(reverse("telework:admin_dashboard")).status_code == 200
    assert client.get(reverse("telework:admin_employee_edit", args=[team_setup["adem"].pk])).status_code == 200
    help_admin = client.get(reverse("telework:help"))
    assert help_admin.status_code == 200
    assert 'data-category="admin"' in help_admin.content.decode("utf-8")


@pytest.mark.django_db
def test_excel_export_invalid_dates_handled_gracefully(client, team_setup):
    """Une date invalide dans les filtres d'export ne provoque pas d'erreur 500."""
    client.force_login(team_setup["adem"])
    resp = client.get(reverse("telework:export_excel"), {"date_from": "not-a-date"}, follow=True)
    assert resp.status_code == 200
