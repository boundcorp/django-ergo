"""Ergo's official bot plugins, referenced by short name in bot.yaml.

Plugins are resolved lazily on demand by
:func:`django_ergo.bots.plugins.resolve_plugin_class`; importing this package
never imports optional plugin implementations or their third-party extras.

Official plugins (see ``OFFICIAL_PLUGINS`` in ``django_ergo.bots.plugins``):

- ``analysis`` (analysis.py): isolated Python/DuckDB/pandas analysis workspaces.
- ``dev`` (dev.py): text-only code/plan review briefs (``bots`` / ``filesystem`` extra).
- ``ergo_kb`` (kb.py): knowledge-base tools and RAG prefetch.
- ``hindsight_memory`` (hindsight_memory.py): Hindsight working memory (``bots`` extra).
- ``bot_management`` (bot_management.py): a bot edits its own repo and proposes changes.
- ``telegram`` (telegram.py): a Telegram channel for a bot (``telegram`` extra).
- ``orca`` (orca.py): manage Orca worktrees, terminals and workers with the Orca CLI.
- ``local_shell`` (local_shell.py): scoped host shell execution.
- ``bash`` (bash.py): run shell commands on the host, with approval.
- ``browser`` (browser.py): drive Chrome over CDP (``browser`` extra / Playwright).
- ``kubectl`` (kubectl.py): inspect configured Kubernetes clusters and run approved changes.
- ``attachments`` (attachments.py): read and write files in chat sessions (lazy EPUB support).
- ``private_exports`` (private_exports.py): approved exports from private bots.
- ``pages`` (pages.py): live Jinja/Markdown bot pages (``bots`` extra).
- ``web_search`` (web_search.py): search the web and read pages.
- ``runpod`` (runpod/plugin.py): approved GPU rentals (``ergo_runpod`` app).
- ``observability`` (observability.py): read-only Grafana/Prometheus (``observability`` extra).
- ``service_intake`` (service_intake.py): structured external service intake.

Bot-specific tools don't belong here; put them in the bot folder's ``tools/``.
"""
