import datetime
import hashlib
import json
import random
import uuid
from functools import partial
from unittest.mock import patch

import pytest
from django.contrib.auth.models import AnonymousUser
from django.contrib.gis.geos import Point
from django.template.defaultfilters import urlencode
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from freezegun import freeze_time
from itoutils.django.decoupage_administratif.models import City, Department, Region
from itoutils.django.testing import assertSnapshotQueries
from pytest_django.asserts import (
    assertContains,
    assertNotContains,
    assertNumQueries,
    assertQuerySetEqual,
    assertRedirects,
    assertTemplateNotUsed,
    assertTemplateUsed,
)

from itou.api.inbound_parsing.enums import InboundParsingKind
from itou.asp.models import Country
from itou.companies.models import CompanyMembership
from itou.geo.utils import coords_to_geometry
from itou.insertion.enums import (
    BeneficiaryContactPreference,
    MobilizationEventKind,
    OrientationContactKind,
    OrientationRefusalReason,
    OrientationStatus,
)
from itou.insertion.models import (
    SOURCE_DORA_VALUE,
    GenericReferenceItemKind,
    GenericReferenceItemSource,
    MobilizationEmail,
    MobilizationEvent,
    Orientation,
    OrientationProcessLink,
)
from itou.job_applications.enums import SenderKind
from itou.prescribers.models import PrescriberMembership
from itou.users.enums import IdentityProvider, Title
from itou.users.models import JobSeekerAssignment
from itou.utils import triggers
from itou.utils.apis.inbound_parsing import generate_inbound_parsing_address
from itou.utils.brand import product_name
from itou.www.insertion_views.views import CONTACT_ORIENTATION_SESSION_KEY, ServiceDetailView
from tests.companies.factories import CompanyMembershipFactory
from tests.files.factories import FileFactory
from tests.geo.factories import create_qpv
from tests.insertion.factories import (
    GenericReferenceItemFactory,
    InPersonReceptionFactory,
    MobilizationEventFactory,
    OrientationFactory,
    OrientationProcessLinkFactory,
    RemoteReceptionFactory,
    ServiceFactory,
    StructureFactory,
)
from tests.prescribers.factories import PrescriberMembershipFactory, PrescriberOrganizationFactory
from tests.users.factories import (
    EmployerFactory,
    ItouStaffFactory,
    JobSeekerAssignmentFactory,
    JobSeekerFactory,
    LaborInspectorFactory,
    PrescriberFactory,
    random_user_kind_factory,
)
from tests.utils.htmx.testing import assertSoupEqual, update_page_with_htmx
from tests.utils.testing import PAGINATION_PAGE_ONE_MARKUP, parse_response_to_soup, pretty_indented


REL_CANONICAL_MARKUP_FOR_SERVICE_PROVIDER = f"""
        <link rel="canonical" href="{reverse("insertion_views:orientation_details_for_service_provider")}">
        """
META_ROBOTS_MARKUP = '<meta name="robots" content="noindex">'
CONTACT_ORIENTATION_BANNER = (
    "Afin d’enregistrer cette prise de contact dans votre tableau de suivi, merci de la rattacher à un usager."
)


class TestStructures:
    def get_structure_url(self, structure):
        return reverse("insertion_views:structure_card", kwargs={"structure_uid": structure.uid})

    def test_card_view_anonymous_renders_description_tab(self, client, snapshot, settings):
        structure = StructureFactory(
            name="Structure test",
            description="Description de test",
            source=GenericReferenceItemFactory(
                source=GenericReferenceItemSource.DATA_INCLUSION,
                kind=GenericReferenceItemKind.SOURCE,
                value=SOURCE_DORA_VALUE,
            ),
            source_link=f"{settings.DORA_WWW_BASE_URL}/structures/structure-test",
        )
        with assertSnapshotQueries(snapshot):
            response = client.get(self.get_structure_url(structure))

        assert response.context["structure"] == structure
        assertTemplateUsed(response, "insertion/structure_card.html")
        assertContains(response, "Structure test")
        assertContains(response, "Présentation de la structure")
        assertContains(response, "Description de test")
        assertContains(
            response,
            f'<link rel="canonical" href="{settings.DORA_WWW_BASE_URL}/structures/structure-test">',
            html=True,
        )
        assertContains(
            response,
            """
            <button class="btn btn-secondary btn-block listen-for-mobilization-event"
                    type="button"
                    data-bs-toggle="modal"
                    data-bs-target="#structure-contact-modal"
                    data-emplois-mobilization-kind="structure_contact"
                    data-matomo-event="true" data-matomo-category="fiche-structure" data-matomo-action="clic"
                    data-matomo-option="voir-coordonnees-structure">
                Voir les coordonnées
            </button>
           """,
            html=True,
        )
        assertContains(response, f'body.set("structure_uid", "{structure.uid}");')

    def test_card_view_non_dora_source_has_no_canonical(self, client):
        structure = StructureFactory(
            source=GenericReferenceItemFactory(
                source=GenericReferenceItemSource.DATA_INCLUSION,
                kind=GenericReferenceItemKind.SOURCE,
                value="other",
            ),
            source_link="https://example.com/structures/structure-test",
        )
        response = client.get(self.get_structure_url(structure))

        assertNotContains(response, 'rel="canonical"', html=True)

    def test_card_view_not_found(self, client):
        response = client.get(reverse("insertion_views:structure_card", kwargs={"structure_uid": "unknown-uid"}))

        assert response.status_code == 404

    def test_card_view_contact_modal_contains_structure_coordinates(self, client, snapshot):
        structure = StructureFactory(
            email="contact@structure.test",
            phone="+33102030405",
            address_line_1="10 rue de la Paix",
            post_code="75002",
            city="Paris",
            website="https://structure.test",
            opening_hours="Mo-Fr 08:30-12:30 open; PH off",
        )
        response = client.get(self.get_structure_url(structure))

        modal = parse_response_to_soup(response, selector="#structure-contact-modal")
        assert pretty_indented(modal) == snapshot

    def test_card_view_description_tab_opening_hours(self, client):
        opening_hours = """Mo 09:00-12:00,14:00-17:30"Sans rendez-vous";Tu 09:00-12:00,14:00-17:30;
        We 09:00-12:00,14:00-17:30;Th 09:00-12:00,14:00-17:30;Fr 09:00-12:00,14:00-17:30; PH off"""
        structure = StructureFactory(
            opening_hours=opening_hours,
        )
        response = client.get(self.get_structure_url(structure))

        assertContains(response, "Lundi : 9h00 à 12h00 - 14h00 à 17h30")
        assertContains(response, "sans rendez-vous")
        assert response.context["formatted_opening_hours"]["has_ph_off"] is True

    def test_card_view_description_tab_opening_hours_with_comments(self, client):
        structure = StructureFactory(
            opening_hours="Mo-Fr 07:45-18:30 open; Sa open; Aug closed; Dec 25-Jan 1 closed",
        )
        response = client.get(self.get_structure_url(structure))

        assert response.status_code == 200
        formatted_opening_hours = response.context["formatted_opening_hours"]
        hours = {e["label"]: e["hours"] for e in formatted_opening_hours["entries"]}
        assert hours["Lundi"] == "7h45 à 18h30"
        assert hours["Samedi"] == "ouvert"
        assert formatted_opening_hours["comments"] == ["Fermé en août", "Fermé du 25 décembre au 1er janvier"]
        assertContains(response, "7h45 à 18h30")
        assertContains(response, "ouvert")
        assertContains(response, "Fermé en août")
        assertContains(response, "Fermé du 25 décembre au 1er janvier")

    def test_card_view_renders_bootstrap_tabs_with_full_payload(self, client, snapshot):
        structure = StructureFactory(
            uid="structure-uid", name="Structure test", description="Description of test structure"
        )

        services = []
        for i in range(3):
            service = ServiceFactory(structure=structure, name=f"Test service {i}", uid=f"service-uid-{i}")
            services.append(service)

        with patch(
            "itou.www.insertion_views.views.bulk_load_division_labels",
            return_value=["Perimeter 1", "Perimeter 2", "Perimeter 3"],
        ):
            response = client.get(self.get_structure_url(structure))

        assert pretty_indented(parse_response_to_soup(response, "main")) == snapshot

    def test_card_view_services_link_to_service_detail(self, client):
        structure = StructureFactory()
        service = ServiceFactory(structure=structure)

        response = client.get(self.get_structure_url(structure))

        service_url = reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid})
        structure_url = reverse("insertion_views:structure_card", kwargs={"structure_uid": structure.uid})
        expected_href = f"{service_url}?back_url={structure_url}%23structure-services"

        assertContains(response, f'href="{expected_href}"')

    def test_card_view_loads_service_perimeters_without_n_plus_one(self, client):
        Region.objects.create(code="53", name="Bretagne")
        for code, name in [("29", "Finistère"), ("56", "Morbihan"), ("35", "Ille-et-Vilaine")]:
            Department.objects.create(code=code, name=name, region="53")

        structure = StructureFactory()
        for name, code in [("Service A", "29"), ("Service B", "56"), ("Service C", "35")]:
            ServiceFactory(structure=structure, name=name, eligibility_zones=[code])

        with assertNumQueries(
            1  # structure + source
            + 1  # services prefetch
            + 1  # service receptions prefetch
            + 1  # reseaux porteurs prefetch
            + 1  # departments bulk (eligibility_zones)
            + 1  # cities bulk (eligibility_zones)
            + 1  # epcis bulk (eligibility_zones)
            + 2  # django session (needed for csrf_token)
            + 2  # savepoint
        ):
            response = client.get(self.get_structure_url(structure))

        assert response.status_code == 200
        perimeters = [service.perimeter for service in response.context["services"]]
        assert perimeters == ["Finistère", "Morbihan", "Ille-et-Vilaine"]
        assertContains(response, "Périmètre : Finistère")
        assertContains(response, "Périmètre : Morbihan")
        assertContains(response, "Périmètre : Ille-et-Vilaine")

    def test_card_view_services_display_reception_location(self, client):
        structure = StructureFactory()
        ServiceFactory(
            structure=structure,
            name="Service Poitiers",
            city="Poitiers",
            receptions=[InPersonReceptionFactory()],
        )
        ServiceFactory(
            structure=structure,
            name="Service Loudun",
            city="Loudun",
            receptions=[InPersonReceptionFactory()],
        )
        ServiceFactory(
            structure=structure,
            name="Service à distance",
            receptions=[RemoteReceptionFactory()],
        )

        response = client.get(self.get_structure_url(structure))

        assertContains(response, "Lieu d'accueil : Poitiers")
        assertContains(response, "Lieu d'accueil : Loudun")
        assertContains(response, "Lieu d'accueil : à distance")

    def test_no_error_when_special_chars_in_uid(self, client):
        structure = StructureFactory()
        service = ServiceFactory(structure=structure, uid="fredo--97416_13643-activités / ateliers")  # real case

        response = client.get(self.get_structure_url(structure))
        assertContains(response, reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid}))

    @pytest.mark.parametrize(
        "user_factory,assertion",
        [
            (None, assertContains),
            (JobSeekerFactory, assertContains),
            (PrescriberFactory, assertContains),
            (EmployerFactory, assertContains),
            (LaborInspectorFactory, assertNotContains),
            (ItouStaffFactory, assertNotContains),
        ],
    )
    def test_card_view_register_mobilization_event_per_user_kind(self, client, user_factory, assertion, settings):
        structure = StructureFactory(
            name="Structure test",
            description="Description de test",
            source=GenericReferenceItemFactory(
                source=GenericReferenceItemSource.DATA_INCLUSION,
                kind=GenericReferenceItemKind.SOURCE,
                value=SOURCE_DORA_VALUE,
            ),
            source_link=f"{settings.DORA_WWW_BASE_URL}/structures/structure-test",
        )
        if user_factory:
            client.force_login(user_factory())
        response = client.get(self.get_structure_url(structure))

        assertion(response, f'body.set("structure_uid", "{structure.uid}");')


