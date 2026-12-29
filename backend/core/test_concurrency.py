"""Concurrency tests against real MySQL and Redis, one connection per thread."""
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase
from rest_framework.test import APIClient

from core.models import Organization, OrganizationInvitation, OrganizationMember, Project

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
