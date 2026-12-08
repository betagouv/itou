import functools
import string

import factory
import factory.fuzzy
from django.conf import settings
from django.utils import timezone

from itou.common_apps.address.departments import department_from_postcode
from itou.prescribers.enums import (
    PrescriberAuthorizationLogSource,
    PrescriberAuthorizationStatus,
    PrescriberOrganizationKind,
)
from itou.prescribers.models import PrescriberAuthorizationLog, PrescriberMembership, PrescriberOrganization
from tests.users.factories import ItouStaffFactory, PrescriberFactory
from tests.utils.factory_boy import AutoNowOverrideMixin
from tests.utils.testing import create_fake_postcode


class PrescriberOrganizationFactory(factory.django.DjangoModelFactory):
    """Returns a PrescriberOrganization() object."""

    class Meta:
        model = PrescriberOrganization
        skip_postgeneration_save = True

    class Params:
        authorized = factory.Trait(
            kind=factory.fuzzy.FuzzyChoice(
                [kind for kind in PrescriberOrganizationKind if kind != PrescriberOrganizationKind.OTHER]
            ),
            authorization_status=PrescriberAuthorizationStatus.VALIDATED,
        )
        with_membership = factory.Trait(
            membership=factory.RelatedFactory(
                "tests.prescribers.factories.PrescriberMembershipFactory", "organization"
            ),
        )
        with_pending_authorization = factory.Trait(
            authorized=True,
            authorization_status=PrescriberAuthorizationStatus.NOT_SET,
        )
        not_in_territorial_experimentation = factory.Trait(
            post_code=factory.LazyFunction(
                functools.partial(
                    create_fake_postcode,
                    ignore=[
                        *settings.AFPA_DEPARTMENTS,
                        *settings.MON_RECAP_BANNER_DEPARTMENTS,
                    ],
                )
            )
        )
        france_travail = factory.Trait(
            kind=PrescriberOrganizationKind.FT,
            code_safir_pole_emploi=factory.fuzzy.FuzzyText(length=5, chars=string.digits),
            authorized=True,
        )

        for_snapshot = factory.Trait(
            uid="0260ad4f-2008-48bd-88cc-b41c0211e219",
            name="Pres. Org.",
            address_line_1="39 rue d'Artois",
            kind=PrescriberOrganizationKind.FT,
            post_code="75008",
            department="75",
            city="Paris",
            email="contact@Presorg.fr",
            phone="0612345678",
            siret="01234567891010",
        )

    name = factory.Faker("name", locale="fr_FR")
    # Don't start a SIRET with 0.
    siret = factory.fuzzy.FuzzyText(length=13, chars=string.digits, prefix="1")
    phone = factory.fuzzy.FuzzyText(length=10, chars=string.digits)
    email = factory.Faker("email", locale="fr_FR")
    post_code = factory.LazyFunction(create_fake_postcode)
    department = factory.LazyAttribute(lambda o: department_from_postcode(o.post_code))
    # Default organization is not authorized, and does not require an authorization validation
    kind = PrescriberOrganizationKind.OTHER
    authorization_status = factory.LazyAttribute(
        lambda obj: (
            PrescriberAuthorizationStatus.NOT_REQUIRED
            if obj.kind == PrescriberOrganizationKind.OTHER
            else PrescriberAuthorizationStatus.NOT_SET
        )
    )
    is_brsa = factory.LazyAttribute(
        lambda o: (
            o.kind == PrescriberOrganizationKind.ODC
            and o.authorization_status == PrescriberAuthorizationStatus.VALIDATED
        )
    )

    @factory.post_generation
    def with_authorization_log(self, create, extracted, **kwargs):
        if not create:
            return
        if extracted:
            if self.kind == PrescriberOrganizationKind.OTHER:
                log_kind = PrescriberOrganizationKind.PLIE
            else:
                log_kind = self.kind
            PrescriberAuthorizationLogFactory(
                organization=self,
                user=self.authorization_updated_by or ItouStaffFactory(),
                new_status=self.authorization_status,
                timestamp=self.authorization_updated_at or timezone.now(),
                authorization_kind=log_kind,
                **kwargs,
            )


class PrescriberAuthorizationLogFactory(AutoNowOverrideMixin, factory.django.DjangoModelFactory):
    class Meta:
        model = PrescriberAuthorizationLog
        skip_postgeneration_save = True

    organization = factory.SubFactory(PrescriberOrganizationFactory, authorized=True)
    user = factory.SubFactory(ItouStaffFactory)
    source = PrescriberAuthorizationLogSource.ADMIN
    authorization_kind = factory.SelfAttribute("organization.kind")
    new_status = PrescriberAuthorizationStatus.VALIDATED


class PrescriberMembershipFactory(factory.django.DjangoModelFactory):
    """
    Returns a PrescriberMembership() object with:
    - its related PrescriberOrganization()
    - its related User()

    https://factoryboy.readthedocs.io/en/latest/recipes.html#many-to-many-relation-with-a-through
    """

    class Meta:
        model = PrescriberMembership

    user = factory.SubFactory(PrescriberFactory, membership=False)
    organization = factory.SubFactory(PrescriberOrganizationFactory)
    is_admin = True
    is_active = True


class PrescriberOrganizationWith2MembershipFactory(PrescriberOrganizationFactory):
    """
    Returns a PrescriberOrganization() object with 2 PrescriberMembership() objects.

    https://factoryboy.readthedocs.io/en/latest/recipes.html#many-to-many-relation-with-a-through
    """

    class Meta:
        skip_postgeneration_save = True

    membership1 = factory.RelatedFactory(PrescriberMembershipFactory, "organization")
    membership2 = factory.RelatedFactory(PrescriberMembershipFactory, "organization", is_admin=False)
