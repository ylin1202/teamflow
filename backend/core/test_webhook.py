from unittest.mock import patch

import stripe
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from core.models import Organization, OrganizationMember, OutboxTask, StripeEventLog, Subscription
from core.services.stripe_service import redis_client
from core.testing import checkout_event, clear_event_locks, line_items, post_webhook

User = get_user_model()

PRO = settings.STRIPE_PRICE_PRO
ENTERPRISE = settings.STRIPE_PRICE_ENTERPRISE


class WebhookTestCase(TransactionTestCase):
    def setUp(self):
        clear_event_locks()
        self.addCleanup(clear_event_locks)
        self.owner = User.objects.create_user(username="o", email="o@example.com", password="x")
        self.org = Organization.objects.create(
            name="Org", slug="org", owner=self.owner, stripe_customer_id="cus_1"
        )
        OrganizationMember.objects.create(organization=self.org, user=self.owner, role="OWNER")

        self.list_line_items = self.start_patch("stripe.checkout.Session.list_line_items")
        self.list_line_items.return_value = line_items(PRO)

    def start_patch(self, target):
        patcher = patch(target)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def assert_one_welcome_email(self):
        tasks = list(OutboxTask.objects.values_list("task_name", "kwargs"))
        self.assertEqual(
            tasks,
            [("core.tasks.send_subscription_welcome_email", {"organization_id": str(self.org.id)})],
        )

    def plan(self):
        self.org.refresh_from_db()
        return self.org.plan

    def log(self, event_id="evt_1"):
        return StripeEventLog.objects.get(event_id=event_id)


class LockTests(WebhookTestCase):
    key = "lock:stripe_event:evt_1"

    def make_log(self, status):
        StripeEventLog.objects.create(event_id="evt_1", type="checkout.session.completed", status=status)

    def test_locked_event_that_is_not_processed_must_be_retried(self):
        redis_client.set(self.key, "someone-else", ex=60)
        event = checkout_event("evt_1", self.org)
        self.assertGreaterEqual(post_webhook(event).status_code, 400)
        for status in ("pending", "failed"):
            StripeEventLog.objects.all().delete()
            self.make_log(status)
            self.assertGreaterEqual(post_webhook(event).status_code, 400)
        self.assertEqual(self.plan(), "FREE")

    def test_locked_event_that_is_processed_is_acknowledged(self):
        redis_client.set(self.key, "someone-else", ex=60)
        self.make_log("processed")
        self.assertEqual(post_webhook(checkout_event("evt_1", self.org)).status_code, 200)

    def test_lock_value_is_unique_and_released(self):
        seen = []

        def lookup(*args, **kwargs):
            seen.append(redis_client.get(self.key))
            return line_items(PRO)

        self.list_line_items.side_effect = lookup
        post_webhook(checkout_event("evt_1", self.org))
        StripeEventLog.objects.all().delete()
        post_webhook(checkout_event("evt_1", self.org))
        self.assertEqual(len(set(seen)), 2)
        self.assertIsNone(redis_client.get(self.key))

    def test_release_leaves_a_lock_taken_over_by_someone_else(self):
        def lookup(*args, **kwargs):
            # Our lock expires during the Stripe call and another worker takes it.
            redis_client.set(self.key, "new-holder", ex=60)
            return line_items(PRO)

        self.list_line_items.side_effect = lookup
        post_webhook(checkout_event("evt_1", self.org))
        self.assertEqual(redis_client.get(self.key), b"new-holder")

    def test_expired_lock_does_not_cause_double_processing(self):
        event = checkout_event("evt_1", self.org)

        def slow_lookup(*args, **kwargs):
            # The lock expires while Stripe is slow; a second delivery runs to the end.
            self.list_line_items.side_effect = None
            redis_client.delete(self.key)
            self.assertEqual(post_webhook(event).status_code, 200)
            return line_items(PRO)

        self.list_line_items.side_effect = slow_lookup
        self.assertEqual(post_webhook(event).status_code, 200)
        self.assertEqual(self.list_line_items.call_count, 2)
        self.assert_one_welcome_email()
        self.assertEqual(self.log().status, "processed")

    def test_late_failure_does_not_overwrite_a_processed_event(self):
        event = checkout_event("evt_1", self.org)

        def lookup(*args, **kwargs):
            self.list_line_items.side_effect = None
            redis_client.delete(self.key)
            post_webhook(event)
            raise stripe.APIConnectionError("timeout")

        self.list_line_items.side_effect = lookup
        post_webhook(event)
        self.assertEqual(self.log().status, "processed")


