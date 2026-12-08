import datetime
import hashlib
import uuid

import factory
from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from itou.insertion.enums import MobilizationEventKind, OrientationRefusalReason, OrientationStatus
from itou.insertion.models import (
    GenericReferenceItem,
    GenericReferenceItemKind,
    GenericReferenceItemSource,
    MobilizationEmail,
    MobilizationEvent,
    Orientation,
    OrientationProcessLink,
    Service,
    Structure,
)
from itou.job_applications.enums import SenderKind


IN_PERSON_RECEPTION_VALUE = "en-presentiel"
REMOTE_RECEPTION_VALUE = "a-distance"
THEMATIC_VALUE = "mobilite--acceder-a-un-vehicule"
THEMATIC_LABEL = "Accéder à un véhicule"
OTHER_THEMATIC_VALUE = "sante--acces-aux-soins"
OTHER_THEMATIC_LABEL = "Accès aux soins"


class GenericReferenceItemFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = GenericReferenceItem

    source = GenericReferenceItemSource.DATA_INCLUSION
    kind = GenericReferenceItemKind.SOURCE
    value = factory.Sequence(lambda n: f"source-{n}")
    label = factory.Faker("word", locale="fr_FR")


class InPersonReceptionFactory(GenericReferenceItemFactory):
    class Meta:
        django_get_or_create = ("source", "kind", "value")

    kind = GenericReferenceItemKind.RECEPTION
    value = IN_PERSON_RECEPTION_VALUE
    label = IN_PERSON_RECEPTION_VALUE


class RemoteReceptionFactory(GenericReferenceItemFactory):
    class Meta:
        django_get_or_create = ("source", "kind", "value")

    kind = GenericReferenceItemKind.RECEPTION
    value = REMOTE_RECEPTION_VALUE
    label = REMOTE_RECEPTION_VALUE


class DefaultThematicFactory(GenericReferenceItemFactory):
    class Meta:
        django_get_or_create = ("source", "kind", "value")

    kind = GenericReferenceItemKind.THEMATIC
    value = THEMATIC_VALUE
    label = THEMATIC_LABEL


class OtherThematicFactory(GenericReferenceItemFactory):
    class Meta:
        django_get_or_create = ("source", "kind", "value")

    kind = GenericReferenceItemKind.THEMATIC
    value = OTHER_THEMATIC_VALUE
    label = OTHER_THEMATIC_LABEL


class StructureFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Structure
        skip_postgeneration_save = True

    uid = factory.Sequence(lambda n: f"structure-uid-{n}")
    source = factory.SubFactory(GenericReferenceItemFactory)
    name = factory.Faker("company", locale="fr_FR")
    description = "Description de la structure."
    updated_on = factory.LazyFunction(timezone.localdate)

    class Params:
        for_snapshot = factory.Trait(
            uid="structure-uid",
            name="Les joies de l’apprentissage",
            description="Une structure spécialisé dans les apprentissages.",
        )

    @factory.post_generation
    def reseaux_porteurs(self, create, extracted, **kwargs):
        if create and extracted:
            self.reseaux_porteurs.set(extracted)


def internal_mobilization_link(service_uid: str = "service-uid") -> str:
    """The link DORA puts on its services to send professionals back to our own orientation form."""
    path = reverse("insertion_views:start_orientation", kwargs={"service_uid": service_uid})
    return f"{settings.ITOU_PROTOCOL}://{settings.ITOU_FQDN}{path}"


class ServiceFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Service
        skip_postgeneration_save = True

    uid = factory.Sequence(lambda n: f"service-uid-{n}")
    source = factory.SubFactory(GenericReferenceItemFactory, kind=GenericReferenceItemKind.SOURCE)
    structure = factory.SubFactory(StructureFactory)
    name = factory.Sequence(lambda n: f"Service {n}")
    description = "Description du service."
    contact_email = "contact@email.fake"
    updated_on = datetime.date(2025, 1, 1)
    score_qualite = 0.5

    class Params:
        for_snapshot = factory.Trait(
            uid="service-uid",
            structure__for_snapshot=True,
            name="Aide aux devoirs",
            description="Un service d’aide aux devoirs pour tous les niveaux.",
            contact_email="service.contact@email.fake",
            address_line_1="13 rue de la porte",
            post_code="29200",
            city="Brest",
        )

    @factory.post_generation
    def receptions(self, create, extracted, **kwargs):
        if create:
            self.receptions.set(extracted if extracted is not None else [InPersonReceptionFactory()])

    @factory.post_generation
    def thematics(self, create, extracted, **kwargs):
        if create:
            self.thematics.set(extracted if extracted is not None else [DefaultThematicFactory()])

    @factory.post_generation
    def publics(self, create, extracted, **kwargs):
        if create and extracted:
            self.publics.set(extracted)


class MobilizationEventFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = MobilizationEvent

    hashed_session_key = factory.LazyFunction(lambda: hashlib.sha256(str(uuid.uuid4()).encode()).hexdigest())
    kind = MobilizationEventKind.STRUCTURE_CONTACT
    structure = factory.SubFactory(StructureFactory)


class MobilizationEmailFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = MobilizationEmail

    service = factory.SubFactory(ServiceFactory)
    sender = factory.SubFactory("tests.users.factories.PrescriberFactory", membership=False)
    sender_prescriber_organization = factory.SubFactory("tests.prescribers.factories.PrescriberOrganizationFactory")


class OrientationFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Orientation

    beneficiary = factory.SubFactory("tests.users.factories.JobSeekerFactory")
    sender = factory.SubFactory("tests.users.factories.PrescriberFactory", membership=False)  # FIXME
    sender_kind = SenderKind.PRESCRIBER
    sender_prescriber_organization = factory.SubFactory("tests.prescribers.factories.PrescriberOrganizationFactory")
    sender_company = None
    service = factory.SubFactory(ServiceFactory)
    referent_first_name = factory.Faker("first_name", locale="fr_FR")
    referent_last_name = factory.Faker("last_name", locale="fr_FR")
    referent_email = factory.Faker("email")
    referent_phone = "0142030405"
    data_protection_commitment = True
    refusal_reasons = factory.LazyAttribute(
        lambda obj: [OrientationRefusalReason.NOT_MOBILE] if obj.status == OrientationStatus.REFUSED else []
    )
    refusal_details = factory.LazyAttribute(
        lambda obj: "C’est un refus car…" if obj.status == OrientationStatus.REFUSED else ""
    )
    status = OrientationStatus.PENDING

    class Params:
        for_snapshot = factory.Trait(
            beneficiary__for_snapshot=True,
            sender__for_snapshot=True,
            sender_prescriber_organization__for_snapshot=True,
            service__for_snapshot=True,
            referent_first_name="Flora",
            referent_last_name="Tristan",
            referent_email="prescriptrice@inclusion.gouv.fr",
            referent_phone="0102030405",
        )


class OrientationProcessLinkFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = OrientationProcessLink

    orientation = factory.SubFactory(OrientationFactory)
