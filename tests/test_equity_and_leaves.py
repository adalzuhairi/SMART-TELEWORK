from datetime import date, datetime, time, timedelta
import pytest
from django.urls import reverse

from apps.accounts.models import Employee
from apps.audit.models import AuditLog
from apps.telework.models import Absence, PublicHoliday, Reservation, RotationOrderEntry, WeeklyRotation
from apps.telework.services import (
    AbsenceConflictError,
    BusinessRuleError,
    cancel_own_leave,
    cancel_reservation,
    create_reservation,
    declare_own_leave,
    get_employee_week_leave_profile,
    modify_reservation,
    rank_candidates_for_date,
    release_priority_manually,
    resolve_slot_contention,
    settle_pending_reservations_for_date,
    update_own_leave,
)
from apps.telework.services.time_utils import BRUSSELS_TZ


def _seed_past_confirmed(employee, target_date, rotation):
    return Reservation.objects.create(
        employee=employee,
        date=target_date,
        week_start_date=rotation.week_start_date,
        weekly_rotation=rotation,
        status=Reservation.Status.CONFIRMED,
        created_by=employee,
    )


def _create_past_rotation(week_monday, priority_employee):
    iso_y, iso_w, _ = week_monday.isocalendar()
    return WeeklyRotation.objects.create(
        week_start_date=week_monday,
        iso_year=iso_y,
        iso_week=iso_w,
        priority_employee=priority_employee,
        status=WeeklyRotation.Status.COMPLETED,
        priority_starts_at=datetime.combine(week_monday, time(0, 0), tzinfo=BRUSSELS_TZ),
        priority_deadline_at=datetime.combine(week_monday, time(12, 0), tzinfo=BRUSSELS_TZ),
    )


# =========================================================================
# TESTS ÉQUITÉ (1 à 8)
# =========================================================================

@pytest.mark.django_db
def test_equity_01_02_03_04_ranking_criteria_and_tiebreak(team_setup):
    """
    Tests 1, 2, 3, 4 :
    - Réduction de priorité après obtention du même jour la semaine précédente.
    - Favoriser ceux ayant obtenu moins souvent le jour demandé.
    - Favoriser ceux ayant obtenu moins de jours au total sur 4 semaines.
    - Rotation hebdomadaire utilisée comme départage.
    """
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    prev_w = w1 - timedelta(days=7)
    two_weeks_ago = w1 - timedelta(days=14)

    rot_prev = _create_past_rotation(prev_w, adem)
    rot_2w = _create_past_rotation(two_weeks_ago, karim)

    # Semaine précédente : Ahmed a eu Jeudi et Vendredi ; Adem Lundi et Mardi ; Julien Mercredi ; Karim aucun
    _seed_past_confirmed(ahmed, prev_w + timedelta(days=3), rot_prev)  # Jeudi
    _seed_past_confirmed(ahmed, prev_w + timedelta(days=4), rot_prev)  # Vendredi
    _seed_past_confirmed(adem, prev_w, rot_prev)                        # Lundi
    _seed_past_confirmed(adem, prev_w + timedelta(days=1), rot_prev)   # Mardi
    _seed_past_confirmed(julien, prev_w + timedelta(days=2), rot_prev) # Mercredi
    # Il y a 2 semaines : Julien a aussi obtenu 1 jeudi (mais 2 jours total sur 4 sem.), Karim 0 jour total
    _seed_past_confirmed(julien, two_weeks_ago + timedelta(days=3), rot_2w)

    thursday_w1 = w1 + timedelta(days=3)
    ranked = rank_candidates_for_date(thursday_w1, [adem, ahmed, julien, karim])
    order_names = [r["employee"].username for r in ranked]

    # Karim : 0 jeudi, 0 jour sur 4 sem. -> #1
    # Adem : 0 jeudi, 2 jours sur 4 sem. -> #2
    # Julien : 1 jeudi (il y a 2 sem.), 2 jours sur 4 sem., pas la sem. dernière -> #3
    # Ahmed : 1 jeudi (sem. dernière !), 2 jours sur 4 sem. -> #4 (priorité réduite)
    assert order_names == ["karim", "adem", "julien", "ahmed"]


