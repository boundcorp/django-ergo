"""Expose the read-only report in standalone knowledge installations as well."""

from django_ergo.management.commands.ergo_usage_report import Command

__all__ = ["Command"]
