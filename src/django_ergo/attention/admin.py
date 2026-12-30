from django.contrib import admin

from django_ergo.attention.models import AttentionItem


@admin.register(AttentionItem)
class AttentionItemAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "kind",
        "stage",
        "urgency",
        "status",
        "scope",
        "subject_type",
        "subject_id",
        "created_at",
    )
    list_filter = ("status", "stage", "urgency", "kind", "subject_type")
    search_fields = ("title", "summary", "scope", "subject_id", "idempotency_key")
    readonly_fields = ("id", "created_at", "updated_at", "resolved_at")
    ordering = ("-created_at",)