@pytest.mark.django_db
def test_equity_04_rotation_used_as_tiebreak(team_setup):
    """Test 4 : À historique égal, la rotation hebdomadaire existante sert de départage."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w2 = team_setup["week2_monday"]  # Ahmed prioritaire en S2 -> Ahmed -> Julien -> Karim -> Adem
    ranked_w2 = rank_candidates_for_date(w2, [adem, ahmed, julien, karim])
    assert [r["employee"].username for r in ranked_w2] == ["ahmed", "julien", "karim", "adem"]


@pytest.mark.django_db
def test_equity_05_lower_priority_still_books_available_slot(team_setup):
    """Test 5 : Une place disponible reste toujours accessible à un collaborateur moins prioritaire."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    w1 = team_setup["week1_monday"]
    prev_w = w1 - timedelta(days=7)
    rot_prev = _create_past_rotation(prev_w, adem)

    # Ahmed a déjà eu jeudi la semaine précédente (priorité réduite pour jeudi W1)
    _seed_past_confirmed(ahmed, prev_w + timedelta(days=3), rot_prev)

    cfg = team_setup["config"]
    cfg.arbitration_days_before = 4
    cfg.save(update_fields=["arbitration_days_before"])
    now_open_mon = datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)
    release_priority_manually(week_start=w1, actor=adem, now=now_open_mon)
    thursday = w1 + timedelta(days=3)
    create_reservation(employee=adem, target_date=thursday, actor=adem, now=now_open_mon)
    create_reservation(employee=julien, target_date=thursday, actor=julien, now=now_open_mon)

    # Il reste 1 place sur 3 -> après l'heure d'arbitrage, Ahmed (bien que moins prioritaire) peut la réserver immédiatement
    now_post_cutoff = datetime.combine(w1 - timedelta(days=1), time(14, 5), tzinfo=BRUSSELS_TZ)
    res_ahmed = create_reservation(employee=ahmed, target_date=thursday, actor=ahmed, now=now_post_cutoff)
    assert res_ahmed.status == Reservation.Status.CONFIRMED


@pytest.mark.django_db
def test_equity_06_07_last_slot_contention_and_capacity_cap(team_setup):
    """Tests 6 & 7 : Dernière place attribuée selon le classement d'équité et capacité 3 jamais dépassée."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    prev_w = w1 - timedelta(days=7)
    rot_prev = _create_past_rotation(prev_w, adem)

    # Ahmed a eu jeudi la semaine dernière (donc moins prioritaire que Karim pour la dernière place)
    _seed_past_confirmed(ahmed, prev_w + timedelta(days=3), rot_prev)

    cfg = team_setup["config"]
    cfg.arbitration_days_before = 4
    cfg.save(update_fields=["arbitration_days_before"])
    now_open_mon = datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)
    release_priority_manually(week_start=w1, actor=adem, now=now_open_mon)
    thursday = w1 + timedelta(days=3)
    create_reservation(employee=adem, target_date=thursday, actor=adem, now=now_open_mon)
    create_reservation(employee=julien, target_date=thursday, actor=julien, now=now_open_mon)

    # Ahmed et Karim demandent tous deux la dernière place après clôture d'arbitrage -> Karim l'emporte par équité
    now_post_cutoff = datetime.combine(w1 - timedelta(days=1), time(14, 5), tzinfo=BRUSSELS_TZ)
    outcome = resolve_slot_contention(target_date=thursday, candidates=[ahmed, karim], now=now_post_cutoff)
    assert len(outcome["allocated"]) == 1
    assert outcome["allocated"][0]["employee"] == karim
    assert len(outcome["rejected"]) == 1
    assert outcome["rejected"][0]["employee"] == ahmed
    assert outcome["rejected"][0]["code"] == "DAILY_CAPACITY_FULL"
    assert Reservation.objects.filter(date=thursday, status=Reservation.Status.CONFIRMED).count() == 3


@pytest.mark.django_db
def test_equity_08_cancelled_reservations_excluded_from_history(team_setup):
    """Test 8 : Les réservations annulées ne comptent jamais comme des jours obtenus."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    prev_w = w1 - timedelta(days=7)
    rot_prev = _create_past_rotation(prev_w, adem)

    # Ahmed avait réservé jeudi la semaine précédente mais a annulé -> ne doit pas être pénalisé
    Reservation.objects.create(
        employee=ahmed,
        date=prev_w + timedelta(days=3),
        week_start_date=prev_w,
        weekly_rotation=rot_prev,
        status=Reservation.Status.CANCELLED,
        created_by=ahmed,
    )

    ranked = rank_candidates_for_date(w1 + timedelta(days=3), [adem, ahmed, julien, karim])
    ahmed_entry = next(r for r in ranked if r["employee"] == ahmed)
    assert ahmed_entry["had_same_weekday_last_week"] is False
    assert ahmed_entry["last_4_weeks_total"] == 0


