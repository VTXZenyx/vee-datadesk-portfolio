"""Capabilities: what each employee account may do in its company workspace.

Small businesses use two account types: an owner (everything, including managing employees)
and employees, whose capabilities the owner chooses. The original single-responsibility roles
(operator, reviewer, publisher, steward) keep fixed capability sets so existing accounts and
records stay valid without migration.

Independent approval is not a capability that can be switched off: whoever authored or
submitted a revision can never approve it (services.review and a database trigger enforce it).
"""
from django.conf import settings
from django.core.exceptions import PermissionDenied

from .models import Membership

CAPABILITIES = {
    "view": "View and search products",
    "create": "Create products",
    "edit": "Edit drafts",
    "verify": "Verify technical facts",
    "submit": "Submit records for review",
    "approve": "Approve records (never their own work)",
    "export": "Export approved records for customers",
    "export_internal": "Export internal workbooks",
    "import": "Import data and supplier sources",
    "propose_knowledge": "Propose business knowledge",
    "approve_knowledge": "Approve business knowledge (never their own proposals)",
    "view_restricted": "View restricted information (internal cost)",
    "manage": "Manage employees and settings",
}
FIXED = {
    "operator": {"view", "create", "edit", "verify", "submit", "propose_knowledge"},
    "reviewer": {"view", "approve", "view_restricted"},
    "publisher": {"export"},
    "steward": {"view", "create", "edit", "verify", "submit", "export", "export_internal", "import",
                "propose_knowledge", "approve_knowledge", "view_restricted"},
    "owner": set(CAPABILITIES),
}
EMPLOYEE_DEFAULT = ("view", "create", "edit", "verify", "submit", "export", "import", "propose_knowledge")
PRESETS = {
    "Product data employee": EMPLOYEE_DEFAULT,
    "Reviewer": ("view", "approve", "view_restricted", "approve_knowledge"),
    "Sales export only": ("export",),
}


def capabilities(membership):
    if membership.role == "employee":
        caps = {c for c in membership.capabilities if c in CAPABILITIES}
        # An export-only account (sales) sees approved, customer-visible information only; "view"
        # (drafts, internal fields, review queue) comes with working on records (review M1).
        if caps - {"export", "view"} or not caps:
            caps.add("view")
        return caps
    return set(FIXED.get(membership.role, ()))


def memberships(user):
    """The memberships this deployment serves. With DATADESK_WORKSPACE set (one customer per
    database, D-68) any other workspace in the database is unreachable from the web app."""
    found = Membership.objects.filter(user=user)
    if settings.DATADESK_WORKSPACE:
        found = found.filter(workspace__name=settings.DATADESK_WORKSPACE)
    return found


def membership(user, workspace):
    if not user.is_authenticated or not user.is_active:
        raise PermissionDenied()
    found = memberships(user).filter(workspace_id=workspace).first()
    if found is None or found.role not in Membership.ROLES:
        raise PermissionDenied()
    return found


def caps(user, workspace):
    return capabilities(membership(user, workspace))


def can(user, workspace, capability):
    try:
        return capability in caps(user, workspace)
    except PermissionDenied:
        return False


def require(user, workspace, capability):
    if capability not in caps(user, workspace):
        raise PermissionDenied()
