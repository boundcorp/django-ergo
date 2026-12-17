"""Django-Q adapter (ORM broker friendly). ``django_q`` is imported lazily.

# host EmbedHost
def enqueue(self, turn_id):
    from django_ergo.embed.adapters.django_q import enqueue
    enqueue(turn_id)
"""

RUN = "django_ergo.embed.worker.run_turn"
RECOVER = "django_ergo.embed.worker.recover_stale"


def enqueue(turn_id: str) -> None:
    from django_q.tasks import async_task

    async_task(RUN, str(turn_id))


def schedule_recovery(minutes: int = 1) -> None:
    from django_q.models import Schedule

    Schedule.objects.update_or_create(
        func=RECOVER,
        defaults={"schedule_type": Schedule.MINUTES, "minutes": minutes},
    )