# =========================================================================
# TESTS CONGÉS AUTONOMES & RÈGLES EXACTES (9 à 24)
# =========================================================================

@pytest.mark.django_db
def test_leave_09_10_11_13_14_single_day_leave_rules(client, team_setup):
    """
    Tests 9, 10, 11, 13, 14 :
    - Déclaration autonome via /mes-conges/ et validation automatique.
    - 1 jour de congé (jeudi) -> max 1 jour TT, mercredi (précédent) et vendredi (suivant) interdits.
    """
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]
    thursday = w1 + timedelta(days=3)

    client.force_login(adem)
    resp = client.post(
        reverse("telework:my_leaves"),
        {
            "start_date": thursday.isoformat(),
            "end_date": thursday.isoformat(),
            "reason": "Rendez-vous familial",
        },
        follow=True,
    )
    assert resp.status_code == 200
    assert Absence.objects.filter(employee=adem, start_date=thursday, is_active=True).exists()

    # Mercredi (jour précédent) interdit
    with pytest.raises(BusinessRuleError) as exc_wed:
        create_reservation(employee=adem, target_date=w1 + timedelta(days=2), actor=adem)
    assert exc_wed.value.code == "LEAVE_ADJACENT_FORBIDDEN"

    # Vendredi (jour suivant) interdit
    with pytest.raises(BusinessRuleError) as exc_fri:
        create_reservation(employee=adem, target_date=w1 + timedelta(days=4), actor=adem)
    assert exc_fri.value.code == "LEAVE_ADJACENT_FORBIDDEN"

    # Lundi autorisé (1er jour TT)
    res_mon = create_reservation(employee=adem, target_date=w1, actor=adem)
    assert res_mon.status == Reservation.Status.CONFIRMED

    # Mardi refusé car limite = 1 jour TT quand 1 jour de congé
    with pytest.raises(BusinessRuleError) as exc_tue:
        create_reservation(employee=adem, target_date=w1 + timedelta(days=1), actor=adem)
    assert exc_tue.value.code == "WEEKLY_LIMIT_WITH_LEAVE_REACHED"


@pytest.mark.django_db
def test_leave_12_15_16_two_or_more_days_continuous_and_separated(team_setup):
    """
    Tests 12, 15, 16 :
    - 2 jours de congé (continus ou séparés) -> 0 télétravail autorisé cette semaine.
    - Congé multi-jours continu -> jours avant et après interdits.
    """
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    w1 = team_setup["week1_monday"]
    w2 = team_setup["week2_monday"]

    # Cas A : 2 jours continus (lundi et mardi W1) -> 0 TT toute la semaine W1
    declare_own_leave(employee=adem, start_date=w1, end_date=w1 + timedelta(days=1), actor=adem)
    for offset in range(5):
        with pytest.raises(BusinessRuleError) as exc:
            create_reservation(employee=adem, target_date=w1 + timedelta(days=offset), actor=adem)
        assert exc.value.code in {"EMPLOYEE_ABSENT", "LEAVE_ZERO_TELEWORK_WEEK"}

    # Cas B : 2 jours séparés dans la même semaine (lundi W2 et jeudi W2) -> 0 TT toute la semaine W2
    declare_own_leave(employee=ahmed, start_date=w2, end_date=w2, actor=ahmed)
    declare_own_leave(
        employee=ahmed,
        start_date=w2 + timedelta(days=3),
        end_date=w2 + timedelta(days=3),
        actor=ahmed,
    )
    profile = get_employee_week_leave_profile(ahmed, w2)
    assert profile["allowed_weekly_quota"] == 0
    assert profile["allowed_days"] == []
    now_w2 = datetime.combine(w2 - timedelta(days=5), time(10, 0), tzinfo=BRUSSELS_TZ)
    with pytest.raises(BusinessRuleError) as exc_w2:
        create_reservation(employee=ahmed, target_date=w2 + timedelta(days=2), actor=ahmed, now=now_w2)
    assert exc_w2.value.code == "LEAVE_ZERO_TELEWORK_WEEK"


