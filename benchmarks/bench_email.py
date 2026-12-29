import os
import time

from django.core.mail.backends.base import BaseEmailBackend


class SimulatedDelayBackend(BaseEmailBackend):
    """Sleeps for a fixed time and sends nothing. This is not SMTP."""

    def send_messages(self, messages):
        time.sleep(int(os.environ["BENCH_DELAY_MS"]) / 1000)
        return len(messages)
