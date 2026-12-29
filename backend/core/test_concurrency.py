"""Concurrency tests against real MySQL and Redis, one connection per thread."""
import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase
from rest_framework.test import APIClient

from core.models import (
    Organization,
    OrganizationInvitation,
    OrganizationMember,
    Project,
    StripeEventLog,
)
from core.services import stripe_service
from core.services.stripe_service import StripeWebhookService
from core.test_webhook import PRO, WebhookTestCase
from core.testing import checkout_event, line_items, post_webhook

User = get_user_model()


def run_together(count, func):
    """Call func(i) from `count` threads released at the same moment."""
    barrier = threading.Barrier(count)

    def worker(i):
        try:
            barrier.wait(timeout=30)
            return func(i)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(worker, range(count)))


class QuotaConcurrencyTests(TransactionTestCase):
    THREADS = 20

    def setUp(self):
        self.owner = User.objects.create_user(username="o", email="o@example.com", password="x")
        self.org = Organization.objects.create(name="Org", slug="org", owner=self.owner)
        OrganizationMember.objects.create(organization=self.org, user=self.owner, role="OWNER")

    def post(self, path, data):
        client = APIClient()
        client.force_authenticate(user=self.owner)
        return client.post(
            path, data, format="json", HTTP_X_ORGANIZATION_ID=str(self.org.id)
        ).status_code

    def test_concurrent_project_creation_stays_within_the_limit(self):
        # Several rounds: without the row lock a single round can pass by luck.
        for round_number in range(5):
            with self.subTest(round=round_number):
                Project.objects.all().delete()
                for i in range(3):
                    Project.objects.create(organization=self.org, name=f"existing {i}")
                codes = run_together(self.THREADS, lambda i: self.post("/api/projects/", {"name": f"p{i}"}))
                self.assertEqual(Project.objects.filter(organization=self.org).count(), 5)
                self.assertEqual(sorted(codes), [201] * 2 + [400] * (self.THREADS - 2))

    def test_concurrent_invitations_stay_within_the_limit(self):
        with patch("core.views.organization.send_invitation_email_task.delay") as delay:
            codes = run_together(
                self.THREADS, lambda i: self.post("/api/invitations/", {"email": f"p{i}@example.com"})
            )
        # FREE allows 3 people and the owner is one of them.
        self.assertEqual(OrganizationInvitation.objects.filter(organization=self.org).count(), 2)
        self.assertEqual(sorted(codes), [201] * 2 + [400] * (self.THREADS - 2))
        self.assertEqual(delay.call_count, 2)

    def test_inviting_a_former_member_again_uses_a_seat_and_works(self):
        OrganizationInvitation.objects.create(
            organization=self.org, email="p@example.com", invited_by=self.owner, is_accepted=True
        )
        with patch("core.views.organization.send_invitation_email_task.delay"):
            self.assertEqual(self.post("/api/invitations/", {"email": "p@example.com"}), 201)
        self.assertFalse(OrganizationInvitation.objects.get().is_accepted)


class WebhookConcurrencyTests(WebhookTestCase):
    THREADS = 50

    def assert_processed_once(self):
        self.assertEqual(self.plan(), "PRO")
        self.assertEqual(StripeEventLog.objects.count(), 1)
        self.assertEqual(self.log().status, "processed")
        self.welcome_email.assert_called_once_with(str(self.org.id))

    def test_50_simultaneous_deliveries_of_one_event(self):
        event = checkout_event("evt_1", self.org)
        refused = threading.Semaphore(0)
        all_refused = []

        def lookup(*args, **kwargs):
            # Keep the winner busy until every other delivery has been answered.
            all_refused.append(all(refused.acquire(timeout=30) for _ in range(self.THREADS - 1)))
            return line_items(PRO)

        def deliver(_):
            code = post_webhook(event).status_code
            if code != 200:
                refused.release()
            return code

        self.list_line_items.side_effect = lookup
        codes = run_together(self.THREADS, deliver)

        self.assertEqual(all_refused, [True])  # one winner, 49 refused while it was working
        self.assertEqual(sorted(codes), [200] + [409] * (self.THREADS - 1))
        self.assert_processed_once()
        # What Stripe does next with the refused deliveries.
        self.assertEqual(set(run_together(10, deliver)), {200})
        self.assert_processed_once()

    def test_database_alone_prevents_double_processing(self):
        """The worst case of an expired lock: all 50 deliveries believe they hold it."""
        event = checkout_event("evt_1", self.org)
        with patch.object(stripe_service.redis_client, "set", return_value=True):
            codes = run_together(self.THREADS, lambda _: post_webhook(event).status_code)
        self.assertEqual(codes, [200] * self.THREADS)
        self.assert_processed_once()

    def test_lock_that_really_expires_during_processing(self):
        event = checkout_event("evt_1", self.org)
        first_is_waiting = threading.Event()
        second_is_done = threading.Event()

        def lookup(*args, **kwargs):
            if not first_is_waiting.is_set():
                first_is_waiting.set()
                second_is_done.wait(timeout=30)
            return line_items(PRO)

        def deliver(i):
            if i == 0:
                return [post_webhook(event).status_code]
            first_is_waiting.wait(timeout=30)
            codes = [post_webhook(event).status_code]
            time.sleep(1.2)
            codes.append(post_webhook(event).status_code)
            second_is_done.set()
            return codes

        self.list_line_items.side_effect = lookup
        with patch.object(StripeWebhookService, "LOCK_EXPIRE_SECONDS", 1):
            first, second = run_together(2, deliver)
        self.assertEqual(second, [409, 200])
        self.assertEqual(first, [200])
        self.assertEqual(self.list_line_items.call_count, 2)
        self.assert_processed_once()


class KilledWorkerTests(WebhookTestCase):
    """A real process is stopped with SIGKILL, so no finally block or rollback runs in it."""

    def kill_worker_at(self, target, event):
        read_end, write_end = os.pipe()
        connection.close()  # the child must not share our MySQL socket
        pid = os.fork()
        if pid == 0:
            try:
                def block(*args, **kwargs):
                    os.write(write_end, b"x")
                    time.sleep(60)

                with patch(target, side_effect=block), patch.object(
                    StripeWebhookService, "LOCK_EXPIRE_SECONDS", 2
                ):
                    StripeWebhookService.handle_event(event)
            finally:
                os._exit(1)
        os.close(write_end)
        try:
            self.assertEqual(os.read(read_end, 1), b"x", "the worker never reached the kill point")
        finally:
            os.close(read_end)
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)

    def check_recovery(self, target):
        event = checkout_event("evt_1", self.org)
        self.kill_worker_at(target, event)

        self.assertEqual(self.plan(), "FREE")
        self.assertEqual(self.log().status, "pending")
        # The dead worker's lock is still there: Stripe must be told to come back.
        self.assertEqual(post_webhook(event).status_code, 409)

        time.sleep(2.1)
        self.assertEqual(post_webhook(event).status_code, 200)
        self.assertEqual(self.plan(), "PRO")
        self.assertEqual(self.log().status, "processed")
        self.welcome_email.assert_called_once_with(str(self.org.id))

    def test_killed_while_calling_stripe(self):
        self.check_recovery("stripe.checkout.Session.list_line_items")

    def test_killed_inside_the_transaction(self):
        self.check_recovery("core.services.stripe_service.transaction.on_commit")