class TestServices:
    LOGIN_URL = reverse("account_login")
    ORIENT_BTN_LABEL = "Orienter votre usager en ligne"
    PHONE_CONTACT_BTN = """
    <button class="btn btn-lg btn-outline-white btn-block justify-content-center" type="button" data-bs-toggle="modal"
            data-bs-target="#service-contact-phone-modal" data-emplois-mobilization-kind="service_contact_phone"
            data-matomo-event="true" data-matomo-category="fiche-service" data-matomo-action="clic"
            data-matomo-option="appeler-contact">
        Appeler
    </button>"""
    EMAIL_CONTACT_BTN = """
    <button class="btn btn-lg btn-outline-white btn-block justify-content-center" type="button" data-bs-toggle="modal"
            data-bs-target="#service-send-email-modal" data-emplois-mobilization-kind="service_contact_email"
            data-matomo-event="true" data-matomo-category="fiche-service" data-matomo-action="clic"
            data-matomo-option="envoyer-email-contact">
        Envoyer un email
    </button>"""
    # Displayed to users who cannot orient (labor inspectors, itou staff) instead of the modal button.
    EMAIL_CONTACT_MAILTO_LINK = """
    <a class="btn btn-lg btn-outline-white btn-block justify-content-center" href="mailto:%s"
       data-emplois-mobilization-kind="service_contact_email"
       data-matomo-event="true" data-matomo-category="fiche-service" data-matomo-action="clic"
       data-matomo-option="envoyer-email-contact">
        Envoyer un email
    </a>"""
    # Displayed when contact details are private and the user is not authenticated: the padlock
    # links to the login page and no iMER is registered.
    LOCKED_PHONE_CONTACT_LINK = """
    <a class="btn btn-lg btn-outline-white btn-block btn-ico justify-content-center" href="%s"
       data-matomo-event="true" data-matomo-category="fiche-service" data-matomo-action="clic"
       data-matomo-option="appeler-contact">
        <i class="ri-phone-lock-line fw-medium" aria-hidden="true"></i>
        <span>Appeler</span>
    </a>"""
    LOCKED_EMAIL_CONTACT_LINK = """
    <a class="btn btn-lg btn-outline-white btn-block btn-ico justify-content-center" href="%s"
       data-matomo-event="true" data-matomo-category="fiche-service" data-matomo-action="clic"
       data-matomo-option="envoyer-email-contact">
        <i class="ri-mail-lock-line fw-medium" aria-hidden="true"></i>
        <span>Envoyer un email</span>
    </a>"""
    LOCKED_ORIENT_BTN_LINK = """
    <a class="btn btn-lg btn-white btn-block btn-ico justify-content-center" href="%s"
       data-matomo-event="true" data-matomo-category="fiche-service" data-matomo-action="clic"
       data-matomo-option="orienter-un-bénéficiaire">
        <i class="ri-file-lock-line fw-medium" aria-hidden="true"></i>
        <span>Orienter votre usager en ligne</span>
    </a>"""
    MISSING_CONTACT_LABEL = "Informations de contact non renseignées"
    DISPLAY_SERVICE_CONTACT_JS = 'body.set("service_uid", "%s");'
    FORMS_TO_FILL = "Documents à compléter"

    def get_service_url(self, service):
        return reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid})

    @staticmethod
    def format_categories(service):
        view = ServiceDetailView()
        view.object = service
        return view.format_categories()

    def test_detail_accessible_without_login(self, client):
        service = ServiceFactory(
            uid="test-service-uid",
            name="Mon service de test",
            updated_on="2025-01-15",
            source__value="dora",
            source__label="Dora",
            structure__uid="test-structure-uid",
            structure__name="Ma structure de test",
            structure__updated_on="2025-01-15",
        )
        response = client.get(self.get_service_url(service))
        assert response.status_code == 200

    def test_detail_opening_hours_with_comments(self, client):
        service = ServiceFactory(
            uid="test-service-uid",
            name="Mon service de test",
            updated_on="2025-01-15",
            source__value="other",
            source__label="Other",
            opening_hours="Mo-Fr 07:45-18:30 open; Sa open; Aug closed; Dec 25-Jan 1 closed",
            structure__uid="test-structure-uid",
            structure__name="Ma structure de test",
            structure__updated_on="2025-01-15",
        )
        response = client.get(self.get_service_url(service))
        assert response.status_code == 200
        formatted_opening_hours = response.context["formatted_opening_hours"]
        hours = {e["label"]: e["hours"] for e in formatted_opening_hours["entries"]}
        assert hours["Lundi"] == "7h45 à 18h30"
        assert hours["Samedi"] == "ouvert"
        assert formatted_opening_hours["comments"] == ["Fermé en août", "Fermé du 25 décembre au 1er janvier"]
        assertContains(response, "7h45 à 18h30")
        assertContains(response, "ouvert")
        assertContains(response, "Fermé en août")
        assertContains(response, "Fermé du 25 décembre au 1er janvier")

    @pytest.mark.parametrize(
        ("volume_horaire_hebdomadaire", "nombre_semaines", "expected_texts", "unexpected_texts"),
        [
            pytest.param(
                21,
                None,
                ["Durée de la prestation", "21 heures par semaine"],
                [", pendant", " semaines"],
                id="volume_only",
            ),
            pytest.param(
                None,
                16,
                ["Durée de la prestation", "16 semaines"],
                ["heures par semaine", ", pendant"],
                id="semaines_only",
            ),
            pytest.param(
                21,
                16,
                [
                    "Durée de la prestation",
                    "21 heures par semaine",
                    ", pendant",
                    "16 semaines",
                ],
                [],
                id="both",
            ),
            pytest.param(
                1,
                1,
                [
                    "Durée de la prestation",
                    "1 heure par semaine",
                    ", pendant",
                    "1 semaine",
                ],
                [],
                id="singular",
            ),
            pytest.param(None, None, [], ["Durée de la prestation"], id="neither"),
        ],
    )
    def test_detail_prestation_duration(
        self,
        client,
        volume_horaire_hebdomadaire,
        nombre_semaines,
        expected_texts,
        unexpected_texts,
    ):
        service = ServiceFactory(
            uid="test-prestation-duration-uid",
            name="Mon service de test",
            updated_on="2025-01-15",
            source__value="dora",
            source__label="Dora",
            volume_horaire_hebdomadaire=volume_horaire_hebdomadaire,
            nombre_semaines=nombre_semaines,
            structure__uid="test-structure-uid",
            structure__name="Ma structure de test",
            structure__updated_on="2025-01-15",
        )
        response = client.get(self.get_service_url(service))
        assert response.status_code == 200
        for text in expected_texts:
            assertContains(response, text)
        for text in unexpected_texts:
            assertNotContains(response, text)

    def test_detail_basic_dora(self, client, snapshot):
        user = PrescriberFactory()
        service = ServiceFactory(
            uid="test-service-uid",
            name="Mon service de test",
            updated_on="2025-01-15",
            source__value="dora",
            source__label="Dora",
            source_link="https://dora.inclusion.gouv.fr/services/test-service-uid",
            access_conditions_di="Ne doit pas apparaître pour dora",
            structure__uid="test-structure-uid",
            structure__name="Ma structure de test",
            structure__updated_on="2025-01-15",
        )
        client.force_login(user)
        response = client.get(self.get_service_url(service))
        assert response.status_code == 200
        assert pretty_indented(parse_response_to_soup(response, "main")) == snapshot

    def test_detail_basic_not_dora(self, client, snapshot):
        user = PrescriberFactory()
        service = ServiceFactory(
            uid="test-service-uid",
            name="Mon service de test",
            updated_on="2025-01-15",
            source__value="other",
            source__label="Other",
            access_conditions_di="Être orienté par un prescripteur\\nAvoir 18 ans",
            structure__uid="test-structure-uid",
            structure__name="Ma structure de test",
            structure__updated_on="2025-01-15",
        )
        client.force_login(user)
        response = client.get(self.get_service_url(service))
        assert response.status_code == 200
        assert pretty_indented(parse_response_to_soup(response, "main")) == snapshot

    def test_detail_with_all_optional_fields(self, client, snapshot):
        user = PrescriberFactory()
        source = GenericReferenceItemFactory(kind=GenericReferenceItemKind.SOURCE, value="dora", label="Dora")
        fee = GenericReferenceItemFactory(kind=GenericReferenceItemKind.FEE, value="gratuit", label="Gratuit")
        public = GenericReferenceItemFactory(kind=GenericReferenceItemKind.PUBLIC, value="adultes", label="Adultes")
        reception = GenericReferenceItemFactory(
            kind=GenericReferenceItemKind.RECEPTION, value="en-presentiel", label="En présentiel"
        )
        thematic = GenericReferenceItemFactory(
            kind=GenericReferenceItemKind.THEMATIC,
            value="logement-hebergement--louer-un-logement",
            label="Louer un logement",
        )
        mobilization = GenericReferenceItemFactory(
            kind=GenericReferenceItemKind.MOBILIZATION, value="telephonique", label="Par téléphone"
        )
        mobilization_public = GenericReferenceItemFactory(
            kind=GenericReferenceItemKind.MOBILIZATION_PUBLIC,
            value="professionnels",
            label="Professionnels",
        )

        Region.objects.create(code="53", name="Bretagne")
        Department.objects.create(code="56", name="Morbihan", region="53")
        eligibility_zones = [
            City.objects.create(
                code=f"56{i:03}",
                name=f"Commune numéro {i} en Bretagne",
                department="56",
            ).code
            for i in range(1, 16)
        ]

        service = ServiceFactory(
            uid="test-service-full-uid",
            name="Service complet",
            updated_on="2025-06-01",
            description="## Description complète\n\nAvec du **markdown**.",
            source=source,
            source_link="https://dora.inclusion.gouv.fr/services/test",
            fee=fee,
            fee_details="Sous conditions de ressources.",
            publics_details="Toute personne majeure.",
            mobilizations_details="Contacter le service par téléphone.",
            contact_email="contact@service.fr",
            contact_phone="01 23 45 67 89",
            volume_horaire_hebdomadaire=21,
            nombre_semaines=16,
            opening_hours="Mo-Fr 09:00-17:00; PH off",
            address_line_1="12 rue de la Paix",
            address_line_2="Bâtiment B",
            post_code="75001",
            city="Paris",
            eligibility_zones=eligibility_zones,
            structure__uid="test-structure-full-uid",
            structure__name="Structure complète",
            structure__updated_on="2025-06-01",
            extra={
                "funding_labels": ["France Travail", "Conseil départemental"],
                "forms": [
                    {
                        "name": "dossier-inscription.pdf",
                        "url": "production/eed8a0d4-238d-4921-a133-f5895e79fafb/dossier-inscription.pdf",
                    },
                    {
                        "name": "autorisation-traitement-donnees.pdf",
                        "url": "production/eed8a0d4-238d-4921-a133-f5895e79fafb/autorisation-traitement-donnees.pdf",
                    },
                    {
                        "name": "bilan-competences.docx",
                        "url": "production/eed8a0d4-238d-4921-a133-f5895e79fafb/bilan-competences.docx",
                    },
                ],
            },
            thematics=[],
            receptions=[],
        )
        service.publics.add(public)
        service.receptions.add(reception)
        service.thematics.add(thematic)
        service.mobilizations.add(mobilization)
        service.mobilization_publics.add(mobilization_public)

        s3_urls = [
            "https://s3.example.com/dossier-inscription.pdf?token=aaa",
            "https://s3.example.com/autorisation-traitement-donnees.pdf?token=bbb",
            "https://s3.example.com/bilan-competences.docx?token=ccc",
        ]
        client.force_login(user)
        with patch(
            "itou.insertion.models.generate_dora_storage_url",
            side_effect=s3_urls,
        ):
            response = client.get(self.get_service_url(service))
        assert response.status_code == 200
        assert response.context["credential_documents"] == [
            ("dossier-inscription.pdf", "https://s3.example.com/dossier-inscription.pdf?token=aaa"),
            (
                "autorisation-traitement-donnees.pdf",
                "https://s3.example.com/autorisation-traitement-donnees.pdf?token=bbb",
            ),
            ("bilan-competences.docx", "https://s3.example.com/bilan-competences.docx?token=ccc"),
        ]
        assert pretty_indented(parse_response_to_soup(response, "main")) == snapshot

    def test_detail_response_delay_shown_only_for_internal_orientation_form(self, client, settings):
        label = "Réponse au formulaire"
        settings.NON_ORIENTABLE_DI_SOURCES = ["blacklisted-source"]
        client.force_login(PrescriberFactory())
        shown = ServiceFactory(average_orientation_response_delay_days=3)
        hidden_source = ServiceFactory(
            source__value="blacklisted-source",
            average_orientation_response_delay_days=3,
        )
        hidden_link = ServiceFactory(
            lien_mobilisation="https://test.example.com",
            average_orientation_response_delay_days=3,
        )
        assertContains(client.get(self.get_service_url(shown)), label)
        assertNotContains(client.get(self.get_service_url(hidden_source)), label)
        assertNotContains(client.get(self.get_service_url(hidden_link)), label)

    def test_detail_with_external_orientation_link(self, client, snapshot):
        user = PrescriberFactory()
        test_link = "https://test.example.com"
        service = ServiceFactory(
            uid="test-external-uid",
            name="Service avec lien externe",
            updated_on="2025-01-15",
            lien_mobilisation="https://test.example.com",
            structure__uid="test-structure-external-uid",
            structure__updated_on="2025-01-15",
        )
        client.force_login(user)
        response = client.get(self.get_service_url(service))
        assertContains(response, self.ORIENT_BTN_LABEL)
        assertContains(response, f'href="{test_link}"')
        orientation_link = parse_response_to_soup(response, ".c-box--action").find("a", href=test_link)
        assert "has-external-link" in orientation_link["class"]
        assert pretty_indented(parse_response_to_soup(response, ".c-box--action")) == snapshot

    def test_detail_mobilization_link_in_modes(self, client):
        user = PrescriberFactory()
        mobilization = GenericReferenceItemFactory(
            kind=GenericReferenceItemKind.MOBILIZATION,
            value="utiliser-lien-mobilisation",
            label="Utiliser le lien de mobilisation",
        )
        external_link = "https://example.com/mobilisation"
        service = ServiceFactory(
            uid="test-mobilization-link-uid",
            updated_on="2025-01-15",
            lien_mobilisation=external_link,
            structure__updated_on="2025-01-15",
        )
        service.mobilizations.add(mobilization)
        client.force_login(user)
        response = client.get(self.get_service_url(service))
        assertContains(response, f'href="{external_link}"')
        assertContains(response, "Utiliser le lien de mobilisation")
        assertContains(response, "has-external-link")
        mobilization_link = parse_response_to_soup(response, "main").find("a", href=external_link)
        assert mobilization_link["data-emplois-mobilization-kind"] == "service_ext_link"

    def test_detail_mobilization_link_clickable_without_authentication(self, client):
        mobilization = GenericReferenceItemFactory(
            kind=GenericReferenceItemKind.MOBILIZATION,
            value="utiliser-lien-mobilisation",
            label="Utiliser le lien de mobilisation",
        )
        external_link = "https://example.com/mobilisation"
        service = ServiceFactory(
            uid="test-mobilization-link-private-uid",
            updated_on="2025-01-15",
            lien_mobilisation=external_link,
            structure__updated_on="2025-01-15",
        )
        service.mobilizations.add(mobilization)
        response = client.get(self.get_service_url(service))
        mobilization_modes = (
            parse_response_to_soup(response, "main").find("small", string="Mode de mobilisation").find_next("strong")
        )
        assert "Utiliser le lien de mobilisation" in mobilization_modes.get_text()
        assert mobilization_modes.find("a", href=external_link)

    def test_detail_phone_modal_title(self, client):
        user = PrescriberFactory()
        service = ServiceFactory(
            uid="test-contact-phone-copy-uid",
            updated_on="2025-01-15",
            contact_phone="01 23 45 67 89",
            structure__updated_on="2025-01-15",
        )
        client.force_login(user)
        response = client.get(self.get_service_url(service))
        modal = parse_response_to_soup(response, "#service-contact-phone-modal")
        assert "Contacter le service par téléphone au 01 23 45 67 89" in modal.find("h3").get_text(strip=True)
        assert modal.find(attrs={"data-it-clipboard-button": "copy"}) is None

    def test_detail_phone_modal_with_copy_button(self, client):
        service = ServiceFactory(
            uid="test-contact-phone-copy-public-uid",
            updated_on="2025-01-15",
            contact_phone="01 23 45 67 89",
            extra={"is_contact_public": True},
            structure__updated_on="2025-01-15",
        )
        response = client.get(self.get_service_url(service))
        modal = parse_response_to_soup(response, "#service-contact-phone-modal")
        copy_button = modal.find(attrs={"data-it-clipboard-button": "copy"})
        assert copy_button is not None
        assert copy_button["data-it-copy-to-clipboard"] == "01 23 45 67 89"

    def test_detail_with_external_orientation_link_for_non_orientable_service(self, client):
        user = PrescriberFactory()
        external_link = "https://test.example.com"
        service = ServiceFactory(
            uid="test-external-no-text-uid",
            name="Service avec lien externe sans intitulé",
            updated_on="2025-01-15",
            lien_mobilisation=external_link,
            structure__uid="test-structure-external-no-text-uid",
            structure__updated_on="2025-01-15",
        )
        client.force_login(user)
        response = client.get(self.get_service_url(service))
        assertContains(response, self.ORIENT_BTN_LABEL)
        assertContains(response, f'href="{external_link}"')

    def test_di_service_orientable_with_external_link_prefers_link(self, client, snapshot):
        user = PrescriberFactory()
        external_link = "https://test.example.com"
        service = ServiceFactory(
            uid="test-orientable-ext-uid",
            name="DI service orientable avec lien externe",
            updated_on="2025-01-15",
            lien_mobilisation=external_link,
            structure__uid="test-structure-orientable-ext-uid",
            structure__updated_on="2025-01-15",
        )

        client.force_login(user)
        response = client.get(self.get_service_url(service))
        assertContains(response, f'href="{external_link}"')
        assertNotContains(response, reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid}))
        assert pretty_indented(parse_response_to_soup(response, ".c-box--action")) == snapshot

    def test_detail_orientable_and_user_authenticated(self, client, snapshot):
        user = PrescriberFactory()
        service = ServiceFactory(
            uid="test-orientable-uid",
            name="Service orientable",
            updated_on="2025-01-15",
            structure__uid="test-structure-orientable-uid",
            structure__updated_on="2025-01-15",
        )
        client.force_login(user)
        response = client.get(self.get_service_url(service))
        assertContains(response, self.ORIENT_BTN_LABEL)
        orientation_link = parse_response_to_soup(response, ".c-box--action").find(
            "a",
            href=reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid}),
        )
        assert "has-external-link" not in orientation_link["class"]
        assert pretty_indented(parse_response_to_soup(response, ".c-box--action")) == snapshot

    def test_detail_orientable_and_job_seeker_authenticated(self, client):
        user = JobSeekerFactory()
        service = ServiceFactory(
            uid="test-orientable-job-seeker-uid",
            updated_on="2025-01-15",
            structure__uid="test-structure-orientable-job-seeker-uid",
            structure__updated_on="2025-01-15",
        )
        client.force_login(user)
        response = client.get(self.get_service_url(service))
        assertNotContains(response, self.ORIENT_BTN_LABEL)
        assertNotContains(
            response,
            reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid}),
        )
        assertNotContains(response, "c-box--action")
        assertNotContains(response, self.MISSING_CONTACT_LABEL)

    def test_detail_orientable_and_user_not_authenticated(self, client):
        service = ServiceFactory(
            uid="test-orientable-uid",
            name="Service orientable",
            updated_on="2025-01-15",
            structure__uid="test-structure-orientable-uid",
            structure__updated_on="2025-01-15",
        )

        service_url = self.get_service_url(service)
        response = client.get(service_url)
        assertContains(response, f'href="{self.LOGIN_URL}?next={service_url}"')

    def test_detail_without_mobilization_link_cannot_use_wizard_without_contact_email(self, client):
        user = PrescriberFactory()
        service = ServiceFactory(contact_email="", contact_full_name="Ludwig B.", contact_phone="3949")
        client.force_login(user)
        response = client.get(self.get_service_url(service))
        assertNotContains(response, self.ORIENT_BTN_LABEL)

    def test_detail_non_orientable_di_sources(self, client, settings):
        user = PrescriberFactory()
        blacklisted_source = "blacklisted-source"
        settings.NON_ORIENTABLE_DI_SOURCES = [blacklisted_source]
        service = ServiceFactory(
            uid="test-orientable-uid",
            name="Service non orientable",
            updated_on="2025-01-15",
            source__value=blacklisted_source,
            contact_full_name="",
            contact_email="",
            contact_phone="",
        )
        client.force_login(user)
        response = client.get(self.get_service_url(service))
        assertNotContains(response, self.ORIENT_BTN_LABEL)
        assertContains(response, self.MISSING_CONTACT_LABEL)

    def test_detail_dora_service_with_no_contact_info_has_missing_contact_label(self, client, settings):
        user = PrescriberFactory()
        blacklisted_source = "blacklisted-source"
        settings.NON_ORIENTABLE_DI_SOURCES = [blacklisted_source]
        service = ServiceFactory(
            uid="test-orientable-uid",
            name="Service non orientable",
            updated_on="2025-01-15",
            source__value="dora",
            contact_full_name="",
            contact_email="",
            contact_phone="",
        )

        client.force_login(user)
        response = client.get(self.get_service_url(service))

        assertContains(response, self.MISSING_CONTACT_LABEL)

    def test_detail_non_orientable_di_sources_with_external_link(self, client, settings):
        user = PrescriberFactory()
        blacklisted_source = "blacklisted-source"
        settings.NON_ORIENTABLE_DI_SOURCES = [blacklisted_source]
        external_link = "https://test.example.com"
        service = ServiceFactory(
            uid="test-orientable-uid",
            name="Service non orientable",
            updated_on="2025-01-15",
            lien_mobilisation=external_link,
            source__value=blacklisted_source,
        )
        client.force_login(user)
        response = client.get(self.get_service_url(service))
        assertContains(response, self.ORIENT_BTN_LABEL)
        assertContains(response, f'href="{external_link}"')

    def test_detail_without_contact_info_still_cannot_use_wizard(self, client):
        user = PrescriberFactory()
        service = ServiceFactory(
            uid="test-no-contact-uid",
            updated_on="2025-01-15",
            contact_full_name="",
            contact_email="",
            contact_phone="",
            structure__uid="test-structure-no-contact-uid",
            structure__updated_on="2025-01-15",
        )
        client.force_login(user)
        response = client.get(self.get_service_url(service))
        assertNotContains(response, self.PHONE_CONTACT_BTN, html=True)
        assertNotContains(response, self.EMAIL_CONTACT_BTN, html=True)
        assertNotContains(response, self.ORIENT_BTN_LABEL)
        assertContains(response, self.MISSING_CONTACT_LABEL)

    def test_detail_contact_button_shown_when_authenticated(self, client):
        user = PrescriberFactory()
        service = ServiceFactory(
            uid="test-contact-auth-uid",
            updated_on="2025-01-15",
            contact_email="contact@example.com",
            structure__uid="test-structure-contact-auth-uid",
            structure__updated_on="2025-01-15",
        )
        client.force_login(user)
        response = client.get(self.get_service_url(service))
        assertContains(response, self.EMAIL_CONTACT_BTN, html=True)
        assertContains(response, self.DISPLAY_SERVICE_CONTACT_JS % service.uid)
        assertContains(response, "contact@example.com")

    @pytest.mark.parametrize(
        "contact_email,contact_phone,expected_buttons",
        [
            pytest.param("", "01 23 45 67 89", ["Appeler"], id="phone"),
            pytest.param("contact@example.com", "", ["Envoyer un email"], id="email"),
            pytest.param(
                "contact@example.com",
                "01 23 45 67 89",
                ["Appeler", "Envoyer un email"],
                id="phone_and_email",
            ),
            pytest.param("", "", [], id="no_contact"),
        ],
    )
    def test_detail_contact_buttons(self, client, contact_email, contact_phone, expected_buttons):
        user = PrescriberFactory()
        service = ServiceFactory(contact_email=contact_email, contact_phone=contact_phone)
        client.force_login(user)

        response = client.get(self.get_service_url(service))

        action_box = parse_response_to_soup(response, ".c-box--action")
        contact_buttons = [
            button.get_text(strip=True)
            for button in action_box.find_all(
                "button",
                {"data-bs-target": ["#service-contact-phone-modal", "#service-send-email-modal"]},
            )
        ]
        assert contact_buttons == expected_buttons

    @pytest.mark.parametrize(
        "extra,is_authenticated_user",
        [
            pytest.param({"is_contact_public": False}, True, id="authenticated_user_sees_private_contact"),
            pytest.param({"is_contact_public": True}, False, id="unauthenticated_user_sees_public_contact"),
        ],
    )
    def test_detail_contact_button_shown_when_public_or_authenticated_user(self, client, extra, is_authenticated_user):
        service = ServiceFactory(
            uid="test-contact-public-uid",
            updated_on="2025-01-15",
            contact_email="contact@example.com",
            contact_phone="01 23 45 67 89",
            structure__uid="test-structure-contact-public-uid",
            structure__updated_on="2025-01-15",
            extra=extra,
        )

        if is_authenticated_user:
            client.force_login(PrescriberFactory())

        response = client.get(self.get_service_url(service))
        assertContains(response, self.PHONE_CONTACT_BTN, html=True)
        if is_authenticated_user:
            assertContains(response, self.EMAIL_CONTACT_BTN, html=True)
        else:
            # An anonymous user cannot orient: they only get a mailto link.
            assertContains(response, self.EMAIL_CONTACT_MAILTO_LINK % service.contact_email, html=True)
        assertContains(response, self.DISPLAY_SERVICE_CONTACT_JS % service.uid)
        assertContains(response, "contact@example.com")

    @pytest.mark.parametrize(
        "extra",
        [
            pytest.param({"is_contact_public": False}, id="contact_info_private"),
            pytest.param(None, id="no_extra_field"),
            pytest.param(
                {
                    "other_extra": True,
                },
                id="extra_does_not_contain_field",
            ),
        ],
    )
    def test_detail_contact_button_redirects_to_auth_when_info_private_and_unauthenticated_user(self, client, extra):
        service = ServiceFactory(
            uid="test-contact-public-uid",
            updated_on="2025-01-15",
            contact_full_name="Joe Blow",
            contact_email="contact@example.com",
            contact_phone="01 23 45 67 89",
            structure__uid="test-structure-contact-public-uid",
            structure__updated_on="2025-01-15",
            extra=extra,
        )

        service_url = self.get_service_url(service)
        response = client.get(service_url)
        login_url = f"{self.LOGIN_URL}?next={urlencode(service_url)}"

        assertNotContains(response, self.PHONE_CONTACT_BTN, html=True)
        assertNotContains(response, self.EMAIL_CONTACT_BTN, html=True)
        assertNotContains(response, "Joe Blow")
        assertNotContains(response, "contact@example.com")
        assertNotContains(response, "01 23 45 67 89")
        assertContains(response, self.LOCKED_PHONE_CONTACT_LINK % login_url, html=True)
        assertContains(response, self.LOCKED_EMAIL_CONTACT_LINK % login_url, html=True)
        # The padlock only leads to the login page: no iMER is registered yet.
        assertNotContains(response, "service_contact_phone")
        assertNotContains(response, "service_contact_email")

    def test_locked_contact_button_login_keeps_the_next_url(self, client):
        # The padlock must link to the first step of the login funnel: "login:existing_user" only
        # works once the email was submitted, and would drop the next param.
        service = ServiceFactory(
            contact_email="contact@example.com",
            contact_phone="01 23 45 67 89",
            extra={"is_contact_public": False},
        )
        service_url = self.get_service_url(service)
        user = PrescriberFactory(email="sender@example.com", identity_provider=IdentityProvider.DJANGO)

        response = client.get(service_url)
        login_url = f"{self.LOGIN_URL}?next={urlencode(service_url)}"
        assertContains(response, self.LOCKED_PHONE_CONTACT_LINK % login_url, html=True)

        # Following the padlock displays the login form, which carries the next url over.
        response = client.get(login_url)
        assertContains(response, f'value="{service_url}"')

        response = client.post(login_url, data={"email": user.email})
        assertRedirects(
            response,
            reverse(
                "login:existing_user",
                query={"back_url": f"/accounts/login/?next={urlencode(service_url)}", "next": service_url},
            ),
        )

    def test_detail_orient_button_has_padlock_for_unauthenticated_user(self, client):
        service = ServiceFactory(contact_email="contact@example.com")
        service_url = self.get_service_url(service)

        response = client.get(service_url)

        assertContains(
            response,
            self.LOCKED_ORIENT_BTN_LINK % f"{self.LOGIN_URL}?next={urlencode(service_url)}",
            html=True,
        )

        client.force_login(PrescriberFactory())
        response = client.get(service_url)
        assertContains(response, self.ORIENT_BTN_LABEL)
        assertNotContains(response, "lock-line")

    def test_detail_with_source_link(self, client):
        user = PrescriberFactory()
        service_with_link = ServiceFactory(
            uid="test-with-link-uid",
            source__value="dora",
            source_link="https://dora.inclusion.gouv.fr/services/test",
            updated_on="2025-01-15",
            structure__uid="test-structure-with-link-uid",
            structure__updated_on="2025-01-15",
        )
        client.force_login(user)
        response = client.get(self.get_service_url(service_with_link))
        assertContains(response, '<link rel="canonical" href="https://dora.inclusion.gouv.fr/services/test">')

    def test_detail_without_source_link(self, client):
        user = PrescriberFactory()
        service_no_link = ServiceFactory(
            uid="test-no-link-uid",
            source_link="",
            updated_on="2025-01-15",
            structure__uid="test-structure-no-link-uid",
            structure__updated_on="2025-01-15",
        )
        client.force_login(user)
        response = client.get(self.get_service_url(service_no_link))
        assertNotContains(response, 'rel="canonical"')

    def test_detail_orientation_url_points_to_wizard_start(self, client):
        user = PrescriberFactory()
        service = ServiceFactory(
            uid="test-wizard-uid",
            updated_on="2025-01-15",
            structure__uid="test-structure-wizard-uid",
            structure__updated_on="2025-01-15",
        )
        client.force_login(user)

        response = client.get(self.get_service_url(service))

        assert response.status_code == 200
        action_box = str(parse_response_to_soup(response, ".c-box--action"))
        wizard_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})
        assert wizard_url in action_box

    def test_detail_credential_documents_empty(self, client):
        service = ServiceFactory(
            uid="test-creds-empty-uid",
            updated_on="2025-01-15",
            extra=None,
            structure__uid="test-structure-creds-empty-uid",
            structure__updated_on="2025-01-15",
        )
        response = client.get(self.get_service_url(service))
        assert response.status_code == 200
        assert response.context["credential_documents"] == []
        assertNotContains(response, self.FORMS_TO_FILL)

    def test_detail_credential_documents(self, client, snapshot):
        service = ServiceFactory(
            uid="test-creds-uid",
            updated_on="2025-01-15",
            extra={
                "forms": [
                    {"name": "my_form.pdf", "url": "production/eed8a0d4-238d-4921-a133-f5895e79fafb/my_form.pdf"},
                    {
                        "name": "justificatif.docx",
                        "url": "production/eed8a0d4-238d-4921-a133-f5895e79fafb/justificatif.docx",
                    },
                ],
                "online_form": "https://example.com/formulaire-inscription",
            },
            structure__uid="test-structure-creds-uid",
            structure__updated_on="2025-01-15",
        )
        s3_urls = [
            "https://s3.example.com/my_form.pdf?token=aaa",
            "https://s3.example.com/justificatif.docx?token=bbb",
        ]
        with patch(
            "itou.insertion.models.generate_dora_storage_url",
            side_effect=s3_urls,
        ) as mock_generate_url:
            response = client.get(self.get_service_url(service))

        assertContains(response, self.FORMS_TO_FILL)
        assert response.context["credential_documents"] == [
            ("my_form.pdf", "https://s3.example.com/my_form.pdf?token=aaa"),
            ("justificatif.docx", "https://s3.example.com/justificatif.docx?token=bbb"),
        ]
        mock_generate_url.assert_any_call("production/eed8a0d4-238d-4921-a133-f5895e79fafb/my_form.pdf")
        mock_generate_url.assert_any_call("production/eed8a0d4-238d-4921-a133-f5895e79fafb/justificatif.docx")
        assert pretty_indented(parse_response_to_soup(response, "#credentials-documents")) == snapshot

    def test_format_categories_no_thematics(self):
        service = ServiceFactory(
            uid="test-categories-uid",
            updated_on="2025-01-15",
            structure__uid="test-structure-categories-uid",
            structure__updated_on="2025-01-15",
            thematics=[],
        )
        assert self.format_categories(service) == []

    def test_format_categories_single_thematic(self):
        thematic = GenericReferenceItemFactory(
            kind=GenericReferenceItemKind.THEMATIC,
            value="choisir-un-metier--explorer-des-metiers",
            label="Explorer des métiers",
        )
        service = ServiceFactory(
            uid="test-categories-uid",
            updated_on="2025-01-15",
            structure__uid="test-structure-categories-uid",
            structure__updated_on="2025-01-15",
            thematics=[thematic],
        )
        assert self.format_categories(service) == [("Choisir un métier", "Explorer des métiers")]

    def test_format_categories_multiple_categories(self):
        thematic_a = GenericReferenceItemFactory(
            kind=GenericReferenceItemKind.THEMATIC,
            value="choisir-un-metier--explorer-des-metiers",
            label="Explorer des métiers",
        )
        thematic_b = GenericReferenceItemFactory(
            kind=GenericReferenceItemKind.THEMATIC,
            value="creer-une-entreprise--definir-son-projet",
            label="Définir son projet",
        )
        service = ServiceFactory(
            uid="test-categories-uid",
            updated_on="2025-01-15",
            structure__uid="test-structure-categories-uid",
            structure__updated_on="2025-01-15",
            thematics=[thematic_a, thematic_b],
        )
        assert self.format_categories(service) == [
            ("Choisir un métier", "Explorer des métiers"),
            ("Créer une entreprise", "Définir son projet"),
        ]

    def test_format_categories_groups_thematics_by_category(self):
        thematic_a = GenericReferenceItemFactory(
            kind=GenericReferenceItemKind.THEMATIC,
            value="creer-une-entreprise--developper-son-entreprise",
            label="Développer son entreprise",
        )
        thematic_b = GenericReferenceItemFactory(
            kind=GenericReferenceItemKind.THEMATIC,
            value="creer-une-entreprise--definir-son-projet",
            label="Définir son projet",
        )
        service = ServiceFactory(
            uid="test-categories-grouped-uid",
            updated_on="2025-01-15",
            structure__uid="test-structure-categories-grouped-uid",
            structure__updated_on="2025-01-15",
            thematics=[thematic_a, thematic_b],
        )
        assert self.format_categories(service) == [
            ("Créer une entreprise", "Définir son projet, Développer son entreprise"),
        ]

    @pytest.mark.parametrize(
        "user_factory,assertion",
        [
            (None, assertContains),
            (JobSeekerFactory, assertContains),
            (PrescriberFactory, assertContains),
            (EmployerFactory, assertContains),
            (LaborInspectorFactory, assertNotContains),
            (ItouStaffFactory, assertNotContains),
        ],
    )
    def test_card_view_register_mobilization_event_per_user_kind(self, client, user_factory, assertion):
        service = ServiceFactory(contact_email="contact@example.com")
        if user_factory:
            client.force_login(user_factory())
        response = client.get(self.get_service_url(service))

        assertion(response, f'body.set("service_uid", "{service.uid}");')

    @pytest.mark.parametrize(
        "user_factory,assertion_mailto,assertion_button",
        [
            (None, assertContains, assertNotContains),
            (ItouStaffFactory, assertContains, assertNotContains),
            (JobSeekerFactory, assertNotContains, assertNotContains),  # the action bar is hidden to job seekers
            (LaborInspectorFactory, assertContains, assertNotContains),
            (PrescriberFactory, assertNotContains, assertContains),
            (EmployerFactory, assertNotContains, assertContains),
        ],
    )
    def test_render_email_contact_button(self, client, user_factory, assertion_mailto, assertion_button):
        service = ServiceFactory(contact_email="contact@example.com", extra={"is_contact_public": True})
        if user_factory:
            client.force_login(user_factory())
        response = client.get(self.get_service_url(service))

        # Users who cannot orient only get a mailto link, the others open the send email modal.
        assertion_mailto(response, f"mailto:{service.contact_email}")
        assertion_button(response, self.EMAIL_CONTACT_BTN, html=True)

    @pytest.mark.parametrize(
        "user_factory,assertion",
        [
            (None, assertContains),
            (ItouStaffFactory, assertContains),
            (JobSeekerFactory, assertNotContains),  # the action bar is hidden to job seekers
            (LaborInspectorFactory, assertContains),
            (PrescriberFactory, assertContains),
            (EmployerFactory, assertContains),
        ],
    )
    def test_render_phone_modal(self, client, user_factory, assertion):
        service = ServiceFactory(contact_phone="01 23 45 67 89", extra={"is_contact_public": True})
        if user_factory:
            client.force_login(user_factory())
        response = client.get(self.get_service_url(service))

        assertion(response, self.PHONE_CONTACT_BTN, html=True)
        modal = parse_response_to_soup(response, "#service-contact-phone-modal")
        save_button = modal.find("button", string="Enregistrer dans le tableau de suivi")
        if user_factory in (PrescriberFactory, EmployerFactory):
            assert not save_button.has_attr("disabled")
            assert modal.find("form")["action"] == reverse(
                "insertion_views:start_contact_orientation", kwargs={"service_uid": service.uid}
            )
            assert modal.find("textarea", {"name": "notes"})
        else:
            # Users who cannot orient only see the contact details.
            assert save_button is None
            assert modal.find("textarea", {"name": "notes"}) is None

    @pytest.mark.parametrize(
        "user_factory,do_snapshot",
        [
            (None, False),
            (ItouStaffFactory, False),
            (JobSeekerFactory, False),
            (LaborInspectorFactory, False),
            (partial(PrescriberFactory, for_snapshot=True), True),
            (partial(EmployerFactory, for_snapshot=True), True),
        ],
        ids=["anonymous", "itou_staff", "job_seeker", "labor_inspector", "prescriber", "employer"],
    )
    def test_render_send_email_to_service_modal(self, client, user_factory, do_snapshot, snapshot):
        service = ServiceFactory(contact_email="contact@example.com", uid="service-uid-1", name="Sers-vis")
        if user_factory:
            client.force_login(user_factory())
        response = client.get(self.get_service_url(service))

        modal_id = 'id="service-send-email-modal"'
        if do_snapshot:
            assert pretty_indented(parse_response_to_soup(response, selector="#service-send-email-modal")) == snapshot(
                name="send-email-modal"
            )
            assert response.context.get("send_email_form") is not None
            assertContains(response, modal_id)
        else:
            assert response.context.get("send_email_form") is None
            assertNotContains(response, modal_id)

    @pytest.mark.parametrize(
        "membership_factory",
        [
            partial(
                PrescriberMembershipFactory,
                user__for_snapshot=True,
                organization__for_snapshot=True,
                organization__authorized=True,
            ),
            partial(
                PrescriberMembershipFactory,
                user__for_snapshot=True,
                organization__for_snapshot=True,
                organization__authorized=False,
            ),
            partial(CompanyMembershipFactory, user__for_snapshot=True, company__for_snapshot=True),
            partial(CompanyMembershipFactory, user__for_snapshot=True, company__for_snapshot=True, user__phone=""),
        ],
        ids=["authorized_prescriber", "prescriber", "employer", "employer_no_phone"],
    )
    @pytest.mark.parametrize(
        "job_seeker_factory",
        [
            None,
            partial(JobSeekerFactory, for_snapshot=True),
            partial(JobSeekerFactory, city="", jobseeker_profile__birthdate=datetime.date(2000, 1, 1)),
            partial(
                JobSeekerFactory, city="Vannes", department="56", post_code="56000", jobseeker_profile__birthdate=None
            ),
            partial(JobSeekerFactory, city="Vannes", department="", jobseeker_profile__birthdate=None),
        ],
        ids=[
            "no_job_seeker",
            "job_seeker_full_info",
            "job_seeker_age_only",
            "job_seeker_city_and_dept",
            "job_seeker_city_only",
        ],
    )
    @freeze_time("2026-01-01")
    def test_prefilled_email_sent_to_service_provider(self, client, membership_factory, job_seeker_factory, snapshot):
        service = ServiceFactory(uid="service-uid-1", name="Sers-vis")
        url = self.get_service_url(service)
        if job_seeker := job_seeker_factory:
            job_seeker = job_seeker_factory()
            url += f"?job_seeker_public_id={job_seeker.public_id}"

        client.force_login(membership_factory().user)
        response = client.get(url)
        # The htmx POST target keeps the job seeker public id of the current page.
        replace_in_attr = [("hx-post", str(job_seeker.public_id), "[PUBLIC ID of JobSeeker]")] if job_seeker else None
        assert pretty_indented(
            parse_response_to_soup(response, selector="#service-send-email-content", replace_in_attr=replace_in_attr)
        ) == snapshot(name="send-email-content")

    @pytest.mark.parametrize(
        "user_factory,is_htmx,expected_status_code",
        [
            (None, True, 403),
            (ItouStaffFactory, True, 403),
            (JobSeekerFactory, True, 403),
            (LaborInspectorFactory, True, 403),
            (PrescriberFactory, False, 403),
            (PrescriberFactory, True, 200),
            (EmployerFactory, False, 403),
            (EmployerFactory, True, 200),
        ],
    )
    def test_post_access(self, client, user_factory, is_htmx, expected_status_code):
        service = ServiceFactory(contact_email="contact@example.com", uid="service-uid-1", name="Sers-vis")
        headers = {"HX-Request": "true"} if is_htmx else {}
        if user_factory:
            client.force_login(user_factory())
        response = client.post(self.get_service_url(service), headers=headers)

        assert response.status_code == expected_status_code

    def test_cannot_post_when_no_contact_email(self, client):
        service = ServiceFactory(contact_email="")
        headers = {"HX-Request": "true"}
        client.force_login(PrescriberFactory())
        response = client.post(self.get_service_url(service), headers=headers)
        assert response.status_code == 403

    @pytest.mark.parametrize(
        "membership_factory",
        [
            partial(PrescriberMembershipFactory, user__email="sender@example.com"),
            partial(CompanyMembershipFactory, user__email="sender@example.com"),
        ],
    )
    def test_professional_sends_email_to_service_provider(self, client, membership_factory, settings, mailoutbox):
        service = ServiceFactory(contact_email="contact@example.com")
        membership = membership_factory()
        sender = membership.user
        if isinstance(membership, PrescriberMembership):
            sender_prescriber_organization = membership.organization
            sender_company = None
        else:
            sender_prescriber_organization = None
            sender_company = membership.company
        client.force_login(sender)
        headers = {"HX-Request": "true"}

        # First, try to send an empty message.
        data = {"body": "   "}
        response = client.post(self.get_service_url(service), headers=headers, data=data)
        assertContains(response, "Ce champ est obligatoire.")
        assert not MobilizationEmail.objects.exists()
        assert len(mailoutbox) == 0

        # Now send a correct form.
        data = {"body": "Bonjour, je souhaiterais orienter un usager."}
        response = client.post(self.get_service_url(service), headers=headers, data=data)

        # The email is sent, the user is then redirected to the follow up table save procedure.
        assert response["HX-Redirect"] == reverse(
            "insertion_views:start_contact_orientation",
            kwargs={"service_uid": service.uid},
            query={"kind": "email"},
        )
        mobilization_email = MobilizationEmail.objects.filter(
            sender=sender,
            sender_prescriber_organization=sender_prescriber_organization,
            sender_company=sender_company,
            service=service,
        ).get()

        [email_to_service] = mailoutbox
        assert email_to_service.to == [service.contact_email]
        assert (
            email_to_service.from_email
            == f"{sender.get_full_name()} {product_name('via')} <{settings.DEFAULT_FROM_EMAIL}>"
        )
        inbound_parsing_address = generate_inbound_parsing_address(
            InboundParsingKind.SERVICE_ANSWER, mobilization_email.inbound_parsing_key
        )
        assert email_to_service.reply_to == [
            f"{sender.get_full_name()} {product_name('via')} <{inbound_parsing_address}>"
        ]

    def test_mobilization_email_is_associated_to_last_mobilization_event(self, client):
        service = ServiceFactory(contact_email="contact@example.com")
        membership = PrescriberMembershipFactory()
        sender = membership.user
        sender_prescriber_organization = membership.organization
        client.force_login(sender)
        headers = {"HX-Request": "true"}

        # Wrong user
        MobilizationEventFactory(
            user=PrescriberFactory(),
            prescriber_organization=sender_prescriber_organization,
            service=service,
            structure=service.structure,
            kind=MobilizationEventKind.SERVICE_CONTACT_EMAIL,
        )
        # Wrong organization
        MobilizationEventFactory(
            user=sender,
            prescriber_organization=PrescriberOrganizationFactory(),
            service=service,
            structure=service.structure,
            kind=MobilizationEventKind.SERVICE_CONTACT_EMAIL,
        )
        # Wrong service
        MobilizationEventFactory(
            user=sender,
            prescriber_organization=sender_prescriber_organization,
            service=ServiceFactory(),
            structure=StructureFactory(),
            kind=MobilizationEventKind.SERVICE_CONTACT_EMAIL,
        )
        # Wrong kind
        MobilizationEventFactory(
            user=sender,
            prescriber_organization=sender_prescriber_organization,
            service=service,
            structure=StructureFactory(),
            kind=MobilizationEventKind.SERVICE_ORIENTATION,
        )
        # Wrong kind: the deprecated kind is not picked up anymore
        MobilizationEventFactory(
            user=sender,
            prescriber_organization=sender_prescriber_organization,
            service=service,
            structure=service.structure,
            kind=MobilizationEventKind.SERVICE_CONTACT,
        )
        data = {"body": "Bonjour, je souhaiterais orienter un usager."}
        client.post(self.get_service_url(service), headers=headers, data=data)
        mobilization_email = MobilizationEmail.objects.filter(
            sender=sender,
            sender_prescriber_organization=sender_prescriber_organization,
            service=service,
        ).get()
        assert mobilization_email.mobilization_event is None

        # Good one
        first_mobilization_event = MobilizationEventFactory(
            user=sender,
            prescriber_organization=sender_prescriber_organization,
            service=service,
            structure=service.structure,
            kind=MobilizationEventKind.SERVICE_CONTACT_EMAIL,
        )
        client.post(self.get_service_url(service), headers=headers, data=data)
        mobilization_email = MobilizationEmail.objects.filter(
            sender=sender,
            sender_prescriber_organization=sender_prescriber_organization,
            service=service,
        ).last()
        assert mobilization_email.mobilization_event == first_mobilization_event

        # Take the last one
        second_mobilization_event = MobilizationEventFactory(
            user=sender,
            prescriber_organization=sender_prescriber_organization,
            service=service,
            structure=service.structure,
            kind=MobilizationEventKind.SERVICE_CONTACT_EMAIL,
        )
        client.post(self.get_service_url(service), headers=headers, data=data)
        mobilization_email = MobilizationEmail.objects.filter(
            sender=sender,
            sender_prescriber_organization=sender_prescriber_organization,
            service=service,
        ).last()
        assert mobilization_email.mobilization_event == second_mobilization_event


