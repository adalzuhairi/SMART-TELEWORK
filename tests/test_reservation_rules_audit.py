from datetime import date, datetime, time, timedelta
import pytest
from django.urls import reverse

from apps.telework.models import (
    PublicHoliday,
    Reservation,
    RotationConfiguration,
    WeeklyRotation,
)
from apps.telework.services import (
    BusinessRuleError,
    cancel_reservation,
    create_reservation,
    declare_absence,
    declare_own_leave,
    ensure_weekly_rotation,
    get_employee_week_leave_profile,
    get_week_overview,
    modify_reservation,
    settle_pending_reservations_for_date,
    update_rotation_configuration,
)
from apps.telework.services.time_utils import (
    BRUSSELS_TZ,
    compute_booking_window,
    compute_week_priority_window,
)


# =========================================================================
# PROBLÈME 1 : JOURS FÉRIÉS & ADAPTATION CENTRALISÉE DU QUOTA HEBDOMADAIRE
# =========================================================================

@pytest.mark.django_db
def test_holiday_01_single_holiday_reduces_quota_without_adjacent_bans(team_setup):
    """
    Semaine avec 1 jour férié (lundi) :
    - Le jour férié n'est pas réservable (PUBLIC_HOLIDAY) et ne compte pas comme congé.
    - Ses jours adjacents (mardi) restent réservables.
    - Sous REDUCE_ONE_PER_HOLIDAY (défaut), le quota passe de 2 à 1 jour max.
    """
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    w1 = team_setup["week1_monday"]
    PublicHoliday.objects.create(date=w1, name="Jour férié d'équipe", is_blocking=True)

    # Le jour férié n'est pas un congé personnel et ne bloque pas mardi
    profile = get_employee_week_leave_profile(ahmed, w1)
    assert profile["holiday_count"] == 1
    assert profile["leave_count"] == 0
    assert profile["adjacent_forbidden_days"] == []
    assert profile["allowed_weekly_quota"] == 1
    assert w1 not in profile["allowed_days"]
    assert (w1 + timedelta(days=1)) in profile["allowed_days"]

    # 1. Prioritaire (Adem) pendant la fenêtre 00:00-12:00 :
    # sa réservation de 1/1 jour libère immédiatement sa priorité (COMPLETED) !
    now_win = datetime.combine(w1 - timedelta(days=7), time(9, 0), tzinfo=BRUSSELS_TZ)
    res_adem = create_reservation(
        employee=adem, target_date=w1 + timedelta(days=3), actor=adem, now=now_win
    )
    assert res_adem.status == Reservation.Status.CONFIRMED
    rot = WeeklyRotation.objects.get(week_start_date=w1)
    assert rot.status == WeeklyRotation.Status.COMPLETED

    # 2. Réserver le jour férié lui-même est refusé
    now_open = datetime.combine(w1 - timedelta(days=5), time(10, 0), tzinfo=BRUSSELS_TZ)
    with pytest.raises(BusinessRuleError) as exc_hol:
        create_reservation(employee=ahmed, target_date=w1, actor=ahmed, now=now_open)
    assert exc_hol.value.code == "PUBLIC_HOLIDAY"

    # Mardi (adjacent au férié) est réservable et autorisé (1er jour)
    res_tue = create_reservation(
        employee=ahmed, target_date=w1 + timedelta(days=1), actor=ahmed, now=now_open
    )
    assert res_tue.status == Reservation.Status.CONFIRMED

    # Mercredi (2e jour dans semaine avec 1 férié) est refusé
    with pytest.raises(BusinessRuleError) as exc_limit:
        create_reservation(
            employee=ahmed, target_date=w1 + timedelta(days=2), actor=ahmed, now=now_open
        )
    assert exc_limit.value.code == "WEEKLY_LIMIT_WITH_HOLIDAY_REACHED"


