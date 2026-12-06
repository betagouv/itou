import enum
import logging
import uuid

from django.conf import settings
from django.db import models, transaction
from django.db.models import Prefetch, Q
from django.forms import ValidationError
from django.utils import timezone

from itou.emails.utils import get_email_message
from itou.users.enums import UserKind


logger = logging.getLogger("itou.members")


class OrganizationKind(enum.StrEnum):
    """str must match memberships' organization through field"""

    COMPANY = "company"
    PRESCRIBER_ORGANIZATION = "organization"
    INSTITUTION = "institution"


class OrganizationQuerySet(models.QuerySet):
    """
    Common methods used by Company, PrescriberOrganization and Institution models query sets.
    """

    def prefetch_active_memberships(self):
        membership_model = self.model.members.through
        qs = membership_model.objects.select_related("user").order_by("-is_admin", "joined_at")
        return self.prefetch_related(Prefetch("memberships", queryset=qs))


class OrganizationAbstract(models.Model):
    """
    Base model for Company, Prescriber Organization and Institution models.
    """

    ORGANIZATION_KIND = None

    name = models.CharField(verbose_name="nom", max_length=255)
    created_at = models.DateTimeField(verbose_name="date de création", default=timezone.now)
    updated_at = models.DateTimeField(verbose_name="date de modification", auto_now=True)

    # This unique ID is supposed to used as a globally unique reference and should never be changed,
    # if the organization is supposed to be the same (even in the case of a change of address or SIRET)
    # It is meant to be the exposed ID of our organizations for external clients, such as in our APIs.
    # This enables us to keep our internal primary key opaque and independent from any external logic.
    uid = models.UUIDField(db_index=True, default=uuid.uuid4, unique=True)

    active_members_email_reminder_last_sent_at = models.DateTimeField(
        null=True,
        verbose_name="date d'envoi du dernier rappel pour vérifier les membres actifs",
    )
    automatic_geocoding_update = models.BooleanField(
        verbose_name="recalculer le geocoding",
        help_text="Si cette case est cochée, les coordonnées géographiques seront mises à jour si l'adresse est "
        "correctement renseignée dans le formulaire d'admin.",
        default=True,
    )

    # Child class should have a "members" attribute, for example:
    # members = models.ManyToManyField(
    #     settings.AUTH_USER_MODEL,
    #     verbose_name="membres",
    #     through="PrescriberMembership",
    #     blank=True,
    #     through_fields=("organization", "user"),
    # )
    objects = OrganizationQuerySet.as_manager()

    class Meta:
        abstract = True

    def __str__(self):
        return f"{self.name}"

    def has_member(self, user):
        return self.active_members.filter(pk=user.pk).exists()

    def has_admin(self, user):
        return self.active_admin_members.filter(pk=user.pk).exists()

    def expire_invitations(self, user):
        expired_invit_to_user = self.invitations.pending().filter(email=user.email).update(validity_days=0)
        context = {
            "org_model": self._meta.label,
            "org_id": self.pk,
            "user_id": user.pk,
        }
        logger.info(
            "Expired %(expired)d invitations to %(org_model)s %(org_id)d for user_id=%(user_id)d.",
            {
                **context,
                "expired": expired_invit_to_user,
            },
        )
        expired_invit_from_user = self.invitations.pending().filter(sender=user).update(validity_days=0)
        logger.info(
            "Expired %(expired)d invitations to %(org_model)s %(org_id)d from user_id=%(user_id)d.",
            {
                **context,
                "expired": expired_invit_from_user,
            },
        )

    def add_or_activate_membership(self, user, *, force_admin=None):
        membership_model = self.members.through
        is_only_active_member = not self.memberships.exists()
        should_be_admin = is_only_active_member if force_admin is None else force_admin
        try:
            membership = membership_model.include_inactive.get(user=user, **{self.members.source_field_name: self})
        except membership_model.DoesNotExist:
            membership = self.memberships.create(user=user, is_admin=should_be_admin)
            action = "Creating"
        else:
            action = "Reactivating"
            membership.is_active = True
            membership.is_admin = should_be_admin
            membership.joined_at = timezone.now()
            membership.save(update_fields=["is_active", "is_admin", "joined_at", "updated_at"])
        self.expire_invitations(user)
        logger.info(
            "%(action)s %(membership)s of organization_id=%(organization_id)d "
            "for user_id=%(user_id)d is_admin=%(is_admin)s.",
            {
                "action": action,
                "membership": membership_model._meta.label,
                "organization_id": self.pk,
                "user_id": user.pk,
                "is_admin": membership.is_admin,
            },
        )
        if membership.is_admin:
            self.add_admin_email(membership.user).send()
        return membership

    def deactivate_membership(self, membership, *, updated_by):
        """
        Deleting the membership was a possibility but we would have lost
        the member activity history. We need it to show to other members
        which job applications this user was managing before leaving the organization.
        """
        membership_organization_id = getattr(membership, f"{self.members.source_field_name}_id")
        if membership_organization_id != self.pk:
            raise ValueError(
                f"Cannot deactivate users from other organizations. {membership_organization_id=} {self.pk=}."
            )
        was_admin = membership.is_admin
        membership.is_active = False
        # If this member is invited again, he should no still be an administrator.
        # Remove admin rights as a precaution.
        membership.is_admin = False
        membership.updated_by = updated_by
        membership.save(update_fields=["is_active", "is_admin", "updated_by", "updated_at"])
        self.expire_invitations(membership.user)
        self.member_deactivation_email(membership.user).send()
        logger.info(
            "User %(updated_by)s deactivated %(membership)s of organization_id=%(organization_id)d "
            "for user_id=%(user_id)d is_admin=%(is_admin)s.",
            {
                "updated_by": updated_by.pk,
                "membership": self.members.through._meta.label,
                "organization_id": self.pk,
                "user_id": membership.user_id,
                "is_admin": was_admin,
            },
        )

    def set_admin_role(self, membership, admin, *, updated_by):
        membership_organization_id = getattr(membership, f"{self.members.source_field_name}_id")
        if membership_organization_id != self.pk:
            raise ValueError(
                f"Cannot set admin role for other organizations. {membership_organization_id=} {self.pk=}."
            )
        membership.is_admin = admin
        membership.updated_by = updated_by
        membership.save(update_fields=["is_admin", "updated_by", "updated_at"])
        logger.info(
            "User %(updated_by)s set admin role for %(membership)s of organization_id=%(organization_id)d: "
            "user_id=%(user_id)d is_admin=%(is_admin)s.",
            {
                "updated_by": updated_by.pk,
                "membership": self.members.through._meta.label,
                "organization_id": self.pk,
                "user_id": membership.user_id,
                "is_admin": admin,
            },
        )
        if admin:
            self.add_admin_email(membership.user).send()
        else:
            self.remove_admin_email(membership.user).send()

    @property
    def active_members(self):
        memberships = self.memberships.all()
        return MembershipQuerySet.to_users_qs(memberships=memberships)

    @property
    def active_admin_members(self):
        memberships = self.memberships.admin()
        return MembershipQuerySet.to_users_qs(memberships=memberships)

    @property
    def display_name(self):
        return self.name

    @property
    def has_members(self):
        return self.active_members.exists()

    #### Emails ####
    def get_documentation_link(self):
        return None

    def add_admin_email(self, user):
        """
        Tell a member he is an administrator now.
        """
        to = [user.email]
        subject = "common/emails/add_admin_email_subject.txt"
        body = "common/emails/add_admin_email_body.md"
        documentation_link = self.get_documentation_link()
        context = {"structure": self, "documentation_link": documentation_link, "user": user}

        return get_email_message(to, context, subject, body)

    def auto_admin_attribution_email(self, user):
        """
        Tell a member he has been automatically assigned the admin role
        because the organization had no active administrator.
        """
        to = [user.email]
        context = {"structure": self, "user": user, "documentation_link": self.get_documentation_link()}
        subject = "common/emails/auto_admin_attribution_email_subject.txt"
        body = "common/emails/auto_admin_attribution_email_body.md"
        return get_email_message(to, context, subject, body)

    def remove_admin_email(self, user):
        """
        Tell a member he is no longer an administrator.
        """
        to = [user.email]
        context = {"structure": self, "user": user}
        subject = "common/emails/remove_admin_email_subject.txt"
        body = "common/emails/remove_admin_email_body.md"
        return get_email_message(to, context, subject, body)

    def member_deactivation_email(self, user):
        """
        Tell a user he is no longer a member of this organization.
        """
        to = [user.email]
        context = {"structure": self, "user": user}
        subject = "common/emails/member_deactivation_email_subject.txt"
        body = "common/emails/member_deactivation_email_body.md"
        return get_email_message(to, context, subject, body)

    @property
    def organization_switch_key(self):
        return f"{self.ORGANIZATION_KIND.name}-{self.pk}"

    @property
    def icon(self):
        match self.ORGANIZATION_KIND:
            case OrganizationKind.PRESCRIBER_ORGANIZATION:
                return "ri-home-smile-line"
            case OrganizationKind.COMPANY:
                return "ri-community-line"
            case OrganizationKind.INSTITUTION:
                return "ri-government-line"

    @property
    def member_kind_display(self):
        match self.ORGANIZATION_KIND:
            case OrganizationKind.PRESCRIBER_ORGANIZATION:
                if self.is_authorized:
                    return "prescripteur habilité"
                return "orienteur"
            case OrganizationKind.COMPANY:
                return "employeur"
            case OrganizationKind.INSTITUTION:
                return "institutionnel"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        # Avoid a circular import: the universal search index reads the organisation models.
        from itou.universal_search.index import refresh_organization  # noqa: PLC0415

        # Why: the universal search finds organisations by name in its own index, kept in step at once
        transaction.on_commit(lambda: refresh_organization(self))