class TestStartContactOrientation:
    def get_url(self, service, **query):
        return reverse(
            "insertion_views:start_contact_orientation",
            kwargs={"service_uid": service.uid},
            query=query,
        )

    @pytest.mark.parametrize(
        "kind,event_kind",
        [
            ("tel", MobilizationEventKind.SERVICE_CONTACT_PHONE),
            ("email", MobilizationEventKind.SERVICE_CONTACT_EMAIL),
        ],
    )
    def test_creates_contact_orientation_with_known_job_seeker(
        self,
        client,
        mailoutbox,
        kind,
        event_kind,
    ):
        membership = PrescriberMembershipFactory(user__phone="01 23 45 67 89")
        sender = membership.user
        service = ServiceFactory(contact_phone="01 23 45 67 89")
        job_seeker = JobSeekerFactory()
        client.force_login(sender)
        # The iMER registered when clicking "Appeler" / "Envoyer un email".
        event = MobilizationEventFactory(
            user=sender,
            prescriber_organization=membership.organization,
            service=service,
            structure=service.structure,
            kind=event_kind,
            hashed_session_key=hashlib.sha256(client.session.session_key.encode()).hexdigest(),
        )

        response = client.post(
            self.get_url(service, job_seeker_public_id=job_seeker.public_id),
            data={"kind": kind, "notes": "Rappeler la semaine prochaine."},
        )

        orientation = Orientation.objects.get()
        assertRedirects(
            response,
            reverse("insertion_views:orientation_details_for_sender", kwargs={"orientation_id": orientation.id}),
        )
        assert orientation.status == OrientationStatus.DIRECT_CONTACT
        assert orientation.service == service
        assert orientation.beneficiary == job_seeker
        assert orientation.sender == sender
        assert orientation.sender_kind == SenderKind.PRESCRIBER
        assert orientation.sender_prescriber_organization == membership.organization
        assert orientation.referent_notes == "Rappeler la semaine prochaine."
        assert orientation.referent_email == sender.email
        assert orientation.referent_last_name == sender.last_name
        assert orientation.referent_first_name == sender.first_name
        # The referent phone is normalized from the sender's own phone number.
        assert orientation.referent_phone == "0123456789"
        assert orientation.contact_kind == kind
        # The iMER is linked to the created orientation.
        event.refresh_from_db()
        assert event.orientation == orientation
        assert JobSeekerAssignment.objects.filter(job_seeker=job_seeker, professional=sender).exists()
        # No notification is sent: the user already contacted the service themselves.
        assert len(mailoutbox) == 0
        assert not OrientationProcessLink.objects.exists()

    def test_email_body_is_saved_as_referent_notes(self, client):
        service = ServiceFactory(contact_email="contact@example.com")
        job_seeker = JobSeekerFactory()
        client.force_login(PrescriberMembershipFactory().user)
        body = "Bonjour, je souhaiterais orienter un usager."

        # Sending the email redirects to the follow up table save procedure.
        response = client.post(
            reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid}),
            headers={"HX-Request": "true"},
            data={"body": body},
        )
        follow_up_url = self.get_url(service, kind="email", job_seeker_public_id=job_seeker.public_id)
        client.get(follow_up_url)

        orientation = Orientation.objects.get()
        assert orientation.status == OrientationStatus.DIRECT_CONTACT
        assert orientation.referent_notes == body
        assert response["HX-Redirect"] == self.get_url(service, kind="email")

    def test_employer_sender(self, client):
        membership = CompanyMembershipFactory()
        service = ServiceFactory(contact_phone="01 23 45 67 89")
        job_seeker = JobSeekerFactory()
        client.force_login(membership.user)

        client.post(self.get_url(service, job_seeker_public_id=job_seeker.public_id), data={"kind": "tel"})

        orientation = Orientation.objects.get()
        assert orientation.sender_kind == SenderKind.EMPLOYER
        assert orientation.sender_company == membership.company
        assert orientation.sender_prescriber_organization is None
        assert orientation.referent_notes == ""
        assert orientation.contact_kind == OrientationContactKind.PHONE

    def test_without_job_seeker_goes_through_the_selection_tunnel(self, client):
        membership = PrescriberMembershipFactory()
        sender = membership.user
        # A phone only service: it cannot be oriented to via the internal form.
        service = ServiceFactory(contact_email="", contact_phone="01 23 45 67 89")
        job_seeker = JobSeekerFactory()
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker, professional=sender, prescriber_organization=membership.organization
        )
        client.force_login(sender)

        response = client.post(self.get_url(service), data={"kind": "tel", "notes": "Pas joignable."})
        select_url = reverse(
            "insertion_views:orientation_select_job_seeker",
            kwargs={"service_uid": service.uid},
            query={"kind": "tel"},
        )
        assertRedirects(response, select_url)
        assert not Orientation.objects.exists()

        # The selection screen is reachable even though the service is not orientable,
        # and explains why a job seeker is needed to save the "prise de contact".
        response = client.get(select_url)
        assert response.status_code == 200
        assertContains(response, CONTACT_ORIENTATION_BANNER)

        # Selecting a job seeker comes back to the "prise de contact" view.
        response = client.post(select_url, data={"job_seeker": job_seeker.public_id})
        assertRedirects(
            response,
            self.get_url(service, kind="tel", job_seeker_public_id=job_seeker.public_id),
            fetch_redirect_response=False,
        )

        # The light creation tunnel comes back through the wizard entry point, which resumes the contact orientation.
        start_orientation_url = reverse(
            "insertion_views:start_orientation",
            kwargs={"service_uid": service.uid},
            query={"kind": "tel", "job_seeker_public_id": job_seeker.public_id},
        )
        response = client.get(start_orientation_url)
        assertRedirects(
            response,
            self.get_url(service, kind="tel", job_seeker_public_id=job_seeker.public_id),
            fetch_redirect_response=False,
        )

        response = client.get(self.get_url(service, kind="tel", job_seeker_public_id=job_seeker.public_id))
        orientation = Orientation.objects.get()
        assertRedirects(
            response,
            reverse("insertion_views:orientation_details_for_sender", kwargs={"orientation_id": orientation.id}),
        )
        # The notes typed in the modal survived the tunnel.
        assert orientation.referent_notes == "Pas joignable."
        assert orientation.status == OrientationStatus.DIRECT_CONTACT

    def test_abandoned_contact_orientation_does_not_hijack_a_plain_orientation(self, client):
        """Going back and starting a regular orientation must ignore the pending "prise de contact"."""
        membership = PrescriberMembershipFactory()
        sender = membership.user
        service = ServiceFactory(contact_email="contact@example.com", contact_phone="01 23 45 67 89")
        job_seeker = JobSeekerFactory()
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker, professional=sender, prescriber_organization=membership.organization
        )
        client.force_login(sender)

        # A "prise de contact" is started, then abandoned: its session key remains.
        client.post(self.get_url(service), data={"kind": "tel", "notes": "Pas joignable."})
        assert CONTACT_ORIENTATION_SESSION_KEY in client.session

        # "Orienter votre usager en ligne" sends the user to the selection screen, without the banner.
        start_orientation_url = reverse("insertion_views:start_orientation", kwargs={"service_uid": service.uid})
        select_url = reverse("insertion_views:orientation_select_job_seeker", kwargs={"service_uid": service.uid})
        response = client.get(start_orientation_url, follow=True)
        assertRedirects(response, select_url)
        assertNotContains(response, CONTACT_ORIENTATION_BANNER)

        # Selecting a job seeker runs the orientation wizard instead of saving a direct contact.
        response = client.post(select_url, data={"job_seeker": job_seeker.public_id})
        assertRedirects(
            response,
            reverse(
                "insertion_views:start_orientation",
                kwargs={"service_uid": service.uid},
                query={"job_seeker_public_id": job_seeker.public_id},
            ),
            fetch_redirect_response=False,
        )
        response = client.get(response["Location"], follow=True)
        assert response.status_code == 200
        assert not Orientation.objects.exists()

    def test_modal_form_action_carries_the_job_seeker(self, client):
        """The modal posts the job seeker in the query: get_job_seeker_from_request() only reads request.GET."""
        service = ServiceFactory(contact_phone="01 23 45 67 89", uid="service-uid-1")
        job_seeker = JobSeekerFactory()
        client.force_login(PrescriberMembershipFactory().user)

        card_url = reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid})
        response = client.get(card_url, data={"job_seeker_public_id": job_seeker.public_id})
        form = parse_response_to_soup(response, selector="#service-contact-phone-modal form")
        assert form["action"] == self.get_url(service, job_seeker_public_id=job_seeker.public_id)

        # Submitting it saves the orientation without going through the selection tunnel.
        response = client.post(form["action"], data={"kind": "tel", "notes": ""})
        orientation = Orientation.objects.get()
        assertRedirects(
            response,
            reverse("insertion_views:orientation_details_for_sender", kwargs={"orientation_id": orientation.id}),
        )
        assert orientation.beneficiary == job_seeker
        assert orientation.status == OrientationStatus.DIRECT_CONTACT

    def test_modal_form_action_without_job_seeker(self, client):
        service = ServiceFactory(contact_phone="01 23 45 67 89", uid="service-uid-1")
        client.force_login(PrescriberMembershipFactory().user)

        card_url = reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid})
        response = client.get(card_url)
        form = parse_response_to_soup(response, selector="#service-contact-phone-modal form")
        assert form["action"] == self.get_url(service)

    def test_bad_kind(self, client):
        service = ServiceFactory()
        job_seeker = JobSeekerFactory()
        client.force_login(PrescriberMembershipFactory().user)

        response = client.post(
            self.get_url(service, job_seeker_public_id=job_seeker.public_id), data={"kind": "carrier pigeon"}
        )
        assert response.status_code == 404
        assert not Orientation.objects.exists()

    @pytest.mark.parametrize("user_factory", [JobSeekerFactory, LaborInspectorFactory, ItouStaffFactory])
    def test_forbidden_for_users_who_cannot_orient(self, client, user_factory):
        service = ServiceFactory()
        job_seeker = JobSeekerFactory()
        client.force_login(user_factory())

        response = client.post(self.get_url(service, job_seeker_public_id=job_seeker.public_id), data={"kind": "tel"})
        assert response.status_code == 403
        assert not Orientation.objects.exists()


