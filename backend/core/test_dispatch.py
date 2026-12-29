"""The webhook and the invitation API must really put a task on the broker.

Publishing is not mocked: the outbox relay sends to Celery's in-memory broker, the
message is read back from the queue, and the task is then run with exactly the
arguments it was sent.
"""
import re
from datetime import timedelta
from unittest.mock import patch

from celery import current_app
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import SimpleTestCase, TransactionTestCase
from django.utils import timezone
from kombu.exceptions import OperationalError
from rest_framework.test import APIClient

from core.models import Organization, OrganizationInvitation, OrganizationMember, OutboxTask
from core.services.outbox import enqueue, publish_next, purge_sent
from core.tasks import send_invitation_email_task
from core.test_concurrency import run_together
from core.testing import checkout_event, clear_event_locks, line_items, post_webhook

User = get_user_model()


class DispatchTests(TransactionTestCase):
    def setUp(self):
        clear_event_locks()
        self.addCleanup(clear_event_locks)
        self.owner = User.objects.create_user(username="o", email="o@example.com", password="x")
        self.org = Organization.objects.create(
            name="Org", slug="org", owner=self.owner, stripe_customer_id="cus_1"
        )
        OrganizationMember.objects.create(organization=self.org, user=self.owner, role="OWNER")

        original = current_app.conf.broker_url
        self.use_broker("memory://")
        self.addCleanup(self.use_broker, original)
        self.sent_tasks()  # start from an empty queue

    def use_broker(self, url):
        current_app.conf.broker_url = url
        current_app.conf.broker_write_url = url
        current_app.conf.broker_read_url = url
        # Drop pools that still point at the previous broker.
        current_app.amqp._producer_pool = None
        current_app._pool = None

    def sent_tasks(self):
        tasks = []
        with current_app.connection_for_read() as conn:
            queue = conn.SimpleQueue(current_app.conf.task_default_queue)
            while True:
                try:
                    message = queue.get(block=False)
                except queue.Empty:
                    break
                message.ack()
                args, kwargs, _ = message.payload
                tasks.append((message.headers["task"], args, kwargs))
            queue.close()
        return tasks

    def run_task(self, task):
        name, args, kwargs = task
        current_app.tasks[name].apply(args=args, kwargs=kwargs, throw=True)

    def invite(self, email):
        client = APIClient()
        client.force_authenticate(user=self.owner)
        return client.post(
            "/api/invitations/", {"email": email}, format="json", HTTP_X_ORGANIZATION_ID=str(self.org.id)
        )

    def unsent(self):
        return OutboxTask.objects.filter(sent_at__isnull=True).count()

    def relay(self):
        """What the relay process does on one pass."""
        while publish_next():
            pass

    def test_invitation_api_queues_the_email(self):
        self.assertEqual(self.invite("new@example.com").status_code, 201)
        self.relay()
        tasks = self.sent_tasks()
        self.assertEqual([task[0] for task in tasks], ["core.tasks.send_invitation_email_task"])
        self.assertEqual(mail.outbox, [])  # nothing is sent inside the request
        self.assertEqual(self.unsent(), 0)

        self.run_task(tasks[0])
        self.assertEqual(mail.outbox[0].to, ["new@example.com"])
        link = re.search(r"http\S+/invite/accept\?token=(\S+)", mail.outbox[0].body)

        # The link in the email is the only place with the token, so it has to work.
        invited = User.objects.create_user(username="n", email="new@example.com", password="x")
        client = APIClient()
        client.force_authenticate(user=invited)
        response = client.post("/api/accept-invitation/", {"token": link[1]}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(OrganizationMember.objects.filter(organization=self.org, user=invited).exists())

    def test_rejected_invitation_queues_nothing(self):
        self.assertEqual(self.invite("").status_code, 400)
        self.assertFalse(OutboxTask.objects.exists())

    @patch("stripe.checkout.Session.list_line_items", return_value=line_items(settings.STRIPE_PRICE_PRO))
    def test_webhook_queues_the_welcome_email_once(self, _):
        event = checkout_event("evt_1", self.org)
        for _ in range(2):
            self.assertEqual(post_webhook(event).status_code, 200)
        self.relay()
        tasks = self.sent_tasks()
        self.assertEqual(
            [(name, kwargs) for name, _, kwargs in tasks],
            [("core.tasks.send_subscription_welcome_email", {"organization_id": str(self.org.id)})],
        )

        self.run_task(tasks[0])
        self.assertEqual(mail.outbox[0].to, ["o@example.com"])
        self.assertIn("PRO", mail.outbox[0].body)

    @patch("stripe.checkout.Session.list_line_items", return_value=line_items("price_other"))
    def test_failed_webhook_queues_nothing(self, _):
        self.assertEqual(post_webhook(checkout_event("evt_1", self.org)).status_code, 500)
        self.assertFalse(OutboxTask.objects.exists())

    @patch("stripe.checkout.Session.list_line_items", return_value=line_items(settings.STRIPE_PRICE_PRO))
    def test_broker_outage_delays_emails_but_loses_none(self, _):
        self.use_broker("amqp://guest:guest@127.0.0.1:1//")  # nothing listens there
        self.assertEqual(self.invite("new@example.com").status_code, 201)
        self.assertEqual(post_webhook(checkout_event("evt_1", self.org)).status_code, 200)
        with self.assertRaises(OperationalError):
            self.relay()
        self.assertEqual(self.unsent(), 2)

        self.use_broker("memory://")
        self.relay()
        self.assertEqual(
            [task[0] for task in self.sent_tasks()],
            ["core.tasks.send_invitation_email_task", "core.tasks.send_subscription_welcome_email"],
        )
        self.assertEqual(self.unsent(), 0)

    def test_relay_command_survives_an_outage_and_catches_up(self):
        """Runs the real command: RabbitMQ is down for the first passes, then returns."""
        self.use_broker("amqp://guest:guest@127.0.0.1:1//")
        self.assertEqual(self.invite("new@example.com").status_code, 201)
        unsent_after_pass = []

        def between_passes(_):
            unsent_after_pass.append(self.unsent())
            if len(unsent_after_pass) == 2:
                self.use_broker("memory://")
            if len(unsent_after_pass) == 3:
                raise KeyboardInterrupt

        with patch("core.management.commands.run_outbox_relay.time.sleep", side_effect=between_passes):
            with self.assertRaises(KeyboardInterrupt):
                call_command("run_outbox_relay")
        self.assertEqual(unsent_after_pass, [1, 1, 0])
        self.assertEqual(len(self.sent_tasks()), 1)

    def test_delivery_is_at_least_once(self):
        """A relay that dies after publishing but before saving sent_at sends again."""
        self.invite("new@example.com")
        with patch.object(OutboxTask, "save", side_effect=RuntimeError("relay died")):
            with self.assertRaises(RuntimeError):
                publish_next()
        self.assertEqual(self.unsent(), 1)
        self.relay()
        self.assertEqual(len(self.sent_tasks()), 2)

    def test_invitation_and_its_email_are_saved_together(self):
        with patch("core.views.organization.enqueue", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.invite("new@example.com")
        self.assertFalse(OrganizationInvitation.objects.exists())

    def add_row(self, sent_days_ago, created_days_ago):
        row = OutboxTask.objects.create(
            task_name=send_invitation_email_task.name,
            kwargs={
                "email": "p@example.com", "organization_name": "Org", "accept_url": "u",
                "sender_email": "s", "role": "MEMBER",
            },
        )
        now = timezone.now()
        OutboxTask.objects.filter(id=row.id).update(
            created_at=now - timedelta(days=created_days_ago),
            sent_at=None if sent_days_ago is None else now - timedelta(days=sent_days_ago),
        )
        return row.id

    def test_only_tasks_sent_more_than_seven_days_ago_are_deleted(self):
        self.add_row(sent_days_ago=7.01, created_days_ago=8)
        kept = {
            self.add_row(sent_days_ago=6.99, created_days_ago=30),
            self.add_row(sent_days_ago=None, created_days_ago=30),
        }
        self.assertEqual(purge_sent(), 1)
        self.assertEqual(set(OutboxTask.objects.values_list("id", flat=True)), kept)

    def test_relay_command_purges_but_keeps_unsent_tasks_during_an_outage(self):
        self.use_broker("amqp://guest:guest@127.0.0.1:1//")
        self.add_row(sent_days_ago=8, created_days_ago=8)
        unsent = self.add_row(sent_days_ago=None, created_days_ago=30)
        with patch("core.management.commands.run_outbox_relay.time.sleep", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                call_command("run_outbox_relay")
        self.assertEqual(OutboxTask.objects.get().id, unsent)

    def test_parallel_relays_publish_each_task_once(self):
        emails = sorted(f"p{i:02}@example.com" for i in range(30))
        for email in emails:
            enqueue(
                send_invitation_email_task,
                email=email, organization_name="Org", accept_url="u", sender_email="s", role="MEMBER",
            )
        run_together(4, lambda _: self.relay())
        self.assertEqual(sorted(kwargs["email"] for _, _, kwargs in self.sent_tasks()), emails)
        self.assertEqual(self.unsent(), 0)


class SynchronousModeTests(SimpleTestCase):
    def test_normal_settings_never_send_inside_the_request(self):
        """Only benchmarks/bench_settings.py, which is not in the image, turns this on."""
        self.assertFalse(getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False))
        source = (settings.BASE_DIR / "config" / "settings.py").read_text()
        self.assertNotIn("EAGER", source)