@pytest.mark.django_db
def test_leave_17_23_24_conflicts_never_delete_reservations(team_setup):
    """
    Tests 17, 23, 24 :
    - Ahmed réserve Mercredi et Vendredi, puis tente de déclarer Jeudi en congé.
    - Conflit détecté, congé non enregistré, réservations confirmées intactes jusqu'à résolution.
    """
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    w1 = team_setup["week1_monday"]
    wed = w1 + timedelta(days=2)
    thu = w1 + timedelta(days=3)
    fri = w1 + timedelta(days=4)

    now_open_mon = datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)
    release_priority_manually(week_start=w1, actor=adem, now=now_open_mon)
    res_wed = create_reservation(employee=ahmed, target_date=wed, actor=ahmed)
    res_fri = create_reservation(employee=ahmed, target_date=fri, actor=ahmed)

    with pytest.raises(AbsenceConflictError) as exc:
        declare_own_leave(employee=ahmed, start_date=thu, end_date=thu, actor=ahmed)

    assert len(exc.value.existing_reservations) == 2
    assert "mercredi" in exc.value.message and "vendredi" in exc.value.message
    # Le congé n'est pas enregistré et aucune réservation n'est supprimée
    assert not Absence.objects.filter(employee=ahmed, is_active=True).exists()
    assert Reservation.objects.filter(employee=ahmed, status=Reservation.Status.CONFIRMED).count() == 2

    # Résolution par le collaborateur : annule vendredi et déplace mercredi vers lundi
    cancel_reservation(reservation_id=res_fri.pk, actor=ahmed)
    modify_reservation(reservation_id=res_wed.pk, new_date=w1, actor=ahmed)

    # Maintenant le congé du jeudi est validé automatiquement
    leave = declare_own_leave(employee=ahmed, start_date=thu, end_date=thu, actor=ahmed)
    assert leave.is_active is True


@pytest.mark.django_db
def test_leave_18_19_modify_and_cancel_recalculate_rights(team_setup):
    """Tests 18 & 19 : Modification et annulation d'un congé recalculent les droits sans toucher aux réservations."""
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]
    mon = w1
    tue = w1 + timedelta(days=1)
    thu = w1 + timedelta(days=3)

    # 2 jours de congé -> 0 TT
    leave = declare_own_leave(employee=adem, start_date=mon, end_date=tue, actor=adem)
    assert get_employee_week_leave_profile(adem, w1)["allowed_weekly_quota"] == 0

    # Modification vers 1 seul jour (jeudi) -> droit passe à 1 jour TT (lundi ou mardi)
    update_own_leave(absence_id=leave.pk, start_date=thu, end_date=thu, actor=adem, reason="Modifié")
    prof_mod = get_employee_week_leave_profile(adem, w1)
    assert prof_mod["allowed_weekly_quota"] == 1
    assert (w1 + timedelta(days=2)) in prof_mod["adjacent_forbidden_days"]

    # Annulation -> droit repasse à 2 jours TT et aucune réservation auto-créée
    cancel_own_leave(absence_id=leave.pk, actor=adem)
    prof_canc = get_employee_week_leave_profile(adem, w1)
    assert prof_canc["allowed_weekly_quota"] == 2
    assert prof_canc["forbidden_days"] == set()
    assert Reservation.objects.filter(employee=adem, week_start_date=w1).count() == 0