class TestOrientationDetailsForSender:
    def get_orientation_url(self, orientation):
        return reverse("insertion_views:orientation_details_for_sender", kwargs={"orientation_id": orientation.id})

    def get_job_seeker_details_url(self, job_seeker):
        return reverse("job_seekers_views:details", kwargs={"public_id": job_seeker.public_id})

    CHECKED_AT = datetime.datetime(2026, 11, 5, tzinfo=datetime.UTC)

    @pytest.mark.parametrize(
        "profile_kwargs,expected,not_expected",
        [
            pytest.param(
                {
                    "jobseeker_profile__rsa_certified_beneficiary": True,
                    "jobseeker_profile__rsa_certified_start_date": datetime.date(2024, 8, 1),
                    "jobseeker_profile__rsa_certification_checked_at": CHECKED_AT,
                },
                ["Ouverts depuis le 01/08/2024", "vérifié le 05/11/2026"],
                ["Fermés"],
                id="beneficiary",
            ),
            pytest.param(
                {
                    "jobseeker_profile__rsa_certified_beneficiary": False,
                    "jobseeker_profile__rsa_certification_checked_at": CHECKED_AT,
                },
                ["Fermés", "vérifié le 05/11/2026"],
                ["Ouverts depuis le 01/08/2024"],
                id="not_beneficiary",
            ),
            pytest.param(
                {},
                ["Non renseigné"],
                ["Ouverts depuis le 01/08/2024", "Fermés", "vérifié le 05/11/2026"],
                id="never_checked",
            ),
            pytest.param(
                # Identity not found by API Particulier: checked, but still no answer.
                {"jobseeker_profile__rsa_certification_checked_at": CHECKED_AT},
                ["vérifié le 05/11/2026"],
                [
                    "Ouverts depuis le 01/08/2024",
                    "Fermés",
                ],
                id="checked_without_answer",
            ),
        ],
    )
    def test_rsa_rights_are_displayed(self, client, profile_kwargs, expected, not_expected):
        membership = PrescriberMembershipFactory(organization__authorized=True)
        beneficiary = JobSeekerFactory(for_snapshot=True, **profile_kwargs)
        orientation = OrientationFactory(
            beneficiary=beneficiary,
            sender=membership.user,
            sender_prescriber_organization=membership.organization,
            sender_kind=SenderKind.PRESCRIBER,
        )
        assert orientation.status != OrientationStatus.ACCEPTED

        client.force_login(membership.user)
        response = client.get(self.get_orientation_url(orientation))

        assertContains(response, "Droits BRSA")
        for fragment in expected:
            assertContains(response, fragment, html=fragment.startswith("<"))
        for fragment in not_expected:
            assertNotContains(response, fragment, html=fragment.startswith("<"))

    @freeze_time("2026-07-24")
    def test_detail_basic_dora(self, client, snapshot):
        service = ServiceFactory(
            uid="source--service",
            name="S’hair vice",
            updated_on="2025-01-15",
            source__value="dora",
            source__label="Dora",
            source_link="https://domain.fake/services/test-service-uid",
            access_conditions_di="Avoir plus de 18 ans\nRésider en France",
            structure__name="Gonflable",
            structure__uid="structure-uid",
        )

        membership = PrescriberMembershipFactory(organization__authorized=True)
        user = membership.user
        organization = membership.organization

        beneficiary = JobSeekerFactory(
            for_snapshot=True,
            address_line_1="9 Allée des Peupliers",
            post_code="33000",
            city="Bordeaux",
            jobseeker_profile__birth_country=Country.objects.get(name="DANEMARK"),
            jobseeker_profile__pole_emploi_id="5555555A",
        )  # full beneficiary details

        orientation = OrientationFactory(
            id=uuid.UUID("00000000-1111-2222-3333-444444444444"),
            beneficiary=beneficiary,
            sender=user,
            sender_prescriber_organization=organization,
            sender_kind=SenderKind.PRESCRIBER,
            service=service,
        )

        client.force_login(user)

        with assertSnapshotQueries(snapshot(name="queries")):
            response = client.get(self.get_orientation_url(orientation))

        assert pretty_indented(parse_response_to_soup(response, selector="#main")) == snapshot(name="page")
        assertContains(response, self.get_job_seeker_details_url(beneficiary))

    @freeze_time("2026-07-24")
    def test_detail_basic_not_dora(self, client, snapshot):
        service = ServiceFactory(
            uid="source--service",
            name="S’hair vice",
            updated_on="2025-01-15",
            source__value="other",
            source__label="Other",
            access_conditions_di="Être orienté par un prescripteur\nAvoir 18 ans",
            structure__name="Gonflable",
            structure__uid="structure-uid",
        )

        membership = PrescriberMembershipFactory(organization__authorized=True)
        user = membership.user
        organization = membership.organization

        beneficiary = JobSeekerFactory(for_snapshot=True)

        orientation = OrientationFactory(
            id=uuid.UUID("00000000-1111-2222-3333-444444444444"),
            beneficiary=beneficiary,
            sender=user,
            sender_prescriber_organization=organization,
            sender_kind=SenderKind.PRESCRIBER,
            service=service,
        )

        client.force_login(user)
        response = client.get(self.get_orientation_url(orientation))

        assert pretty_indented(parse_response_to_soup(response, selector="#main")) == snapshot(name="page")
        assertContains(response, self.get_job_seeker_details_url(beneficiary))

    @freeze_time("2026-07-24")
    def test_detail_with_all_fields_dora(self, client, snapshot):
        service = ServiceFactory(
            uid="test-service-full-uid",
            name="Service complet",
            updated_on="2025-06-01",
            source__value="dora",
            access_conditions_di="Être orienté par un prescripteur.",
            mobilizations_details="Contacter le service par téléphone.",
            contact_email="contact@service.fr",
            contact_phone="01 23 45 67 89",
            structure__name="Structure complète",
            structure__uid="structure-uid",
        )
        beneficiary = JobSeekerFactory(for_snapshot=True)

        for membership_factory in [
            partial(PrescriberMembershipFactory, organization__authorized=True),
            CompanyMembershipFactory,
        ]:
            # Output should be the same for prescribers and employers
            membership = membership_factory()
            user = membership.user
            organization = membership.organization if isinstance(membership, PrescriberMembership) else None
            company = membership.company if isinstance(membership, CompanyMembership) else None

            orientation = OrientationFactory(
                id=uuid.UUID("00000000-1111-2222-3333-444444444444"),
                beneficiary=beneficiary,
                sender=user,
                sender_prescriber_organization=organization,
                sender_company=company,
                sender_kind=SenderKind.PRESCRIBER if organization else SenderKind.EMPLOYER,
                service=service,
                beneficiary_contact_preferences=[
                    BeneficiaryContactPreference.EMAIL,
                    BeneficiaryContactPreference.PHONE,
                    BeneficiaryContactPreference.OTHER,
                ],
                beneficiary_other_contact_method="courrier postal",
                beneficiary_availability=datetime.date(2026, 7, 31),
                requirements=["NonAffiché"],
                situation=["NonAffiché"],
                situation_other="NonAffiché",
                referent_last_name="NonAffiché",
                referent_first_name="NonAffiché",
                referent_email="NonAffiché",
                referent_phone="NonAffiché",
                orientation_reasons="Pour améliorer l’embauchabilité de cette bénéficiaire.",
                status=OrientationStatus.ACCEPTED,
                processing_date=datetime.datetime(2099, 12, 31, 23, 59, tzinfo=datetime.UTC),  # not displayed
                duration_weekly_hours=5,
                duration_weeks=8,
                data_protection_commitment=False,  # not displayed
            )
            document = FileFactory(key="orientations/cv.pdf")
            orientation.documents.set([document])

            client.force_login(user)
            response = client.get(self.get_orientation_url(orientation))

            assert pretty_indented(
                parse_response_to_soup(
                    response,
                    selector="#main",
                    replace_in_attr=[("href", str(document.pk), "[PK of File]")],
                )
            ) == snapshot(name="page")
            assertNotContains(response, "NonAffiché")

            orientation.delete()
            document.delete()

    @pytest.mark.parametrize("is_in_qpv,assertion", [(True, assertContains), (False, assertNotContains)])
    def test_address_qpv(self, client, is_in_qpv, assertion):
        create_qpv("QP075019")
        membership = PrescriberMembershipFactory(organization__authorized=True)
        beneficiary = JobSeekerFactory(
            for_snapshot=True,
            geocoding_score=1,
            coords=coords_to_geometry("48.85592", "2.41299") if is_in_qpv else Point(0, 0),
        )
        orientation = OrientationFactory(
            beneficiary=beneficiary,
            sender=membership.user,
            sender_prescriber_organization=membership.organization,
        )
        qpv_markup = '<span class="badge badge-sm rounded-pill bg-success text-white">QPV</span>'

        client.force_login(membership.user)

        response = client.get(self.get_orientation_url(orientation))
        assertion(response, qpv_markup, html=True)

    @pytest.mark.parametrize(
        "user_factory,status_code",
        [
            (ItouStaffFactory, 403),
            (JobSeekerFactory, 403),
            (LaborInspectorFactory, 403),
            (PrescriberFactory, 404),  # authorized but not in the the sender org
            (EmployerFactory, 404),  # authorized but not in the sender org
        ],
    )
    def test_no_access(self, client, user_factory, status_code):
        orientation = OrientationFactory()
        client.force_login(user_factory())
        response = client.get(self.get_orientation_url(orientation))
        assert response.status_code == status_code

    def test_access_members_of_sender_prescriber_org(self, client):
        membership = PrescriberMembershipFactory()
        user = membership.user
        organization = membership.organization
        other_user = PrescriberMembershipFactory(organization=organization).user

        orientation = OrientationFactory(
            sender=other_user, sender_kind=SenderKind.PRESCRIBER, sender_prescriber_organization=organization
        )
        client.force_login(user)
        response = client.get(self.get_orientation_url(orientation))
        assertContains(response, orientation.service.name)

    def test_access_members_of_sender_company(self, client):
        membership = CompanyMembershipFactory()
        user = membership.user
        company = membership.company
        other_user = CompanyMembershipFactory(company=company).user

        orientation = OrientationFactory(
            sender=other_user,
            sender_kind=SenderKind.EMPLOYER,
            sender_prescriber_organization=None,
            sender_company=company,
        )
        client.force_login(user)
        response = client.get(self.get_orientation_url(orientation))
        assertContains(response, orientation.service.name)

    def test_non_authorized_prescriber_cannot_see_pii(self, client):
        service = ServiceFactory(
            uid="test-service-uid",
            name="Service complet",
            source__value="dora",
            mobilizations_details="Contacter le service par téléphone.",
        )

        membership = PrescriberMembershipFactory()
        user = membership.user
        organization = membership.organization

        beneficiary = JobSeekerFactory(
            title=Title.MME,
            first_name="Marimprobable",
            last_name="Astellrare",
            email="marimprobable.astell@email.fake",
            phone="0987654321",
            jobseeker_profile__pole_emploi_id="5555555A",
            jobseeker_profile__birth_country=Country.objects.get(name="DANEMARK"),
        )

        orientation = OrientationFactory(
            beneficiary=beneficiary,
            sender=user,
            sender_prescriber_organization=organization,
            sender_kind=SenderKind.PRESCRIBER,
            service=service,
            orientation_reasons="Pour améliorer l’embauchabilité de cette bénéficiaire.",
            status=OrientationStatus.ACCEPTED,
        )

        client.force_login(user)
        response = client.get(self.get_orientation_url(orientation))

        assertNotContains(response, f"<strong>{beneficiary.title}</strong>", html=True)
        assertNotContains(response, beneficiary.first_name)
        assertContains(response, "<strong>M…</strong>", html=True)
        assertNotContains(response, beneficiary.last_name)
        assertContains(response, "<strong>A…</strong>", html=True)
        assertNotContains(response, beneficiary.jobseeker_profile.birth_country.name.title())
        assertNotContains(response, beneficiary.email)
        assertNotContains(response, beneficiary.address_on_one_line)
        assertNotContains(response, beneficiary.phone)
        assertNotContains(response, beneficiary.jobseeker_profile.pole_emploi_id)
        assertNotContains(response, self.get_job_seeker_details_url(beneficiary))

    @pytest.mark.parametrize(
        "status, assertion",
        [
            (OrientationStatus.PENDING, assertNotContains),
            (OrientationStatus.REFUSED, assertNotContains),
            (OrientationStatus.EXPIRED, assertNotContains),
            (OrientationStatus.ACCEPTED, assertContains),
        ],
    )
    def test_display_pole_emploi_id_only_for_accepted(self, client, status, assertion):
        service = ServiceFactory()

        membership = PrescriberMembershipFactory(organization__authorized=True)
        user = membership.user
        organization = membership.organization

        beneficiary = JobSeekerFactory(jobseeker_profile__pole_emploi_id="5555555A")

        orientation = OrientationFactory(
            beneficiary=beneficiary,
            sender=user,
            sender_prescriber_organization=organization,
            sender_kind=SenderKind.PRESCRIBER,
            service=service,
            status=status,
        )

        client.force_login(user)
        response = client.get(self.get_orientation_url(orientation))
        assertion(response, "Identifiant France Travail")
        assertion(response, beneficiary.jobseeker_profile.pole_emploi_id)

        beneficiary.jobseeker_profile.pole_emploi_id = ""
        with triggers.fake_context():
            beneficiary.jobseeker_profile.save()

        response = client.get(self.get_orientation_url(orientation))
        assertion(
            response,
            '<li><small>Identifiant France Travail</small><i class="text-disabled">Non renseigné</i></li>',
            html=True,
        )

    @pytest.mark.parametrize("is_active, assertion", [(True, assertContains), (False, assertNotContains)])
    def test_hide_service_link_if_inactive(self, client, is_active, assertion):
        service = ServiceFactory(is_active=is_active)

        membership = PrescriberMembershipFactory(organization__authorized=True)
        user = membership.user
        organization = membership.organization

        orientation = OrientationFactory(
            sender=user,
            sender_prescriber_organization=organization,
            sender_kind=SenderKind.PRESCRIBER,
            service=service,
        )

        client.force_login(user)
        response = client.get(self.get_orientation_url(orientation))
        service_url = reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid})
        servce_button_markup = f"""<a href="{service_url}?back_url={self.get_orientation_url(orientation)}"
                                      class="btn btn-lg btn-secondary" data-matomo-event="true"
                                      data-matomo-category="orientation-detail" data-matomo-action="clic"
                                      data-matomo-option="voir-service">
                <span>Accéder au détail du service</span>
            </a>"""
        assertion(response, servce_button_markup, html=True)

    def test_meta_robots_and_canonical_for_sender(self, client):
        membership = PrescriberMembershipFactory(organization__authorized=True)
        user = membership.user
        organization = membership.organization

        orientation = OrientationFactory(
            sender=user,
            sender_prescriber_organization=organization,
            sender_kind=SenderKind.PRESCRIBER,
        )

        client.force_login(user)
        response = client.get(self.get_orientation_url(orientation))
        assertContains(response, META_ROBOTS_MARKUP, html=True)
        assertContains(response, REL_CANONICAL_MARKUP_FOR_SERVICE_PROVIDER, html=True)


