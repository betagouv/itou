from django.urls import reverse
from freezegun import freeze_time
from itoutils.django.testing import assertSnapshotQueries
from rest_framework.test import APIClient

from itou.api.models import ServiceToken
from itou.insertion.enums import OrientationStatus
from itou.insertion.models import OrientationProcessLink
from itou.job_applications.enums import SenderKind
from tests.companies.factories import CompanyFactory
from tests.insertion.factories import OrientationFactory, StructureFactory


class TestOrientationAPI:
    url = reverse("v1:orientations-list")

    def api_client(self):
        token = ServiceToken.objects.create(service="dora")
        headers = {"Authorization": f"Token {token.key}"}
        return APIClient(headers=headers)

    def test_unauthenticated(self, api_client):
        response = api_client.post(self.url)
        assert response.status_code == 401

        response = api_client.post(self.url, data={"structure_uid": "dora--structure-uid"})
        assert response.status_code == 401

    def test_list(self, snapshot):
        api_client = self.api_client()
        with freeze_time("2026-07-01"):
            accepted_orientation = OrientationFactory(
                status=OrientationStatus.ACCEPTED,
                beneficiary__first_name="Alix",
                beneficiary__last_name="Abé",
                beneficiary__jobseeker_profile__pole_emploi_id="1234567C",  # accepted orientation, will be displayed
                service__uid="service-uid-accepted-orientation",
                sender__first_name="Alexis",
                sender__last_name="Acé",
                sender_prescriber_organization__name="France Travail - Arles",
            )
        structure = accepted_orientation.service.structure

        with freeze_time("2026-08-01"):
            expired_orientation = OrientationFactory(
                status=OrientationStatus.EXPIRED,
                beneficiary__first_name="Bob",
                beneficiary__last_name="Bobard",
                beneficiary__jobseeker_profile__pole_emploi_id="hidden",  # will not be displayed
                service__uid="service-uid-expired-orientation",
                service__structure=structure,
                sender__first_name="Brice",
                sender__last_name="Bubble",
                sender_prescriber_organization__name="France Travail - Brest",
            )
        with freeze_time("2026-09-01"):
            refused_orientation = OrientationFactory(
                status=OrientationStatus.REFUSED,
                beneficiary__first_name="Charly",
                beneficiary__last_name="Cha",
                beneficiary__jobseeker_profile__pole_emploi_id="hidden",  # will not be displayed
                service__uid="service-uid-refused-orientation",
                service__structure=structure,
                sender__first_name="Chris",
                sender__last_name="Croutch",
                sender_prescriber_organization=None,
                sender_kind=SenderKind.EMPLOYER,
                sender_company=CompanyFactory(brand="Compas nie"),
                sender_company__brand="Compas nie",
            )

        # Orientation for another structure
        OrientationFactory(beneficiary__first_name="hidden", beneficiary__last_name="hidden")

        with assertSnapshotQueries(snapshot):
            response = api_client.post(self.url, data={"structure_uid": structure.uid})

        assert response.json()["results"] == [
            {
                "created_at": "2026-07-01T02:00:00+02:00",
                "status": "VALIDÉE",
                "beneficiary_name": "Alix ABÉ",
                "france_travail_id": "1234567C",
                "service_uid": "service-uid-accepted-orientation",
                "sender_organization_name": "France Travail - Arles",
                "sender_name": "Alexis ACÉ",
                "process_link": accepted_orientation.process_links.first().process_link,
            },
            {
                "created_at": "2026-08-01T02:00:00+02:00",
                "status": "EXPIRÉE",
                "beneficiary_name": "Bob BOBARD",
                "france_travail_id": None,
                "service_uid": "service-uid-expired-orientation",
                "sender_organization_name": "France Travail - Brest",
                "sender_name": "Brice BUBBLE",
                "process_link": expired_orientation.process_links.first().process_link,
            },
            {
                "created_at": "2026-09-01T02:00:00+02:00",
                "status": "REFUSÉE",
                "beneficiary_name": "Charly CHA",
                "france_travail_id": None,
                "service_uid": "service-uid-refused-orientation",
                "sender_organization_name": "Compas nie",
                "sender_name": "Chris CROUTCH",
                "process_link": refused_orientation.process_links.first().process_link,
            },
        ]

    def test_generate_process_link_only_for_current_page(self):
        api_client = self.api_client()
        structure = OrientationFactory().service.structure
        OrientationFactory(service__structure=structure)
        assert not OrientationProcessLink.objects.exists()

        response = api_client.post(self.url + "?page_size=1", data={"structure_uid": structure.uid})
        assert response.json()["next"] is not None
        assert OrientationProcessLink.objects.count() == 1

    def test_bad_input(self):
        api_client = self.api_client()

        response = api_client.post(self.url)
        assert response.json() == {"structure_uid": ["Ce champ est obligatoire."]}

        response = api_client.post(self.url, data={"structure_uid": ""})
        assert response.json() == {"structure_uid": ["Ce champ ne peut être vide."]}

    def test_empty_list(self):
        api_client = self.api_client()

        response = api_client.post(self.url, data={"structure_uid": "no_match"})
        assert response.json() == {"count": 0, "next": None, "previous": None, "results": []}

    def test_direct_contact_orientation_excluded(self):
        api_client = self.api_client()

        orientation = OrientationFactory(status=OrientationStatus.DIRECT_CONTACT)

        response = api_client.post(self.url, data={"structure_uid": orientation.service.structure.uid})

        assert response.json() == {"count": 0, "next": None, "previous": None, "results": []}


class TestOrientationCountAPI:
    url = reverse("v1:orientations-count")

    def api_client(self):
        token = ServiceToken.objects.create(service="dora")
        headers = {"Authorization": f"Token {token.key}"}
        return APIClient(headers=headers)

    def test_unauthenticated(self, api_client):
        response = api_client.post(self.url)
        assert response.status_code == 401

        response = api_client.post(self.url, data={"structure_uid": "dora--structure-uid"})
        assert response.status_code == 401

    def test_count(self, snapshot):
        api_client = self.api_client()
        pending_orientation = OrientationFactory(status=OrientationStatus.PENDING)
        structure = pending_orientation.service.structure

        for status in OrientationStatus:
            OrientationFactory(status=status, service__structure=structure)

        # Orientation for another structure
        OrientationFactory()

        with assertSnapshotQueries(snapshot):
            response = api_client.get(self.url, query_params={"structure_uid": structure.uid})

        # Direct contact orientations are excluded from the count so the correct amount is 5:
        # One for each of the 4 eligibile statuses plus the extra pending orientation
        assert response.json() == {"pending_count": 2, "total_count": 5}

    def test_bad_input(self):
        api_client = self.api_client()

        response = api_client.get(self.url)
        assert response.json() == {"structure_uid": ["Ce champ est obligatoire."]}

        response = api_client.get(self.url, query_params={"structure_uid": ""})
        assert response.json() == {"structure_uid": ["Ce champ ne peut être vide."]}

    def test_no_match(self):
        api_client = self.api_client()

        response = api_client.get(self.url, query_params={"structure_uid": "no_match"})
        assert response.json() == {"pending_count": 0, "total_count": 0}

    def test_exclude_direct_contact_orientations(self):
        api_client = self.api_client()

        orienation = OrientationFactory(status=OrientationStatus.DIRECT_CONTACT)

        response = api_client.get(self.url, query_params={"structure_uid": orienation.service.structure.uid})

        assert response.json() == {"pending_count": 0, "total_count": 0}
