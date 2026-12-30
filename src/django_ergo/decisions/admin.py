from django.contrib import admin

from django_ergo.decisions.models import DecisionCall


@admin.register(DecisionCall)
class DecisionCallAdmin(admin.ModelAdmin):
    list_select_related = ["user"]
    list_display = [
        "kind",
        "ok",
        "model",
        "user",
        "input_tokens",
        "estimated_cost_usd",
        "cost_status",
        "cost_usd",
        "reserved_usd",
        "replayed",
        "latency_ms",
        "error_code",
        "http_status",
        "created_at",
    ]
    list_filter = ["kind", "ok", "model", "error_code", "cost_status", "replayed"]
    search_fields = [
        "kind",
        "rubric_hash",
        "request_fingerprint",
        "error_code",
        "error_message",
    ]
    readonly_fields = [f.name for f in DecisionCall._meta.fields]  # noqa: SLF001

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
