from django.urls import path
from . import api, views

app_name = "telework"

urlpatterns = [
    path("health/", api.health_check, name="health"),
    path("", views.dashboard_view, name="dashboard"),
    path("planning/", views.planning_view, name="planning"),
    path("reservations/", views.reservations_view, name="reservations"),
    path("reservations/creer/", views.create_reservation_action, name="reservation_create"),
    path("reservations/<int:pk>/modifier/", views.modify_reservation_action, name="reservation_modify"),
    path("reservations/<int:pk>/annuler/", views.cancel_reservation_action, name="reservation_cancel"),
    path("mes-conges/", views.my_leaves_view, name="my_leaves"),
    path("mes-conges/<int:pk>/modifier/", views.my_leave_edit_view, name="my_leave_edit"),
    path("mes-conges/<int:pk>/annuler/", views.my_leave_cancel_action, name="my_leave_cancel"),
    path("rotation/", views.rotation_view, name="rotation"),
    path("rotation/<str:week_start>/liberer/", views.release_priority_action, name="release_priority"),
    path("aide/", views.help_view, name="help"),

    # Administration
    path("administration/", views.admin_dashboard_view, name="admin_dashboard"),
    path("administration/collaborateurs/creer/", views.admin_employee_create, name="admin_employee_create"),
    path("administration/collaborateurs/<int:pk>/modifier/", views.admin_employee_edit, name="admin_employee_edit"),
    path("administration/collaborateurs/<int:pk>/invitation/", views.admin_employee_invite_link, name="admin_employee_invite"),
    path("administration/collaborateurs/<int:pk>/statut/", views.admin_employee_toggle_active, name="admin_employee_toggle"),
    path("administration/rotation/retirer/<int:pk>/", views.admin_remove_from_rotation, name="admin_remove_from_rotation"),
    path("administration/configuration/", views.admin_update_config, name="admin_update_config"),
    path("administration/rotation/corriger/", views.admin_override_rotation, name="admin_override_rotation"),
    path("administration/absences/declarer/", views.admin_declare_absence, name="admin_declare_absence"),
    path("administration/absences/<int:pk>/annuler/", views.admin_cancel_absence, name="admin_cancel_absence"),
    path("administration/jours-feries/ajouter/", views.admin_add_holiday, name="admin_add_holiday"),
    path("administration/jours-feries/<int:pk>/supprimer/", views.admin_delete_holiday, name="admin_delete_holiday"),
    path("administration/arbitrage/<str:target_date>/forcer/", views.admin_settle_pending, name="admin_settle_pending"),

    # Exports
    path("exports/planning-hebdo.pdf", views.export_weekly_pdf_view, name="export_weekly_pdf"),
    path("exports/planning-mensuel.pdf", views.export_monthly_pdf_view, name="export_monthly_pdf"),
    path("exports/reservations.xlsx", views.export_excel_view, name="export_excel"),

    # API REST / FullCalendar / Cron
    path("cron/settle-pending/", api.cron_settle_pending_api, name="cron_settle_pending"),
    path("api/calendar-events/", api.calendar_events_api, name="api_calendar_events"),
    path("api/reservations/", api.create_reservation_api, name="api_reservation_create"),
    path("api/reservations/<int:pk>/cancel/", api.cancel_reservation_api, name="api_reservation_cancel"),
    path("api/weeks/<str:week_start>/release-priority/", api.release_priority_api, name="api_release_priority"),
    path("api/weeks/<str:week_start>/overview/", api.week_overview_api, name="api_week_overview"),
]
