from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import (
    LoginView,
    LogoutView,
    PasswordResetCompleteView,
    PasswordResetConfirmView,
    PasswordResetDoneView,
    PasswordResetView,
)
from django.shortcuts import redirect, render
from django.urls import reverse_lazy

from apps.audit.models import AuditLog
from apps.audit.services import record_audit

from .forms import (
    EmployeeProfileForm,
    FirstLoginPersonalInfoForm,
    FrenchAuthenticationForm,
    FrenchPasswordChangeForm,
    FrenchPasswordResetForm,
    FrenchSetPasswordForm,
)
from .services import clear_login_failures, is_login_rate_limited, record_failed_login


class SmartLoginView(LoginView):
    template_name = "registration/login.html"
    authentication_form = FrenchAuthenticationForm
    redirect_authenticated_user = True

    def post(self, request, *args, **kwargs):
        username = (request.POST.get("username") or "").strip()
        if is_login_rate_limited(request, username):
            form = self.get_form()
            form.add_error(
                None,
                "Trop de tentatives de connexion échouées. Veuillez patienter 15 minutes avant de réessayer.",
            )
            return self.render_to_response(self.get_context_data(form=form), status=429)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        user = form.get_user()
        clear_login_failures(self.request, user.username)
        return super().form_valid(form)

    def form_invalid(self, form):
        username = (self.request.POST.get("username") or "").strip()
        record_failed_login(self.request, username)
        return super().form_invalid(form)


class SmartLogoutView(LogoutView):
    next_page = reverse_lazy("accounts:login")


class SmartPasswordResetView(PasswordResetView):
    template_name = "registration/password_reset_form.html"
    form_class = FrenchPasswordResetForm
    email_template_name = "registration/password_reset_email.txt"
    subject_template_name = "registration/password_reset_subject.txt"
    success_url = reverse_lazy("accounts:password_reset_done")


class SmartPasswordResetDoneView(PasswordResetDoneView):
    template_name = "registration/password_reset_done.html"


class SmartPasswordResetConfirmView(PasswordResetConfirmView):
    template_name = "registration/password_reset_confirm.html"
    form_class = FrenchSetPasswordForm
    success_url = reverse_lazy("accounts:password_reset_complete")

    def form_valid(self, form):
        response = super().form_valid(form)
        user = form.user
        if user.must_change_password:
            user.must_change_password = False
            user.save(update_fields=["must_change_password"])
        return response


class SmartPasswordResetCompleteView(PasswordResetCompleteView):
    template_name = "registration/password_reset_complete.html"


@login_required
def profile_view(request):
    if request.method == "POST":
        form = EmployeeProfileForm(request.POST, instance=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, "Votre profil a bien été mis à jour.")
            return redirect("accounts:profile")
    else:
        form = EmployeeProfileForm(instance=request.user)
    return render(request, "accounts/profile.html", {"form": form, "active_nav": "profile"})


@login_required
def password_change_view(request):
    is_first_login = bool(request.user.must_change_password)
    if request.method == "POST":
        form = FrenchPasswordChangeForm(request.user, request.POST)
        info_form = (
            FirstLoginPersonalInfoForm(request.POST, instance=request.user)
            if is_first_login
            else None
        )
        forms_valid = form.is_valid() and (info_form is None or info_form.is_valid())
        if forms_valid:
            user = form.save()
            if info_form is not None:
                user = info_form.save()
            if user.must_change_password:
                user.must_change_password = False
                user.save(update_fields=["must_change_password"])
            update_session_auth_hash(request, user)
            record_audit(
                actor=user,
                action=AuditLog.Action.EMPLOYEE_UPDATED,
                target_type="Employee",
                target_id=str(user.pk),
                target_employee=user,
                details=(
                    "Première connexion validée : mot de passe personnel et informations mis à jour."
                    if is_first_login
                    else "Mot de passe modifié par l'utilisateur."
                ),
            )
            messages.success(request, "Votre mot de passe personnel a été enregistré.")
            if is_first_login and user.is_admin_role:
                return redirect("telework:admin_dashboard")
            return redirect("telework:dashboard")
    else:
        form = FrenchPasswordChangeForm(request.user)
        info_form = (
            FirstLoginPersonalInfoForm(instance=request.user)
            if is_first_login
            else None
        )

    return render(
        request,
        "accounts/password_change.html",
        {
            "form": form,
            "info_form": info_form,
            "is_first_login": is_first_login,
        },
    )
