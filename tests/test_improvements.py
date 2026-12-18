from datetime import datetime, time, timedelta
from io import BytesIO, StringIO
import pytest
from django.core.management import call_command
from django.urls import reverse
from openpyxl import load_workbook

from apps.audit.models import AuditLog, Notification
from apps.telework.models import PublicHoliday, Reservation
from apps.telework.services import (
    BusinessRuleError,
    HolidayConflictError,
    create_public_holiday,
    create_reservation,
    ensure_weekly_rotation,
    release_priority_manually,
)
from apps.telework.services.export_service import (
    export_reservations_excel,
    export_weekly_planning_pdf,
)
from apps.telework.services.time_utils import BRUSSELS_TZ


@pytest.mark.django_db
def test_dashboard_displays_open_week_booking_panel_and_pending_badges(client, team_setup):
    """Le tableau de bord affiche la semaine ouverte à J-7, les demandes PENDING et le bouton Réserver."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    thursday = w1 + timedelta(days=3)

    if not ensure_weekly_rotation(w1).is_priority_released:
        release_priority_manually(week_start=w1, actor=adem)
    create_reservation(employee=adem, target_date=thursday, actor=adem)
    create_reservation(employee=julien, target_date=thursday, actor=julien)
    create_reservation(employee=karim, target_date=thursday, actor=karim)

    client.force_login(ahmed)
    resp = client.get(reverse("telework:dashboard"))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "Réservations ouvertes" in html
    assert "(en attente)" in html
    assert "Demander (arbitrage)" in html


@pytest.mark.django_db
def test_settle_pending_management_command_and_cron_endpoint_security(client, monkeypatch, team_setup):
    """Vérifie manage.py settle_pending et la sécurité du endpoint POST /cron/settle-pending/."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    thursday = w1 + timedelta(days=3)

    if not ensure_weekly_rotation(w1).is_priority_released:
        release_priority_manually(week_start=w1, actor=adem)
    create_reservation(employee=adem, target_date=thursday, actor=adem)
    create_reservation(employee=julien, target_date=thursday, actor=julien)
    r_ahmed = create_reservation(employee=ahmed, target_date=thursday, actor=ahmed)
    assert r_ahmed.status == Reservation.Status.PENDING

    # Sans CRON_SECRET configuré -> 503
    monkeypatch.delenv("CRON_SECRET", raising=False)
    assert client.post(reverse("telework:cron_settle_pending")).status_code == 503

    # Mauvais jeton -> 403
    monkeypatch.setenv("CRON_SECRET", "super-secret-cron-token-123")
    assert (
        client.post(
            reverse("telework:cron_settle_pending"),
            HTTP_AUTHORIZATION="Bearer wrong-token",
        ).status_code
        == 403
    )

    # Échéance non atteinte sans --force -> rien arbitré
    r_karim = create_reservation(employee=karim, target_date=thursday, actor=karim)
    assert r_karim.status == Reservation.Status.PENDING

    # Endpoint valide avant échéance : répond 200 sans promouvoir
    ok_resp = client.post(
        reverse("telework:cron_settle_pending"),
        HTTP_AUTHORIZATION="Bearer super-secret-cron-token-123",
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["settled"] == []

    # Commande manage.py settle_pending --force -> règle immédiatement
    out = StringIO()
    call_command("settle_pending", date=thursday.isoformat(), force=True, stdout=out)
    assert "Arbitrage effectué" in out.getvalue()
    assert Reservation.objects.filter(date=thursday, status=Reservation.Status.CONFIRMED).count() == 3
    assert Reservation.objects.filter(date=thursday, status=Reservation.Status.PENDING).count() == 0


@pytest.mark.django_db
def test_admin_manual_settle_pending_button_and_audit(client, team_setup):
    """L'administrateur peut déclencher l'arbitrage depuis /administration/ avec trace d'audit."""
    admin = team_setup["admin"]
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    w1 = team_setup["week1_monday"]
    thursday = w1 + timedelta(days=3)

    if not ensure_weekly_rotation(w1).is_priority_released:
        release_priority_manually(week_start=w1, actor=adem)
    create_reservation(employee=adem, target_date=thursday, actor=adem)
    create_reservation(employee=julien, target_date=thursday, actor=julien)
    r_ahmed = create_reservation(employee=ahmed, target_date=thursday, actor=ahmed)
    assert r_ahmed.status == Reservation.Status.PENDING

    # Collaborateur interdit (403)
    client.force_login(ahmed)
    assert (
        client.post(reverse("telework:admin_settle_pending", args=[thursday.isoformat()])).status_code
        == 403
    )

    # Admin voit le bouton et arbitre
    client.force_login(admin)
    admin_page = client.get(reverse("telework:admin_dashboard"))
    assert "Arbitrer maintenant" in admin_page.content.decode("utf-8")

    resp = client.post(
        reverse("telework:admin_settle_pending", args=[thursday.isoformat()]),
        follow=True,
    )
    assert resp.status_code == 200
    r_ahmed.refresh_from_db()
    assert r_ahmed.status == Reservation.Status.CONFIRMED
    assert AuditLog.objects.filter(
        action=AuditLog.Action.ADMIN_EXCEPTION,
        target_type="Arbitration",
        target_date=thursday,
    ).exists()


@pytest.mark.django_db
def test_holiday_creation_conflict_detection_cancel_and_keep_decisions(client, team_setup):
    """L'ajout d'un jour férié bloquant sur des réservations existantes exige une décision explicite."""
    admin = team_setup["admin"]
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    w1 = team_setup["week1_monday"]
    thursday = w1 + timedelta(days=3)

    if not ensure_weekly_rotation(w1).is_priority_released:
        release_priority_manually(week_start=w1, actor=adem)
    r_adem = create_reservation(employee=adem, target_date=thursday, actor=adem)
    r_jul = create_reservation(employee=julien, target_date=thursday, actor=julien)
    r_ahmed_pending = create_reservation(employee=ahmed, target_date=thursday, actor=ahmed)

    # Service sans décision -> HolidayConflictError et rien n'est supprimé
    with pytest.raises(HolidayConflictError) as exc:
        create_public_holiday(
            holiday_date=thursday,
            name="Pont exceptionnel",
            is_blocking=True,
            actor=admin,
        )
    assert len(exc.value.existing_reservations) == 3
    assert not PublicHoliday.objects.filter(date=thursday).exists()

    # UI sans décision -> alerte holiday_conflict affichée
    client.force_login(admin)
    resp_conflict = client.post(
        reverse("telework:admin_add_holiday"),
        {"date": thursday.isoformat(), "name": "Pont exceptionnel", "is_blocking": "on"},
        follow=True,
    )
    assert resp_conflict.status_code == 200
    assert resp_conflict.context["holiday_conflict"] is not None

    # Décision KEEP sans motif -> refusée
    with pytest.raises(BusinessRuleError) as exc_keep:
        create_public_holiday(
            holiday_date=thursday,
            name="Pont exceptionnel",
            is_blocking=True,
            actor=admin,
            existing_reservation_action="KEEP",
            reason="",
        )
    assert exc_keep.value.code == "OVERRIDE_REASON_REQUIRED"

    # Décision CANCEL via UI -> jour férié créé, créneaux annulés proprement et notifiés
    resp_cancel = client.post(
        reverse("telework:admin_add_holiday"),
        {
            "date": thursday.isoformat(),
            "name": "Pont exceptionnel",
            "is_blocking": "on",
            "existing_reservation_action": "CANCEL",
        },
        follow=True,
    )
    assert resp_cancel.status_code == 200
    assert PublicHoliday.objects.filter(date=thursday, is_blocking=True).exists()
    r_adem.refresh_from_db()
    r_jul.refresh_from_db()
    r_ahmed_pending.refresh_from_db()
    assert r_adem.status == Reservation.Status.CANCELLED
    assert r_jul.status == Reservation.Status.CANCELLED
    assert r_ahmed_pending.status == Reservation.Status.CANCELLED
    assert Notification.objects.filter(
        recipient=adem, category=Notification.Category.RESERVATION_CANCELLED
    ).exists()


@pytest.mark.django_db
def test_leave_warns_pending_and_exports_reflect_pending(client, team_setup):
    """
    - Poser un congé avertit si une demande PENDING devient incompatible.
    - Les exports PDF hebdomadaire et Excel reflètent les demandes PENDING.
    """
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    w1 = team_setup["week1_monday"]
    thursday = w1 + timedelta(days=3)
    friday = w1 + timedelta(days=4)

    if not ensure_weekly_rotation(w1).is_priority_released:
        release_priority_manually(week_start=w1, actor=adem)
    create_reservation(employee=adem, target_date=thursday, actor=adem)
    create_reservation(employee=julien, target_date=thursday, actor=julien)
    r_ahmed = create_reservation(employee=ahmed, target_date=thursday, actor=ahmed)
    assert r_ahmed.status == Reservation.Status.PENDING

    # Export PDF + Excel contiennent la semaine et le statut PENDING
    pdf_buf = export_weekly_planning_pdf(w1)
    assert pdf_buf.getvalue().startswith(b"%PDF")

    xlsx_buf = export_reservations_excel(requester=ahmed)
    wb = load_workbook(BytesIO(xlsx_buf.getvalue()))
    stats_ws = wb["Statistiques équipe"]
    headers = [c.value for c in stats_ws[1]]
    assert "Demandes en attente" in headers

    # Ahmed déclare un congé vendredi (rendant son PENDING du jeudi adjacent/incompatible) -> avertissement UI
    client.force_login(ahmed)
    resp = client.post(
        reverse("telework:my_leaves"),
        {"start_date": friday.isoformat(), "end_date": friday.isoformat(), "reason": "Repos"},
        follow=True,
    )
    assert resp.status_code == 200
    msg_texts = [str(m) for m in resp.context["messages"]]
    assert any("en attente d'arbitrage" in t for t in msg_texts)