@pytest.mark.django_db
def test_leave_20_21_ownership_and_private_reason_isolation(client, team_setup):
    """Tests 20 & 21 : Un collaborateur ne gère que ses congés et ne voit jamais les motifs des autres."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    w1 = team_setup["week1_monday"]

    secret_reason = "Chirurgie dentaire confidentielle"
    leave_adem = declare_own_leave(
        employee=adem,
        start_date=w1,
        end_date=w1,
        actor=adem,
        reason=secret_reason,
    )

    # Service : Ahmed ne peut ni déclarer, modifier ni annuler pour Adem
    with pytest.raises(BusinessRuleError) as exc1:
        declare_own_leave(employee=adem, start_date=w1 + timedelta(days=3), end_date=w1 + timedelta(days=3), actor=ahmed)
    assert exc1.value.code == "UNAUTHORIZED"

    with pytest.raises(BusinessRuleError) as exc2:
        update_own_leave(absence_id=leave_adem.pk, start_date=w1, end_date=w1, actor=ahmed)
    assert exc2.value.code == "UNAUTHORIZED"

    with pytest.raises(BusinessRuleError) as exc3:
        cancel_own_leave(absence_id=leave_adem.pk, actor=ahmed)
    assert exc3.value.code == "UNAUTHORIZED"

    # UI / API : Ahmed connecté ne voit ni les congés ni le motif privé d'Adem
    client.force_login(ahmed)
    assert client.get(reverse("telework:my_leave_edit", args=[leave_adem.pk])).status_code == 403
    assert client.post(reverse("telework:my_leave_cancel", args=[leave_adem.pk])).status_code == 403

    for page_url in [
        reverse("telework:dashboard"),
        reverse("telework:planning"),
        reverse("telework:my_leaves"),
        reverse("audit:history"),
        reverse("telework:api_calendar_events") + f"?start={w1.isoformat()}&end={(w1 + timedelta(days=5)).isoformat()}",
    ]:
        resp = client.get(page_url)
        assert resp.status_code == 200
        assert secret_reason not in resp.content.decode("utf-8")


@pytest.mark.django_db
def test_leave_22_respects_holidays_and_weekends(team_setup):
    """Test 22 : Les week-ends seuls ne sont pas des congés valides et les jours fériés sont exclus."""
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]
    saturday = w1 + timedelta(days=5)
    sunday = w1 + timedelta(days=6)

    with pytest.raises(BusinessRuleError) as exc_we:
        declare_own_leave(employee=adem, start_date=saturday, end_date=sunday, actor=adem)
    assert exc_we.value.code == "NO_WORKING_DAYS_IN_LEAVE"

    # Lundi férié + Mardi congé -> ne compte que 1 jour de congé ouvrable (Mardi)
    PublicHoliday.objects.create(date=w1, name="Lundi férié", is_blocking=True)
    declare_own_leave(employee=adem, start_date=w1, end_date=w1 + timedelta(days=1), actor=adem)
    profile = get_employee_week_leave_profile(adem, w1)
    assert profile["leave_count"] == 1
    assert profile["allowed_weekly_quota"] == 1


@pytest.mark.django_db
def test_admin_exception_requires_mandatory_reason_and_audits(team_setup):
    """Vérifie qu'un admin ne peut contourner une règle de congé sans motif explicite et journalisé."""
    admin = team_setup["admin"]
    adem = team_setup["adem"]
    w1 = team_setup["week1_monday"]
    declare_own_leave(employee=adem, start_date=w1 + timedelta(days=3), end_date=w1 + timedelta(days=3), actor=adem)

    # Admin sans override explicite est soumis aux règles
    with pytest.raises(BusinessRuleError) as exc_normal:
        create_reservation(employee=adem, target_date=w1 + timedelta(days=2), actor=admin)
    assert exc_normal.value.code == "LEAVE_ADJACENT_FORBIDDEN"

    # Override sans motif refusé
    with pytest.raises(BusinessRuleError) as exc_no_reason:
        create_reservation(
            employee=adem,
            target_date=w1 + timedelta(days=2),
            actor=admin,
            admin_override=True,
            override_reason="",
        )
    assert exc_no_reason.value.code == "OVERRIDE_REASON_REQUIRED"

    # Override explicite avec motif validé et audité
    res = create_reservation(
        employee=adem,
        target_date=w1 + timedelta(days=2),
        actor=admin,
        admin_override=True,
        override_reason="Dérogation exceptionnelle direction",
    )
    assert res.status == Reservation.Status.CONFIRMED
    assert AuditLog.objects.filter(action=AuditLog.Action.ADMIN_EXCEPTION, target_employee=adem).exists()


@pytest.mark.django_db
def test_role_change_to_admin_and_remove_button_updates_rotation_order(client, team_setup):
    """
    Vérifie le correctif demandé :
    - Passer un collaborateur en Administrateur le retire automatiquement de l'ordre de rotation.
    - Le bouton 'Retirer de la rotation' retire également le collaborateur sans planter si vide.
    """
    admin = team_setup["admin"]
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]

    client.force_login(admin)
    # 1. Changement de rôle Collaborateur -> Administrateur pour Adem
    resp = client.post(
        reverse("telework:admin_employee_edit", args=[adem.pk]),
        {
            "display_name": "Adem",
            "first_name": "",
            "last_name": "",
            "email": "adem.admin@example.org",
            "job_title": "",
            "role": Employee.Role.ADMIN,
            "color_hex": "#2563EB",
            "rotation_order": 1,
            "is_in_rotation": True,
            "is_active": True,
        },
    )
    assert resp.status_code == 302
    adem.refresh_from_db()
    assert adem.role == Employee.Role.ADMIN
    assert adem.is_in_rotation is False
    assert not RotationOrderEntry.objects.filter(employee=adem).exists()

    # 2. Bouton Retirer de la rotation pour Ahmed
    resp2 = client.post(reverse("telework:admin_remove_from_rotation", args=[ahmed.pk]))
    assert resp2.status_code == 302
    ahmed.refresh_from_db()
    assert ahmed.is_in_rotation is False
    assert not RotationOrderEntry.objects.filter(employee=ahmed).exists()


