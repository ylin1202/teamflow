import logging
import time

from django.core.management.base import BaseCommand
from kombu.exceptions import OperationalError

from core.services.outbox import publish_next, purge_sent

logger = logging.getLogger(__name__)

PURGE_INTERVAL = 3600  # seconds


class Command(BaseCommand):
    help = (
        "Publish queued tasks from the outbox table to RabbitMQ and delete those sent more "
        "than 7 days ago. Runs until it is stopped."
    )

    def add_arguments(self, parser):
        parser.add_argument("--interval", type=float, default=0.5, help="Seconds between polls")

    def handle(self, *args, **options):
        next_purge = 0
        while True:
            if time.monotonic() >= next_purge:
                purge_sent()
                next_purge = time.monotonic() + PURGE_INTERVAL
            try:
                while publish_next():
                    pass
            except OperationalError as e:
                logger.warning(f"[Outbox] RabbitMQ is unavailable, tasks stay queued: {e}")
            time.sleep(options["interval"])
