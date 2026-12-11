from django.conf import settings
from django.db import models


class AuditLog(models.Model):
    """Journal d'audit immuable (ajout uniquement) pour toutes les actions métier et d'administration."""

    class Action(models.TextChoices):
        RESERVATION_CREATED = "RESERVATION_CREATED", "Réservation confirmée"
        RESERVATION_PENDING = "RESERVATION_PENDING", "Demande en attente d'arbitrage"
        ARBITRATION_PROMOTED = "ARBITRATION_PROMOTED", "Demande confirmée par arbitrage"
        ARBITRATION_REJECTED = "ARBITRATION_REJECTED", "Demande non retenue à l'arbitrage"
        RESERVATION_UPDATED = "RESERVATION_UPDATED", "Réservation modifiée"
        RESERVATION_CANCELLED = "RESERVATION_CANCELLED", "Réservation annulée"
        RESERVATION_REJECTED = "RESERVATION_REJECTED", "Réservation refusée"
        PRIORITY_ACTIVATED = "PRIORITY_ACTIVATED", "Priorité activée"
        PRIORITY_RELEASED = "PRIORITY_RELEASED", "Priorité libérée"
        PRIORITY_COMPLETED = "PRIORITY_COMPLETED", "Priorité terminée"
        PRIORITY_EXPIRED = "PRIORITY_EXPIRED", "Priorité expirée"
        PRIORITY_SKIPPED = "PRIORITY_SKIPPED", "Tour de rotation sauté"
        ROTATION_UPDATED = "ROTATION_UPDATED", "Configuration de rotation modifiée"
        ROTATION_OVERRIDDEN = "ROTATION_OVERRIDDEN", "Rotation hebdomadaire corrigée"
        ABSENCE_DECLARED = "ABSENCE_DECLARED", "Congé / absence déclaré(e)"
        ABSENCE_UPDATED = "ABSENCE_UPDATED", "Congé / absence modifié(e)"
        ABSENCE_CANCELLED = "ABSENCE_CANCELLED", "Congé / absence annulé(e)"
        ADMIN_EXCEPTION = "ADMIN_EXCEPTION", "Exception administrative"
        HOLIDAY_CREATED = "HOLIDAY_CREATED", "Jour férié ajouté"
        HOLIDAY_DELETED = "HOLIDAY_DELETED", "Jour férié supprimé"
        CONFIG_UPDATED = "CONFIG_UPDATED", "Paramètres modifiés"
        EMPLOYEE_CREATED = "EMPLOYEE_CREATED", "Collaborateur créé"
        EMPLOYEE_UPDATED = "EMPLOYEE_UPDATED", "Collaborateur modifié"
        EMPLOYEE_DEACTIVATED = "EMPLOYEE_DEACTIVATED", "Collaborateur désactivé"
        EXPORT_GENERATED = "EXPORT_GENERATED", "Export généré"

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="audit_actions",
        verbose_name="Acteur",
    )
    actor_username = models.CharField(
        max_length=150,
        blank=True,
        verbose_name="Identifiant acteur",
    )
    action = models.CharField(
        max_length=64,
        choices=Action.choices,
        db_index=True,
        verbose_name="Action",
    )
    target_type = models.CharField(max_length=64, verbose_name="Type d'objet")
    target_id = models.CharField(max_length=64, blank=True, verbose_name="ID objet")
    target_employee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="audit_target_entries",
        verbose_name="Collaborateur concerné",
    )
    target_date = models.DateField(null=True, blank=True, db_index=True, verbose_name="Date concernée")
    week_start_date = models.DateField(null=True, blank=True, db_index=True, verbose_name="Semaine (lundi)")
    previous_status = models.CharField(max_length=64, blank=True, verbose_name="Ancien statut")
    new_status = models.CharField(max_length=64, blank=True, verbose_name="Nouveau statut")
    previous_data = models.JSONField(default=dict, blank=True, verbose_name="Anciennes valeurs")
    new_data = models.JSONField(default=dict, blank=True, verbose_name="Nouvelles valeurs")
    details = models.TextField(blank=True, verbose_name="Détails")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True, verbose_name="Horodatage")

    class Meta:
        verbose_name = "Entrée d'audit"
        verbose_name_plural = "Journal d'audit"
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"[{self.created_at:%d/%m/%Y %H:%M}] {self.get_action_display()} ({self.actor_username or 'Système'})"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PermissionError("Les entrées du journal d'audit sont immuables et ne peuvent pas être modifiées.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError("Les entrées du journal d'audit sont immuables et ne peuvent pas être supprimées.")


class Notification(models.Model):
    """Notification applicative destinée à un collaborateur."""

    class Category(models.TextChoices):
        PRIORITY_ACTIVE = "PRIORITY_ACTIVE", "Priorité active"
        PRIORITY_RELEASED = "PRIORITY_RELEASED", "Priorité libérée"
        RESERVATION_CONFIRMED = "RESERVATION_CONFIRMED", "Réservation confirmée"
        RESERVATION_PENDING = "RESERVATION_PENDING", "Demande en attente d'arbitrage"
        RESERVATION_CANCELLED = "RESERVATION_CANCELLED", "Réservation annulée"
        ABSENCE_DECLARED = "ABSENCE_DECLARED", "Absence déclarée"
        RESERVATION_REJECTED = "RESERVATION_REJECTED", "Réservation refusée"

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
        verbose_name="Destinataire",
    )
    category = models.CharField(
        max_length=40,
        choices=Category.choices,
        verbose_name="Catégorie",
    )
    title = models.CharField(max_length=150, verbose_name="Titre")
    message = models.TextField(verbose_name="Message")
    link_url = models.CharField(max_length=255, blank=True, verbose_name="Lien")
    is_read = models.BooleanField(default=False, db_index=True, verbose_name="Lue")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True, verbose_name="Créée le")

    class Meta:
        verbose_name = "Notification"
        verbose_name_plural = "Notifications"
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"{self.recipient} - {self.title}"
