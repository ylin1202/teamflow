import uuid

from rest_framework import serializers
from core.models import OrganizationMember, OrganizationInvitation, Project, Task, Document, User


class UserSimpleSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "email", "username"]


class ProjectSerializer(serializers.ModelSerializer):
    class Meta:
        model = Project
        fields = ["id", "name", "description", "created_at", "updated_at"]
        read_only_fields = ["id", "created_at", "updated_at"]
    

class OrganizationMemberSerializer(serializers.ModelSerializer):
    # Expose user_email and email aliases for frontend convenience and backward compatibility
    user_email = serializers.EmailField(source="user.email", read_only=True)
    email = serializers.EmailField(source="user.email", read_only=True)

    class Meta:
        model = OrganizationMember
        fields = ["id", "organization", "user", "user_email", "email", "role", "created_at"]
        read_only_fields = ["organization", "user"]


class OrganizationInvitationSerializer(serializers.ModelSerializer):
    # The token is left out on purpose: only the invited person gets it, by email.
    class Meta:
        model = OrganizationInvitation
        fields = ["id", "organization", "email", "role", "invited_by", "is_accepted", "expires_at", "created_at"]
        read_only_fields = ["organization", "invited_by", "is_accepted", "expires_at"]
        

class SameOrganizationProjectMixin:
    """Rejects a project that belongs to a different organization than the request."""

    def validate_project(self, project):
        org_id = self.context["request"].headers.get("X-Organization-ID")
        # Same message as an unknown id, so other tenants' projects cannot be probed.
        if uuid.UUID(org_id) != project.organization_id:
            raise serializers.ValidationError(f'Invalid pk "{project.pk}" - object does not exist.')
        return project


class TaskSerializer(SameOrganizationProjectMixin, serializers.ModelSerializer):
    class Meta:
        model = Task
        fields = ["id", "project", "organization", "title", "description", "status", "assignee", "created_at", "updated_at"]
        read_only_fields = ["organization"]

    def validate_assignee(self, user):
        org_id = self.context["request"].headers.get("X-Organization-ID")
        if user and not OrganizationMember.objects.filter(organization_id=org_id, user=user).exists():
            # Same message as an unknown id, so users of other tenants cannot be probed.
            raise serializers.ValidationError(f'Invalid pk "{user.pk}" - object does not exist.')
        return user


class DocumentSerializer(SameOrganizationProjectMixin, serializers.ModelSerializer):
    class Meta:
        model = Document
        fields = ["id", "project", "organization", "title", "content", "created_by", "created_at", "updated_at"]
        read_only_fields = ["organization"]