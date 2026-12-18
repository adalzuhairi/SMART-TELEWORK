from datetime import timedelta
import pytest
from django.urls import reverse

from apps.audit.models import AuditLog
from apps.telework.services import (
    create_reservation,
    ensure_weekly_rotation,
    release_priority_manually,
)


@pytest.mark.django_db
def test_views_access_and_permissions(client, team_setup):
    """Vérifie l'accès authentifié, le health check et les permissions administrateur."""
    # Health check public
    health = client.get(reverse("telework:health"))
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    # Non authentifié -> redirection login
    resp = client.get(reverse("telework:dashboard"))
    assert resp.status_code == 302

    # Collaborateur standard -> accès dashboard, refus administration
    client.force_login(team_setup["adem"])
    assert client.get(reverse("telework:dashboard")).status_code == 200
    assert client.get(reverse("telework:planning")).status_code == 200
    assert client.get(reverse("telework:reservations")).status_code == 200
    assert client.get(reverse("telework:rotation")).status_code == 200
    assert client.get(reverse("audit:history")).status_code == 200
    assert client.get(reverse("telework:admin_dashboard")).status_code == 403

    # Administrateur -> accès administration
    client.force_login(team_setup["admin"])
    assert client.get(reverse("telework:admin_dashboard")).status_code == 200


@pytest.mark.django_db
def test_pdf_and_excel_exports(client, team_setup):
    """Vérifie la génération des exports PDF hebdomadaire, mensuel et Excel."""
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]
    create_reservation(employee=adem, target_date=w1, actor=adem)

    client.force_login(adem)
    pdf_week = client.get(reverse("telework:export_weekly_pdf"), {"week": w1.isoformat()})
    assert pdf_week.status_code == 200
    assert pdf_week["Content-Type"] == "application/pdf"
    assert pdf_week.content.startswith(b"%PDF")

    pdf_month = client.get(
        reverse("telework:export_monthly_pdf"),
        {"year": w1.year, "month": w1.month},
    )
    assert pdf_month.status_code == 200
    assert pdf_month["Content-Type"] == "application/pdf"
    assert pdf_month.content.startswith(b"%PDF")

    xlsx = client.get(reverse("telework:export_excel"))
    assert xlsx.status_code == 200
    assert "spreadsheetml" in xlsx["Content-Type"]
    assert xlsx.content[:2] == b"PK"


@pytest.mark.django_db
def test_audit_log_is_immutable(team_setup):
    """Vérifie que AuditLog est strictement en ajout seul."""
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]
    create_reservation(employee=adem, target_date=w1, actor=adem)

    entry = AuditLog.objects.first()
    assert entry is not None

    with pytest.raises(PermissionError):
        entry.details = "Tentative d'altération"
        entry.save()

    with pytest.raises(PermissionError):
        entry.delete()


@pytest.mark.django_db
def test_api_calendar_and_reservation_endpoints(client, team_setup):
    """Vérifie les endpoints REST FullCalendar et réservation."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    w1 = team_setup["week1_monday"]

    client.force_login(adem)
    if not ensure_weekly_rotation(w1).is_priority_released:
        release_priority_manually(week_start=w1, actor=adem)

    res = client.post(
        reverse("telework:api_reservation_create"),
        data={"date": w1.isoformat()},
        content_type="application/json",
    )
    assert res.status_code == 201

    events = client.get(
        reverse("telework:api_calendar_events"),
        {"start": w1.isoformat(), "end": (w1 + timedelta(days=5)).isoformat()},
    )
    assert events.status_code == 200
    assert len(events.json()) >= 1

    # Un autre collaborateur ne peut pas annuler via l'API
    client.force_login(ahmed)
    res_id = res.json()["id"]
    forbidden = client.post(reverse("telework:api_reservation_cancel", args=[res_id]))
    assert forbidden.status_code == 403
