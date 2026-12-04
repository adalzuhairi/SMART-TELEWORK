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

from .forms import (
    EmployeeProfileForm,
    FrenchAuthenticationForm,
    FrenchPasswordChangeForm,
    FrenchPasswordResetForm,
    FrenchSetPasswordForm,
)


class SmartLoginView(LoginView):
    template_name = "registration/login.html"
    authentication_form = FrenchAuthenticationForm
    redirect_authenticated_user = True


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
    return render(request, "accounts/profile.html", {"form": form})


@login_required
def password_change_view(request):
    if request.method == "POST":
        form = FrenchPasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            if user.must_change_password:
                user.must_change_password = False
                user.save(update_fields=["must_change_password"])
            update_session_auth_hash(request, user)
            messages.success(request, "Votre mot de passe a été modifié avec succès.")
            return redirect("telework:dashboard")
    else:
        form = FrenchPasswordChangeForm(request.user)
    return render(request, "accounts/password_change.html", {"form": form})
