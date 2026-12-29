import uuid

from rest_framework import exceptions, permissions
from core.models import OrganizationMember, OrganizationRole

class HasOrganizationRole(permissions.BasePermission):
    """
    Base permission class to check if a user holds the required role within a specific organization.
    """
    allowed_roles = []

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False

        # Extract org_id from URL kwargs or request headers
        org_id = view.kwargs.get("org_id") or request.headers.get("X-Organization-ID")
        try:
            uuid.UUID(str(org_id))
        except ValueError:
            raise exceptions.ValidationError(
                {"detail": "A valid X-Organization-ID header is required."}
            )

        # Query the user's membership and role in the specified organization
        membership = OrganizationMember.objects.filter(
            organization_id=org_id,
            user=request.user
        ).first()

        if not membership:
            return False

        # Cache the membership record on the request object for downstream views to prevent redundant queries
        request.org_membership = membership
        return membership.role in self.allowed_roles


class IsOrganizationMember(HasOrganizationRole):
    """General member tier: Accessible by OWNER, ADMIN, and MEMBER roles."""
    allowed_roles = [
        OrganizationRole.OWNER, 
        OrganizationRole.ADMIN, 
        OrganizationRole.MEMBER
    ]


class IsOrganizationAdmin(HasOrganizationRole):
    """Admin tier: Restricted to OWNER and ADMIN roles for modifying resources."""
    allowed_roles = [
        OrganizationRole.OWNER, 
        OrganizationRole.ADMIN
    ]


class IsOrganizationOwner(HasOrganizationRole):
    """Owner tier: Restricted exclusively to OWNER for sensitive operations (e.g., deleting workspace, transferring ownership, billing)."""
    allowed_roles = [
        OrganizationRole.OWNER
    ]


def ensure_can_assign_role(membership, role):
    """Only an Owner may hand out the OWNER role."""
    if role == OrganizationRole.OWNER and membership.role != OrganizationRole.OWNER:
        raise exceptions.PermissionDenied("Only a Workspace Owner can grant the OWNER role.")
