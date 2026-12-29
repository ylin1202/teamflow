"""Shared helpers for tests that go through the real webhook endpoint."""
import hashlib
import hmac
import json
import time

from django.conf import settings
from django.test import Client

from core.services.stripe_service import redis_client


def clear_event_locks():
    for key in redis_client.scan_iter("lock:stripe_event:*"):
        redis_client.delete(key)


def line_items(price_id):
    return {"data": [{"price": {"id": price_id}}]}


def checkout_event(event_id, org, **session):
    return {
        "id": event_id,
        "object": "event",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": f"cs_{event_id}",
                "payment_status": "paid",
                "customer": org.stripe_customer_id,
                "client_reference_id": str(org.id),
                "metadata": {"organization_id": str(org.id)},
                **session,
            }
        },
    }


def post_webhook(event, secret=None):
    """Send an event signed as Stripe would, with the configured secret by default."""
    body = json.dumps(event)
    timestamp = int(time.time())
    signature = hmac.new(
        (secret or settings.STRIPE_WEBHOOK_SECRET).encode(), f"{timestamp}.{body}".encode(), hashlib.sha256
    ).hexdigest()
    return Client(raise_request_exception=False).post(
        "/webhooks/stripe/",
        data=body,
        content_type="application/json",
        HTTP_STRIPE_SIGNATURE=f"t={timestamp},v1={signature}",
    )