class TestOrientationDetailsForServiceProvider:
    def get_process_link_url(self, link):
        return reverse("insertion_views:orientation_details_for_service_provider", query={"token": link.id})

    @pytest.mark.parametrize("is_authenticated", [True, False])
    def test_access(self, client, is_authenticated):
        # Having an account and being authenticated does not prevent accessing the process page.
        process_link = OrientationProcessLinkFactory()
        assert process_link.first_opened_at is None

        if is_authenticated:
            client.force_login(random_user_kind_factory())

        now = timezone.now()
        with freeze_time(now):
            response = client.get(self.get_process_link_url(process_link))
        assert response.status_code == 200
        process_link.refresh_from_db()
        assert process_link.first_opened_at == now

        client.get(self.get_process_link_url(process_link))
        assert response.status_code == 200
        process_link.refresh_from_db()
        assert process_link.first_opened_at == now

    @freeze_time("2026-07-24")
    def test_detail_basic_dora(self, client, snapshot):
        service = ServiceFactory(
            uid="source--service",
            name="S’hair vice",
            updated_on="2025-01-15",
            source__value="dora",
            source__label="Dora",
            source_link="https://domain.fake/services/test-service-uid",
            access_conditions_di="Avoir plus de 18 ans\nRésider en France",
        )

        membership = PrescriberMembershipFactory(user__for_snapshot=True, organization__for_snapshot=True)
        process_link = OrientationProcessLinkFactory(
            id="1111111111zzzzzzzzzz3333333333_4",
            orientation__id=uuid.UUID("00000000-1111-2222-3333-444444444444"),
            orientation__beneficiary=JobSeekerFactory(
                for_snapshot=True,
                address_line_1="9 Allée des Peupliers",
                post_code="33000",
                city="Bordeaux",
                jobseeker_profile__birth_country=Country.objects.get(name="DANEMARK"),
                jobseeker_profile__pole_emploi_id="5555555A",
            ),  # full beneficiary details
            orientation__service=service,
            orientation__sender=membership.user,
            orientation__sender_prescriber_organization=membership.organization,
            orientation__referent_first_name="Lizzy",
            orientation__referent_last_name="Old",
            orientation__referent_email="referent@email.fake",
            orientation__referent_phone="0203040506",
        )

        with assertSnapshotQueries(snapshot(name="queries")):
            response = client.get(self.get_process_link_url(process_link))

        assert pretty_indented(parse_response_to_soup(response, selector="#main")) == snapshot(name="page")

    @freeze_time("2026-07-24")
    def test_detail_with_all_fields_dora(self, client, snapshot):
        service = ServiceFactory(
            uid="test-service-full-uid",
            name="Service complet",
            updated_on="2025-06-01",
            source__value="dora",
            access_conditions_di="Être orienté par un prescripteur.",
            mobilizations_details="Contacter le service par téléphone.",
            contact_email="contact@service.fr",
            contact_phone="01 23 45 67 89",
            structure__name="Structure complète",
            structure__uid="structure-uid",
        )

        membership = CompanyMembershipFactory(user__for_snapshot=True, company__for_snapshot=True)
        process_link = OrientationProcessLinkFactory(
            id="1111111111zzzzzzzzzz3333333333_4",
            orientation__id=uuid.UUID("00000000-1111-2222-3333-444444444444"),
            orientation__beneficiary=JobSeekerFactory(for_snapshot=True),
            orientation__sender=membership.user,
            orientation__sender_prescriber_organization=None,
            orientation__sender_company=membership.company,
            orientation__sender_kind=SenderKind.EMPLOYER,
            orientation__service=service,
            orientation__beneficiary_contact_preferences=[
                BeneficiaryContactPreference.EMAIL,
                BeneficiaryContactPreference.PHONE,
                BeneficiaryContactPreference.OTHER,
            ],
            orientation__beneficiary_other_contact_method="courrier postal",
            orientation__beneficiary_availability=datetime.date(2026, 7, 31),
            orientation__requirements=["NonAffiché"],
            orientation__situation=["NonAffiché"],
            orientation__situation_other="NonAffiché",
            orientation__referent_first_name="Lizzy",
            orientation__referent_last_name="Old",
            orientation__referent_email="referent@email.fake",
            orientation__referent_phone="0203040506",
            orientation__orientation_reasons="Pour améliorer l’embauchabilité de cette bénéficiaire.",
            orientation__status=OrientationStatus.PENDING,
            orientation__duration_weekly_hours=5,
            orientation__duration_weeks=8,
            orientation__data_protection_commitment=False,  # not displayed
        )
        document = FileFactory(key="orientations/cv.pdf")
        process_link.orientation.documents.set([document])

        response = client.get(self.get_process_link_url(process_link))

        assert pretty_indented(
            parse_response_to_soup(
                response, selector="#main", replace_in_attr=[("href", str(document.pk), "[PK of File]")]
            )
        ) == snapshot(name="page")
        assertNotContains(response, "NonAffiché")

    @pytest.mark.parametrize(
        "status, assertion",
        [
            (OrientationStatus.PENDING, assertNotContains),
            (OrientationStatus.REFUSED, assertNotContains),
            (OrientationStatus.EXPIRED, assertNotContains),
            (OrientationStatus.ACCEPTED, assertContains),
        ],
    )
    def test_display_pole_emploi_id_only_for_accepted(self, client, status, assertion):
        beneficiary = JobSeekerFactory(jobseeker_profile__pole_emploi_id="5555555A")
        process_link = OrientationProcessLinkFactory(orientation__beneficiary=beneficiary, orientation__status=status)

        response = client.get(self.get_process_link_url(process_link))
        assertion(response, "Identifiant France Travail")
        assertion(response, beneficiary.jobseeker_profile.pole_emploi_id)

        beneficiary.jobseeker_profile.pole_emploi_id = ""
        with triggers.fake_context():
            beneficiary.jobseeker_profile.save()

        response = client.get(self.get_process_link_url(process_link))
        assertion(
            response,
            '<li><small>Identifiant France Travail</small><i class="text-disabled">Non renseigné</i></li>',
            html=True,
        )

    @pytest.mark.parametrize("is_in_qpv,assertion", [(True, assertContains), (False, assertNotContains)])
    def test_address_qpv(self, client, is_in_qpv, assertion):
        create_qpv("QP075019")
        beneficiary = JobSeekerFactory(
            for_snapshot=True,
            geocoding_score=1,
            coords=coords_to_geometry("48.85592", "2.41299") if is_in_qpv else Point(0, 0),
        )
        process_link = OrientationProcessLinkFactory(orientation__beneficiary=beneficiary)
        qpv_markup = '<span class="badge badge-sm rounded-pill bg-success text-white">QPV</span>'

        response = client.get(self.get_process_link_url(process_link))
        assertion(response, qpv_markup, html=True)

    @pytest.mark.parametrize("query", [{}, {"token": ""}, {"token": "bad_token"}])
    def test_access_without_token_or_bad_token(self, client, query):
        response = client.get(reverse("insertion_views:orientation_details_for_service_provider", query=query))
        assert response.status_code == 404

    @pytest.mark.parametrize("is_authenticated", [True, False])
    def test_access_with_old_token(self, client, is_authenticated):
        process_link = OrientationProcessLinkFactory(
            created_at=timezone.now() - datetime.timedelta(days=8)
        )  # created more than 7 days ago
        if is_authenticated:
            client.force_login(random_user_kind_factory())
        response = client.get(self.get_process_link_url(process_link))
        assertContains(response, "Demander un nouveau lien d’accès")
        response = client.post(self.get_process_link_url(process_link))
        assertContains(
            response, "Un e-mail avec un nouveau lien d’accès a été envoyé à l’adresse de contact du service."
        )
        assert OrientationProcessLink.objects.filter(orientation=process_link.orientation).count() == 2

    @pytest.mark.parametrize("is_active, assertion", [(True, assertContains), (False, assertNotContains)])
    def test_hide_service_link_if_inactive(self, client, is_active, assertion):
        service = ServiceFactory(is_active=is_active)
        process_link = OrientationProcessLinkFactory(orientation__service=service)
        service_url = reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid})

        response = client.get(self.get_process_link_url(process_link))
        service_button_markup = f"""
            <a href="{service_url}?back_url={urlencode(self.get_process_link_url(process_link))}"
               class="btn btn-lg btn-secondary" data-matomo-event="true"
               data-matomo-category="orientation-detail" data-matomo-action="clic"
               data-matomo-option="voir-service">
                <span>Accéder au détail du service</span>
            </a>"""
        assertion(response, service_button_markup, html=True)

    def test_meta_robots_and_canonical_for_service_provider(self, client):
        process_link = OrientationProcessLinkFactory()
        response = client.get(self.get_process_link_url(process_link))
        assertContains(response, META_ROBOTS_MARKUP, html=True)
        assertContains(response, REL_CANONICAL_MARKUP_FOR_SERVICE_PROVIDER, html=True)

    @pytest.mark.parametrize("status", OrientationStatus.values)
    def test_display_actions(self, client, status, snapshot):
        with freeze_time("2026-08-01"):
            link = OrientationProcessLinkFactory(
                orientation__status=status,
                orientation__service__name="Accompagnement aux devoirs",
                orientation__service__uid="uid-service",
            )
            response = client.get(self.get_process_link_url(link))

        assert (
            pretty_indented(
                parse_response_to_soup(
                    response,
                    selector=".s-title-02",
                    replace_in_attr=[("href", str(link.id), "[PK of OrientationProcessLink]")],
                )
            )
            == snapshot
        )

    def test_accept(self, client, mailoutbox):
        link = OrientationProcessLinkFactory(
            orientation__status=OrientationStatus.PENDING,
            orientation__service__name="Accompagnement aux devoirs",
            orientation__service__uid="uid-service",
        )
        response = client.get(self.get_process_link_url(link))

        assertContains(response, "<span>Accepter</span>", html=True)

        accepted_at = timezone.now() + datetime.timedelta(hours=1)
        with freeze_time(accepted_at):
            response = client.post(self.get_process_link_url(link), data={"action": "accept"}, follow=True)
        assertContains(response, "Demande d’orientation acceptée", html=True)
        orientation = Orientation.objects.get()
        assert orientation.status == OrientationStatus.ACCEPTED
        assert orientation.updated_at == accepted_at

        response = client.post(self.get_process_link_url(link), data={"action": "accept"}, follow=True)
        assertContains(response, "Cette orientation a déjà été traitée.")
        assert orientation.updated_at == accepted_at

        assert len(mailoutbox) == 4  # email sent to structure, sender, beneficiary and referent

    @pytest.mark.parametrize(
        "from_status", [OrientationStatus.ACCEPTED, OrientationStatus.REFUSED, OrientationStatus.EXPIRED]
    )
    def test_cannot_accept(self, client, from_status):
        link = OrientationProcessLinkFactory(
            orientation__status=from_status,
            orientation__service__name="Accompagnement aux devoirs",
            orientation__service__uid="uid-service",
        )
        response = client.post(self.get_process_link_url(link), data={"action": "accept"})
        assertContains(response, "Cette orientation a déjà été traitée.")

        orientation = Orientation.objects.get()
        assert orientation.status == link.orientation.status


