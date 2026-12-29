from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from core.models import (
    Document,
    Organization,
    OrganizationInvitation,
    OrganizationMember,
    OrganizationRole,
    OutboxTask,
    Project,
    Task,
)

User = get_user_model()


def make_user(name):
    return User.objects.create_user(username=name, email=f"{name}@example.com", password="x")


def make_org(name, owner):
    org = Organization.objects.create(name=name, slug=name, owner=owner)
    OrganizationMember.objects.create(organization=org, user=owner, role=OrganizationRole.OWNER)
    return org


class TenantTestCase(APITestCase):
    def setUp(self):
        self.owner = make_user("owner")
        self.admin = make_user("admin")
        self.member = make_user("member")
        self.outsider = make_user("outsider")
        self.org = make_org("org-a", self.owner)
        self.other_org = make_org("org-b", self.outsider)
        self.admin_row = OrganizationMember.objects.create(
            organization=self.org, user=self.admin, role=OrganizationRole.ADMIN
        )
        self.member_row = OrganizationMember.objects.create(
            organization=self.org, user=self.member, role=OrganizationRole.MEMBER
        )
        self.owner_row = OrganizationMember.objects.get(organization=self.org, user=self.owner)
        self.project = Project.objects.create(organization=self.org, name="A")
        self.other_project = Project.objects.create(organization=self.other_org, name="B")

    def call(self, user, method, path, data=None, org=None):
        self.client.force_authenticate(user=user)
        return getattr(self.client, method)(
            path, data, format="json", HTTP_X_ORGANIZATION_ID=str((org or self.org).id)
        )


class MemberApiTests(TenantTestCase):
    url = "/api/org-members/"

    def detail(self, row):
        return f"{self.url}{row.id}/"

    def role_of(self, row):
        return OrganizationMember.objects.get(id=row.id).role

    def test_nobody_can_add_a_membership_directly(self):
        payload = {"organization": str(self.org.id), "user": str(self.outsider.id), "role": "OWNER"}
        for user in (self.outsider, self.member, self.admin, self.owner):
            with self.subTest(user=user.username):
                response = self.call(user, "post", self.url, payload)
                self.assertIn(response.status_code, (403, 405))
        # Same attempt while presenting the attacker's own organization.
        response = self.call(self.outsider, "post", self.url, payload, org=self.other_org)
        self.assertEqual(response.status_code, 405)
        self.assertFalse(
            OrganizationMember.objects.filter(organization=self.org, user=self.outsider).exists()
        )

    def test_only_members_can_read(self):
        self.assertEqual(self.call(self.outsider, "get", self.url).status_code, 403)
        self.assertEqual(self.call(self.outsider, "get", self.detail(self.owner_row)).status_code, 403)
        response = self.call(self.member, "get", self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 3)

    def test_rows_of_another_tenant_are_not_reachable(self):
        for method in ("get", "patch", "delete"):
            with self.subTest(method=method):
                response = self.call(
                    self.outsider, method, self.detail(self.member_row), {"role": "ADMIN"}, org=self.other_org
                )
                self.assertEqual(response.status_code, 404)
        self.assertEqual(self.role_of(self.member_row), "MEMBER")

    def test_member_cannot_change_or_remove(self):
        self.assertEqual(
            self.call(self.member, "patch", self.detail(self.member_row), {"role": "OWNER"}).status_code, 403
        )
        self.assertEqual(self.call(self.member, "delete", self.detail(self.admin_row)).status_code, 403)
        self.assertEqual(self.role_of(self.member_row), "MEMBER")

    def test_admin_can_manage_non_owners(self):
        self.assertEqual(
            self.call(self.admin, "patch", self.detail(self.member_row), {"role": "ADMIN"}).status_code, 200
        )
        self.assertEqual(self.role_of(self.member_row), "ADMIN")
        self.assertEqual(self.call(self.admin, "delete", self.detail(self.member_row)).status_code, 204)

    def test_admin_cannot_grant_owner_or_touch_an_owner(self):
        for row, role in (
            (self.member_row, "OWNER"),
            (self.admin_row, "OWNER"),
            (self.owner_row, "MEMBER"),
        ):
            with self.subTest(target=row.role, role=role):
                response = self.call(self.admin, "patch", self.detail(row), {"role": role})
                self.assertEqual(response.status_code, 403)
        self.assertIn(self.call(self.admin, "delete", self.detail(self.owner_row)).status_code, (400, 403))
        self.assertEqual(self.role_of(self.owner_row), "OWNER")
        self.assertEqual(self.role_of(self.member_row), "MEMBER")

    def test_owner_can_grant_owner_but_the_last_owner_cannot_step_down(self):
        response = self.call(self.owner, "patch", self.detail(self.owner_row), {"role": "MEMBER"})
        self.assertEqual(response.status_code, 400)
        response = self.call(self.owner, "patch", self.detail(self.admin_row), {"role": "OWNER"})
        self.assertEqual(response.status_code, 200)
        response = self.call(self.owner, "patch", self.detail(self.owner_row), {"role": "MEMBER"})
        self.assertEqual(response.status_code, 200)

    def test_patch_cannot_move_a_row_to_another_user_or_tenant(self):
        self.call(
            self.owner,
            "patch",
            self.detail(self.member_row),
            {"organization": str(self.other_org.id), "user": str(self.outsider.id)},
        )
        self.member_row.refresh_from_db()
        self.assertEqual(self.member_row.organization_id, self.org.id)
        self.assertEqual(self.member_row.user_id, self.member.id)