class SignatureTests(WebhookTestCase):
    def assert_rejected(self, response, minimum=400):
        self.assertGreaterEqual(response.status_code, minimum)
        self.assertFalse(StripeEventLog.objects.exists())
        self.assertEqual(self.plan(), "FREE")

    def test_forged_events_are_rejected_even_in_debug(self):
        event = checkout_event("evt_1", self.org)
        for debug in (True, False):
            with self.subTest(debug=debug), override_settings(DEBUG=debug):
                self.assert_rejected(post_webhook(event, secret="whsec_wrong"))
                self.assert_rejected(
                    Client().post("/webhooks/stripe/", data=event, content_type="application/json")
                )

    @override_settings(STRIPE_WEBHOOK_SECRET="", DEBUG=True)
    def test_nothing_is_accepted_without_a_configured_secret(self):
        event = checkout_event("evt_1", self.org)
        # 5xx: the event may be genuine, so Stripe should send it again once this is fixed.
        self.assert_rejected(post_webhook(event, secret="whsec_any"), minimum=500)


class CheckoutCompletedTests(WebhookTestCase):
    def test_line_items_are_fetched_outside_the_transaction(self):
        in_transaction = []

        def lookup(*args, **kwargs):
            in_transaction.append(connection.in_atomic_block)
            return line_items(ENTERPRISE)

        self.list_line_items.side_effect = lookup
        self.assertEqual(post_webhook(checkout_event("evt_1", self.org)).status_code, 200)
        self.assertEqual(in_transaction, [False])
        self.assertEqual(self.plan(), "ENTERPRISE")

    def test_stripe_failure_marks_failed_and_a_retry_succeeds(self):
        event = checkout_event("evt_1", self.org)
        self.list_line_items.side_effect = stripe.APIConnectionError("timeout")
        self.assertGreaterEqual(post_webhook(event).status_code, 500)
        self.assertEqual(self.plan(), "FREE")
        self.assertEqual(self.log().status, "failed")
        self.assertIn("timeout", self.log().error_message)

        self.list_line_items.side_effect = None
        self.assertEqual(post_webhook(event).status_code, 200)
        self.assertEqual(self.plan(), "PRO")
        self.assertEqual(self.log().status, "processed")
        self.assertIsNone(self.log().error_message)

    def test_unknown_or_missing_price_never_grants_a_plan(self):
        for number, items in enumerate((line_items("price_other"), line_items(None), {"data": []})):
            with self.subTest(items=items):
                self.list_line_items.return_value = items
                event_id = f"evt_{number}"
                self.assertGreaterEqual(post_webhook(checkout_event(event_id, self.org)).status_code, 500)
                self.assertEqual(self.plan(), "FREE")
                self.assertEqual(self.log(event_id).status, "failed")
        self.assertFalse(Subscription.objects.exists())
        self.assertFalse(OutboxTask.objects.exists())

    def test_payment_without_an_organization_is_kept_for_a_retry(self):
        event = checkout_event(
            "evt_1", self.org, customer="cus_new", client_reference_id=None, metadata={}
        )
        self.assertGreaterEqual(post_webhook(event).status_code, 500)
        self.assertEqual(self.log().status, "failed")
        self.assertIn("cs_evt_1", self.log().error_message)
        self.assertFalse(OutboxTask.objects.exists())

        # Once the customer is linked to its workspace, the next delivery succeeds.
        Organization.objects.filter(id=self.org.id).update(stripe_customer_id="cus_new")
        self.assertEqual(post_webhook(event).status_code, 200)
        self.assertEqual(self.plan(), "PRO")
        self.assertEqual(self.log().status, "processed")

    def test_null_metadata_is_accepted(self):
        event = checkout_event("evt_1", self.org, metadata=None, client_reference_id=None)
        self.assertEqual(post_webhook(event).status_code, 200)
        self.assertEqual(self.plan(), "PRO")


