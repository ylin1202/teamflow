"""The webhook and the invitation API must really put a task on the broker.

`.delay` is not mocked: messages go to Celery's in-memory broker, are read back
from the queue, and the task is then run with exactly the arguments it was sent.
"""
from unittest.mock import patch

from celery import current_app
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TransactionTestCase
from rest_framework.test import APIClient

from core.models import Organization, OrganizationInvitation, OrganizationMember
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

    def test_invitation_api_queues_the_email(self):
        self.assertEqual(self.invite("new@example.com").status_code, 201)
        tasks = self.sent_tasks()
        self.assertEqual([task[0] for task in tasks], ["core.tasks.send_invitation_email_task"])
        self.assertEqual(mail.outbox, [])  # nothing is sent inside the request

        self.run_task(tasks[0])
        self.assertEqual(mail.outbox[0].to, ["new@example.com"])
        self.assertIn(OrganizationInvitation.objects.get().token, mail.outbox[0].body)

    def test_rejected_invitation_queues_nothing(self):
        self.assertEqual(self.invite("").status_code, 400)
        self.assertEqual(self.sent_tasks(), [])

    @patch("stripe.checkout.Session.list_line_items", return_value=line_items(settings.STRIPE_PRICE_PRO))
    def test_webhook_queues_the_welcome_email_once(self, _):
        event = checkout_event("evt_1", self.org)
        for _ in range(2):
            self.assertEqual(post_webhook(event).status_code, 200)
        tasks = self.sent_tasks()
        self.assertEqual(tasks, [("core.tasks.send_subscription_welcome_email", [str(self.org.id)], {})])

        self.run_task(tasks[0])
        self.assertEqual(mail.outbox[0].to, ["o@example.com"])
        self.assertIn("PRO", mail.outbox[0].body)

    @patch("stripe.checkout.Session.list_line_items", return_value=line_items("price_other"))
    def test_failed_webhook_queues_nothing(self, _):
        self.assertEqual(post_webhook(checkout_event("evt_1", self.org)).status_code, 500)
        self.assertEqual(self.sent_tasks(), [])
