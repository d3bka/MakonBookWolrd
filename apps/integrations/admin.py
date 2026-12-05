from django.contrib import admin

from .models import (
    HollihopAttendance,
    HollihopCredentialDelivery,
    HollihopGroupHistory,
    HollihopStudyPeriod,
    HollihopSyncConflict,
    HollihopSyncLog,
    HollihopSyncState,
    HollihopTeacherPeriod,
)


@admin.register(HollihopSyncState)
class HollihopSyncStateAdmin(admin.ModelAdmin):
    list_display = ("provider", "initial_sync_completed", "last_status", "last_attempt", "last_successful_sync", "last_incremental_sync", "updated_at")
    readonly_fields = ("updated_at",)


@admin.register(HollihopSyncLog)
class HollihopSyncLogAdmin(admin.ModelAdmin):
    list_display = ("event_type", "entity_type", "external_id", "user", "classroom", "created_at")
    list_filter = ("event_type", "entity_type")
    search_fields = ("external_id", "user__username", "user__email", "classroom__name")
    readonly_fields = ("created_at",)


@admin.register(HollihopSyncConflict)
class HollihopSyncConflictAdmin(admin.ModelAdmin):
    list_display = ("external_type", "external_id", "display_name", "status", "updated_at")
    list_filter = ("external_type", "status")
    search_fields = ("external_id", "display_name", "normalized_email", "normalized_phone")


@admin.register(HollihopAttendance)
class HollihopAttendanceAdmin(admin.ModelAdmin):
    list_display = ("student", "classroom", "date", "status", "accepted", "updated_at")
    list_filter = ("status", "accepted", "date")
    search_fields = ("student__username", "student__email", "classroom__name", "external_key")


@admin.register(HollihopCredentialDelivery)
class HollihopCredentialDeliveryAdmin(admin.ModelAdmin):
    list_display = ("user", "overall_status", "email_status", "sms_status", "created_at", "completed_at")
    list_filter = ("overall_status", "email_status", "sms_status")
    search_fields = ("user__username", "user__email")


# V128: Hollihop history for SAT results. Only the subject correction is editable.
class HollihopTeacherPeriodInline(admin.TabularInline):
    model = HollihopTeacherPeriod
    extra = 0
    can_delete = False
    fields = ("hollihop_teacher_id", "teacher_name", "teacher", "begin", "end")
    readonly_fields = fields


@admin.register(HollihopGroupHistory)
class HollihopGroupHistoryAdmin(admin.ModelAdmin):
    list_display = ("name", "discipline", "subject", "subject_override", "is_sat", "status", "classroom", "synced_at")
    list_filter = ("subject", "subject_override", "is_sat", "status")
    list_editable = ("subject_override",)
    search_fields = ("name", "discipline", "edunit_id")
    readonly_fields = ("edunit_id", "name", "discipline", "status", "subject", "is_sat", "classroom", "synced_at")
    inlines = [HollihopTeacherPeriodInline]


@admin.register(HollihopStudyPeriod)
class HollihopStudyPeriodAdmin(admin.ModelAdmin):
    list_display = ("student_name", "student_client_id", "user", "group", "status", "begin", "end")
    list_filter = ("status", "group__subject")
    search_fields = ("student_name", "student_client_id", "user__username", "user__first_name", "user__last_name", "group__name")
    raw_id_fields = ("user", "group")
    readonly_fields = ("group", "student_client_id", "student_name", "user", "status", "begin", "end", "synced_at")
