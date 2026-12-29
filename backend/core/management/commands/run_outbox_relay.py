import logging
import time

from django.core.management.base import BaseCommand
from kombu.exceptions import OperationalError

from core.services.outbox import publish_next

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Publish queued tasks from the outbox table to RabbitMQ. Runs until it is stopped."

    def add_arguments(self, parser):
        parser.add_argument("--interval", type=float, default=0.5, help="Seconds between polls")

    def handle(self, *args, **options):
        while True:
            try:
                while publish_next():
                    pass
            except OperationalError as e:
                logger.warning(f"[Outbox] RabbitMQ is unavailable, tasks stay queued: {e}")
            time.sleep(options["interval"])
