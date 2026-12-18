from datetime import time
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q


class RotationConfiguration(models.Model):
    """Paramètres globaux de rotation et de capacité gérés par l'administrateur."""

    WEEKDAY_CHOICES = [
        (0, "Lundi"),
        (1, "Mardi"),
        (2, "Mercredi"),
        (3, "Jeudi"),
        (4, "Vendredi"),
    ]

    class HolidayQuotaPolicy(models.TextChoices):
        REDUCE_ONE_PER_HOLIDAY = (
            "REDUCE_ONE_PER_HOLIDAY",
            "Déduire 1 jour par jour férié ouvrable (ex. 1 férié = 1 jour max, 2+ = 0)",
        )
        CAP_AT_ONE = (
            "CAP_AT_ONE",
            "Plafonner à 1 jour dès qu'un jour férié est présent (0 si aucun jour ouvré)",
        )
        PRORATA = (
            "PRORATA",
            "Prorata des jours ouvrables restants (arrondi inférieur)",
        )
        NO_REDUCTION = (
            "NO_REDUCTION",
            "Aucune réduction de quota (jours fériés bloqués uniquement)",
        )

    name = models.CharField(
        max_length=100,
        default="Configuration active",
        verbose_name="Libellé",
    )
    rotation_start_date = models.DateField(
        verbose_name="Date de début de rotation (lundi de référence)",
    )
    max_days_per_week = models.PositiveSmallIntegerField(
        default=2,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        verbose_name="Jours max par collaborateur / semaine",
    )
    max_employees_per_day = models.PositiveSmallIntegerField(
        default=3,
        validators=[MinValueValidator(1), MaxValueValidator(20)],
        verbose_name="Capacité max par jour",
    )
    priority_deadline_weekday = models.PositiveSmallIntegerField(
        choices=WEEKDAY_CHOICES,
        default=0,
        verbose_name="Jour limite de priorité",
    )
    priority_deadline_time = models.TimeField(
        default=time(12, 0),
        verbose_name="Heure limite de priorité",
    )
    arbitration_days_before = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(0), MaxValueValidator(7)],
        verbose_name="Clôture arbitrage (J-N jours avant)",
    )
    arbitration_cutoff_time = models.TimeField(
        default=time(14, 0),
        verbose_name="Heure limite d'arbitrage (Europe/Brussels)",
    )
    booking_open_days_before = models.PositiveSmallIntegerField(
        default=7,
        validators=[MinValueValidator(1), MaxValueValidator(28)],
        verbose_name="Ouverture des réservations (J-N jours avant le lundi)",
    )
    holiday_quota_policy = models.CharField(
        max_length=32,
        choices=HolidayQuotaPolicy.choices,
        default=HolidayQuotaPolicy.REDUCE_ONE_PER_HOLIDAY,
        verbose_name="Règle de quota en semaine avec jour(s) férié(s)",
    )
    is_active = models.BooleanField(default=True, verbose_name="Active")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_rotation_configs",
        verbose_name="Modifiée par",
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Dernière modification")

    class Meta:
        verbose_name = "Configuration de rotation"
        verbose_name_plural = "Configurations de rotation"

    def __str__(self) -> str:
        return f"{self.name} (début {self.rotation_start_date:%d/%m/%Y})"


class RotationOrderEntry(models.Model):
    """Ordre séquentiel des collaborateurs dans la rotation."""

    configuration = models.ForeignKey(
        RotationConfiguration,
        on_delete=models.CASCADE,
        related_name="order_entries",
        verbose_name="Configuration",
    )
    employee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="rotation_order_entries",
        verbose_name="Collaborateur",
    )
    position = models.PositiveSmallIntegerField(verbose_name="Position")

    class Meta:
        verbose_name = "Ordre de rotation"
        verbose_name_plural = "Ordres de rotation"
        ordering = ["position", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["configuration", "position"],
                name="uniq_rotation_position_per_config",
            ),
            models.UniqueConstraint(
                fields=["configuration", "employee"],
                name="uniq_rotation_employee_per_config",
            ),
        ]

    def __str__(self) -> str:
        return f"#{self.position} - {self.employee}"


class WeeklyRotation(models.Model):
    """Enregistrement persistant de la priorité hebdomadaire pour préserver l'historique."""

    class Status(models.TextChoices):
        UPCOMING = "UPCOMING", "À venir"
        ACTIVE = "ACTIVE", "Active"
        COMPLETED = "COMPLETED", "Terminée"
        RELEASED = "RELEASED", "Libérée"
        SKIPPED = "SKIPPED", "Sautée"
        EXPIRED = "EXPIRED", "Expirée"

    week_start_date = models.DateField(
        unique=True,
        db_index=True,
        verbose_name="Lundi de la semaine",
    )
    iso_year = models.PositiveSmallIntegerField(verbose_name="Année ISO")
    iso_week = models.PositiveSmallIntegerField(verbose_name="Semaine ISO")
    priority_employee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="priority_weeks",
        verbose_name="Collaborateur prioritaire",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.UPCOMING,
        db_index=True,
        verbose_name="Statut de priorité",
    )
    priority_starts_at = models.DateTimeField(verbose_name="Début de priorité")
    priority_deadline_at = models.DateTimeField(verbose_name="Échéance de priorité")
    max_days_per_week_snapshot = models.PositiveSmallIntegerField(
        default=2,
        verbose_name="Quota hebdo appliqué",
    )
    released_at = models.DateTimeField(null=True, blank=True, verbose_name="Libérée le")
    released_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="released_weekly_rotations",
        verbose_name="Libérée par",
    )
    release_reason = models.CharField(max_length=255, blank=True, verbose_name="Motif de libération")
    is_manual_override = models.BooleanField(default=False, verbose_name="Correction manuelle")
    override_reason = models.TextField(blank=True, verbose_name="Motif de correction")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Rotation hebdomadaire"
        verbose_name_plural = "Rotations hebdomadaires"
        ordering = ["week_start_date"]

    def __str__(self) -> str:
        return f"Semaine {self.iso_week}/{self.iso_year} ({self.week_start_date:%d/%m/%Y}) - {self.priority_employee}"

    @property
    def is_priority_released(self) -> bool:
        return self.status in {
            self.Status.COMPLETED,
            self.Status.RELEASED,
            self.Status.SKIPPED,
            self.Status.EXPIRED,
        }