# =========================================================================
# TESTS FILE D'ARBITRAGE PENDING (CHOIX A)
# =========================================================================

@pytest.mark.django_db
def test_arbitration_two_slots_confirmed_third_pending_and_single_candidate_wins(team_setup):
    """
    - Jusqu'à 2/3 places occupées : confirmation immédiate.
    - 3e place avant l'échéance (J-1 14:00) : statut PENDING.
    - Un seul candidat PENDING (même avec priorité réduite) obtient la place à l'échéance.
    """
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    w1 = team_setup["week1_monday"]
    prev_w = w1 - timedelta(days=7)
    rot_prev = _create_past_rotation(prev_w, adem)
    _seed_past_confirmed(ahmed, prev_w + timedelta(days=3), rot_prev)

    thursday = w1 + timedelta(days=3)
    now_mon = datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)
    now_before = datetime.combine(w1 - timedelta(days=5), time(10, 0), tzinfo=BRUSSELS_TZ)
    now_after = datetime.combine(thursday - timedelta(days=1), time(14, 1), tzinfo=BRUSSELS_TZ)

    release_priority_manually(week_start=w1, actor=adem, now=now_mon)
    r1 = create_reservation(employee=adem, target_date=thursday, actor=adem, now=now_before)
    r2 = create_reservation(employee=julien, target_date=thursday, actor=julien, now=now_before)
    assert r1.status == Reservation.Status.CONFIRMED
    assert r2.status == Reservation.Status.CONFIRMED

    # 3e demande avant échéance -> PENDING même si Ahmed est seul demandeur
    r3 = create_reservation(employee=ahmed, target_date=thursday, actor=ahmed, now=now_before)
    assert r3.status == Reservation.Status.PENDING
    assert Reservation.objects.filter(date=thursday, status=Reservation.Status.CONFIRMED).count() == 2

    # À l'échéance, seul candidat éligible -> confirmé même avec historique plus élevé
    outcome = settle_pending_reservations_for_date(thursday, now=now_after)
    assert outcome["settled"] is True
    assert len(outcome["promoted"]) == 1
    r3.refresh_from_db()
    assert r3.status == Reservation.Status.CONFIRMED


@pytest.mark.django_db
def test_arbitration_sequential_candidates_best_equity_wins(team_setup):
    """
    En séquentiel avant clôture : un collaborateur moins prioritaire qui réserve en premier
    ne vole pas la dernière place si un collègue plus prioritaire la demande aussi avant J-1 14:00.
    """
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    prev_w = w1 - timedelta(days=7)
    rot_prev = _create_past_rotation(prev_w, adem)

    # Ahmed a déjà eu jeudi la semaine passée -> moins prioritaire que Karim
    _seed_past_confirmed(ahmed, prev_w + timedelta(days=3), rot_prev)

    thursday = w1 + timedelta(days=3)
    now_mon = datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)
    now_t1 = datetime.combine(w1 - timedelta(days=5), time(9, 0), tzinfo=BRUSSELS_TZ)
    now_t2 = datetime.combine(w1 - timedelta(days=2), time(11, 30), tzinfo=BRUSSELS_TZ)
    now_after = datetime.combine(thursday - timedelta(days=1), time(14, 0), tzinfo=BRUSSELS_TZ)

    release_priority_manually(week_start=w1, actor=adem, now=now_mon)
    r_adem = create_reservation(employee=adem, target_date=thursday, actor=adem, now=now_t1)
    r_julien = create_reservation(employee=julien, target_date=thursday, actor=julien, now=now_t1)

    # Ahmed clique en premier à t1 -> PENDING ; Karim clique plus tard à t2 -> PENDING
    r_ahmed = create_reservation(employee=ahmed, target_date=thursday, actor=ahmed, now=now_t1)
    r_karim = create_reservation(employee=karim, target_date=thursday, actor=karim, now=now_t2)
    assert r_ahmed.status == Reservation.Status.PENDING
    assert r_karim.status == Reservation.Status.PENDING

    outcome = settle_pending_reservations_for_date(thursday, now=now_after)
    assert len(outcome["promoted"]) == 1
    assert len(outcome["rejected"]) == 1

    r_adem.refresh_from_db()
    r_julien.refresh_from_db()
    r_karim.refresh_from_db()
    r_ahmed.refresh_from_db()

    # Aucune réservation CONFIRMED existante supprimée
    assert r_adem.status == Reservation.Status.CONFIRMED
    assert r_julien.status == Reservation.Status.CONFIRMED
    # Karim gagne l'arbitrage par équité, Ahmed est annulé
    assert r_karim.status == Reservation.Status.CONFIRMED
    assert r_ahmed.status == Reservation.Status.CANCELLED
    assert AuditLog.objects.filter(
        action=AuditLog.Action.ARBITRATION_PROMOTED, target_employee=karim, target_date=thursday
    ).exists()
    assert AuditLog.objects.filter(
        action=AuditLog.Action.ARBITRATION_REJECTED, target_employee=ahmed, target_date=thursday
    ).exists()


