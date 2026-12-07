from django.contrib import admin

from .models import SatResult, SatResultChange, SatResultPost, SatResultTopic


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


@admin.register(SatResultTopic)
class SatResultTopicAdmin(admin.ModelAdmin):
    """V138: the topics of the results group (one per city)."""
    list_display = ("topic_id", "chat_id", "name", "city", "kind", "updated_at")
    search_fields = ("name", "city")


@admin.register(SatResultChange)
class SatResultChangeAdmin(admin.ModelAdmin):
    """V138: who changed which SAT result."""
    list_display = ("created_at", "student_name", "test_date", "action", "user")
    list_filter = ("action",)
    search_fields = ("student_name",)
    raw_id_fields = ("result", "user")
    readonly_fields = ("result", "student_name", "test_date", "user", "action", "before", "after", "created_at")
