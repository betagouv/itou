import dataclasses
import logging
from typing import ClassVar

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.utils import timezone

from itou.openid_connect.models import OIDConnectState, OIDConnectUserData
from itou.prescribers.models import PrescriberOrganization
from itou.users.enums import IdentityProvider, UserKind
from itou.users.models import User


logger = logging.getLogger(__name__)


class ProConnectState(OIDConnectState):
    data = models.JSONField(verbose_name="données de session", default=dict, blank=True)


@dataclasses.dataclass
class ProConnectUserData(OIDConnectUserData):
    kind: UserKind = UserKind.PROFESSIONAL
    identity_provider: IdentityProvider = IdentityProvider.PRO_CONNECT
    allowed_identity_provider_migration: ClassVar[tuple[IdentityProvider]] = (IdentityProvider.DJANGO,)

    def allow_sub_update(self, user):
        # Only ProConnect may update the sub based on the email.
        # Users may delete the account on MonComptePro (the default identity provider for ProConnect)
        # and create a new one, changing the sub in the process and generating many support tickets.
        # We are confident that the email is enough to identity prescribers and employers.
        # For our admins, we only allow it if user.allow_next_sso_sub_update is True.
        if user.is_itou_staff:
            return False
        return True

    @staticmethod
    def user_info_mapping_dict(user_info: dict):
        return {
            "username": user_info["sub"],
            "first_name": user_info["given_name"],
            "last_name": user_info["usual_name"],
            "email": user_info["email"],
        }

    def join_org(self, user: User, safir: str):
        if not user.is_professional:
            raise ValueError(f"Invalid user kind: {user.kind}")
        try:
            organization = PrescriberOrganization.objects.get(code_safir_pole_emploi=safir)
        except PrescriberOrganization.DoesNotExist:
            logger.warning("Organization with SAFIR %s does not exist. Unable to add user %s.", safir, user)
            raise
        if organization.has_member(user):
            return None
        organization.add_or_activate_membership(user)
        return organization


class ProConnectAuthentication(models.Model):
    """A _temporary_ append-only model that stores metadata about each
    authentication made through ProConnect.

    The goal is to gather statistics about identity providers that do
    or do not implement MFA.

    Should be removed once we force MFA on ProConnect (mid-2026?).
    """

    timestamp = models.DateTimeField(default=timezone.now, db_index=True)
    user_public_id = models.UUIDField(db_index=True)
    amr = ArrayField(models.TextField(), db_index=True)
    idp_id = models.TextField(db_index=True)
