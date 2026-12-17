"""Celery adapter. ``celery`` is imported by the host, never by the core.

# host tasks.py
from django_ergo.embed.adapters.celery import register
run_embed_turn = register(app)

# host EmbedHost
def enqueue(self, turn_id):
    run_embed_turn.delay(turn_id)
"""

from django_ergo.embed.worker import recover_stale
from django_ergo.embed.worker import run_turn


def register(app, *, name: str = "django_ergo.embed.run_turn"):
    @app.task(name=name, acks_late=True, ignore_result=True)
    def run_embed_turn(turn_id):
        return run_turn(turn_id)

    return run_embed_turn


def register_recovery(app, *, name: str = "django_ergo.embed.recover_stale"):
    @app.task(name=name, ignore_result=True)
    def recover_embed_turns():
        return recover_stale()

    return recover_embed_turns
