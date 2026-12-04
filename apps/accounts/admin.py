from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from .models import Employee


@admin.register(Employee)
class EmployeeAdmin(UserAdmin):
    list_display = (
        "username",
        "display_name",
        "role",
        "rotation_order",
        "is_in_rotation",
        "is_active",
    )
    list_filter = ("role", "is_in_rotation", "is_active")
    fieldsets = UserAdmin.fieldsets + (
        (
            "Smart Telework",
            {
                "fields": (
                    "role",
                    "display_name",
                    "job_title",
                    "color_hex",
                    "rotation_order",
                    "is_in_rotation",
                    "must_change_password",
                    "email_notifications",
                )
            },
        ),
    )