class TestOrientationRefuseForServiceProvider:
    def get_process_link_url(self, link):
        return reverse("insertion_views:orientation_details_for_service_provider", query={"token": link.id})

    def get_refuse_link_url(self, link):
        return reverse("insertion_views:refuse_orientation", query={"token": link.id})

    @pytest.mark.parametrize("is_authenticated", [True, False])
    def test_access(self, client, is_authenticated):
        # Having an account and being authenticated does not prevent accessing the refuse page.
        process_link = OrientationProcessLinkFactory()
        if is_authenticated:
            client.force_login(random_user_kind_factory())
        response = client.get(self.get_refuse_link_url(process_link))
        assert response.status_code == 200

    @pytest.mark.parametrize("query", [{}, {"token": ""}, {"token": "bad_token"}])
    def test_access_without_token_or_bad_token(self, client, query):
        response = client.get(reverse("insertion_views:refuse_orientation", query=query))
        assert response.status_code == 404

    def test_refuse(self, client, mailoutbox):
        link = OrientationProcessLinkFactory(
            orientation__status=OrientationStatus.PENDING,
            orientation__service__name="Accompagnement aux devoirs",
            orientation__service__uid="uid-service",
        )
        orientation = link.orientation
        response = client.get(self.get_process_link_url(link))
        assertContains(response, self.get_refuse_link_url(link))

        response = client.get(self.get_refuse_link_url(link))
        assertContains(
            response,
            f"""
                       Vous êtes sur le point de décliner une demande de prescription de service qui vous a été
                       adressée par {orientation.sender.get_full_name()} de la structure
                       {orientation.sender_organization.name} pour le service {orientation.service.name}. L’usager
                       {orientation.beneficiary.get_full_name()} recevra la décision par e-mail. Pour des
                       raisons de confidentialité, le motif et le détail du refus ne lui seront pas transmis.
            """,
            html=True,
        )
        assertContains(response, self.get_process_link_url(link))  # reset button

        refused_at = timezone.now() + datetime.timedelta(hours=1)
        with freeze_time(refused_at):
            response = client.post(
                self.get_refuse_link_url(link),
                data={
                    "refusal_reasons": [OrientationRefusalReason.NOT_MOBILE, OrientationRefusalReason.SESSION_FULL],
                    "refusal_details": "Details.",
                },
                follow=True,
            )
        assertRedirects(response, self.get_process_link_url(link))
        assertContains(response, "Demande d’orientation déclinée", html=True)
        orientation.refresh_from_db()
        assert orientation.status == OrientationStatus.REFUSED
        assert orientation.refusal_reasons == [
            OrientationRefusalReason.NOT_MOBILE,
            OrientationRefusalReason.SESSION_FULL,
        ]
        assert orientation.updated_at == refused_at

        assert len(mailoutbox) == 4  # email sent to structure, sender, beneficiary and referent

    def test_refuse_incorrect_data(self, client):
        with freeze_time(timezone.now()):  # ensure created_at == updated_at
            link = OrientationProcessLinkFactory(
                orientation__status=OrientationStatus.PENDING,
                orientation__service__name="Accompagnement aux devoirs",
                orientation__service__uid="uid-service",
            )
        orientation = link.orientation

        # missing refusal reason
        response = client.post(
            self.get_refuse_link_url(link), data={"refusal_reasons": [], "refusal_details": "Des détails."}
        )
        assertContains(
            response,
            """
            <div id="id_refusal_reasons_error" class="w-100">
                <div class="invalid-feedback d-block">Ce champ est obligatoire.</div>
            </div>""",
            html=True,
        )

        # missing refusal details (the field is trimmed)
        response = client.post(
            self.get_refuse_link_url(link),
            data={"refusal_reasons": [OrientationRefusalReason.NOT_REACHABLE], "refusal_details": "   "},
        )
        assertContains(
            response,
            """
            <div id="id_refusal_details_error" class="w-100">
                <div class="invalid-feedback d-block">Ce champ est obligatoire.</div>
            </div>""",
            html=True,
        )

        # incorrect refusal reason
        response = client.post(
            self.get_refuse_link_url(link), data={"refusal_reasons": ["invalid_input"], "refusal_details": ""}
        )
        assertContains(
            response,
            "Sélectionnez un choix valide. invalid_input n’en fait pas partie.",
            html=True,
        )

        orientation.refresh_from_db()
        assert orientation.status == OrientationStatus.PENDING
        assert orientation.refusal_reasons == []
        assert orientation.refusal_details == ""
        assert orientation.updated_at == orientation.created_at

    @pytest.mark.parametrize(
        "from_status", [OrientationStatus.ACCEPTED, OrientationStatus.REFUSED, OrientationStatus.EXPIRED]
    )
    def test_cannot_refuse(self, client, from_status):
        refusal_reasons = [OrientationRefusalReason.NOT_REACHABLE] if from_status == OrientationStatus.REFUSED else []
        refusal_details = "Details." if from_status == OrientationStatus.REFUSED else ""
        link = OrientationProcessLinkFactory(
            orientation__status=from_status,
            orientation__refusal_reasons=refusal_reasons,
            orientation__refusal_details=refusal_details,
            orientation__service__name="Accompagnement aux devoirs",
            orientation__service__uid="uid-service",
        )

        response = client.get(self.get_refuse_link_url(link))
        assert response.status_code == 404
        response = client.post(
            self.get_refuse_link_url(link),
            data={"refusal_reasons": [OrientationRefusalReason.NOT_MOBILE], "refusal_details": "Détails."},
        )
        assert response.status_code == 404