@pytest.mark.django_db
def test_arbitration_skips_ineligible_winner_by_leave_or_quota(team_setup):
    """
    L'éligibilité est recalculée au moment de l'arbitrage :
    - Si le candidat le mieux classé a posé un congé incompatible ou atteint son quota entretemps,
      il est écarté et le candidat éligible suivant obtient la place.
    """
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    prev_w = w1 - timedelta(days=7)
    rot_prev = _create_past_rotation(prev_w, adem)
    _seed_past_confirmed(ahmed, prev_w + timedelta(days=3), rot_prev)

    thursday = w1 + timedelta(days=3)
    friday = w1 + timedelta(days=4)
    now_mon = datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)
    now_before = datetime.combine(w1 - timedelta(days=5), time(9, 0), tzinfo=BRUSSELS_TZ)
    now_after = datetime.combine(thursday - timedelta(days=1), time(14, 0), tzinfo=BRUSSELS_TZ)

    release_priority_manually(week_start=w1, actor=adem, now=now_mon)
    create_reservation(employee=adem, target_date=thursday, actor=adem, now=now_before)
    create_reservation(employee=julien, target_date=thursday, actor=julien, now=now_before)

    # Karim (mieux classé) et Ahmed demandent jeudi -> tous deux PENDING
    r_karim = create_reservation(employee=karim, target_date=thursday, actor=karim, now=now_before)
    r_ahmed = create_reservation(employee=ahmed, target_date=thursday, actor=ahmed, now=now_before)

    # Entretemps, Karim pose un congé vendredi (rendant jeudi adjacent et interdit)
    declare_own_leave(employee=karim, start_date=friday, end_date=friday, actor=karim, now=now_before)

    outcome = settle_pending_reservations_for_date(thursday, now=now_after)
    assert outcome["settled"] is True
    r_karim.refresh_from_db()
    r_ahmed.refresh_from_db()
    assert r_karim.status == Reservation.Status.CANCELLED
    assert r_ahmed.status == Reservation.Status.CONFIRMED


