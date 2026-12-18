from django import forms

from apps.accounts.forms import BootstrapFormMixin
from apps.accounts.models import Employee
from apps.telework.models import PublicHoliday, RotationConfiguration, WeeklyRotation


class RotationConfigurationForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = RotationConfiguration
        fields = [
            "rotation_start_date",
            "max_days_per_week",
            "max_employees_per_day",
            "priority_deadline_weekday",
            "priority_deadline_time",
            "arbitration_days_before",
            "arbitration_cutoff_time",
            "booking_open_days_before",
            "holiday_quota_policy",
        ]
        labels = {
            "rotation_start_date": "Date de début de rotation (lundi)",
            "max_days_per_week": "Jours maximum / collaborateur / semaine",
            "max_employees_per_day": "Capacité maximale / jour",
            "priority_deadline_weekday": "Jour limite de priorité",
            "priority_deadline_time": "Heure limite de priorité (Europe/Brussels)",
            "arbitration_days_before": "Clôture arbitrage (J-N jours avant)",
            "arbitration_cutoff_time": "Heure limite d'arbitrage (Europe/Brussels)",
            "booking_open_days_before": "Ouverture des réservations (jours avant la semaine)",
            "holiday_quota_policy": "Quota si semaine avec jour(s) férié(s)",
        }
        widgets = {
            "rotation_start_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "priority_deadline_time": forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
            "arbitration_cutoff_time": forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap_classes()


class PublicHolidayForm(BootstrapFormMixin, forms.ModelForm):
    existing_reservation_action = forms.ChoiceField(
        label="Décision sur les réservations existantes",
        required=False,
        choices=[
            ("", "-- Demander confirmation si conflit --"),
            ("CANCEL", "Annuler les réservations et demandes en attente sur cette date"),
            ("KEEP", "Conserver exceptionnellement les réservations existantes (motif requis)"),
        ],
    )
    reason = forms.CharField(
        label="Motif exceptionnel (si conservation)",
        max_length=255,
        required=False,
    )

    class Meta:
        model = PublicHoliday
        fields = ["date", "name", "is_blocking"]
        labels = {
            "date": "Date",
            "name": "Intitulé du jour férié / indisponible",
            "is_blocking": "Bloquer les réservations ce jour",
        }
        widgets = {
            "date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap_classes()


class AbsenceDeclareForm(BootstrapFormMixin, forms.Form):
    employee = forms.ModelChoiceField(
        queryset=Employee.objects.filter(is_active=True).order_by("rotation_order", "display_name"),
        label="Collaborateur",
    )
    start_date = forms.DateField(
        label="Date de début",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    end_date = forms.DateField(
        label="Date de fin",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    reason = forms.CharField(
        label="Motif (optionnel)",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Congé, maladie, formation..."}),
    )
    existing_reservation_action = forms.ChoiceField(
        label="Décision sur les réservations existantes",
        required=False,
        choices=[
            ("", "-- Demander confirmation si conflit --"),
            ("CANCEL", "Annuler les réservations confirmées sur cette période"),
            ("KEEP", "Conserver les réservations confirmées existantes (motif requis)"),
        ],
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap_classes()


class RotationOverrideForm(BootstrapFormMixin, forms.Form):
    week_start_date = forms.DateField(
        label="Semaine concernée (date dans la semaine)",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    priority_employee = forms.ModelChoiceField(
        queryset=Employee.objects.filter(is_active=True, is_in_rotation=True).order_by("rotation_order", "display_name"),
        label="Collaborateur prioritaire",
    )
    status = forms.ChoiceField(
        label="Statut de la priorité",
        choices=WeeklyRotation.Status.choices,
    )
    reason = forms.CharField(
        label="Motif de la correction exceptionnelle",
        max_length=255,
        required=True,
        widget=forms.TextInput(attrs={"placeholder": "Ex. Échange exceptionnel validé par la direction"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap_classes()


class SelfLeaveForm(BootstrapFormMixin, forms.Form):
    """Formulaire autonome de déclaration / modification de congé par un collaborateur."""

    start_date = forms.DateField(
        label="Date de début",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    end_date = forms.DateField(
        label="Date de fin",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    reason = forms.CharField(
        label="Motif personnel (facultatif, confidentiel)",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Congé, rendez-vous personnel..."}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap_classes()
