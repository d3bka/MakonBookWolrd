from django.contrib import admin

from .models import SatResult, SatResultPost


@admin.register(SatResult)
class SatResultAdmin(admin.ModelAdmin):
    list_display = ("student_name", "test_date", "reading_writing", "math", "total", "math_teacher_name",
                    "english_teacher_name", "status", "manually_edited")
    list_filter = ("status", "test_date", "manually_edited")
    search_fields = ("student_name", "math_teacher_name", "english_teacher_name", "student__username")
    raw_id_fields = ("student", "math_teacher", "english_teacher")
    readonly_fields = ("identity_key", "created_at", "updated_at")


@admin.register(SatResultPost)
class SatResultPostAdmin(admin.ModelAdmin):
    list_display = ("message_id", "chat_id", "source", "status", "posted_at", "result", "attempts", "error")
    list_filter = ("status", "source")
    search_fields = ("caption", "error")
    raw_id_fields = ("result",)
    readonly_fields = ("chat_id", "message_id", "file_unique_id", "extraction", "created_at", "updated_at", "processed_at")
