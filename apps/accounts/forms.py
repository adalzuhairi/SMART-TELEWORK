from django import forms
from django.contrib.auth.forms import (
    AuthenticationForm,
    PasswordChangeForm,
    PasswordResetForm,
    SetPasswordForm,
)
from django.contrib.auth.password_validation import validate_password

from .models import Employee


class BootstrapFormMixin:
    """Applique les classes Bootstrap 5 aux champs du formulaire."""

    def _apply_bootstrap_classes(self):
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault("class", "form-check-input")
            elif isinstance(widget, forms.Select):
                widget.attrs.setdefault("class", "form-select")
            elif isinstance(widget, forms.ColorInput):
                widget.attrs.setdefault("class", "form-control form-control-color")
            else:
                widget.attrs.setdefault("class", "form-control")


class FrenchAuthenticationForm(BootstrapFormMixin, AuthenticationForm):
    username = forms.CharField(
        label="Nom d'utilisateur",
        widget=forms.TextInput(attrs={"autofocus": True, "placeholder": "Ex. adem"}),
    )
    password = forms.CharField(
        label="Mot de passe",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password", "placeholder": "••••••••"}),
    )

    error_messages = {
        "invalid_login": "Identifiant ou mot de passe incorrect.",
        "inactive": "Ce compte est désactivé. Contactez un administrateur.",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap_classes()


class FrenchPasswordChangeForm(BootstrapFormMixin, PasswordChangeForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["old_password"].label = "Mot de passe actuel"
        self.fields["new_password1"].label = "Nouveau mot de passe"
        self.fields["new_password2"].label = "Confirmer le nouveau mot de passe"
        self._apply_bootstrap_classes()


class FrenchPasswordResetForm(BootstrapFormMixin, PasswordResetForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["email"].label = "Adresse e-mail"
        self._apply_bootstrap_classes()


class FrenchSetPasswordForm(BootstrapFormMixin, SetPasswordForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["new_password1"].label = "Nouveau mot de passe"
        self.fields["new_password2"].label = "Confirmer le mot de passe"
        self._apply_bootstrap_classes()


class FirstLoginPersonalInfoForm(BootstrapFormMixin, forms.ModelForm):
    """Informations personnelles complétées lors de la première connexion sécurisée."""

    class Meta:
        model = Employee
        fields = ["display_name", "first_name", "last_name", "email"]
        labels = {
            "display_name": "Nom affiché",
            "first_name": "Prénom",
            "last_name": "Nom",
            "email": "Adresse e-mail",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if getattr(self.instance, "is_admin_role", False):
            self.fields["email"].required = True
        self._apply_bootstrap_classes()


class EmployeeProfileForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Employee
        fields = [
            "display_name",
            "first_name",
            "last_name",
            "email",
            "job_title",
            "email_notifications",
        ]
        labels = {
            "display_name": "Nom affiché",
            "first_name": "Prénom",
            "last_name": "Nom",
            "email": "Adresse e-mail (optionnelle)",
            "job_title": "Fonction",
            "email_notifications": "Recevoir les notifications par e-mail",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap_classes()


class EmployeeAdminCreateForm(BootstrapFormMixin, forms.ModelForm):
    """Création d'un collaborateur par l'administrateur sans mot de passe prédéfini obligatoire."""

    initial_password = forms.CharField(
        label="Mot de passe temporaire (optionnel)",
        required=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text=(
            "Laissez vide pour générer un lien unique sécurisé permettant au "
            "collaborateur de choisir lui-même son mot de passe."
        ),
    )

    class Meta:
        model = Employee
        fields = [
            "username",
            "display_name",
            "first_name",
            "last_name",
            "email",
            "job_title",
            "role",
            "color_hex",
            "rotation_order",
            "is_in_rotation",
            "is_active",
        ]
        labels = {
            "username": "Identifiant de connexion",
            "display_name": "Nom affiché",
            "first_name": "Prénom",
            "last_name": "Nom",
            "email": "Adresse e-mail (optionnelle)",
            "job_title": "Fonction",
            "role": "Rôle",
            "color_hex": "Couleur sur le planning",
            "rotation_order": "Position dans la rotation",
            "is_in_rotation": "Inclus dans la rotation hebdomadaire",
            "is_active": "Compte actif",
        }
        widgets = {
            "color_hex": forms.TextInput(attrs={"type": "color"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap_classes()

    def clean_initial_password(self):
        pwd = self.cleaned_data.get("initial_password", "").strip()
        if pwd:
            validate_password(pwd)
        return pwd

    def clean(self):
        cleaned = super().clean()
        role = cleaned.get("role")
        email = (cleaned.get("email") or "").strip()
        if role == Employee.Role.ADMIN and not email:
            self.add_error(
                "email",
                "Une adresse e-mail personnelle est requise pour un compte administrateur.",
            )
        return cleaned


class EmployeeAdminUpdateForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Employee
        fields = [
            "display_name",
            "first_name",
            "last_name",
            "email",
            "job_title",
            "role",
            "color_hex",
            "rotation_order",
            "is_in_rotation",
            "is_active",
        ]
        labels = {
            "display_name": "Nom affiché",
            "first_name": "Prénom",
            "last_name": "Nom",
            "email": "Adresse e-mail (optionnelle)",
            "job_title": "Fonction",
            "role": "Rôle",
            "color_hex": "Couleur sur le planning",
            "rotation_order": "Position dans la rotation",
            "is_in_rotation": "Inclus dans la rotation hebdomadaire",
            "is_active": "Compte actif",
        }
        widgets = {
            "color_hex": forms.TextInput(attrs={"type": "color"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap_classes()