class DailyCapacityLock(models.Model):
    """Ligne de verrouillage PostgreSQL garantissant la capacité journalière en concurrence."""

    date = models.DateField(unique=True, db_index=True, verbose_name="Date")
    max_capacity = models.PositiveSmallIntegerField(default=3, verbose_name="Capacité maximale")
    confirmed_count = models.PositiveSmallIntegerField(default=0, verbose_name="Réservations confirmées")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Verrou de capacité journalière"
        verbose_name_plural = "Verrous de capacité journalière"
        ordering = ["date"]

    def __str__(self) -> str:
        return f"{self.date:%d/%m/%Y} ({self.confirmed_count}/{self.max_capacity})"


class Reservation(models.Model):
    """Réservation d'une journée de télétravail par un collaborateur."""

    class Status(models.TextChoices):
        CONFIRMED = "CONFIRMED", "Confirmée"
        PENDING = "PENDING", "En attente d'arbitrage"
        CANCELLED = "CANCELLED", "Annulée"

    employee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="reservations",
        verbose_name="Collaborateur",
    )
    date = models.DateField(db_index=True, verbose_name="Date")
    week_start_date = models.DateField(db_index=True, verbose_name="Semaine (lundi)")
    weekly_rotation = models.ForeignKey(
        WeeklyRotation,
        on_delete=models.PROTECT,
        related_name="reservations",
        verbose_name="Rotation hebdomadaire",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.CONFIRMED,
        db_index=True,
        verbose_name="Statut",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_reservations",
        verbose_name="Créée par",
    )
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="cancelled_reservations",
        verbose_name="Annulée par",
    )
    cancelled_at = models.DateTimeField(null=True, blank=True, verbose_name="Annulée le")
    cancellation_reason = models.CharField(max_length=255, blank=True, verbose_name="Motif d'annulation")
    arbitration_cutoff_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Échéance d'arbitrage",
    )
    notes = models.CharField(max_length=255, blank=True, verbose_name="Remarque")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Créée le")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Modifiée le")

    class Meta:
        verbose_name = "Réservation"
        verbose_name_plural = "Réservations"
        ordering = ["-date", "employee__rotation_order", "employee__display_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["employee", "date"],
                condition=Q(status="CONFIRMED"),
                name="uniq_confirmed_reservation_employee_date",
            ),
            models.UniqueConstraint(
                fields=["employee", "date"],
                condition=Q(status="PENDING"),
                name="uniq_pending_reservation_employee_date",
            ),
        ]
        indexes = [
            models.Index(fields=["week_start_date", "status"]),
            models.Index(fields=["date", "status"]),
            models.Index(fields=["employee", "week_start_date", "status"]),
        ]

    def __str__(self) -> str:
        return f"{self.employee} - {self.date:%d/%m/%Y} ({self.get_status_display()})"


class Absence(models.Model):
    """Absence déclarée par l'administrateur pour un collaborateur."""

    employee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="absences",
        verbose_name="Collaborateur",
    )
    start_date = models.DateField(db_index=True, verbose_name="Date de début")
    end_date = models.DateField(db_index=True, verbose_name="Date de fin")
    week_start_date = models.DateField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name="Semaine concernée (lundi)",
    )
    reason = models.CharField(max_length=255, blank=True, verbose_name="Motif")
    is_active = models.BooleanField(default=True, db_index=True, verbose_name="Active")
    declared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="declared_absences",
        verbose_name="Déclarée par",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Déclarée le")

    class Meta:
        verbose_name = "Absence"
        verbose_name_plural = "Absences"
        ordering = ["-start_date", "-id"]

    def __str__(self) -> str:
        return f"{self.employee} ({self.start_date:%d/%m/%Y} - {self.end_date:%d/%m/%Y})"


class PublicHoliday(models.Model):
    """Jour férié ou journée bloquée non réservable."""

    date = models.DateField(unique=True, db_index=True, verbose_name="Date")
    name = models.CharField(max_length=120, verbose_name="Nom du jour férié")
    is_blocking = models.BooleanField(default=True, verbose_name="Bloque les réservations")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_holidays",
        verbose_name="Ajouté par",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Jour férié"
        verbose_name_plural = "Jours fériés"
        ordering = ["date"]

    def __str__(self) -> str:
        return f"{self.name} ({self.date:%d/%m/%Y})"