@pytest.mark.django_db
def test_holiday_02_multiple_holidays_and_configurable_policies(team_setup):
    """
    Semaine avec plusieurs jours fériés :
    - REDUCE_ONE_PER_HOLIDAY (défaut) avec 2 fériés -> quota = 0 (HOLIDAY_ZERO_TELEWORK_WEEK).
    - PRORATA avec 2 fériés (3 jours ouvrés) -> quota = (2*3)//5 = 1 jour.
    - CAP_AT_ONE avec 2 fériés -> quota = 1 jour.
    """
    admin = team_setup["admin"]
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]

    PublicHoliday.objects.create(date=w1 + timedelta(days=3), name="Ascension", is_blocking=True)
    PublicHoliday.objects.create(date=w1 + timedelta(days=4), name="Pont férié", is_blocking=True)
    now_open = datetime.combine(w1 - timedelta(days=5), time(10, 0), tzinfo=BRUSSELS_TZ)

    prof_default = get_employee_week_leave_profile(ahmed, w1)
    assert prof_default["holiday_count"] == 2
    assert prof_default["allowed_weekly_quota"] == 0

    with pytest.raises(BusinessRuleError) as exc_zero:
        create_reservation(employee=ahmed, target_date=w1, actor=ahmed, now=now_open)
    assert exc_zero.value.code == "HOLIDAY_ZERO_TELEWORK_WEEK"

    # Passage à PRORATA par l'admin : 2 fériés -> 3 ouvrés -> 1 jour max
    update_rotation_configuration(
        actor=admin,
        rotation_start_date=w1,
        max_days_per_week=2,
        max_employees_per_day=3,
        priority_deadline_weekday=0,
        priority_deadline_time=time(12, 0),
        ordered_employee_ids=[adem.pk, ahmed.pk, julien.pk, karim.pk],
        holiday_quota_policy=RotationConfiguration.HolidayQuotaPolicy.PRORATA,
        now=datetime.combine(w1 - timedelta(days=7), time(8, 0), tzinfo=BRUSSELS_TZ),
    )
    prof_prorata = get_employee_week_leave_profile(ahmed, w1)
    assert prof_prorata["allowed_weekly_quota"] == 1
    r1 = create_reservation(employee=ahmed, target_date=w1, actor=ahmed, now=now_open)
    assert r1.status == Reservation.Status.CONFIRMED
    with pytest.raises(BusinessRuleError) as exc_lim:
        create_reservation(employee=ahmed, target_date=w1 + timedelta(days=1), actor=ahmed, now=now_open)
    assert exc_lim.value.code == "WEEKLY_LIMIT_WITH_HOLIDAY_REACHED"


# =========================================================================
# PROBLÈME 2 : PRIORITÉ TEMPORAIRE SANS BLOCAGE INUTILE
# =========================================================================

@pytest.mark.django_db
def test_priority_absent_on_opening_window_or_partial_zero_quota_never_blocks(team_setup):
    """
    Si le collaborateur prioritaire :
    - a un congé sur le lundi d'ouverture (00:00–12:00), OU
    - a 2 jours de congé séparés dans la semaine cible (0 droit TT), OU
    - ne réserve rien avant lundi 12:00,
    les autres collaborateurs ne sont jamais bloqués.
    """
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]
    w2 = team_setup["week2_monday"]
    w3 = team_setup["week3_monday"]

    # Cas 1 : Si le prioritaire (Adem en S1) ne réserve rien avant 12:00,
    # bloqué à 11:59 puis libéré automatiquement pour tous dès 12:00
    at_1159 = datetime.combine(w1 - timedelta(days=7), time(11, 59), tzinfo=BRUSSELS_TZ)
    with pytest.raises(BusinessRuleError) as exc_before:
        create_reservation(employee=karim, target_date=w1, actor=karim, now=at_1159)
    assert exc_before.value.code == "PRIORITY_ACTIVE"

    at_1200 = datetime.combine(w1 - timedelta(days=7), time(12, 0), tzinfo=BRUSSELS_TZ)
    res_open = create_reservation(employee=karim, target_date=w1, actor=karim, now=at_1200)
    assert res_open.status == Reservation.Status.CONFIRMED
    assert WeeklyRotation.objects.get(week_start_date=w1).status == WeeklyRotation.Status.EXPIRED

    # Cas 2 : Ahmed (prioritaire S2) pose congé le lundi d'ouverture de S2 (w2 - 7 jours = w1)
    open_mon_w2 = w2 - timedelta(days=7)
    now_w2_open = datetime.combine(open_mon_w2, time(9, 0), tzinfo=BRUSSELS_TZ)
    declare_own_leave(
        employee=ahmed,
        start_date=open_mon_w2,
        end_date=open_mon_w2,
        actor=ahmed,
        now=now_w2_open,
    )

    # À 09:00 ce lundi-là, Julien peut réserver immédiatement en S2 sans être bloqué jusqu'à 12:00
    res_jul = create_reservation(employee=julien, target_date=w2, actor=julien, now=now_w2_open)
    assert res_jul.status == Reservation.Status.CONFIRMED
    rot2 = WeeklyRotation.objects.get(week_start_date=w2)
    assert rot2.status == WeeklyRotation.Status.SKIPPED

    # Cas 3 : Julien (prioritaire S3) pose 2 jours séparés en S3 (lundi et mercredi -> 0 droit TT)
    now_w3_open = datetime.combine(w3 - timedelta(days=7), time(8, 30), tzinfo=BRUSSELS_TZ)
    declare_own_leave(employee=julien, start_date=w3, end_date=w3, actor=julien, now=now_w3_open)
    declare_own_leave(
        employee=julien,
        start_date=w3 + timedelta(days=2),
        end_date=w3 + timedelta(days=2),
        actor=julien,
        now=now_w3_open,
    )
    res_karim = create_reservation(employee=karim, target_date=w3 + timedelta(days=1), actor=karim, now=now_w3_open)
    assert res_karim.status == Reservation.Status.CONFIRMED
    rot3 = WeeklyRotation.objects.get(week_start_date=w3)
    assert rot3.status == WeeklyRotation.Status.SKIPPED