class TestDocumentDownload:
    def get_download_url(self, document, link=None):
        return reverse(
            "insertion_views:document_download",
            kwargs={"document_id": document.pk},
            query={"token": link.pk if link else ""},
        )

    @pytest.mark.parametrize("membership_factory", [CompanyMembershipFactory, PrescriberMembershipFactory])
    def test_authenticated_access(self, client, membership_factory, caplog):
        membership = membership_factory()
        user = membership.user

        if isinstance(membership, PrescriberMembership):
            sender_kind = SenderKind.PRESCRIBER
            prescriber_organization = membership.organization
            company = None
        else:
            sender_kind = SenderKind.EMPLOYER
            prescriber_organization = None
            company = membership.company
        orientation = OrientationFactory(
            sender=user,
            sender_kind=sender_kind,
            sender_prescriber_organization=prescriber_organization,
            sender_company=company,
        )
        document = FileFactory(key="orientations/document.pdf")
        orientation.documents.set([document])

        client.force_login(user)
        # Boto3 signed requests depend on the current date, with a second resolution.
        # See X-Amz-Date in
        # https://docs.aws.amazon.com/AmazonS3/latest/API/sigv4-query-string-auth.html
        with freeze_time():
            response = client.get(self.get_download_url(document))
            assert response.url == document.url(
                parameters={"ResponseContentDisposition": content_disposition_header(False, "document.pdf")}
            )
        assert f"orientation document_download user={user.pk} document={document.pk}" in caplog.messages

    @pytest.mark.parametrize("membership_factory", [CompanyMembershipFactory, PrescriberMembershipFactory])
    def test_authenticated_access_other_member_in_organization(self, client, membership_factory, caplog):
        membership = membership_factory()
        user = membership.user
        organization = membership.organization if isinstance(membership, PrescriberMembership) else membership.company
        other_member = PrescriberFactory()
        organization.members.add(other_member)

        if isinstance(membership, PrescriberMembership):
            sender_kind = SenderKind.PRESCRIBER
            prescriber_organization = membership.organization
            company = None
        else:
            sender_kind = SenderKind.EMPLOYER
            prescriber_organization = None
            company = membership.company
        orientation = OrientationFactory(
            sender=other_member,
            sender_kind=sender_kind,
            sender_prescriber_organization=prescriber_organization,
            sender_company=company,
        )
        document = FileFactory(key="orientations/document.pdf")
        orientation.documents.set([document])

        client.force_login(user)
        # Boto3 signed requests depend on the current date, with a second resolution.
        # See X-Amz-Date in
        # https://docs.aws.amazon.com/AmazonS3/latest/API/sigv4-query-string-auth.html
        with freeze_time():
            response = client.get(self.get_download_url(document))
            assert response.url == document.url(
                parameters={"ResponseContentDisposition": content_disposition_header(False, "document.pdf")}
            )
        assert f"orientation document_download user={user.pk} document={document.pk}" in caplog.messages

    @pytest.mark.parametrize("is_authenticated", [True, False])
    def test_magic_link_access(self, client, is_authenticated, caplog):
        if is_authenticated:
            client.force_login(random_user_kind_factory())

        link = OrientationProcessLinkFactory()
        document = FileFactory(key="orientations/document.pdf")
        link.orientation.documents.set([document])

        # Boto3 signed requests depend on the current date, with a second resolution.
        # See X-Amz-Date in
        # https://docs.aws.amazon.com/AmazonS3/latest/API/sigv4-query-string-auth.html
        with freeze_time():
            response = client.get(self.get_download_url(document, link))
            assert response.url == document.url(
                parameters={"ResponseContentDisposition": content_disposition_header(False, "document.pdf")}
            )
        assert (
            f"orientation document_download orientation_process_link={link.pk} document={document.pk}"
            in caplog.messages
        )

    def test_no_access_not_authenticated(self, client):
        orientation = OrientationFactory()
        document = FileFactory(key="orientations/document.pdf")
        orientation.documents.set([document])

        response = client.get(self.get_download_url(document))
        assert response.status_code == 404

    def test_no_access_not_authorized(self, client):
        membership = PrescriberMembershipFactory()
        user = membership.user
        other_organization = PrescriberMembershipFactory(user=user).organization
        client.force_login(user)

        # Check the user is connected with the first created membership organization
        response = client.get(reverse("dashboard:index"))
        assert response.context["request"].current_organization == membership.organization

        # The user did not send this specific orientation
        orientation = OrientationFactory()
        document = FileFactory(key="orientations/document.pdf")
        orientation.documents.set([document])
        response = client.get(self.get_download_url(document))
        assert response.status_code == 404

        # The user sent the orientation but on behalf of another organization
        other_organization_orientation = OrientationFactory(
            sender=user, sender_prescriber_organization=other_organization
        )
        other_document = FileFactory(key="orientations/other_document.pdf")
        other_organization_orientation.documents.set([other_document])
        response = client.get(self.get_download_url(other_document))
        assert response.status_code == 404

    def test_no_access_nonexistent_link(self, client):
        link = OrientationProcessLinkFactory()
        document = FileFactory(key="orientations/document.pdf")
        link.orientation.documents.set([document])

        response = client.get(self.get_download_url(document) + "?token=WRONG")
        assert response.status_code == 404

    def test_no_access_expired_link(self, client):
        with freeze_time(timezone.now() - datetime.timedelta(seconds=OrientationProcessLink.MAX_VALIDITY_SECONDS + 1)):
            link = OrientationProcessLinkFactory()
        document = FileFactory(key="orientations/document.pdf")
        link.orientation.documents.set([document])

        response = client.get(self.get_download_url(document, link))
        assert response.status_code == 404


class TestOrientationsList:
    LIST_URL = reverse("insertion_views:orientations_list")
    RESET_BTN_MARKUP = f"""
    <a href="{LIST_URL}" class="btn btn-ico btn-dropdown-filter" aria-label="Réinitialiser le filtre actif">
        <i class="ri-eraser-line fw-medium" aria-hidden="true"></i>
        <span>Effacer tout</span>
    </a>
    """

    @staticmethod
    def replace_attrs(soup, attrs, attrs_to_update, **find_all_kwargs):
        nodes = soup.find_all(attrs=attrs, **find_all_kwargs)
        for node in nodes:
            node.attrs.update(attrs_to_update)
        return soup

    def test_list_display(self, client, snapshot):
        membership = PrescriberMembershipFactory(
            organization__authorized=True, user__first_name="André", user__last_name="Dufour"
        )
        organization = membership.organization
        user = membership.user
        other_user = PrescriberFactory(
            first_name="Daphnée", last_name="Delavigne", membership__organization=organization
        )

        beneficiary = JobSeekerFactory(for_snapshot=True)
        other_beneficiary = JobSeekerFactory(first_name="Mary", last_name="Astell")

        client.force_login(user)
        response = client.get(self.LIST_URL)
        assert pretty_indented(parse_response_to_soup(response, selector="#main")) == snapshot(name="empty page")

        with freeze_time(datetime.datetime(2026, 1, 15, 1, 0, tzinfo=datetime.UTC)):
            last_updated = OrientationFactory(
                id=uuid.UUID("00000000-1111-2222-3333-444444444444"),
                beneficiary=beneficiary,
                sender=user,
                sender_prescriber_organization=organization,
                sender_kind=SenderKind.PRESCRIBER,
                service=ServiceFactory(name="S’hair-vice", structure__name="Structure à cuire"),
                created_at=datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC),
            )
        with freeze_time(datetime.datetime(2026, 1, 15, 0, 0, tzinfo=datetime.UTC)):
            first_updated = OrientationFactory(
                id=uuid.UUID("00000000-1111-2222-3333-555555555555"),
                beneficiary=other_beneficiary,
                sender=other_user,
                sender_prescriber_organization=organization,
                sender_kind=SenderKind.PRESCRIBER,
                service=ServiceFactory(name="Sers vis", structure__name="Structure gonflable"),
                created_at=datetime.datetime(2026, 1, 1, 0, 0, tzinfo=datetime.UTC),
                status=OrientationStatus.REFUSED,
            )
        client.force_login(user)

        with assertSnapshotQueries(snapshot(name="queries")):
            response = client.get(self.LIST_URL)
        soup = parse_response_to_soup(response, selector="#main")
        for structure in [last_updated.service.structure, first_updated.service.structure]:
            soup = self.replace_attrs(
                soup,
                attrs={"name": "structures", "value": structure.pk},
                attrs_to_update={"value": "[PK of Structure]"},
            )
        for beneficiary in [last_updated.beneficiary, first_updated.beneficiary]:
            soup = self.replace_attrs(
                soup,
                attrs={"value": beneficiary.pk},
                attrs_to_update={"value": "[PK of Beneficiary]"},
                name="option",
            )
        for sender in [last_updated.sender, first_updated.sender]:
            soup = self.replace_attrs(
                soup,
                attrs={"value": sender.pk},
                attrs_to_update={"value": "[PK of Sender]"},
                name="option",
            )

        assert pretty_indented(soup) == snapshot(name="page")
        assert response.context["orientations_page"].object_list == [last_updated, first_updated]

    def test_non_authorized_prescriber_cannot_see_pii(self, client):
        membership = PrescriberMembershipFactory()
        user = membership.user
        organization = membership.organization

        beneficiary = JobSeekerFactory(
            first_name="Marimprobable",
            last_name="Astellrare",
        )

        OrientationFactory(
            beneficiary=beneficiary,
            sender=user,
            sender_prescriber_organization=organization,
            sender_kind=SenderKind.PRESCRIBER,
        )

        client.force_login(user)
        response = client.get(self.LIST_URL)

        assertNotContains(response, beneficiary.first_name)
        assertNotContains(response, beneficiary.last_name)
        assertContains(response, "A… M…", html=True)

    @override_settings(PAGE_SIZE_DEFAULT=1)
    def test_pagination(self, client):
        membership = PrescriberMembershipFactory(
            organization__authorized=True, user__first_name="André", user__last_name="Dufour"
        )
        organization = membership.organization
        user = membership.user
        OrientationFactory.create_batch(2, sender=user, sender_prescriber_organization=organization)
        client.force_login(user)
        response = client.get(self.LIST_URL)
        assertContains(response, PAGINATION_PAGE_ONE_MARKUP % (self.LIST_URL + "?page=1"), html=True)

    @pytest.mark.parametrize(
        "membership_factory",
        [CompanyMembershipFactory, partial(PrescriberMembershipFactory, organization__authorized=True)],
    )
    def test_list_contains_only_org_orientations(self, membership_factory, client):
        membership = membership_factory()
        user = membership.user

        prescriber_organization = None
        company = None
        other_prescriber_organization_same_user = None
        other_company_same_user = None
        other_prescriber_organization = None
        other_company = None
        if isinstance(membership, PrescriberMembership):
            sender_kind = SenderKind.PRESCRIBER
            prescriber_organization = membership.organization
            other_prescriber_organization_same_user = membership_factory(user=user).organization
            other_user_same_org = membership_factory(organization=prescriber_organization).user
            other_membership = PrescriberMembershipFactory()
            other_user = other_membership.user
            other_prescriber_organization = other_membership.organization
        elif isinstance(membership, CompanyMembership):
            sender_kind = SenderKind.EMPLOYER
            company = membership.company
            other_company_same_user = membership_factory(user=user).company
            other_user_same_org = membership_factory(company=company).user
            other_membership = CompanyMembershipFactory()
            other_user = other_membership.user
            other_company = other_membership.company

        # Orientation made by any user of current organization is displayed
        displayed_orientations = [
            OrientationFactory(
                sender_kind=sender_kind,
                sender=user,
                sender_prescriber_organization=prescriber_organization,
                sender_company=company,
            ),
            OrientationFactory(
                sender_kind=sender_kind,
                sender=other_user_same_org,
                sender_prescriber_organization=prescriber_organization,
                sender_company=company,
            ),
        ]

        # Other orientations are not displayed
        OrientationFactory(
            sender_kind=sender_kind,
            sender=user,
            sender_prescriber_organization=other_prescriber_organization_same_user,
            sender_company=other_company_same_user,
        )
        OrientationFactory(
            sender_kind=sender_kind,
            sender=other_user,
            sender_prescriber_organization=other_prescriber_organization,
            sender_company=other_company,
        )

        client.force_login(user)
        response = client.get(self.LIST_URL)
        assertQuerySetEqual(response.context["orientations_page"], displayed_orientations, ordered=False)

    def test_list_contains_all_statuses(self, client):
        membership = PrescriberMembershipFactory(organization__authorized=True)
        organization = membership.organization
        user = membership.user

        for status in OrientationStatus:
            OrientationFactory(sender=user, sender_prescriber_organization=organization, status=status)

        client.force_login(user)
        response = client.get(self.LIST_URL)
        displayed_statuses = [orientation.status for orientation in response.context["orientations_page"].object_list]
        assert set(displayed_statuses) == set(OrientationStatus.values)

    def test_no_results(self, client):
        client.force_login(PrescriberFactory())

        response = client.get(self.LIST_URL)
        assertContains(response, "Aucune demande d’orientation pour le moment")

        response = client.get(self.LIST_URL, {"statuses": [OrientationStatus.PENDING]})
        assertContains(response, "Aucun résultat avec les filtres actuels")

    def test_htmx_filters(self, client):
        membership = PrescriberMembershipFactory(organization__authorized=True)
        organization = membership.organization
        user = membership.user
        status = random.choice(OrientationStatus.values)
        OrientationFactory(sender=user, sender_prescriber_organization=organization, status=status)
        client.force_login(user)

        response = client.get(self.LIST_URL)
        page = parse_response_to_soup(response, selector="#main")
        assertNotContains(response, self.RESET_BTN_MARKUP, html=True)

        # Simulate the data-emplois-sync-with and check both checkboxes.
        status_checkboxes = page.find_all("input", attrs={"name": "statuses", "value": status})
        assert len(status_checkboxes) == 2
        for status_checkbox in status_checkboxes:
            status_checkbox["checked"] = ""
        response = client.get(self.LIST_URL, {"statuses": [status]}, headers={"HX-Request": "true"})
        update_page_with_htmx(page, f"form[hx-get='{self.LIST_URL}']", response)

        response = client.get(self.LIST_URL, {"statuses": [status]})
        fresh_page = parse_response_to_soup(response, selector="#main")
        assertSoupEqual(page, fresh_page)

        assertContains(response, self.RESET_BTN_MARKUP, html=True)

    def test_beneficiary_filters(self, client):
        membership = PrescriberMembershipFactory(organization__authorized=True)
        organization = membership.organization
        user = membership.user
        orientation_jack = OrientationFactory(
            sender=user, sender_prescriber_organization=organization, beneficiary__first_name="Jack"
        )
        jack = orientation_jack.beneficiary
        orientation_mary = OrientationFactory(
            sender=user, sender_prescriber_organization=organization, beneficiary__first_name="Mary"
        )
        client.force_login(user)

        response = client.get(self.LIST_URL, {"beneficiary": jack.pk})
        assert response.context["orientations_page"].object_list == [orientation_jack]

        response = client.get(self.LIST_URL, {"beneficiary": ["INVALID"]})
        assert set(response.context["orientations_page"].object_list) == {orientation_jack, orientation_mary}
        assertContains(response, "Sélectionnez un choix valide. INVALID n’en fait pas partie.")

    def test_statuses_filters(self, client):
        membership = PrescriberMembershipFactory(organization__authorized=True)
        organization = membership.organization
        user = membership.user
        pending_orientation = OrientationFactory(
            sender=user, sender_prescriber_organization=organization, status=OrientationStatus.PENDING
        )
        rejected_orientation = OrientationFactory(
            sender=user, sender_prescriber_organization=organization, status=OrientationStatus.REFUSED
        )
        client.force_login(user)

        response = client.get(self.LIST_URL, {"statuses": [OrientationStatus.ACCEPTED.value]})
        assert response.context["orientations_page"].object_list == []

        response = client.get(self.LIST_URL, {"statuses": [OrientationStatus.PENDING.value]})
        assert response.context["orientations_page"].object_list == [pending_orientation]

        response = client.get(
            self.LIST_URL, {"statuses": [OrientationStatus.PENDING.value, OrientationStatus.REFUSED.value]}
        )
        assert set(response.context["orientations_page"].object_list) == {pending_orientation, rejected_orientation}

        response = client.get(self.LIST_URL, {"statuses": OrientationStatus.values})
        assert set(response.context["orientations_page"].object_list) == {pending_orientation, rejected_orientation}

        response = client.get(self.LIST_URL, {"statuses": ["INVALID"]})
        assert set(response.context["orientations_page"].object_list) == {pending_orientation, rejected_orientation}
        assertContains(response, "Sélectionnez un choix valide. INVALID n’en fait pas partie.")

        response = client.get(self.LIST_URL, {"statuses": ["INVALID"]})
        assert set(response.context["orientations_page"].object_list) == set(
            [pending_orientation, rejected_orientation]
        )
        assertContains(response, "Sélectionnez un choix valide. INVALID n’en fait pas partie.")

    def test_senders_filters_for_prescribers(self, client):
        membership = PrescriberMembershipFactory(organization__authorized=True)
        organization = membership.organization
        user = membership.user
        other_user = PrescriberMembershipFactory(organization=organization).user
        old_user = PrescriberMembershipFactory(organization=organization, is_active=False).user
        unrelated_user = OrientationFactory().sender
        orientation_1 = OrientationFactory(sender=user, sender_prescriber_organization=organization)
        orientation_2 = OrientationFactory(sender=other_user, sender_prescriber_organization=organization)
        orientation_3 = OrientationFactory(sender=old_user, sender_prescriber_organization=organization)
        client.force_login(user)

        response = client.get(self.LIST_URL, {"senders": [other_user.id]})
        assert response.context["orientations_page"].object_list == [orientation_2]

        response = client.get(self.LIST_URL, {"senders": [user.id, other_user.id, old_user.id]})
        assert set(response.context["orientations_page"].object_list) == {orientation_1, orientation_2, orientation_3}

        response = client.get(self.LIST_URL, {"senders": []})
        assert set(response.context["orientations_page"].object_list) == {orientation_1, orientation_2, orientation_3}

        response = client.get(self.LIST_URL, {"senders": [unrelated_user.pk]})
        assert set(response.context["orientations_page"].object_list) == {orientation_1, orientation_2, orientation_3}
        assertContains(response, f"Sélectionnez un choix valide. {unrelated_user.pk} n’en fait pas partie.")

    def test_senders_filters_for_employers(self, client):
        membership = CompanyMembershipFactory()
        company = membership.company
        user = membership.user
        other_user = CompanyMembershipFactory(company=company).user
        old_user = CompanyMembershipFactory(company=company, is_active=False).user
        unrelated_user = OrientationFactory().sender
        orientation_1 = OrientationFactory(
            sender=user,
            sender_prescriber_organization=None,
            sender_company=company,
            sender_kind=SenderKind.EMPLOYER,
        )
        orientation_2 = OrientationFactory(
            sender=other_user,
            sender_prescriber_organization=None,
            sender_company=company,
            sender_kind=SenderKind.EMPLOYER,
        )
        orientation_3 = OrientationFactory(
            sender=old_user,
            sender_prescriber_organization=None,
            sender_company=company,
            sender_kind=SenderKind.EMPLOYER,
        )
        client.force_login(user)

        response = client.get(self.LIST_URL, {"senders": [other_user.id]})
        assert response.context["orientations_page"].object_list == [orientation_2]

        response = client.get(self.LIST_URL, {"senders": [user.id, other_user.id, old_user.id]})
        assert set(response.context["orientations_page"].object_list) == {orientation_1, orientation_2, orientation_3}

        response = client.get(self.LIST_URL, {"senders": []})
        assert set(response.context["orientations_page"].object_list) == {orientation_1, orientation_2, orientation_3}

        response = client.get(self.LIST_URL, {"senders": [unrelated_user.pk]})
        assert set(response.context["orientations_page"].object_list) == {orientation_1, orientation_2, orientation_3}
        assertContains(response, f"Sélectionnez un choix valide. {unrelated_user.pk} n’en fait pas partie.")

    def test_structures_filters(self, client):
        membership = PrescriberMembershipFactory(organization__authorized=True)
        organization = membership.organization
        user = membership.user
        orientation_1 = OrientationFactory(sender=user, sender_prescriber_organization=organization)
        structure_1 = orientation_1.service.structure
        orientation_2 = OrientationFactory(sender=user, sender_prescriber_organization=organization)
        structure_2 = orientation_2.service.structure
        structure_3 = StructureFactory()
        client.force_login(user)

        response = client.get(self.LIST_URL, {"structures": [structure_1.id]})
        assert response.context["orientations_page"].object_list == [orientation_1]

        response = client.get(self.LIST_URL, {"structures": [structure_1.id, structure_2.id]})
        assert set(response.context["orientations_page"].object_list) == {orientation_1, orientation_2}

        response = client.get(self.LIST_URL, {"structures": []})
        assert set(response.context["orientations_page"].object_list) == {orientation_1, orientation_2}

        response = client.get(self.LIST_URL, {"structures": [structure_3.pk]})
        assert set(response.context["orientations_page"].object_list) == {orientation_1, orientation_2}
        assertContains(response, f"Sélectionnez un choix valide. {structure_3.pk} n’en fait pas partie.")

    def test_mishmash_filters(self, client):
        membership = PrescriberMembershipFactory(organization__authorized=True)
        organization = membership.organization
        user = membership.user
        other_user = PrescriberMembershipFactory(organization=organization).user
        orientation_1 = OrientationFactory(
            sender=other_user, sender_prescriber_organization=organization, status=OrientationStatus.PENDING
        )
        orientation_2 = OrientationFactory(
            sender=user, sender_prescriber_organization=organization, status=OrientationStatus.REFUSED
        )
        client.force_login(user)

        response = client.get(
            self.LIST_URL,
            {
                "statuses": [OrientationStatus.PENDING.value],
                "structures": [orientation_1.service.structure.id],
                "beneficiary": orientation_1.beneficiary.pk,
                "senders": [other_user.pk],
            },
        )
        assert response.context["orientations_page"].object_list == [orientation_1]

        response = client.get(
            self.LIST_URL, {"statuses": ["INVALID"], "structures": [orientation_1.service.structure.id]}
        )
        assert set(response.context["orientations_page"].object_list) == {orientation_1, orientation_2}
        assertContains(response, "Sélectionnez un choix valide. INVALID n’en fait pas partie.")