class InvitationRoleTests(TenantTestCase):
    url = "/api/invitations/"

    def setUp(self):
        super().setUp()
        # These tests are about roles, not the FREE member limit.
        Organization.objects.filter(id=self.org.id).update(plan="PRO")

    def test_admin_cannot_invite_an_owner(self):
        response = self.call(self.admin, "post", self.url, {"email": "new@example.com", "role": "OWNER"})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(OrganizationInvitation.objects.exists())
        self.assertFalse(OutboxTask.objects.exists())

    def test_admin_cannot_raise_an_invitation_to_owner(self):
        created = self.call(self.admin, "post", self.url, {"email": "new@example.com", "role": "MEMBER"})
        self.assertEqual(created.status_code, 201)
        response = self.call(self.admin, "patch", f"{self.url}{created.data['id']}/", {"role": "OWNER"})
        self.assertEqual(response.status_code, 403)
        response = self.call(self.admin, "post", self.url, {"email": "new@example.com", "role": "OWNER"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(OrganizationInvitation.objects.get().role, "MEMBER")

    def test_owner_can_invite_an_owner(self):
        response = self.call(self.owner, "post", self.url, {"email": "new@example.com", "role": "OWNER"})
        self.assertEqual(response.status_code, 201)

    def test_unknown_role_is_rejected(self):
        response = self.call(self.owner, "post", self.url, {"email": "new@example.com", "role": "ROOT"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(OrganizationInvitation.objects.exists())

    def test_member_and_outsider_cannot_invite(self):
        for user in (self.member, self.outsider):
            response = self.call(user, "post", self.url, {"email": "new@example.com"})
            self.assertEqual(response.status_code, 403)

    def test_responses_never_contain_the_token(self):
        created = self.call(self.admin, "post", self.url, {"email": "new@example.com", "role": "MEMBER"})
        self.assertEqual(created.status_code, 201)
        detail = f"{self.url}{created.data['id']}/"
        responses = {
            "create": created,
            "list": self.call(self.member, "get", self.url),
            "retrieve": self.call(self.member, "get", detail),
            "update": self.call(self.admin, "patch", detail, {"role": "ADMIN"}),
            "send again": self.call(self.admin, "post", self.url, {"email": "new@example.com"}),
        }
        for name, response in responses.items():
            with self.subTest(name):
                self.assertIn(response.status_code, (200, 201))
                self.assertContains(response, "new@example.com", status_code=response.status_code)
                self.assertNotContains(response, "token", status_code=response.status_code)
                self.assertNotIn(OrganizationInvitation.objects.get().token, response.content.decode())

    def test_admin_cannot_demote_an_owner_through_an_invitation(self):
        response = self.call(self.admin, "post", self.url, {"email": self.owner.email, "role": "MEMBER"})
        self.assertEqual(response.status_code, 400)
        # An invitation that already exists (sent before the person became an Owner).
        OrganizationInvitation.objects.create(
            organization=self.org, email=self.owner.email, role="MEMBER", invited_by=self.admin, token="tok"
        )
        self.call(self.owner, "post", "/api/accept-invitation/", {"token": "tok"})
        self.owner_row.refresh_from_db()
        self.assertEqual(self.owner_row.role, "OWNER")


class BillingReadTests(TenantTestCase):
    urls = ("/api/billing/subscription/", "/api/billing/project-usage/")

    def test_only_members_can_read(self):
        for url in self.urls:
            with self.subTest(url=url):
                self.assertEqual(self.call(self.outsider, "get", url).status_code, 403)
                for user in (self.owner, self.admin, self.member):
                    self.assertEqual(self.call(user, "get", url).status_code, 200)

    def test_missing_or_malformed_header_is_a_client_error(self):
        self.client.force_authenticate(user=self.owner)
        for url in self.urls:
            self.assertEqual(self.client.get(url).status_code, 400)
            self.assertEqual(self.client.get(url, HTTP_X_ORGANIZATION_ID="nope").status_code, 400)


class ProjectRbacTests(TenantTestCase):
    def test_member_can_create_and_read_but_not_edit_or_delete(self):
        url = f"/api/projects/{self.project.id}/"
        self.assertEqual(self.call(self.member, "post", "/api/projects/", {"name": "New"}).status_code, 201)
        self.assertEqual(self.call(self.member, "get", url).status_code, 200)
        self.assertEqual(self.call(self.member, "patch", url, {"name": "X"}).status_code, 403)
        self.assertEqual(self.call(self.member, "put", url, {"name": "X"}).status_code, 403)
        self.assertEqual(self.call(self.member, "delete", url).status_code, 403)

    def test_admin_and_owner_can_edit_and_delete(self):
        for user in (self.admin, self.owner):
            project = Project.objects.create(organization=self.org, name="tmp")
            url = f"/api/projects/{project.id}/"
            self.assertEqual(self.call(user, "patch", url, {"name": "X"}).status_code, 200)
            self.assertEqual(self.call(user, "delete", url).status_code, 204)


class CrossTenantWorkspaceTests(TenantTestCase):
    def test_outsider_is_refused_everywhere(self):
        for path in ("projects", "tasks", "documents", "invitations"):
            with self.subTest(path=path):
                self.assertEqual(self.call(self.outsider, "get", f"/api/{path}/").status_code, 403)
                self.assertEqual(self.call(self.outsider, "post", f"/api/{path}/", {}).status_code, 403)

    def test_other_tenants_rows_are_not_reachable_from_own_org(self):
        task = Task.objects.create(organization=self.org, project=self.project, title="t")
        doc = Document.objects.create(organization=self.org, project=self.project, title="d")
        for url in (
            f"/api/projects/{self.project.id}/",
            f"/api/tasks/{task.id}/",
            f"/api/documents/{doc.id}/",
        ):
            for method in ("get", "patch", "delete"):
                with self.subTest(url=url, method=method):
                    response = self.call(self.outsider, method, url, {}, org=self.other_org)
                    self.assertEqual(response.status_code, 404)

    def test_task_and_document_project_must_belong_to_the_organization(self):
        for path, model in (("tasks", Task), ("documents", Document)):
            with self.subTest(path=path):
                bad = {"title": "x", "project": str(self.other_project.id)}
                self.assertEqual(self.call(self.member, "post", f"/api/{path}/", bad).status_code, 400)
                self.assertFalse(model.objects.exists())

                good = {"title": "x", "project": str(self.project.id)}
                created = self.call(self.member, "post", f"/api/{path}/", good)
                self.assertEqual(created.status_code, 201)
                response = self.call(
                    self.member, "patch", f"/api/{path}/{created.data['id']}/", {"project": str(self.other_project.id)}
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(model.objects.get().project_id, self.project.id)

    def test_task_assignee_must_be_a_member_of_the_organization(self):
        def body(user):
            return {"title": "x", "project": str(self.project.id), "assignee": user and str(user.id)}

        self.assertEqual(self.call(self.member, "post", "/api/tasks/", body(self.outsider)).status_code, 400)
        self.assertFalse(Task.objects.exists())

        created = self.call(self.member, "post", "/api/tasks/", body(self.admin))
        self.assertEqual(created.status_code, 201)
        url = f"/api/tasks/{created.data['id']}/"
        self.assertEqual(self.call(self.member, "patch", url, {"assignee": str(self.outsider.id)}).status_code, 400)
        self.assertEqual(Task.objects.get().assignee, self.admin)
        self.assertEqual(self.call(self.member, "patch", url, {"assignee": None}).status_code, 200)

    def test_task_of_a_former_member_can_still_be_edited(self):
        task = Task.objects.create(
            organization=self.org, project=self.project, title="t", assignee=self.outsider
        )
        response = self.call(self.member, "patch", f"/api/tasks/{task.id}/", {"status": "done"})
        self.assertEqual(response.status_code, 200)
