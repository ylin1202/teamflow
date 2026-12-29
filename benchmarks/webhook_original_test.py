"""50 threads call StripeWebhookService.handle_event with one event, on commit 1495a74.

Not part of the backend suite: it targets the old service, before the outbox. Stripe and
Celery's .delay are replaced by counters; MySQL and Redis are real. How to run it is
described in README.md.
"""
import os
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase

from core.models import Organization, StripeEventLog
from core.services import stripe_service
from core.services.stripe_service import StripeWebhookService

THREADS = 50
ROUNDS = 10


class OriginalWebhook(TransactionTestCase):
    def deliver(self, name, starts, lookup_seconds=0):
        owner = get_user_model().objects.create_user(username=name, email=f"{name}@example.com")
        org = Organization.objects.create(name=name, slug=name, owner=owner)
        event = {"id": f"evt_{name}", "type": "checkout.session.completed", "data": {"object": {
            "id": f"cs_{name}", "payment_status": "paid", "client_reference_id": str(org.id)}}}
        barrier = threading.Barrier(len(starts))

        def lookup(*args, **kwargs):
            time.sleep(lookup_seconds)
            return {"data": [{"price": {"id": os.environ["STRIPE_PRICE_PRO"]}}]}

        def call(start):
            try:
                barrier.wait()
                time.sleep(start)
                return StripeWebhookService.handle_event(event)
            finally:
                connection.close()

        with patch("stripe.checkout.Session.list_line_items", side_effect=lookup), patch(
            "core.services.stripe_service.send_subscription_welcome_email.delay"
        ) as email, ThreadPoolExecutor(len(starts)) as pool:
            returned = Counter(pool.map(call, starts))
        logs = StripeEventLog.objects.filter(event_id=event["id"]).count()
        print(f"RESULT {name}: welcome emails={email.call_count} returned={dict(returned)} event logs={logs}", flush=True)

    def test_1_unmodified(self):
        for i in range(ROUNDS):
            self.deliver(f"unmodified-round{i + 1}", [0] * THREADS)

    def test_2_redis_lock_disabled(self):
        """Every thread is told that it got the lock."""
        with patch.object(stripe_service.redis_client, "set", return_value=True):
            for i in range(ROUNDS):
                self.deliver(f"lock-disabled-round{i + 1}", [0] * THREADS)

    def test_3_lock_expires_during_a_slow_stripe_call(self):
        """Shortened to a 1 s lock and a 1.6 s Stripe call; the second delivery comes at 1.2 s."""
        with patch.object(StripeWebhookService, "LOCK_EXPIRE_SECONDS", 1):
            self.deliver("lock-expired", [0, 1.2], lookup_seconds=1.6)