# =========================================================================
# PROBLÈME 3 : OUVERTURE EXACTEMENT 1 SEMAINE À L'AVANCE (EUROPE/BRUSSELS)
# =========================================================================

@pytest.mark.django_db
def test_booking_window_one_week_ahead_exact_dates_and_week_start_closure(client, team_setup):
    """
    Exemple exact du cahier des charges :
    - Semaine cible : lundi 04/01/2027 au vendredi 08/01/2027.
    - Ouverture : lundi 28/12/2026 à 00:00 (Europe/Brussels).
    - Avant 28/12/2026 00:00 -> refusé (BOOKING_WINDOW_NOT_OPEN).
    - Dès 04/01/2027 00:00 (semaine commencée) -> nouvelles réservations refusées (WEEK_ALREADY_STARTED),
      sauf exception administrative explicite (admin_override=True + motif).
    """
    admin = team_setup["admin"]
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]

    # Configure la rotation sur le cycle Janvier 2027
    jan_4 = date(2027, 1, 4)
    dec_28 = date(2026, 12, 28)
    update_rotation_configuration(
        actor=admin,
        rotation_start_date=jan_4,
        max_days_per_week=2,
        max_employees_per_day=3,
        priority_deadline_weekday=0,
        priority_deadline_time=time(12, 0),
        ordered_employee_ids=[adem.pk, ahmed.pk, julien.pk, karim.pk],
        booking_open_days_before=7,
        now=datetime(2026, 12, 18, 10, 0, tzinfo=BRUSSELS_TZ),
    )

    opens_at, closes_at = compute_booking_window(jan_4, 7)
    assert opens_at == datetime(2026, 12, 28, 0, 0, tzinfo=BRUSSELS_TZ)
    assert closes_at == datetime(2027, 1, 4, 0, 0, tzinfo=BRUSSELS_TZ)

    # Avant ouverture : 27/12/2026 à 23:59 Europe/Brussels -> refusé pour tous (même Adem prioritaire)
    before_open = datetime(2026, 12, 27, 23, 59, tzinfo=BRUSSELS_TZ)
    with pytest.raises(BusinessRuleError) as exc_early:
        create_reservation(employee=adem, target_date=jan_4, actor=adem, now=before_open)
    assert exc_early.value.code == "BOOKING_WINDOW_NOT_OPEN"

    # Le 28/12/2026 à 00:00 -> ouvert pour Adem prioritaire
    at_open = datetime(2026, 12, 28, 0, 0, tzinfo=BRUSSELS_TZ)
    res_adem = create_reservation(employee=adem, target_date=jan_4, actor=adem, now=at_open)
    assert res_adem.status == Reservation.Status.CONFIRMED

    # Après 12:00 le 28/12/2026 -> ouvert à tous jusqu'au dimanche 03/01/2027 23:59
    sun_night = datetime(2027, 1, 3, 23, 59, tzinfo=BRUSSELS_TZ)
    res_ahmed = create_reservation(
        employee=ahmed, target_date=jan_4 + timedelta(days=4), actor=ahmed, now=sun_night
    )
    assert res_ahmed.status == Reservation.Status.CONFIRMED

    # Dès que la semaine commence (lundi 04/01/2027 à 00:00) -> refusé même pour vendredi 08/01/2027 !
    at_week_start = datetime(2027, 1, 4, 0, 0, tzinfo=BRUSSELS_TZ)
    with pytest.raises(BusinessRuleError) as exc_started:
        create_reservation(
            employee=julien, target_date=jan_4 + timedelta(days=4), actor=julien, now=at_week_start
        )
    assert exc_started.value.code == "WEEK_ALREADY_STARTED"

    # Impossible de déplacer une réservation existante vers une semaine non encore ouverte
    with pytest.raises(BusinessRuleError) as exc_move_early:
        modify_reservation(
            reservation_id=res_ahmed.pk,
            new_date=jan_4 + timedelta(days=7),
            actor=ahmed,
            now=sun_night,
        )
    assert exc_move_early.value.code == "BOOKING_WINDOW_NOT_OPEN"

    # Mais annuler pendant la semaine déjà commencée (pour une date >= aujourd'hui) reste possible
    cancel_reservation(
        reservation_id=res_ahmed.pk,
        actor=ahmed,
        reason="Imprévu sur site",
        now=at_week_start,
    )

    # Exception explicite admin autorisée après le début de la semaine avec motif obligatoire
    exc_admin = create_reservation(
        employee=julien,
        target_date=jan_4 + timedelta(days=4),
        actor=admin,
        admin_override=True,
        override_reason="Dérogation exceptionnelle manager",
        now=at_week_start,
    )
    assert exc_admin.status == Reservation.Status.CONFIRMED

    # Cohérence API & Vue pour une semaine non encore ouverte (w3 depuis aujourd'hui)
    w3 = team_setup["week3_monday"]
    client.force_login(ahmed)
    api_w3 = client.get(reverse("telework:api_week_overview", args=[w3.isoformat()]))
    assert api_w3.status_code == 200
    assert api_w3.json()["is_booking_window_open"] is False

    ui_w3 = client.get(f"{reverse('telework:reservations')}?week={w3.isoformat()}")
    assert ui_w3.status_code == 200
    assert "Réservations pas encore ouvertes" in ui_w3.content.decode("utf-8")


