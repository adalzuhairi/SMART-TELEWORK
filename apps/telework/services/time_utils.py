from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

BRUSSELS_TZ = ZoneInfo("Europe/Brussels")

FRENCH_WEEKDAYS = [
    "lundi",
    "mardi",
    "mercredi",
    "jeudi",
    "vendredi",
    "samedi",
    "dimanche",
]

FRENCH_MONTHS = [
    "",
    "janvier",
    "février",
    "mars",
    "avril",
    "mai",
    "juin",
    "juillet",
    "août",
    "septembre",
    "octobre",
    "novembre",
    "décembre",
]

FRENCH_NUMBERS = {
    1: "un",
    2: "deux",
    3: "trois",
    4: "quatre",
    5: "cinq",
}


def number_word_fr(n: int) -> str:
    return FRENCH_NUMBERS.get(n, str(n))


def get_now(now: datetime | None = None) -> datetime:
    """Retourne la date/heure courante consciente du fuseau Europe/Brussels."""
    if now is None:
        return datetime.now(BRUSSELS_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=BRUSSELS_TZ)
    return now.astimezone(BRUSSELS_TZ)


def get_today(now: datetime | None = None) -> date:
    return get_now(now).date()


def get_week_start(target_date: date) -> date:
    """Retourne le lundi de la semaine ISO contenant target_date."""
    return target_date - timedelta(days=target_date.weekday())


def get_week_days(week_start: date) -> list[date]:
    """Retourne les 5 jours ouvrables (lundi à vendredi) d'une semaine."""
    monday = get_week_start(week_start)
    return [monday + timedelta(days=offset) for offset in range(5)]


def compute_priority_window(
    week_start: date,
    deadline_weekday: int,
    deadline_time: time,
) -> tuple[datetime, datetime]:
    """
    Calcule le début (lundi 00:00) et l'échéance de priorité en heure locale Europe/Brussels,
    en tenant compte automatiquement des changements d'heure (CET/CEST).
    """
    monday = get_week_start(week_start)
    starts_at = datetime.combine(monday, time(0, 0), tzinfo=BRUSSELS_TZ)
    deadline_date = monday + timedelta(days=deadline_weekday)
    deadline_at = datetime.combine(deadline_date, deadline_time, tzinfo=BRUSSELS_TZ)
    return starts_at, deadline_at


def compute_booking_window(
    week_start: date,
    open_days_before: int = 7,
) -> tuple[datetime, datetime]:
    """
    Calcule la fenêtre de réservation d'une semaine cible en heure locale Europe/Brussels :
    - Ouverture : lundi précédent (week_start - open_days_before jours) à 00:00.
    - Fermeture : week_start à 00:00 (dès que la semaine cible commence).
    """
    monday = get_week_start(week_start)
    opens_date = monday - timedelta(days=open_days_before)
    opens_at = datetime.combine(opens_date, time(0, 0), tzinfo=BRUSSELS_TZ)
    closes_at = datetime.combine(monday, time(0, 0), tzinfo=BRUSSELS_TZ)
    return opens_at, closes_at


def compute_week_priority_window(
    week_start: date,
    open_days_before: int = 7,
    deadline_weekday: int = 0,
    deadline_time: time = time(12, 0),
) -> tuple[datetime, datetime]:
    """
    Ancre la fenêtre de priorité temporaire (lundi 00:00 -> lundi 12:00 par défaut)
    sur l'ouverture des réservations (J-open_days_before avant week_start).
    """
    monday = get_week_start(week_start)
    priority_anchor_monday = get_week_start(monday - timedelta(days=open_days_before))
    return compute_priority_window(priority_anchor_monday, deadline_weekday, deadline_time)


def compute_arbitration_cutoff(
    target_date: date,
    days_before: int = 1,
    cutoff_time: time = time(14, 0),
) -> datetime:
    """Calcule l'échéance d'arbitrage (par défaut J-1 à 14:00 Europe/Brussels)."""
    cutoff_date = target_date - timedelta(days=days_before)
    return datetime.combine(cutoff_date, cutoff_time, tzinfo=BRUSSELS_TZ)


def format_date_fr(target_date: date) -> str:
    return f"{target_date:%d/%m/%Y}"


def format_day_full_fr(target_date: date) -> str:
    weekday = FRENCH_WEEKDAYS[target_date.weekday()].capitalize()
    month = FRENCH_MONTHS[target_date.month]
    return f"{weekday} {target_date.day} {month} {target_date.year}"
