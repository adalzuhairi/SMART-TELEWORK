from django.urls import path
from . import views

app_name = "accounts"

urlpatterns = [
    path("connexion/", views.SmartLoginView.as_view(), name="login"),
    path("deconnexion/", views.SmartLogoutView.as_view(), name="logout"),
    path("profil/", views.profile_view, name="profile"),
    path("mot-de-passe/", views.password_change_view, name="password_change"),
    path("reinitialisation/", views.SmartPasswordResetView.as_view(), name="password_reset"),
    path("reinitialisation/envoye/", views.SmartPasswordResetDoneView.as_view(), name="password_reset_done"),
    path(
        "reinitialisation/<uidb64>/<token>/",
        views.SmartPasswordResetConfirmView.as_view(),
        name="password_reset_confirm",
    ),
    path(
        "reinitialisation/termine/",
        views.SmartPasswordResetCompleteView.as_view(),
        name="password_reset_complete",
    ),
]
