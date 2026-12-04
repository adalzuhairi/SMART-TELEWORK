from django.urls import path
from . import views

app_name = "audit"

urlpatterns = [
    path("historique/", views.history_view, name="history"),
    path("notifications/", views.notifications_view, name="notifications"),
    path("notifications/<int:pk>/lue/", views.mark_notification_read, name="notification_read"),
    path("notifications/tout-lire/", views.mark_all_notifications_read, name="notifications_read_all"),
]