class MembershipQuerySet(models.QuerySet):
    @property
    def active_lookup(self):
        return Q(is_active=True)

    @property
    def admin_lookup(self):
        # Active or inactive admins
        return Q(is_admin=True, user__is_active=True)

    def active(self):
        """
        * user.is_active: user is able to do something on the platform.
        * user.membership.is_active: is a member of this structure.
        """
        return self.filter(user__is_active=True).filter(self.active_lookup)

    def inactive(self):
        return self.filter(user__is_active=True).exclude(self.active_lookup)

    def admin(self):
        return self.filter(self.admin_lookup)

    @staticmethod
    def to_users_qs(memberships):
        """
        Return a User QuerySet. Useful to iterate over User objects instead of Membership ones.
        """
        user_field = memberships.model._meta.get_field("user")
        remote_field_lookup = user_field.remote_field.name  # for exemple "companymemberships"
        return user_field.related_model.objects.filter(**{f"{remote_field_lookup}__in": memberships})


class ActiveMembershipManager(models.Manager.from_queryset(MembershipQuerySet)):
    def get_queryset(self):
        return super().get_queryset().active()


MEMBERSHIP_FUNCTION_MAX_LENGTH = 150


class MembershipAbstract(models.Model):
    """
    Abstract class to handle memberships.
    Inherit from it to create an intermediary model between `User` and another model.
    Example: itou.prescribers.models.PrescriberMembership

    The child model should implement the following elements:
    ```
    related_model = models.ForeignKey(MyModel, on_delete=models.CASCADE)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="updated_membershipmodel_set",
        null=True,
        on_delete=models.RESTRICT,  # For traceability and accountability
        verbose_name="mis à jour par",
    )

    class Meta:
        unique_together = ("user_id", "related_model_id")
    ```

    `updated_by` was meant to track significant changes (`is_admin`, `is_active`), and is deliberately left untouched
    for other changes (e.g. when a member edits their own `function`).
    It is an unsatisfying audit trail: it only keeps the last author, without the change itself nor its date
    (`updated_at` follows every change).
    It should probably be removed.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    joined_at = models.DateTimeField(verbose_name="date d'adhésion", default=timezone.now)
    is_admin = models.BooleanField(verbose_name="administrateur", default=False)
    is_active = models.BooleanField("rattachement actif", default=True)
    created_at = models.DateTimeField(verbose_name="date de création", default=timezone.now)
    updated_at = models.DateTimeField(verbose_name="date de modification", auto_now=True)

    objects = ActiveMembershipManager()
    include_inactive = MembershipQuerySet.as_manager()

    class Meta:
        abstract = True

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        cls.user.field.remote_field.limit_choices_to = {"kind": UserKind.PROFESSIONAL}

    def clean(self, *args, **kwargs):
        super().clean()
        if getattr(self, "user", None) and not self.user.is_professional:
            raise ValidationError(f"L'utilisateur d'un {self.__class__.__name__} doit être un professionnel")

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)
