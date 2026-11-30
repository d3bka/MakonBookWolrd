from django.contrib import admin
from django.contrib.sessions.models import Session
from django.utils.html import format_html
from django.contrib.auth.models import User
import json
from .models import *

class SessionAdmin(admin.ModelAdmin):
    list_display = ['session_key', 'user', 'expire_date']
    readonly_fields = ['session_data_pretty']
    ordering = ['-expire_date']
    search_fields = ['user']  # Placeholder for username search (custom logic)

    def session_data_pretty(self, obj):
        try:
            session_data = obj.get_decoded()
            return format_html("<pre>{}</pre>", json.dumps(session_data, indent=4))
        except Exception as e:
            return str(e)

    def user(self, obj):
        session_data = obj.get_decoded()
        user_id = session_data.get('_auth_user_id')
        if user_id:
            try:
                user = User.objects.get(id=user_id)
                return user.username
            except User.DoesNotExist:
                return "Unknown User"
        return "Anonymous"

    # Custom search to filter sessions by username
    def get_search_results(self, request, queryset, search_term):
        try:
            users = User.objects.filter(username__icontains=search_term)
            user_ids = [user.id for user in users]
            session_keys = []
            for session in queryset:
                session_data = session.get_decoded()
                if session_data.get('_auth_user_id') in map(str, user_ids):
                    session_keys.append(session.session_key)
            queryset = queryset.filter(session_key__in=session_keys)
        except Exception as e:
            self.message_user(request, f"Search error: {str(e)}")
        return queryset, False

@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ['user', 'user_active', 'hollihop_status', 'self_registered', 'email_verified_at', 'hollihop_client_id', 'is_offline_user', 'created_at']
    list_filter = ['user__is_active', 'hollihop_created', 'self_registered', 'created_at', 'updated_at']
    search_fields = ['user__username', 'user__first_name', 'user__last_name']
    readonly_fields = ['created_at', 'updated_at']
    actions = ['activate_users', 'deactivate_users']

    @admin.display(boolean=True, description='Active', ordering='user__is_active')
    def user_active(self, obj):
        # V117.1: the account's "Active" (Django admin → Users) is what lets the student sign in.
        return obj.user.is_active

    @admin.action(description='Activate the selected users (they can sign in)')
    def activate_users(self, request, queryset):
        count = User.objects.filter(pk__in=queryset.values('user_id'), is_active=False).update(is_active=True)
        self.message_user(request, f'{count} user(s) activated.')

    @admin.action(description='Deactivate the selected users (they cannot sign in)')
    def deactivate_users(self, request, queryset):
        count = User.objects.filter(pk__in=queryset.values('user_id'), is_active=True, is_superuser=False).update(is_active=False)
        self.message_user(request, f'{count} user(s) deactivated.')

    def is_offline_user(self, obj):
        return obj.is_offline_user()
    is_offline_user.boolean = True
    is_offline_user.short_description = 'Is Offline User'

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('user')

admin.site.register(Session, SessionAdmin)
admin.site.register(EmailVerification)



@admin.register(GeneralIssueReport)
class GeneralIssueReportAdmin(admin.ModelAdmin):
    list_display = ("id", "category", "status", "reporter_display", "page_url_short", "created_at")
    list_filter = ("status", "category", "created_at")
    search_fields = ("message", "reporter__username", "reporter_name", "reporter_email", "page_url")
    readonly_fields = ("reporter", "reporter_name", "reporter_email", "category", "message", "page_url", "page_title", "user_agent", "context_data", "created_at", "updated_at")
    fieldsets = (
        ("Report", {"fields": ("status", "admin_note")}),
        ("Submitted data", {"fields": ("reporter", "reporter_name", "reporter_email", "category", "message", "page_url", "page_title", "user_agent", "context_data", "created_at", "updated_at")}),
    )

    @admin.display(description="Reporter")
    def reporter_display(self, obj):
        return obj.reporter or obj.reporter_name or obj.reporter_email or "Anonymous"

    @admin.display(description="Page")
    def page_url_short(self, obj):
        return (obj.page_url[:70] + "...") if len(obj.page_url) > 70 else obj.page_url


# Keep Django's native admin UI; only the text branding is customized.
admin.site.site_header = "MakonBook administration"
admin.site.site_title = "MakonBook admin"
admin.site.index_title = "Site administration"


@admin.register(PendingRegistration)
class PendingRegistrationAdmin(admin.ModelAdmin):
    """V84: sign-ups waiting for their email code (read-only; codes are never shown)."""
    list_display = ("email", "first_name", "last_name", "created_at", "expires_at", "attempts", "sends", "completed_at")
    search_fields = ("email", "first_name", "last_name")
    fields = ("email", "first_name", "last_name", "created_at", "expires_at", "attempts", "sends", "completed_at")
    readonly_fields = fields

    def has_add_permission(self, request):
        return False


@admin.register(HolidayTheme)
class HolidayThemeAdmin(admin.ModelAdmin):
    """V85: holiday decor on the public pages. Correct Ramazon/Qurbon Hayit dates once announced."""
    list_display = ("key", "start_date", "end_date", "is_active", "note")
    list_editable = ("start_date", "end_date", "is_active")
    list_filter = ("key", "is_active")
    date_hierarchy = "start_date"
    search_fields = ("note",)


@admin.register(SatmakonLinkCode)
class SatmakonLinkCodeAdmin(admin.ModelAdmin):
    """V84: SMS codes sent to join a self-registered account to its SATMakon account."""
    list_display = ("user", "phone", "created_at", "verified_at", "used_at", "attempts")
    search_fields = ("user__username", "user__email", "phone")
    fields = ("user", "phone", "created_at", "expires_at", "verified_at", "used_at", "attempts")
    readonly_fields = fields

    def has_add_permission(self, request):
        return False