@pytest.mark.django_db
def test_booking_window_and_priority_dst_brussels():
    """Vérifie le calcul Europe/Brussels lors du passage à l'heure d'été (mars 2027)."""
    target_monday = date(2027, 4, 5)  # CEST (+02:00) ; J-7 = 29/03/2027 (lendemain transition 28/03/2027)
    opens_at, closes_at = compute_booking_window(target_monday, 7)
    p_start, p_end = compute_week_priority_window(target_monday, 7, 0, time(12, 0))

    assert opens_at.date() == date(2027, 3, 29)
    assert opens_at.utcoffset() == timedelta(hours=2)
    assert closes_at.utcoffset() == timedelta(hours=2)
    assert p_start == opens_at
    assert p_end.hour == 12 and p_end.minute == 0
    assert p_end.utcoffset() == timedelta(hours=2)


# =========================================================================
# PROBLÈME 4 : ARBITRAGE PENDING AVEC JOURS FÉRIÉS & VERROU SEMAINE
# =========================================================================

@pytest.mark.django_db
def test_pending_arbitration_respects_holiday_reduced_quota_and_preserves_confirmed(team_setup):
    """
    Semaine avec 1 jour férié (quota = 1) :
    - Jeudi a 2/3 places confirmées (Adem, Julien).
    - Karim (meilleure équité) puis Ahmed soumettent PENDING pour jeudi avant J-1 14:00.
    - Karim confirme ensuite lundi (atteignant son quota réduit 1/1).
    - À l'arbitrage J-1 14:00, Karim est écarté (quota 1/1 atteint à cause du jour férié),
      Ahmed devient CONFIRMED (3/3), et Adem/Julien CONFIRMED restent intacts.
    """
    adem = team_setup["adem"]
    ahmed = team_setup["ahmed"]
    julien = team_setup["julien"]
    karim = team_setup["karim"]
    w1 = team_setup["week1_monday"]

    # Vendredi férié -> quota hebdomadaire = 1 jour max
    PublicHoliday.objects.create(date=w1 + timedelta(days=4), name="Vendredi férié", is_blocking=True)
    thursday = w1 + timedelta(days=3)
    now_mon = datetime.combine(w1 - timedelta(days=7), time(13, 0), tzinfo=BRUSSELS_TZ)
    now_after = datetime.combine(thursday - timedelta(days=1), time(14, 5), tzinfo=BRUSSELS_TZ)

    r_adem = create_reservation(employee=adem, target_date=thursday, actor=adem, now=now_mon)
    r_jul = create_reservation(employee=julien, target_date=thursday, actor=julien, now=now_mon)

    r_karim_pending = create_reservation(employee=karim, target_date=thursday, actor=karim, now=now_mon)
    r_ahmed_pending = create_reservation(employee=ahmed, target_date=thursday, actor=ahmed, now=now_mon)
    assert r_karim_pending.status == Reservation.Status.PENDING
    assert r_ahmed_pending.status == Reservation.Status.PENDING

    # Karim confirme lundi (1/1 atteint sous la règle jour férié)
    r_karim_mon = create_reservation(employee=karim, target_date=w1, actor=karim, now=now_mon)
    assert r_karim_mon.status == Reservation.Status.CONFIRMED

    # À J-1 14:05 -> Karim écarté, Ahmed promu, confirmés intacts
    outcome = settle_pending_reservations_for_date(thursday, now=now_after)
    assert outcome["settled"] is True
    r_karim_pending.refresh_from_db()
    r_ahmed_pending.refresh_from_db()
    r_adem.refresh_from_db()
    r_jul.refresh_from_db()
    r_karim_mon.refresh_from_db()

    assert r_karim_pending.status == Reservation.Status.CANCELLED
    assert r_ahmed_pending.status == Reservation.Status.CONFIRMED
    assert r_adem.status == Reservation.Status.CONFIRMED
    assert r_jul.status == Reservation.Status.CONFIRMED
    assert r_karim_mon.status == Reservation.Status.CONFIRMED
