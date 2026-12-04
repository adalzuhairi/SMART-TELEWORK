from django.contrib import messages
from django.shortcuts import redirect
from django.urls import reverse


class ForcePasswordChangeMiddleware:
    """Force l'utilisateur à définir son propre mot de passe lors de sa première connexion si requis."""

    EXEMPT_URL_NAMES = {
        "accounts:password_change",
        "accounts:logout",
        "accounts:login",
        "telework:health",
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user and user.is_authenticated and getattr(user, "must_change_password", False):
            resolver_match = getattr(request, "resolver_match", None)
            path = request.path
            if not path.startswith("/static/") and not path.startswith("/django-admin/"):
                change_url = reverse("accounts:password_change")
                logout_url = reverse("accounts:logout")
                if path not in {change_url, logout_url} and not path.startswith("/compte/reinitialisation/"):
                    messages.warning(
                        request,
                        "Pour votre sécurité, veuillez définir votre mot de passe personnel avant de continuer.",
                    )
                    return redirect(change_url)
        return self.get_response(request)