class TestRegisterMobilizationEvent:
    @pytest.mark.parametrize("user_factory", [None, PrescriberFactory, JobSeekerFactory])
    @pytest.mark.parametrize(
        "kind, with_service, service_external_link",
        [
            (MobilizationEventKind.STRUCTURE_CONTACT, False, ""),
            (MobilizationEventKind.SERVICE_CONTACT, True, ""),
            (MobilizationEventKind.SERVICE_CONTACT_EMAIL, True, ""),
            (MobilizationEventKind.SERVICE_CONTACT_PHONE, True, ""),
            (MobilizationEventKind.SERVICE_EXT_LINK, True, "https://site.fake"),
        ],
    )
    def test_register_mobilization_event(self, client, user_factory, kind, with_service, service_external_link):
        structure = StructureFactory()
        service = ServiceFactory(structure=structure) if with_service else None

        if user_factory:
            user = user_factory()
            client.force_login(user)
        else:
            user = AnonymousUser()
            # Init session for anonymous user -- TODO: tweak client.force_login to allow force_login(AnonymousUser())
            client.get(reverse("insertion_views:structure_card", kwargs={"structure_uid": structure.uid}))

        data = {
            "kind": kind,
            "structure_uid": structure.uid,
            "service_uid": service.uid if with_service else "",
            "service_external_link": service_external_link,
        }
        response = client.post(reverse("insertion_views:register_mobilization_event"), data=data)
        assert response.content == b'{"message": "ok"}'

        assert MobilizationEvent.objects.filter(
            user=user if user_factory else None,
            kind=kind,
            structure=structure,
            service=service,
            service_external_link=service_external_link,
        ).exists()

    @pytest.mark.parametrize("user_factory", [ItouStaffFactory, LaborInspectorFactory])
    def test_register_mobilization_event_bad_user(self, client, user_factory):
        structure = StructureFactory()
        user = user_factory()
        client.force_login(user)

        data = {"kind": MobilizationEventKind.STRUCTURE_CONTACT, "structure_uid": structure.uid, "service_uid": ""}
        response = client.post(reverse("insertion_views:register_mobilization_event"), data=data)

        assert response.status_code == 403
        assert not MobilizationEvent.objects.exists()

    @pytest.mark.parametrize(
        "kind,message,status_code,expected_exists",
        [
            (MobilizationEventKind.STRUCTURE_CONTACT.value, "", 200, True),
            ("", "missing or bad kind", 400, False),
            ("wrong_kind", "missing or bad kind", 400, False),
            (MobilizationEventKind.SERVICE_CONTACT.value, "", 500, False),
        ],
        ids=["good kind", "missing kind", "bad kind", "inconsistent kind (no service)"],
    )
    def test_register_mobilization_event_kind(self, client, kind, message, status_code, expected_exists):
        structure = StructureFactory()
        user = PrescriberFactory()
        client.force_login(user)

        data = {"kind": kind, "structure_uid": structure.uid, "service_uid": ""}
        response = client.post(reverse("insertion_views:register_mobilization_event"), data=data)

        assert response.status_code == status_code
        if message:
            assert json.loads(response.content.decode()) == {"message": message}
        assert MobilizationEvent.objects.exists() is expected_exists

    @pytest.mark.parametrize(
        "structure_uid,service_uid,message,status_code,expected_exists",
        [
            # No service_uid
            ("structure-uid", "", "", 200, True),
            ("", "", "missing structure_uid", 400, False),
            ("inexisting-structure-uid", "", "", 404, False),
            # With service_uid
            ("structure-uid", "service-uid", "", 200, True),
            ("inexisting-structure-uid", "service-uid", "", 200, True),
            ("", "service-uid", "", 200, True),
            ("structure-uid", "inexisting-service-uid", "", 404, False),
        ],
    )
    def test_register_mobilization_event_structure_service(
        self, client, structure_uid, service_uid, message, status_code, expected_exists
    ):
        structure = StructureFactory(uid="structure-uid")
        ServiceFactory(uid="service-uid", structure=structure)
        user = PrescriberFactory()
        client.force_login(user)

        kind = MobilizationEventKind.SERVICE_CONTACT if service_uid else MobilizationEventKind.STRUCTURE_CONTACT

        data = {"kind": kind, "structure_uid": structure_uid, "service_uid": service_uid}
        response = client.post(reverse("insertion_views:register_mobilization_event"), data=data)

        assert response.status_code == status_code
        if message:
            assert json.loads(response.content.decode()) == {"message": message}
        assert MobilizationEvent.objects.exists() is expected_exists


class TestContactOrientationDetails:
    """The detail page of an orientation created through a "prise de contact"."""

    def get_url(self, orientation):
        return reverse("insertion_views:orientation_details_for_sender", kwargs={"orientation_id": orientation.id})

    def get_process_url(self, orientation):
        return reverse("insertion_views:process_contact_orientation", kwargs={"orientation_id": orientation.id})

    def create_orientation(self, **kwargs):
        membership = PrescriberMembershipFactory(organization__authorized=True)
        orientation = OrientationFactory(
            sender=membership.user,
            sender_kind=SenderKind.PRESCRIBER,
            sender_prescriber_organization=membership.organization,
            **{
                "status": OrientationStatus.DIRECT_CONTACT,
                "contact_kind": OrientationContactKind.PHONE,
                "referent_notes": "Le service rappellera l’usager lundi.",
            }
            | kwargs,
        )
        return membership.user, orientation

    def test_contact_orientation_uses_the_contact_template(self, client):
        user, orientation = self.create_orientation()
        client.force_login(user)

        response = client.get(self.get_url(orientation))

        assertTemplateUsed(response, "insertion/orientations/contact_details.html")
        assertTemplateNotUsed(response, "insertion/orientations/details.html")
        # Both tabs, and the liaison sheet shared with the regular detail page.
        assertContains(response, "Fiche de liaison")
        assertContains(response, "Prises de contact")
        assertContains(response, "Usager")

    def test_plain_orientation_keeps_the_regular_template(self, client):
        user, orientation = self.create_orientation(contact_kind="", status=OrientationStatus.PENDING)
        client.force_login(user)

        response = client.get(self.get_url(orientation))

        assertTemplateUsed(response, "insertion/orientations/details.html")
        assertTemplateNotUsed(response, "insertion/orientations/contact_details.html")
        assertNotContains(response, "Prises de contact")

    @pytest.mark.parametrize(
        "contact_kind,expected,not_expected",
        [
            (OrientationContactKind.PHONE, "Vous avez appelé", "Vous avez envoyé un e-mail"),
            (OrientationContactKind.EMAIL, "Vous avez envoyé un e-mail à", "Vous avez appelé"),
        ],
    )
    def test_contact_log_distinguishes_call_from_email(self, client, contact_kind, expected, not_expected):
        user, orientation = self.create_orientation(
            contact_kind=contact_kind, service__contact_full_name="Michelle POIREAU"
        )
        client.force_login(user)

        response = client.get(self.get_url(orientation))

        assertContains(response, f"{expected} Michelle POIREAU")
        assertNotContains(response, not_expected)
        assertContains(response, "Le service rappellera l’usager lundi.")

    @pytest.mark.parametrize(
        "contact_kind,expected",
        [
            (OrientationContactKind.PHONE, "Vous avez appelé le contact référent du service"),
            # "à le service" would be wrong French.
            (OrientationContactKind.EMAIL, "Vous avez envoyé un e-mail au contact référent du service"),
        ],
    )
    def test_contact_log_without_a_contact_name(self, client, contact_kind, expected):
        user, orientation = self.create_orientation(contact_kind=contact_kind, service__contact_full_name="")
        client.force_login(user)

        response = client.get(self.get_url(orientation))

        assertContains(response, expected)

    def test_banner_is_displayed_in_both_tabs_whatever_the_status(self, client):
        user, orientation = self.create_orientation(status=OrientationStatus.ACCEPTED)
        client.force_login(user)

        response = client.get(self.get_url(orientation))

        assertContains(response, "Orientation initiée par téléphone", count=2)
        assertContains(response, "aucun mail ni lien pour accéder aux détails", count=2)
        # One banner per tab: their collapse targets must not collide.
        assertContains(response, 'id="contact-banner-liaison-sheet"', count=1)
        assertContains(response, 'id="contact-banner-log"', count=1)

    def test_banner_wording_depends_on_the_contact_kind(self, client):
        """An e-mail did reach the service; a phone call left no trace at all."""
        user, orientation = self.create_orientation(contact_kind=OrientationContactKind.EMAIL)
        client.force_login(user)

        response = client.get(self.get_url(orientation))

        assertContains(response, "Orientation initiée par mail", count=2)
        assertContains(response, "aucun lien pour accéder aux détails", count=2)
        assertContains(response, "Il a reçu votre message dans sa boîte mail", count=2)
        assertContains(response, "Les échanges futurs restent confidentiels", count=2)
        assertNotContains(response, "aucun mail ni lien")

    @pytest.mark.parametrize(
        "status,assertion",
        [
            (OrientationStatus.DIRECT_CONTACT, assertContains),
            (OrientationStatus.ACCEPTED, assertNotContains),
            (OrientationStatus.REFUSED, assertNotContains),
        ],
    )
    def test_actions_only_while_untreated(self, client, status, assertion):
        user, orientation = self.create_orientation(status=status)
        client.force_login(user)

        response = client.get(self.get_url(orientation))

        assertion(response, "Marquer comme acceptée")
        assertion(response, "Marquer comme déclinée")

    @pytest.mark.parametrize(
        "action,expected_status",
        [("accept", OrientationStatus.ACCEPTED), ("refuse", OrientationStatus.REFUSED)],
    )
    def test_process_changes_the_status_without_notifying_anyone(self, client, action, expected_status, mailoutbox):
        user, orientation = self.create_orientation()
        client.force_login(user)

        response = client.post(self.get_process_url(orientation), {"action": action})

        assertRedirects(response, self.get_url(orientation))
        orientation.refresh_from_db()
        assert orientation.status == expected_status
        # The service was contacted directly: it has no access link and gets no e-mail.
        assert mailoutbox == []
        assert not OrientationProcessLink.objects.filter(orientation=orientation).exists()
        assert orientation.contact_kind == OrientationContactKind.PHONE

    def test_refuse_fills_in_the_refusal_reasons(self, client):
        """The sender is not asked for a reason, but the DB constraint requires one."""
        user, orientation = self.create_orientation()
        client.force_login(user)

        client.post(self.get_process_url(orientation), {"action": "refuse"})

        orientation.refresh_from_db()
        assert orientation.refusal_reasons == [OrientationRefusalReason.OTHER]
        assert "contact direct" in orientation.refusal_details

    def test_process_an_already_treated_orientation(self, client):
        user, orientation = self.create_orientation(status=OrientationStatus.ACCEPTED)
        client.force_login(user)

        response = client.post(self.get_process_url(orientation), {"action": "accept"}, follow=True)

        assertContains(response, "Cette demande a déjà été traitée.")
        orientation.refresh_from_db()
        assert orientation.status == OrientationStatus.ACCEPTED

    def test_process_rejects_an_unknown_action(self, client):
        user, orientation = self.create_orientation()
        client.force_login(user)

        assert client.post(self.get_process_url(orientation), {"action": "expire"}).status_code == 404

    def test_process_rejects_a_plain_orientation(self, client):
        user, orientation = self.create_orientation(contact_kind="", status=OrientationStatus.PENDING)
        client.force_login(user)

        assert client.post(self.get_process_url(orientation), {"action": "accept"}).status_code == 404

    def test_process_is_post_only(self, client):
        user, orientation = self.create_orientation()
        client.force_login(user)

        assert client.get(self.get_process_url(orientation)).status_code == 405

    def test_process_forbidden_outside_the_sender_organization(self, client):
        _user, orientation = self.create_orientation()
        client.force_login(PrescriberFactory())

        assert client.post(self.get_process_url(orientation), {"action": "accept"}).status_code == 404
