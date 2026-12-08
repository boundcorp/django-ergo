from django.contrib import admin

from ergonaut.utils.admin import register

from . import models


@register(models.PageActionCall)
class PageActionCallAdmin(admin.ModelAdmin):
    list_display = ["created_at", "bot", "action", "user", "page", "approved", "duration_ms", "outcome"]
    list_filter = ["bot", "action", "approved"]
    search_fields = ["action", "page", "user__username", "error"]
    date_hierarchy = "created_at"
    readonly_fields = [f.name for f in models.PageActionCall._meta.fields]

    @admin.display(description="Outcome")
    def outcome(self, obj):
        return f"failed: {obj.error}"[:100] if obj.error else "ok"

    def has_add_permission(self, request):
        return False


@register(models.StudioBridgeJob)
class StudioBridgeJobAdmin(admin.ModelAdmin):
    list_display = [
        "created_at",
        "id",
        "studio_account_id",
        "studio_project_id",
        "episode",
        "status",
        "authorized_free",
        "is_fixture",
    ]
    list_filter = ["status", "authorized_free", "is_fixture", "paused"]
    search_fields = ["id", "idempotency_key", "studio_account_id", "studio_project_id", "handoff_id"]
    date_hierarchy = "created_at"
    readonly_fields = [f.name for f in models.StudioBridgeJob._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@register(models.StudioBridgeAuditEvent)
class StudioBridgeAuditEventAdmin(admin.ModelAdmin):
    list_display = [
        "created_at",
        "operation",
        "outcome",
        "reason_code",
        "service_id",
        "credential_slot",
        "studio_account_id",
        "studio_project_id",
    ]
    list_filter = ["operation", "outcome", "credential_slot"]
    search_fields = ["service_id", "studio_account_id", "studio_project_id", "reason_code", "detail"]
    date_hierarchy = "created_at"
    readonly_fields = [f.name for f in models.StudioBridgeAuditEvent._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