@pytest.mark.django_db
def test_arbitration_skips_candidate_who_exhausted_weekly_quota_meanwhile(team_setup):
    """Un candidat PENDING ayant atteint ses 2 jours confirmés sur d'autres jours est écarté à l'arbitrage."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    thursday = w1 + timedelta(days=3)
    now_mon = datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)
    now_before = datetime.combine(w1 - timedelta(days=5), time(9, 0), tzinfo=BRUSSELS_TZ)
    now_after = datetime.combine(thursday - timedelta(days=1), time(14, 5), tzinfo=BRUSSELS_TZ)

    release_priority_manually(week_start=w1, actor=adem, now=now_mon)
    create_reservation(employee=adem, target_date=thursday, actor=adem, now=now_before)
    create_reservation(employee=julien, target_date=thursday, actor=julien, now=now_before)

    r_karim = create_reservation(employee=karim, target_date=thursday, actor=karim, now=now_before)
    r_ahmed = create_reservation(employee=ahmed, target_date=thursday, actor=ahmed, now=now_before)

    # Karim confirme ensuite lundi et mardi (quota 2/2 atteint avant l'arbitrage de jeudi)
    now_mon_pm = datetime.combine(w1 - timedelta(days=7), time(13, 0), tzinfo=BRUSSELS_TZ)
    create_reservation(employee=karim, target_date=w1, actor=karim, now=now_mon_pm)
    create_reservation(employee=karim, target_date=w1 + timedelta(days=1), actor=karim, now=now_mon_pm)

    settle_pending_reservations_for_date(thursday, now=now_after)
    r_karim.refresh_from_db()
    r_ahmed.refresh_from_db()
    assert r_karim.status == Reservation.Status.CANCELLED
    assert r_ahmed.status == Reservation.Status.CONFIRMED


@pytest.mark.django_db
def test_arbitration_withdraw_own_pending_and_admin_cutoff_config(team_setup):
    """
    - Un collaborateur peut retirer sa propre demande PENDING, mais pas celle d'un collègue.
    - L'administrateur peut configurer l'échéance d'arbitrage (J-N, heure Bruxelles).
    """
    admin = team_setup["admin"]
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    thursday = w1 + timedelta(days=3)
    now_mon = datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)
    now_before = datetime.combine(w1 - timedelta(days=5), time(10, 0), tzinfo=BRUSSELS_TZ)

    release_priority_manually(week_start=w1, actor=adem, now=now_mon)
    create_reservation(employee=adem, target_date=thursday, actor=adem, now=now_before)
    create_reservation(employee=julien, target_date=thursday, actor=julien, now=now_before)
    r_ahmed = create_reservation(employee=ahmed, target_date=thursday, actor=ahmed, now=now_before)
    assert r_ahmed.status == Reservation.Status.PENDING

    # Karim ne peut pas retirer la demande PENDING d'Ahmed
    with pytest.raises(BusinessRuleError) as exc:
        cancel_reservation(reservation_id=r_ahmed.pk, actor=karim, now=now_before)
    assert exc.value.code == "UNAUTHORIZED"

    # Ahmed retire sa propre demande PENDING
    cancelled = cancel_reservation(
        reservation_id=r_ahmed.pk, actor=ahmed, reason="Changement d'organisation", now=now_before
    )
    assert cancelled.status == Reservation.Status.CANCELLED

    # L'administrateur reconfigure l'arbitrage à J-4 10:00 -> dimanche J-4 10:05 (avant début S1), confirmation immédiate
    from apps.telework.services import update_rotation_configuration

    update_rotation_configuration(
        actor=admin,
        rotation_start_date=w1,
        max_days_per_week=2,
        max_employees_per_day=3,
        priority_deadline_weekday=0,
        priority_deadline_time=time(12, 0),
        ordered_employee_ids=[adem.pk, ahmed.pk, julien.pk, karim.pk],
        arbitration_days_before=4,
        arbitration_cutoff_time=time(10, 0),
        now=datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ),
    )
    now_1005 = datetime.combine(w1 - timedelta(days=1), time(10, 5), tzinfo=BRUSSELS_TZ)
    r_karim = create_reservation(employee=karim, target_date=thursday, actor=karim, now=now_1005)
    assert r_karim.status == Reservation.Status.CONFIRMED


@pytest.mark.django_db
def test_arbitration_ui_and_api_pending_flow(client, team_setup):
    """Vérifie le parcours HTTP + API DRF pour une demande PENDING avant échéance et son retrait."""
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    thursday = w1 + timedelta(days=3)

    from apps.telework.services import ensure_weekly_rotation

    if not ensure_weekly_rotation(w1).is_priority_released:
        release_priority_manually(week_start=w1, actor=adem)
    create_reservation(employee=adem, target_date=thursday, actor=adem)
    create_reservation(employee=julien, target_date=thursday, actor=julien)

    # API DRF : Ahmed demande la 3e place avant clôture -> statut PENDING
    client.force_login(ahmed)
    api_resp = client.post(
        reverse("telework:api_reservation_create"),
        data={"date": thursday.isoformat()},
        content_type="application/json",
    )
    assert api_resp.status_code == 201
    payload = api_resp.json()
    assert payload["status"] == Reservation.Status.PENDING
    assert payload["arbitration_cutoff_at"] is not None

    # Vue /reservations/ + /planning/ rendent sans erreur avec PENDING affiché
    res_page = client.get(f"{reverse('telework:reservations')}?week={w1.isoformat()}")
    assert res_page.status_code == 200
    assert "En attente" in res_page.content.decode("utf-8")

    plan_page = client.get(f"{reverse('telework:planning')}?week={w1.isoformat()}")
    assert plan_page.status_code == 200

    # Vue HTML POST : Karim soumet aussi une demande PENDING
    client.force_login(karim)
    post_resp = client.post(
        reverse("telework:reservation_create"),
        data={"date": thursday.isoformat()},
    )
    assert post_resp.status_code == 302
    assert Reservation.objects.filter(
        employee=karim, date=thursday, status=Reservation.Status.PENDING
    ).exists()
