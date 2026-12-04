from django.contrib import admin

from .models import (
    Absence,
    DailyCapacityLock,
    PublicHoliday,
    Reservation,
    RotationConfiguration,
    RotationOrderEntry,
    WeeklyRotation,
)


class RotationOrderEntryInline(admin.TabularInline):
    model = RotationOrderEntry
    extra = 1


@admin.register(RotationConfiguration)
class RotationConfigurationAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "rotation_start_date",
        "max_days_per_week",
        "max_employees_per_day",
        "priority_deadline_weekday",
        "priority_deadline_time",
        "is_active",
    )
    inlines = [RotationOrderEntryInline]


@admin.register(WeeklyRotation)
class WeeklyRotationAdmin(admin.ModelAdmin):
    list_display = (
        "week_start_date",
        "iso_week",
        "iso_year",
        "priority_employee",
        "status",
        "priority_deadline_at",
        "is_manual_override",
    )
    list_filter = ("status", "iso_year", "is_manual_override")


@admin.register(DailyCapacityLock)
class DailyCapacityLockAdmin(admin.ModelAdmin):
    list_display = ("date", "confirmed_count", "max_capacity")


@admin.register(Reservation)
class ReservationAdmin(admin.ModelAdmin):
    list_display = ("date", "employee", "status", "week_start_date", "created_by", "created_at")
    list_filter = ("status", "week_start_date")


@admin.register(Absence)
class AbsenceAdmin(admin.ModelAdmin):
    list_display = ("employee", "start_date", "end_date", "is_active", "declared_by")
    list_filter = ("is_active",)


@admin.register(PublicHoliday)
class PublicHolidayAdmin(admin.ModelAdmin):
    list_display = ("date", "name", "is_blocking")
