"""
Transactional outbox: emails are queued through a database table.

A request never talks to RabbitMQ. It stores the task next to its own data, and the
relay (`manage.py run_outbox_relay`) publishes it to RabbitMQ afterwards, where the
Celery worker picks it up. While RabbitMQ is down the rows simply wait. Delivery is
at-least-once: a relay that dies after publishing but before saving sent_at publishes
the same task again, so an email can be sent twice.
"""
from datetime import timedelta
from functools import partial

from celery import current_app
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from core import tasks  # noqa: F401  (registers the tasks published below)
from core.models import OutboxTask

# The rows contain email addresses and invitation links, so they are not kept for long.
RETENTION = timedelta(days=7)


def enqueue(task, **kwargs):
    """Queue a task. Call this inside the transaction that saves the related data."""
    if getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
        # Benchmarks only (benchmarks/bench_settings.py): run it inside the request.
        transaction.on_commit(partial(task.apply_async, kwargs=kwargs))
        return
    OutboxTask.objects.create(task_name=task.name, kwargs=kwargs)


def publish_next() -> bool:
    """
    Publish the oldest unsent task. Returns False when there is none. If RabbitMQ does
    not confirm the message this raises and the task stays unsent.
    """
    with transaction.atomic():
        # The row lock with skip_locked keeps two relays from taking the same task.
        row = (
            OutboxTask.objects.select_for_update(skip_locked=True)
            .filter(sent_at__isnull=True)
            .order_by("created_at")
            .first()
        )
        if row is None:
            return False
        current_app.tasks[row.task_name].apply_async(kwargs=row.kwargs, task_id=str(row.id))
        row.sent_at = timezone.now()
        row.save(update_fields=["sent_at", "updated_at"])
    return True


def purge_sent() -> int:
    """Delete tasks that were sent more than RETENTION ago. Unsent tasks are never deleted."""
    deleted, _ = OutboxTask.objects.filter(sent_at__lt=timezone.now() - RETENTION).delete()
    return deleted
