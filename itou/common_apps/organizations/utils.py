def get_org_admins(organizations, user=None):
    """This function excludes the given user from its org admins if given.

    Returns a dict of User: Organization.

    The organizations param should be taken from `request.organizations`, so:

        get_org_admins(getattr(request, 'organizations', None), request.user)

    should be what you need.
    """
    admins = {}
    if organizations:
        for organization in organizations:
            org_admins_memberships = organization.memberships.filter(is_admin=True)
            for admin_membership in org_admins_memberships:
                if admin_membership.user != user:
                    admins[admin_membership.user] = organization
    return admins


def get_admin_organizations(organizations, user):
    """Return the organizations (taken from `request.organizations`) the given user is an admin of."""
    return [
        organization
        for organization in organizations or []
        if organization.memberships.filter(user=user, is_admin=True).exists()
    ]


def get_members_organizations(organizations, exclude_user=None):
    """Return a dict of user_id: [organizations] for the active members of the given organizations."""
    members_organizations = {}
    for organization in organizations or []:
        for user_id in organization.memberships.values_list("user_id", flat=True):
            if exclude_user is None or user_id != exclude_user.pk:
                members_organizations.setdefault(user_id, []).append(organization)
    return members_organizations
