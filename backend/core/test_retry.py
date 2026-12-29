import smtplib
from unittest.mock import patch

from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.test import TestCase

from core.models import Organization
from core.tasks import send_invitation_email_task, send_subscription_welcome_email


class RetryTests(TestCase):
    def test_failed_emails_are_retried_after_a_fixed_60_seconds(self):
        owner = get_user_model().objects.create_user(username="o", email="o@example.com", password="x")
        org = Organization.objects.create(name="Org", slug="org", owner=owner)
        invitation = dict(email="p@example.com", organization_name="Org", accept_url="u", sender_email="s", role="MEMBER")
        for task, kwargs in (
            (send_invitation_email_task, invitation),
            (send_subscription_welcome_email, {"organization_id": str(org.id)}),
        ):
            for retries in range(3):
                with self.subTest(task=task.name, retries=retries):
                    task.push_request(id="t", args=(), kwargs=kwargs, retries=retries, called_directly=False)
                    try:
                        with patch("core.tasks.send_mail", side_effect=smtplib.SMTPException("down")), patch(
                            "celery.canvas.Signature.apply_async"
                        ), self.assertRaises(Retry) as caught:
                            task.run(**kwargs)
                    finally:
                        task.pop_request()
                    self.assertEqual(caught.exception.when, 60)
