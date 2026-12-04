"""Root URL configuration for Smart Telework."""
from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("django-admin/", admin.site.urls),
    path("compte/", include("apps.accounts.urls")),
    path("audit/", include("apps.audit.urls")),
    path("", include("apps.telework.urls")),
]