class PlanOrderTests(WebhookTestCase):
    def pay(self, event_id, price_id):
        self.list_line_items.return_value = line_items(price_id)
        return post_webhook(checkout_event(event_id, self.org))

    def test_late_pro_payment_does_not_downgrade_enterprise(self):
        self.assertEqual(self.pay("evt_enterprise", ENTERPRISE).status_code, 200)
        self.assertEqual(self.pay("evt_pro", PRO).status_code, 200)

        self.assertEqual(self.plan(), "ENTERPRISE")
        subscription = Subscription.objects.get(organization=self.org)
        self.assertEqual((subscription.plan, subscription.stripe_price_id), ("ENTERPRISE", ENTERPRISE))
        # Processed, so Stripe stops retrying; no second "you have been upgraded" email.
        self.assertEqual(self.log("evt_pro").status, "processed")
        self.assert_one_welcome_email()

    def test_enterprise_without_a_subscription_row_is_not_downgraded(self):
        Organization.objects.filter(id=self.org.id).update(plan="ENTERPRISE")
        self.assertEqual(self.pay("evt_pro", PRO).status_code, 200)
        self.assertEqual(self.plan(), "ENTERPRISE")
        self.assertFalse(OutboxTask.objects.exists())

    def test_pro_can_still_upgrade_to_enterprise(self):
        self.pay("evt_pro", PRO)
        self.pay("evt_enterprise", ENTERPRISE)
        self.assertEqual(self.plan(), "ENTERPRISE")
        self.assertEqual(Subscription.objects.get(organization=self.org).plan, "ENTERPRISE")


class PaymentFailedTests(WebhookTestCase):
    def test_null_last_payment_error(self):
        for number, error in enumerate((None, {}, {"message": "Card declined"})):
            with self.subTest(error=error):
                event = {
                    "id": f"evt_{number}",
                    "object": "event",
                    "type": "payment_intent.payment_failed",
                    "data": {"object": {"id": "pi_1", "customer": "cus_1", "last_payment_error": error}},
                }
                self.assertEqual(post_webhook(event).status_code, 200)
        subscription = Subscription.objects.get(organization=self.org)
        self.assertEqual(subscription.status, "unpaid")
        subscription.full_clean()  # "unpaid" has to be a declared choice


class CheckoutSessionTests(WebhookTestCase):
    def checkout(self, price_id):
        client = APIClient()
        client.force_authenticate(user=self.owner)
        return client.post(
            "/api/billing/checkout/",
            {"price_id": price_id},
            format="json",
            HTTP_X_ORGANIZATION_ID=str(self.org.id),
        )

    def test_only_configured_prices_are_accepted(self):
        create = self.start_patch("stripe.checkout.Session.create")
        create.return_value.url = "https://checkout.stripe.test/session"
        for price_id in ("price_other", "", None, ["price_test_pro"]):
            with self.subTest(price_id=price_id):
                self.assertEqual(self.checkout(price_id).status_code, 400)
        create.assert_not_called()
        for price_id in (PRO, ENTERPRISE):
            self.assertEqual(self.checkout(price_id).status_code, 200)

    def test_same_or_lower_plans_cannot_be_bought(self):
        create = self.start_patch("stripe.checkout.Session.create")
        create.return_value.url = "https://checkout.stripe.test/session"
        subscription = Subscription.objects.create(organization=self.org)
        for current, price_id, expected in (
            ("PRO", PRO, 400),
            ("PRO", ENTERPRISE, 200),
            ("ENTERPRISE", PRO, 400),
            ("ENTERPRISE", ENTERPRISE, 400),
        ):
            with self.subTest(current=current, price_id=price_id):
                create.reset_mock()
                subscription.plan = current
                subscription.save()
                self.assertEqual(self.checkout(price_id).status_code, expected)
                self.assertEqual(create.called, expected == 200)
