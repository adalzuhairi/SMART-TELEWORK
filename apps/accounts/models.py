from django.contrib.auth.models import AbstractUser
from django.core.validators import RegexValidator
from django.db import models


hex_color_validator = RegexValidator(
    regex=r"^#[0-9A-Fa-f]{6}$",
    message="Veuillez saisir un code couleur hexadécimal valide (ex. #2563EB).",
)


class Employee(AbstractUser):
    """Utilisateur / collaborateur de l'application Smart Telework."""

    class Role(models.TextChoices):
        ADMIN = "ADMIN", "Administrateur"
        EMPLOYEE = "EMPLOYEE", "Collaborateur"

    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        default=Role.EMPLOYEE,
        verbose_name="Rôle",
    )
    display_name = models.CharField(
        max_length=80,
        blank=True,
        verbose_name="Nom affiché",
    )
    color_hex = models.CharField(
        max_length=7,
        default="#2563EB",
        validators=[hex_color_validator],
        verbose_name="Couleur planning",
    )
    rotation_order = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        verbose_name="Position dans la rotation",
    )
    is_in_rotation = models.BooleanField(
        default=True,
        verbose_name="Inclus dans la rotation",
    )
    must_change_password = models.BooleanField(
        default=False,
        verbose_name="Changement de mot de passe requis",
    )
    email_notifications = models.BooleanField(
        default=False,
        verbose_name="Recevoir les notifications par e-mail",
    )
    job_title = models.CharField(
        max_length=100,
        blank=True,
        verbose_name="Fonction",
    )

    class Meta:
        verbose_name = "Collaborateur"
        verbose_name_plural = "Collaborateurs"
        ordering = ["rotation_order", "display_name", "username"]

    def __str__(self) -> str:
        return self.get_display_name()

    def get_display_name(self) -> str:
        if self.display_name:
            return self.display_name
        full = f"{self.first_name} {self.last_name}".strip()
        return full or self.username

    @property
    def initials(self) -> str:
        name = self.get_display_name().strip()
        parts = [p for p in name.split() if p]
        if len(parts) >= 2:
            return (parts[0][0] + parts[1][0]).upper()
        return name[:2].upper() if name else "?"

    @property
    def is_admin_role(self) -> bool:
        return self.role == self.Role.ADMIN or self.is_superuser
