import logging
import uuid

import stripe
from redis import Redis, RedisError
from django.db import transaction
from django.conf import settings
from django.utils import timezone

from core.models import Organization, StripeEventLog, Subscription, SubscriptionStatus
from core.services.outbox import enqueue
from core.tasks import send_subscription_welcome_email

logger = logging.getLogger(__name__)

REDIS_URL = getattr(settings, "REDIS_URL", "redis://redis:6379/0")
redis_client = Redis.from_url(REDIS_URL)
stripe.api_key = getattr(settings, "STRIPE_SECRET_KEY", "")


# Deletes the lock only while it still holds our token, so a worker whose lock has
# expired cannot release the lock of the worker that took over.
RELEASE_LOCK_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""


class EventInProgress(Exception):
    """Another worker holds the lock and has not finished; Stripe must retry."""


class PriceLookupError(Exception):
    """The purchased plan could not be determined; Stripe must retry."""


class OrganizationNotFound(Exception):
    """A paid session matches no organization; the payment must not be dropped."""


PLAN_RANK = {"FREE": 0, "PRO": 1, "ENTERPRISE": 2}


class StripeWebhookService:
    """
    Handles Stripe Webhook business logic:
    1. A Redis lock per event keeps concurrent deliveries from doing the same work.
    2. The StripeEventLog row, locked and re-checked in the same transaction as the
       plan change, guarantees that an event is applied once even if that lock expires.
    3. An event is acknowledged only once it is PROCESSED. Everything else raises, so
       the endpoint answers with an error and Stripe delivers the event again.
    """
    LOCK_EXPIRE_SECONDS = 60

    # Stripe Price ID -> plan. A price that is not configured is left out.
    PRICE_MAP = {
        price_id: plan
        for price_id, plan in (
            (settings.STRIPE_PRICE_PRO, "PRO"),
            (settings.STRIPE_PRICE_ENTERPRISE, "ENTERPRISE"),
        )
        if price_id
    }

    @classmethod
    def handle_event(cls, event_data) -> bool:
        # Normalize Stripe event payloads/dicts into a standard Python dict to prevent AttributeErrors
        if hasattr(event_data, "to_dict_recursive"):
            event_data = event_data.to_dict_recursive()
        elif hasattr(event_data, "to_dict"):
            event_data = event_data.to_dict()
        elif not isinstance(event_data, dict):
            event_data = dict(event_data)

        event_id = event_data.get("id")
        event_type = event_data.get("type")

        if not event_id:
            logger.error("[Webhook Error] Event data missing 'id'")
            return False

        lock_key = f"lock:stripe_event:{event_id}"
        lock_token = uuid.uuid4().hex
        if not redis_client.set(lock_key, lock_token, ex=cls.LOCK_EXPIRE_SECONDS, nx=True):
            if StripeEventLog.objects.filter(
                event_id=event_id, status=StripeEventLog.EventStatus.PROCESSED
            ).exists():
                return True
            raise EventInProgress(f"Event {event_id} is being processed by another worker")

        try:
            cls._process_event(event_id, event_type, event_data)
            return True
        except Exception as e:
            logger.error(f"[Webhook Error] Failed to process event {event_id}: {str(e)}", exc_info=True)
            # Another worker may have finished the event after our lock expired.
            StripeEventLog.objects.filter(event_id=event_id).exclude(
                status=StripeEventLog.EventStatus.PROCESSED
            ).update(status=StripeEventLog.EventStatus.FAILED, error_message=str(e))
            raise
        finally:
            try:
                redis_client.eval(RELEASE_LOCK_SCRIPT, 1, lock_key, lock_token)
            except RedisError:
                logger.warning(f"[Redis Lock] Could not release {lock_key}; it will expire on its own.")

    @classmethod
    def _process_event(cls, event_id: str, event_type: str, event_data: dict):
        event_log, _ = StripeEventLog.objects.get_or_create(
            event_id=event_id,
            defaults={"type": event_type, "payload": event_data},
        )
        if event_log.status == StripeEventLog.EventStatus.PROCESSED:
            logger.info(f"[Idempotency] Event {event_id} has already been processed previously. Skipping.")
            return

        payload_obj = event_data.get("data", {}).get("object", {})

        # The Stripe API call stays outside the transaction: it can be slow, and no
        # row lock should be held while waiting for it.
        price_id = None
        if cls._is_paid_checkout(event_type, payload_obj):
            price_id = cls._fetch_price_id(payload_obj.get("id"))

        with transaction.atomic():
            event_log = StripeEventLog.objects.select_for_update().get(event_id=event_id)
            if event_log.status == StripeEventLog.EventStatus.PROCESSED:
                logger.info(f"[Idempotency] Event {event_id} was processed by another worker. Skipping.")
                return

            cls._process_event_payload(event_type, payload_obj, price_id)

            event_log.status = StripeEventLog.EventStatus.PROCESSED
            event_log.error_message = None
            event_log.processed_at = timezone.now()
            event_log.save()

    @staticmethod
    def _is_paid_checkout(event_type: str, payload_obj: dict) -> bool:
        return event_type == "checkout.session.completed" and payload_obj.get("payment_status") == "paid"

    @classmethod
    def _fetch_price_id(cls, session_id: str) -> str:
        """Return the configured Price ID bought in this session, or raise."""
        line_items = stripe.checkout.Session.list_line_items(session_id, limit=1)

        # Parse Price ID compatibly across Stripe SDK objects and pure dict responses
        items_data = line_items.get("data", []) if isinstance(line_items, dict) else getattr(line_items, "data", [])
        price_id = None
        if items_data:
            first_item = items_data[0]
            price_obj = first_item.get("price") if isinstance(first_item, dict) else getattr(first_item, "price", None)
            price_id = price_obj.get("id") if isinstance(price_obj, dict) else getattr(price_obj, "id", None)

        if price_id not in cls.PRICE_MAP:
            raise PriceLookupError(f"Session {session_id} has an unknown price_id: {price_id!r}")
        return price_id

    @classmethod
    def _process_event_payload(cls, event_type: str, payload_obj: dict, price_id: str | None):
        # One-time payment/Checkout completed (checkout.session.completed)
        if event_type == "checkout.session.completed":
            session_id = payload_obj.get("id")
            if not cls._is_paid_checkout(event_type, payload_obj):
                logger.info(
                    f"[Webhook] Checkout Session {session_id} payment_status is "
                    f"'{payload_obj.get('payment_status')}', skipping."
                )
                return

            customer_id = payload_obj.get("customer")
            metadata = payload_obj.get("metadata") or {}
            org_id = payload_obj.get("client_reference_id") or metadata.get("organization_id")

            organizations = Organization.objects.select_for_update()
            org = None
            if org_id:
                org = organizations.filter(id=org_id).first()

            if not org and customer_id:
                org = organizations.filter(stripe_customer_id=customer_id).first()

            if not org:
                raise OrganizationNotFound(f"No organization for paid session {session_id}, org_id: {org_id}")

            # Synchronize Organization plan and Subscription records
            target_plan = cls.PRICE_MAP[price_id]
            current_plan = org.current_plan
            if PLAN_RANK[target_plan] < PLAN_RANK.get(current_plan, 0):
                # Two checkouts were open and the cheaper one was handled last.
                logger.warning(
                    f"[Webhook] Paid session {session_id} is for {target_plan}, but Org {org.id} already "
                    f"has {current_plan}. The plan is kept; the payment may need a refund."
                )
                return

            if customer_id:
                org.stripe_customer_id = customer_id
            org.plan = target_plan
            org.save()

            subscription, _ = Subscription.objects.get_or_create(organization=org)
            subscription.stripe_price_id = price_id
            subscription.plan = target_plan
            subscription.status = SubscriptionStatus.ACTIVE
            subscription.save()

            enqueue(send_subscription_welcome_email, organization_id=str(org.id))

            logger.info(f"[Webhook Success] Upgraded Org {org.id} to Plan '{target_plan}'")

        # Payment failed (payment_intent.payment_failed)
        elif event_type == "payment_intent.payment_failed":
            customer_id = payload_obj.get("customer")
            last_payment_error = (payload_obj.get("last_payment_error") or {}).get("message") or "Unknown payment error"
            
            logger.warning(
                f"[Webhook Border Event] Payment failed for Customer {customer_id}. Reason: {last_payment_error}"
            )
            
            if customer_id:
                org = Organization.objects.filter(stripe_customer_id=customer_id).first()
                if org:
                    # Update subscription state to unpaid without modifying tier limits
                    subscription, _ = Subscription.objects.get_or_create(organization=org)
                    subscription.status = SubscriptionStatus.UNPAID
                    subscription.save()
                    logger.info(f"[Webhook Border Event] Marked subscription as 'unpaid' for Org {org.name}")

        # Session expired / abandoned (checkout.session.expired)
        elif event_type == "checkout.session.expired":
            session_id = payload_obj.get("id")
            logger.info(f"[Webhook Border Event] Checkout session {session_id} expired without payment.")
