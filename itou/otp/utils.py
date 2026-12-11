from django.conf import settings
from django.db import transaction

from itou.common_apps.organizations.utils import get_admin_organizations, get_members_organizations
from itou.companies.models import CompanyMembership
from itou.otp.models import ItouStaticDevice, ItouStaticToken, ItouTOTPDevice, ResetRequest
from itou.prescribers.models import PrescriberMembership


FAKE_DEVICE_MODEL = "fake-for-external-totp-device"
STATIC_DEVICE_BACKUP_CODE_NAME = "backup-code"
# Session variable containing the name of the device the user just enrolled when enabling 2FA. Used to display a
# one-time dismissable alert on the dashboard.
JUST_ENROLLED_DEVICE_NAME_SESSION_KEY = "otp_just_enrolled_device_name"


def get_user_devices(user):
    return sorted(
        ItouTOTPDevice.objects.filter(user=user, disabled_at=None),
        key=lambda device: device.name,
    )


def verify_token_for_user(user, otp_token):
    """Return the user's device that validates `otp_token`, or None.

    django_otp's `verify_token` increments the per-device throttle counter of
    every device it fails on. Since we cannot know upfront which device produced
    the code, we try each one. But a correct code would then penalise every
    device tried before the match. We roll back that collateral increment on
    those earlier devices, preserving their genuine prior failures.

    Devices are locked with `select_for_update()` so a concurrent verification
    attempt cannot interleave with the throttle read/rollback (lost update).
    """
    with transaction.atomic():
        devices = (
            ItouTOTPDevice.objects.filter(user=user, disabled_at=None)
            .select_for_update()
            .order_by("name")  # deterministic lock order
        )
        tried = []
        for device in devices:
            prev_count, prev_timestamp = (device.throttling_failure_count, device.throttling_failure_timestamp)
            if device.verify_token(otp_token):
                # Roll back the collateral increment on every earlier (failed) device
                ItouTOTPDevice.objects.bulk_update(tried, ["throttling_failure_count", "throttling_failure_timestamp"])
                return device
            device.throttling_failure_count = prev_count
            device.throttling_failure_timestamp = prev_timestamp
            tried.append(device)
        return None


def create_otp_backup_code(user) -> str:
    device, _ = ItouStaticDevice.objects.get_or_create(
        user=user,
        defaults={"name": STATIC_DEVICE_BACKUP_CODE_NAME},
    )
    clear_code, _ = ItouStaticToken.objects.create(device)
    return clear_code


def user_is_concerned_by_otp(user):
    """Whether 2FA applies to this user, regardless of whether they have already
    verified in the current session (unlike `require_otp`, which short-circuits on
    `is_verified()`). Assumes an authenticated itou user."""
    if user.is_itou_staff and settings.REQUIRE_OTP_FOR_STAFF:
        return True

    if user.is_professional and _require_otp_for_pro(user):
        return True

    return False


def user_uses_external_mfa(user):
    """Whether the current session was verified by the identity provider's own MFA.

    See `create_placeholder_for_external_totp_device()`.
    Only meaningful for the request user after OTPMiddleware.
    """
    return isinstance(getattr(user, "otp_device", None), ExternalTOTPDevice)


def user_can_enroll_otp_device(user):
    """Whether our own 2FA applies to this user and the identity provider does not already
    handle it: enrolling a device is useful."""
    if user_uses_external_mfa(user):
        return False
    return (user.is_itou_staff and settings.REQUIRE_OTP_FOR_STAFF) or (
        user.is_professional and settings.REQUIRE_MFA_FOR_PROS
    )


def user_can_manage_otp_devices(user):
    """Same as `user_can_enroll_otp_device`, plus at least one device to see, use or delete."""
    return user_can_enroll_otp_device(user) and ItouTOTPDevice.objects.filter(user=user, disabled_at=None).exists()


def require_otp(user):
    if not user.is_authenticated:
        return False

    # openid_connect can connect users from models but is_verified is set by otp middleware
    if hasattr(user, "is_verified") and user.is_verified():  # user has already authenticated with MFA
        return False

    if getattr(user, "is_hijacked", False):
        return False

    return user_is_concerned_by_otp(user)


def _require_otp_for_pro(user):
    assert user.is_professional
    if not settings.REQUIRE_MFA_FOR_PROS:
        return False
    # We tested the enrollment flow on some users who were not yet in
    # the targeted batches that we check below. If they have enrolled
    # a device, we should require them to use it.
    if ItouTOTPDevice.objects.filter(user=user, disabled_at=None).exists():
        return True

    # We set up a very small pool in June when we started our own 2FA
    # implementation.
    org_ids = set(
        PrescriberMembership.objects.active().filter(user_id=user.id).values_list("organization_id", flat=True)
    )
    if org_ids & settings.REQUIRE_MFA_ON_ORGANIZATION_IDS:
        return True
    company_ids = set(CompanyMembership.objects.active().filter(user_id=user.id).values_list("company_id", flat=True))
    if company_ids & settings.REQUIRE_MFA_ON_COMPANY_IDS:
        return True

    # And now we start rolling out on more users.
    all_ids = org_ids | company_ids
    if not all_ids:
        # ItouCurrentOrganizationMiddleware logs out the user if they
        # do not have any membership, no need to enforce MFA.
        return False
    # Use the id of companies/organizations (and not the user id) so
    # that colleagues of the same company/org can help each other.
    base_id = min(all_ids)
    return settings.REQUIRE_MFA_FOR_PROS_BATCH > base_id % 10


def create_placeholder_for_external_totp_device(user):
    """When a user connects through ProConnect with MFA, we do not
    want to ask again for our own MFA process. Instead, we create a
    fake TOTPDevice that is seen by django_otp but is invisible from
    the user.
    """
    return ExternalTOTPDevice(user.id)


def load_placeholder_for_external_totp_device(persistent_id):
    """Load placeholder from session.

    See `create_placeholder_for_external_totp_device` for further
    details.
    """
    try:
        model_label, user_id = persistent_id.split("/")
        user_id = int(user_id)
    except ValueError:  # unexpected format, should not happen
        return None
    if model_label != FAKE_DEVICE_MODEL:
        return None
    return ExternalTOTPDevice(user_id)


class ExternalTOTPDevice:
    """This placeholder is a session-only marker: verification already happened on ProConnect's side."""

    # Read by django_otp's OTPMiddleware, which ignores unconfirmed devices since django-otp 1.7.5
    confirmed = True

    def __init__(self, user_id: int):
        self.user_id = user_id

    @property
    def persistent_id(self):
        return f"{FAKE_DEVICE_MODEL}/{self.user_id}"


def get_reset_requests_managed_by(user, organizations):
    """Return the reset requests the given user can manage as an organization admin.

    Returns a tuple (queryset, members_organizations) where members_organizations is a dict
    of user_id: [organizations] restricted to the organizations the user is an admin of.
    The queryset is None if the user is not an admin of any of the given organizations.

    The organizations param should be taken from `request.organizations`.
    """
    admin_organizations = get_admin_organizations(organizations, user)
    if not admin_organizations:
        return None, {}
    members_organizations = get_members_organizations(admin_organizations, exclude_user=user)
    reset_requests = ResetRequest.objects.filter(user_id__in=members_organizations.keys()).select_related("user")
    return reset_requests, members_organizations
