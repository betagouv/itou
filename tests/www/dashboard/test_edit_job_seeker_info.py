import datetime
import math

import factory
import pytest
from django.contrib.gis.geos import Point
from django.urls import reverse
from itoutils.django.testing import assertSnapshotQueries
from pytest_django.asserts import assertContains, assertFormError, assertNotContains, assertRedirects

from itou.asp.models import Commune, Country
from itou.cities.models import City
from itou.job_applications.enums import JobApplicationState
from itou.users.enums import IdentityProvider, LackOfNIRReason, LackOfPoleEmploiId, Title
from itou.users.models import User
from itou.users.notifications import EditJobSeekerEmailNotification, EditJobSeekerInfoNotification
from itou.utils.mocks.address_format import mock_get_geocoding_data_by_ban_api_resolved
from itou.www.dashboard.forms import (
    EMAIL_HELP_TEXT_CREATOR_ONLY,
    EMAIL_HELP_TEXT_JOB_SEEKER_ONLY,
    EditJobSeekerInfoForm,
)
from tests.companies.factories import CompanyFactory
from tests.eligibility.factories import IAESelectedAdministrativeCriteriaFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.prescribers import factories as prescribers_factories
from tests.users.factories import EmployerFactory, JobSeekerFactory, PrescriberFactory, ProfessionalFactory
from tests.utils.testing import parse_response_to_soup, pretty_indented


DISABLED_NIR = 'disabled aria-describedby="id_nir_helptext" id="id_nir"'
EMAIL_TRACKING_CONSENT_FIELD_ID = "id_email_tracking_consent"


class TestEditJobSeekerInfo:
    NIR_UPDATE_LINK_LABEL = "Demander la correction du numéro de sécurité sociale"
    EMAIL_LABEL = "Adresse électronique"

    @pytest.fixture(autouse=True)
    def setup_method(self, client):
        self.city = City.objects.create(
            name="Geispolsheim",
            slug="geispolsheim-67",
            department="67",
            coords=Point(7.644817, 48.515883),
            post_codes=["67118"],
            code_insee="67152",
        )

    @property
    def address_form_fields(self):
        return {
            "ban_api_resolved_address": "37 B Rue du Général De Gaulle, 67118 Geispolsheim",
            "address_line_1": "37 B Rue du Général De Gaulle",
            "insee_code": "67152",
            "post_code": "67118",
            "fill_mode": "ban_api",
        }

    def _test_address_autocomplete(self, user, post_data):
        geocoding_data = mock_get_geocoding_data_by_ban_api_resolved(post_data["ban_api_resolved_address"])
        assert user.address_line_1 == post_data["address_line_1"]
        if post_data.get("addres_line_2"):
            assert user.address_line_2 == post_data["address_line_2"]
        assert user.post_code == post_data["post_code"]
        assert user.city == self.city.name
        assert math.isclose(user.latitude, geocoding_data.get("latitude"), abs_tol=1e-5)
        assert math.isclose(user.longitude, geocoding_data.get("longitude"), abs_tol=1e-5)

    def test_edit_job_seeker_info_form(self):
        job_seeker = JobSeekerFactory(
            born_in_france=True,
            with_ban_geoloc_address=True,
            title="M",
            jobseeker_profile__lack_of_pole_emploi_id_reason=LackOfPoleEmploiId.REASON_NOT_REGISTERED,
            jobseeker_profile__birthdate=datetime.date(1978, 12, 20),
            jobseeker_profile__nir="178122978200508",
        )
        professional = ProfessionalFactory()
        post_data = {
            "email": job_seeker.email,
            "title": job_seeker.title,
            "first_name": job_seeker.first_name,
            "last_name": job_seeker.last_name,
            "birthdate": job_seeker.jobseeker_profile.birthdate,
            "birth_place": job_seeker.jobseeker_profile.birth_place.pk,
            "phone": job_seeker.phone,
            "address_line_1": job_seeker.address_line_1,
            "post_code": job_seeker.post_code,
            "city": job_seeker.city,
            "nir": job_seeker.jobseeker_profile.nir,
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
        }
        form = EditJobSeekerInfoForm(
            instance=job_seeker,
            editor=professional,
            data=post_data,
        )

        assert form.is_valid()
        assert form.has_changed() is False

        birthdate = datetime.date(1978, 12, 1)
        birth_place = Commune.objects.by_insee_code_and_period(self.city.code_insee, birthdate)
        post_data = {
            "email": "bob@saintclar.net",
            "title": "M",
            "first_name": "Bob",
            "last_name": "Saint Clar",
            "birthdate": birthdate.isoformat(),
            "birth_country": job_seeker.jobseeker_profile.birth_country,
            "birth_place": birth_place.pk,
            "city": self.city.pk,
            "nir": job_seeker.jobseeker_profile.nir,
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
            "address_for_autocomplete": "0",
        }
        form = EditJobSeekerInfoForm(
            instance=job_seeker,
            editor=professional,
            data=post_data,
        )

        assert form.is_valid()
        assert form.has_changed()
        # The professional did not create the job seeker's account
        assert "email" not in form.changed_data

    def test_third_party_cannot_answer_email_tracking_consent(self):
        job_seeker = JobSeekerFactory(
            born_in_france=True,
            with_ban_geoloc_address=True,
            title="M",
            jobseeker_profile__lack_of_pole_emploi_id_reason=LackOfPoleEmploiId.REASON_NOT_REGISTERED,
            email_tracking_consent=False,
        )
        answered_at = job_seeker.email_tracking_consent_updated_at
        post_data = {
            "email": job_seeker.email,
            "title": job_seeker.title,
            "first_name": job_seeker.first_name,
            "last_name": job_seeker.last_name,
            "birthdate": job_seeker.jobseeker_profile.birthdate,
            "birth_place": job_seeker.jobseeker_profile.birth_place.pk,
            "address_line_1": job_seeker.address_line_1,
            "post_code": job_seeker.post_code,
            "city": job_seeker.city,
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
            "email_tracking_consent": "True",
        }
        form = EditJobSeekerInfoForm(instance=job_seeker, editor=ProfessionalFactory(), data=post_data)

        assert form.has_email_tracking_consent_field is False
        assert form.is_valid(), form.errors
        form.save(commit=False)
        assert job_seeker.email_tracking_consent is False
        assert job_seeker.email_tracking_consent_updated_at == answered_at

    @pytest.mark.parametrize("born_in_france", [True, False])
    @pytest.mark.usefixtures("mock_get_geocoding_data_resolved")
    def test_display_modal_when_form_changed(self, client, snapshot, born_in_france, mocker):
        birthdate = datetime.date(1990, 1, 1)
        job_seeker = JobSeekerFactory(
            public_id="7614fc4b-aef9-4694-ab17-12324300180a",
            title="MME",
            first_name="Jane",
            last_name="Doe",
            email="jane.doe@test.local",
            phone="0612345678",
            address_line_1="12 rue Georges Bizet",
            post_code="35000",
            city="Rennes",
            department="35",
            ban_api_resolved_address="12 rue Georges Bizet, 35000 Rennes",
            born_in_france=born_in_france,
            born_outside_france=(not born_in_france),
            jobseeker_profile__birthdate=birthdate,
            jobseeker_profile__nir="290010101010125",
            jobseeker_profile__lack_of_pole_emploi_id_reason=LackOfPoleEmploiId.REASON_NOT_REGISTERED,
        )

        job_application = JobApplicationFactory(
            for_snapshot=True,
            sent_by_prescriber_alone=True,
            job_seeker=job_seeker,
        )
        user = job_application.to_company.members.first()

        # Ensure that the job seeker is not autonomous and that the employer can edit their email
        job_seeker.created_by = user
        job_seeker.save()
        previous_last_checked_at = job_seeker.last_checked_at

        client.force_login(user)

        back_url = reverse("apply:details_for_company", kwargs={"job_application_id": job_application.id})
        url = reverse("dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_seeker.public_id})
        url = f"{url}?back_url={back_url}&from_application={job_application.pk}"

        # send identical data to make sure no confirmation modal is displayed
        post_data = {
            "email": job_seeker.email,
            "title": job_seeker.title,
            "first_name": job_seeker.first_name,
            "last_name": job_seeker.last_name,
            "phone": job_seeker.phone,
            "ban_api_resolved_address": job_seeker.ban_api_resolved_address,
            "address_line_1": job_seeker.address_line_1,
            "post_code": job_seeker.post_code,
            "city": job_seeker.city,
            "birthdate": job_seeker.jobseeker_profile.birthdate,
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
        }

        # create mocks to track calls
        spy_form = mocker.spy(EditJobSeekerInfoForm, "save")
        mock_info_edited_notification = mocker.patch("itou.www.dashboard.views.EditJobSeekerInfoNotification")
        mock_email_changed_notification = mocker.patch("itou.www.dashboard.views.EditJobSeekerEmailNotification")

        if born_in_france:
            post_data |= {"birth_place": job_seeker.jobseeker_profile.birth_place_id}
        else:
            post_data |= {"birth_country": job_seeker.jobseeker_profile.birth_country_id}

        response = client.post(url, data=post_data | {"preview": 1})
        assert response.status_code == 302
        assert response.url == back_url

        birthdate = datetime.date(1990, 1, 10)
        post_data = {
            "email": job_seeker.email,
            "title": job_seeker.title,
            "first_name": "Odile",
            "last_name": "Deray",
            "phone": "0700000070",
            "ban_api_resolved_address": "23 avenue de Nantes, 86000 Poitiers",
            "address_line_1": "23 avenue de Nantes",
            "post_code": "86000",
            "city": "Poitiers",
            "birthdate": birthdate.isoformat(),
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
        }

        # change birth country
        if born_in_france:
            post_data |= {
                "birth_country": Country.objects.order_by("?").exclude(group=Country.Group.FRANCE).first().pk,
            }
        else:
            post_data |= {
                "birth_place": Commune.objects.order_by("?")
                .filter(start_date__lte=birthdate, end_date__gte=birthdate)
                .first()
                .pk,
            }

        response = client.post(url, data=post_data | {"preview": 1})
        assert pretty_indented(parse_response_to_soup(response, selector="#ask_for_confirmation_modal")) == snapshot(
            name="modal"
        )
        _response = client.post(url, data=post_data | {"confirm": 1})
        spy_form.assert_called_once()
        mock_info_edited_notification.return_value.send.assert_called_once()

        old_email_address = job_seeker.email
        post_data["email"] = "odile.deray@test.local"
        _response = client.post(url, data=post_data | {"confirm": 1})
        spy_form.assert_called()
        mock_info_edited_notification.return_value.send.assert_called()
        mock_email_changed_notification.return_value.send.assert_called_once()

        job_seeker = User.objects.get(id=job_seeker.id)
        assert job_seeker.email == post_data["email"]
        assert job_seeker.first_name == post_data["first_name"]
        assert job_seeker.last_name == post_data["last_name"]
        assert job_seeker.phone == post_data["phone"]
        assert job_seeker.ban_api_resolved_address == post_data["ban_api_resolved_address"]
        assert job_seeker.address_line_1 == post_data["address_line_1"]
        assert job_seeker.post_code == post_data["post_code"]
        assert job_seeker.city == post_data["city"]
        assert job_seeker.jobseeker_profile.birthdate == birthdate
        assert job_seeker.jobseeker_profile.birth_place_id == post_data.get("birth_place")
        assert (
            job_seeker.jobseeker_profile.birth_country_id == Country.FRANCE_ID
            if not post_data.get("birth_country")
            else post_data["birth_country"]
        )

        # last_checked_at should have been updated
        assert job_seeker.last_checked_at > previous_last_checked_at

        # Check content of the generated emails
        email = EditJobSeekerInfoNotification(
            job_seeker,
            organization=job_application.to_company,
        ).build()
        # To
        assert email.to == [job_seeker.email]
        assert len(email.bcc) == 0
        # Subject
        assert "Vos données personnelles ont été mises à jour sur La plateforme de l’inclusion" in email.subject
        # Body
        assert job_seeker.get_full_name() in email.body
        assert job_application.to_company.name in email.body
        assert reverse("dashboard:edit_user_info") in email.body

        email = EditJobSeekerEmailNotification(
            job_seeker,
            organization=job_application.to_company,
            old_email_address=old_email_address,
        ).build()
        # To
        assert email.to == [job_seeker.email, old_email_address]
        assert len(email.bcc) == 0
        # Subject
        assert "Votre adresse e-mail a été mise à jour sur La plateforme de l’inclusion" in email.subject
        # Body
        assert job_seeker.get_full_name() in email.body
        assert job_application.to_company.name in email.body
        assert old_email_address in email.body
        assert job_seeker.email in email.body
        assert reverse("dashboard:edit_user_info") in email.body

    @pytest.mark.usefixtures("mock_get_geocoding_data_resolved")
    def test_edit_by_company_with_nir(self, client, snapshot):
        job_application = JobApplicationFactory(
            for_snapshot=True,
            sent_by_prescriber_alone=True,
            job_seeker__jobseeker_profile__nir="178122978200508",
        )
        user = job_application.to_company.members.first()

        # Ensure that the job seeker is not autonomous (i.e. he did not register by himself).
        job_application.job_seeker.created_by = user
        job_application.job_seeker.save()
        previous_last_checked_at = job_application.job_seeker.last_checked_at

        client.force_login(user)

        back_url = reverse("apply:details_for_company", kwargs={"job_application_id": job_application.id})
        url = reverse(
            "dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_application.job_seeker.public_id}
        )
        url = f"{url}?back_url={back_url}&from_application={job_application.pk}"

        with assertSnapshotQueries(snapshot(name="view queries")):
            response = client.get(url)
            assertContains(
                response,
                (
                    '<a href="'
                    f'{
                        reverse(
                            "job_seekers_views:nir_modification_request",
                            kwargs={"public_id": job_application.job_seeker.public_id},
                            query={"back_url": url},
                        )
                    }">{self.NIR_UPDATE_LINK_LABEL}</a>'
                ),
                html=True,
            )

        birthdate = datetime.date(1978, 12, 20)
        birth_place = Commune.objects.by_insee_code_and_period(self.city.code_insee, birthdate)
        post_data = {
            "email": "bob@saintclar.net",
            "title": "M",
            "first_name": "Bob",
            "last_name": "Saint Clar",
            "birthdate": birthdate.isoformat(),
            "birth_place": birth_place.pk,
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
        } | self.address_form_fields

        response = client.post(url, data=post_data | {"preview": 1})
        assert pretty_indented(parse_response_to_soup(response, selector="#ask_for_confirmation_modal")) == snapshot(
            name="modal"
        )

        response = client.post(url, data=post_data | {"confirm": 1})
        assert response.status_code == 302
        assert response.url == back_url

        job_seeker = User.objects.get(id=job_application.job_seeker.id)
        assert job_seeker.first_name == post_data["first_name"]
        assert job_seeker.last_name == post_data["last_name"]
        assert job_seeker.jobseeker_profile.birthdate == birthdate
        self._test_address_autocomplete(user=job_seeker, post_data=post_data)

        # Optional fields
        post_data |= {
            "phone": "0610203050",
            "address_line_2": "Sous l'escalier",
        }
        response = client.post(url, data=post_data | {"confirm": 1})
        job_seeker.refresh_from_db()

        assert job_seeker.phone == post_data["phone"]
        assert job_seeker.address_line_2 == post_data["address_line_2"]

        # last_checked_at should have been updated
        assert job_seeker.last_checked_at > previous_last_checked_at

    @pytest.mark.usefixtures("mock_get_geocoding_data_resolved")
    def test_edit_by_company_with_lack_of_nir_reason(self, client, snapshot):
        job_application = JobApplicationFactory(
            for_snapshot=True,
            sent_by_prescriber_alone=True,
            job_seeker__jobseeker_profile__nir="",
            job_seeker__jobseeker_profile__lack_of_nir_reason=LackOfNIRReason.NO_NIR,
        )
        user = job_application.to_company.members.first()

        # Ensure that the job seeker is not autonomous (i.e. he did not register by himself).
        job_application.job_seeker.created_by = user
        job_application.job_seeker.save()
        previous_last_checked_at = job_application.job_seeker.last_checked_at

        client.force_login(user)

        back_url = reverse("apply:details_for_company", kwargs={"job_application_id": job_application.id})
        url = reverse(
            "dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_application.job_seeker.public_id}
        )
        url = f"{url}?back_url={back_url}"

        response = client.get(url)
        assertContains(response, LackOfNIRReason.NO_NIR.label, html=True)
        assertContains(response, DISABLED_NIR)
        assertNotContains(response, self.NIR_UPDATE_LINK_LABEL, html=True)
        assertContains(response, "Pour ajouter le numéro de sécurité sociale, veuillez décocher la case")

        NEW_NIR = "1 781 22978200508"

        birthdate = datetime.date(1978, 12, 20)
        birth_place = Commune.objects.by_insee_code_and_period(self.city.code_insee, birthdate)
        post_data = {
            "email": "bob@saintclar.net",
            "title": "M",
            "first_name": "Bob",
            "last_name": "Saint Clar",
            "birthdate": birthdate.isoformat(),
            "birth_place": birth_place.pk,
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
            "lack_of_nir": False,
            "nir": NEW_NIR,
        } | self.address_form_fields

        response = client.post(url, data=post_data | {"preview": 1})
        assert pretty_indented(parse_response_to_soup(response, selector="#ask_for_confirmation_modal")) == snapshot(
            name="modal"
        )

        response = client.post(url, data=post_data | {"confirm": 1})
        assert response.status_code == 302
        assert response.url == back_url

        job_seeker = User.objects.get(id=job_application.job_seeker.id)
        assert job_seeker.jobseeker_profile.lack_of_nir_reason == ""
        assert job_seeker.jobseeker_profile.nir == NEW_NIR.replace(" ", "")

        # last_checked_at should have been updated
        assert job_seeker.last_checked_at > previous_last_checked_at

    @pytest.mark.usefixtures("mock_get_geocoding_data_resolved")
    def test_edit_by_company_without_nir_information(self, client, snapshot):
        job_application = JobApplicationFactory(
            for_snapshot=True,
            sent_by_prescriber_alone=True,
            job_seeker__jobseeker_profile__nir="",
            job_seeker__jobseeker_profile__lack_of_nir_reason="",
        )
        user = job_application.to_company.members.first()

        # Ensure that the job seeker is not autonomous (i.e. he did not register by himself).
        job_application.job_seeker.created_by = user
        job_application.job_seeker.save()
        previous_last_checked_at = job_application.job_seeker.last_checked_at

        client.force_login(user)

        back_url = reverse("apply:details_for_company", kwargs={"job_application_id": job_application.id})
        url = reverse(
            "dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_application.job_seeker.public_id}
        )
        url = f"{url}?back_url={back_url}"

        response = client.get(url)
        # Check that the NIR field is enabled
        assert not response.context["form"]["nir"].field.disabled
        assertNotContains(response, self.NIR_UPDATE_LINK_LABEL, html=True)

        birthdate = datetime.date(1978, 12, 20)
        birth_place = Commune.objects.by_insee_code_and_period(self.city.code_insee, birthdate)
        post_data = {
            "email": "bob@saintclar.net",
            "title": "M",
            "first_name": "Bob",
            "last_name": "Saint Clar",
            "birthdate": birthdate.isoformat(),
            "birth_place": birth_place.pk,
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
            "lack_of_nir": False,
        } | self.address_form_fields

        response = client.post(url, data=post_data)
        assertContains(response, "Le numéro de sécurité sociale n'est pas valide", html=True)

        post_data["lack_of_nir"] = True
        response = client.post(url, data=post_data)
        assertContains(response, "Le numéro de sécurité sociale n'est pas valide", html=True)
        assertContains(response, "Veuillez sélectionner un motif pour continuer", html=True)

        post_data.update(
            {
                "lack_of_nir": True,
                "lack_of_nir_reason": LackOfNIRReason.NO_NIR.value,
            }
        )

        response = client.post(url, data=post_data | {"preview": 1})
        assert pretty_indented(parse_response_to_soup(response, selector="#ask_for_confirmation_modal")) == snapshot(
            name="modal"
        )

        response = client.post(url, data=post_data | {"confirm": 1})
        assertRedirects(response, expected_url=back_url)
        job_seeker = User.objects.get(id=job_application.job_seeker.id)
        assert job_seeker.jobseeker_profile.lack_of_nir_reason == LackOfNIRReason.NO_NIR
        assert job_seeker.jobseeker_profile.nir == ""

        response = client.get(url)
        assertContains(response, "Pour ajouter le numéro de sécurité sociale, veuillez décocher la case")

        post_data.update(
            {
                "lack_of_nir": False,
                "nir": "1234",
            }
        )
        response = client.post(url, data=post_data)
        assertContains(response, "Le numéro de sécurité sociale n'est pas valide", html=True)
        assertFormError(
            response.context["form"],
            "nir",
            "Le numéro de sécurité sociale est trop court (15 caractères autorisés).",
        )

        NEW_NIR = "1 781 22978200508"
        post_data["nir"] = NEW_NIR
        response = client.post(url, data=post_data | {"confirm": 1})
        assertRedirects(response, expected_url=back_url)

        job_seeker.refresh_from_db()
        assert job_seeker.jobseeker_profile.lack_of_nir_reason == ""
        assert job_seeker.jobseeker_profile.nir == NEW_NIR.replace(" ", "")

        # last_checked_at should have been updated
        assert job_seeker.last_checked_at > previous_last_checked_at

    def test_edit_by_prescriber(self, client, snapshot):
        job_application = JobApplicationFactory(
            sent_by_authorized_prescriber=True,
            job_seeker__born_in_france=True,
        )
        user = job_application.sender

        # Ensure that the job seeker is not autonomous (i.e. he did not register by himself).
        job_application.job_seeker.created_by = user
        job_application.job_seeker.save()

        client.force_login(user)
        url = reverse(
            "dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_application.job_seeker.public_id}
        )
        with assertSnapshotQueries(snapshot(name="view queries")):
            response = client.get(url)
        assert response.status_code == 200
        assertNotContains(response, EMAIL_TRACKING_CONSENT_FIELD_ID)

    def test_edit_by_prescriber_of_organization(self, client):
        job_application = JobApplicationFactory(sent_by_authorized_prescriber=True)
        prescriber = job_application.sender

        # Ensure that the job seeker is not autonomous (i.e. he did not register by himself).
        job_application.job_seeker.created_by = prescriber
        job_application.job_seeker.save()

        # Log as other member of the same organization
        other_prescriber = ProfessionalFactory()
        prescribers_factories.PrescriberMembershipFactory(
            user=other_prescriber, organization=job_application.sender_prescriber_organization
        )
        client.force_login(other_prescriber)
        url = reverse(
            "dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_application.job_seeker.public_id}
        )
        response = client.get(url)
        assert response.status_code == 200

    def test_edit_autonomous_not_allowed(self, client):
        job_application = JobApplicationFactory(sent_by_prescriber=True)
        # The job seeker manages his own personal information (autonomous)
        client.force_login(job_application.sender)

        url = reverse(
            "dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_application.job_seeker.public_id}
        )

        response = client.get(url)
        assert response.status_code == 403

    def test_edit_not_allowed(self, client):
        # Ensure that the job seeker is not autonomous (i.e. he did not register by himself).
        job_application = JobApplicationFactory(
            sent_by_prescriber_alone=True, job_seeker__created_by=ProfessionalFactory()
        )

        # Lambda prescriber not member of the sender organization
        client.force_login(PrescriberFactory())
        url = reverse(
            "dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_application.job_seeker.public_id}
        )

        response = client.get(url)
        assert response.status_code == 403

    def test_edit_not_allowed_for_unauthorized_prescriber_colleague(self, client):
        """
        A colleague of the account creator could edit the job seeker's email,
        but an unauthorized prescriber cannot access the page at all.
        """
        organization = prescribers_factories.PrescriberOrganizationFactory()
        job_seeker = JobSeekerFactory(created_by=PrescriberFactory(membership__organization=organization))

        client.force_login(PrescriberFactory(membership__organization=organization))
        url = reverse("dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_seeker.public_id})

        response = client.get(url)
        assert response.status_code == 403

    def test_name_is_required(self, client):
        company = CompanyFactory(with_membership=True)
        user = company.members.first()
        job_application = JobApplicationFactory(
            sent_by_prescriber_alone=True, to_company=company, job_seeker__created_by=user
        )
        post_data = {
            "title": "M",
            "email": "bidou@yopmail.com",
            "birthdate": "20/12/1978",
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
        } | self.address_form_fields

        client.force_login(user)
        response = client.post(
            reverse(
                "dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_application.job_seeker.public_id}
            ),
            data=post_data,
        )
        assertContains(
            response,
            """
            <div class="form-group is-invalid form-group-required">
            <label class="form-label" for="id_first_name">Prénom</label>
            <input type="text" name="first_name" maxlength="150" class="form-control is-invalid"
                   aria-describedby="id_first_name_error"
                   required aria-invalid="true" id="id_first_name">
            <div id="id_first_name_error" class="w-100">
             <div class="invalid-feedback d-block">Ce champ est obligatoire.</div>
            </div>
            </div>
            """,
            html=True,
            count=1,
        )
        assertContains(
            response,
            """
            <div class="form-group is-invalid form-group-required">
            <label class="form-label" for="id_last_name">Nom</label>
            <input type="text" name="last_name" maxlength="150" class="form-control is-invalid"
                   aria-describedby="id_last_name_error"
                    required aria-invalid="true" id="id_last_name">
            <div id="id_last_name_error" class="w-100">
             <div class="invalid-feedback d-block">Ce champ est obligatoire.</div>
            </div>
            </div>
            """,
            html=True,
            count=1,
        )

    @pytest.mark.usefixtures("mock_get_geocoding_data_resolved")
    def test_edit_email_when_unconfirmed(self, client, snapshot):
        """
        The professional who created the job seeker's account can edit their email,
        until the job seeker logs in or confirms it.
        """
        new_email = "bidou@yopmail.com"
        company = CompanyFactory(with_membership=True)
        user = company.members.first()
        job_application = JobApplicationFactory(
            for_snapshot=True,
            sent_by_prescriber_alone=True,
            to_company=company,
            job_seeker__created_by=user,
            job_seeker__jobseeker_profile__nir="178122978200508",
        )

        client.force_login(user)

        back_url = reverse("apply:details_for_company", kwargs={"job_application_id": job_application.id})
        url = reverse(
            "dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_application.job_seeker.public_id}
        )
        url = f"{url}?back_url={back_url}"

        response = client.get(url)
        assertContains(response, self.EMAIL_LABEL)

        birthdate = datetime.date(1978, 12, 20)
        birth_place = Commune.objects.by_insee_code_and_period(self.city.code_insee, birthdate)
        post_data = {
            "title": "M",
            "first_name": "Manuel",
            "last_name": "Calavera",
            "email": new_email,
            "birthdate": birthdate.isoformat(),
            "birth_place": birth_place.pk,
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
        } | self.address_form_fields

        response = client.post(url, data=post_data | {"preview": 1})
        assert pretty_indented(parse_response_to_soup(response, selector="#ask_for_confirmation_modal")) == snapshot(
            name="modal"
        )

        response = client.post(url, data=post_data | {"confirm": 1})
        assert response.status_code == 302
        assert response.url == back_url

        job_seeker = User.objects.get(id=job_application.job_seeker.id)
        assert job_seeker.email == new_email

        # Optional fields
        post_data |= {
            "phone": "0610203050",
            "address_line_2": "Sous l'escalier",
        }
        response = client.post(url, data=post_data | {"confirm": 1})
        job_seeker.refresh_from_db()

        assert job_seeker.phone == post_data["phone"]
        self._test_address_autocomplete(user=job_seeker, post_data=post_data)

    @pytest.mark.usefixtures("mock_get_geocoding_data_resolved")
    def test_edit_email_when_confirmed(self, client, snapshot):
        new_email = "bidou@yopmail.com"
        job_application = JobApplicationFactory(
            for_snapshot=True,
            sent_by_prescriber_alone=True,
            job_seeker__jobseeker_profile__nir="178122978200508",
            job_seeker__with_verified_email=True,
        )
        user = job_application.to_company.members.first()
        old_email = job_application.job_seeker.email

        # Ensure that the job seeker is not autonomous (i.e. he did not register by himself).
        job_application.job_seeker.created_by = user
        job_application.job_seeker.save()

        # Now the SIAE wants to edit the jobseeker email. The field is disabled, and it cannot be bypassed
        client.force_login(user)

        back_url = reverse("apply:details_for_company", kwargs={"job_application_id": job_application.id})
        url = reverse(
            "dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_application.job_seeker.public_id}
        )
        url = f"{url}?back_url={back_url}"

        response = client.get(url)
        assert response.context["form"].fields["email"].disabled
        assertContains(response, EMAIL_HELP_TEXT_JOB_SEEKER_ONLY)

        birthdate = datetime.date(1978, 12, 20)
        birth_place = Commune.objects.by_insee_code_and_period(self.city.code_insee, birthdate)
        post_data = {
            "title": "M",
            "first_name": "Manuel",
            "last_name": "Calavera",
            "email": new_email,
            "birthdate": birthdate.isoformat(),
            "birth_place": birth_place.pk,
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
        } | self.address_form_fields

        response = client.post(url, data=post_data | {"preview": 1})
        assert pretty_indented(parse_response_to_soup(response, selector="#ask_for_confirmation_modal")) == snapshot(
            name="modal"
        )

        response = client.post(url, data=post_data | {"confirm": 1})
        assert response.status_code == 302
        assert response.url == back_url

        job_seeker = User.objects.get(id=job_application.job_seeker.id)
        # The email is not changed, but other fields are taken into account
        assert job_seeker.email == old_email
        assert job_seeker.jobseeker_profile.birthdate == birthdate
        assert job_seeker.address_line_1 == post_data["address_line_1"]
        assert job_seeker.post_code == post_data["post_code"]
        assert job_seeker.city == self.city.name

        # Optional fields
        post_data |= {
            "phone": "0610203050",
            "address_line_2": "Sous l'escalier",
        }
        response = client.post(url, data=post_data | {"confirm": 1})
        job_seeker.refresh_from_db()

        assert job_seeker.phone == post_data["phone"]
        self._test_address_autocomplete(user=job_seeker, post_data=post_data)

    def test_edit_email_of_autonomous_job_seeker(self, client, mocker):
        """
        An employer unrelated to an autonomous job seeker cannot change their email,
        since it is their login and receives the password reset links.
        """
        mocker.patch(
            "itou.utils.apis.geocoding.get_geocoding_data",
            side_effect=mock_get_geocoding_data_by_ban_api_resolved,
        )
        mock_email_changed_notification = mocker.patch("itou.www.dashboard.views.EditJobSeekerEmailNotification")
        job_seeker = JobSeekerFactory(
            last_login_days_ago=1,
            with_verified_email=True,
            jobseeker_profile__nir="178122978200508",
        )
        old_email = job_seeker.email
        employer = EmployerFactory()  # Member of a company unrelated to the job seeker

        client.force_login(employer)
        url = reverse("dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_seeker.public_id})
        response = client.get(url)
        assert response.context["form"].fields["email"].disabled
        assertContains(response, EMAIL_HELP_TEXT_JOB_SEEKER_ONLY)

        birthdate = datetime.date(1978, 12, 20)
        post_data = {
            "title": "M",
            "first_name": "Manuel",
            "last_name": "Calavera",
            "email": "bidou@yopmail.com",
            "birthdate": birthdate.isoformat(),
            "birth_place": Commune.objects.by_insee_code_and_period(self.city.code_insee, birthdate).pk,
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
        } | self.address_form_fields
        response = client.post(url, data=post_data | {"confirm": 1})
        assertRedirects(response, reverse("dashboard:index"))

        job_seeker.refresh_from_db()
        assert job_seeker.email == old_email
        assert job_seeker.first_name == post_data["first_name"]
        mock_email_changed_notification.assert_not_called()

    @pytest.mark.parametrize(
        "creator,job_seeker_kwargs,email_editable",
        [
            pytest.param("editor", {}, True, id="handled_by_editor"),
            pytest.param("editor", {"last_login_days_ago": 1}, False, id="job_seeker_logged_in"),
            pytest.param("editor", {"with_verified_email": True}, False, id="verified_email"),
            pytest.param("colleague", {}, True, id="created_by_colleague"),
            pytest.param("colleague", {"last_login_days_ago": 1}, False, id="created_by_colleague_logged_in"),
            pytest.param("colleague", {"with_verified_email": True}, False, id="created_by_colleague_verified"),
            pytest.param("former_colleague", {}, False, id="created_by_former_colleague"),
            pytest.param("other_professional", {}, False, id="created_by_other_professional"),
            pytest.param(None, {"last_login_days_ago": 1, "with_verified_email": True}, False, id="autonomous"),
        ],
    )
    def test_email_field_editable_by_employer(self, creator, job_seeker_kwargs, email_editable):
        editor = EmployerFactory()
        company = editor.company_set.get()
        if creator == "editor":
            created_by = editor
        elif creator == "colleague":
            created_by = EmployerFactory(membership__company=company)
        elif creator == "former_colleague":
            created_by = EmployerFactory(membership__company=company, membership__is_active=False)
        elif creator == "other_professional":
            created_by = PrescriberFactory()
        else:
            created_by = None
        job_seeker = JobSeekerFactory(created_by=created_by, **job_seeker_kwargs)

        form = EditJobSeekerInfoForm(instance=job_seeker, editor=editor, organization=company)

        self._assert_email_field_editable(form, email_editable)

    @pytest.mark.parametrize(
        "state,to_editor_company,email_editable",
        [
            pytest.param(JobApplicationState.ACCEPTED, True, True, id="accepted"),
            pytest.param(JobApplicationState.ACCEPTED, False, False, id="accepted_by_another_company"),
            pytest.param(JobApplicationState.CANCELLED, True, False, id="cancelled"),
            pytest.param(JobApplicationState.REFUSED, True, False, id="refused"),
            pytest.param(JobApplicationState.PROCESSING, True, False, id="processing"),
        ],
    )
    def test_email_field_editable_by_hiring_employer(self, state, to_editor_company, email_editable):
        editor = EmployerFactory()
        company = editor.company_set.get()
        job_seeker = JobSeekerFactory(created_by=PrescriberFactory())
        JobApplicationFactory(
            sent_by_authorized_prescriber=True,
            job_seeker=job_seeker,
            to_company=company if to_editor_company else CompanyFactory(),
            state=state,
        )

        form = EditJobSeekerInfoForm(instance=job_seeker, editor=editor, organization=company)

        self._assert_email_field_editable(form, email_editable)

    def test_email_field_editable_by_authorized_prescriber_colleague(self):
        organization = prescribers_factories.PrescriberOrganizationFactory(authorized=True)
        editor = PrescriberFactory(membership__organization=organization)
        job_seeker = JobSeekerFactory(created_by=PrescriberFactory(membership__organization=organization))

        form = EditJobSeekerInfoForm(instance=job_seeker, editor=editor, organization=organization)

        self._assert_email_field_editable(form, True)

    @staticmethod
    def _assert_email_field_editable(form, editable):
        __tracebackhide__ = True
        assert form.fields["email"].disabled is not editable
        assert form.fields["email"].widget.is_hidden is False

    @pytest.mark.parametrize(
        "created_by_professional,job_seeker_kwargs,help_text",
        [
            pytest.param(True, {}, EMAIL_HELP_TEXT_CREATOR_ONLY, id="handled_by_proxy"),
            pytest.param(True, {"last_login_days_ago": 1}, EMAIL_HELP_TEXT_JOB_SEEKER_ONLY, id="job_seeker_logged_in"),
            pytest.param(True, {"with_verified_email": True}, EMAIL_HELP_TEXT_JOB_SEEKER_ONLY, id="verified_email"),
            pytest.param(
                False,
                {"last_login_days_ago": 1, "with_verified_email": True},
                EMAIL_HELP_TEXT_JOB_SEEKER_ONLY,
                id="autonomous",
            ),
        ],
    )
    def test_email_field_help_text(self, created_by_professional, job_seeker_kwargs, help_text):
        """A professional who cannot edit the email sees it disabled, with who can edit it."""
        editor = EmployerFactory()
        created_by = PrescriberFactory() if created_by_professional else None
        job_seeker = JobSeekerFactory(created_by=created_by, **job_seeker_kwargs)

        form = EditJobSeekerInfoForm(instance=job_seeker, editor=editor, organization=editor.company_set.get())

        self._assert_email_field_editable(form, False)
        assert form.fields["email"].help_text == help_text

    def test_email_field_hidden_to_job_seeker(self):
        job_seeker = JobSeekerFactory()

        form = EditJobSeekerInfoForm(instance=job_seeker, editor=job_seeker)

        assert form.fields["email"].disabled
        assert form.fields["email"].widget.is_hidden

    def test_edit_no_address_does_not_crash(self, client):
        job_application = JobApplicationFactory(sent_by_authorized_prescriber=True)
        user = job_application.sender

        # Ensure that the job seeker is not autonomous (i.e. he did not register by himself).
        job_application.job_seeker.created_by = user
        job_application.job_seeker.save()

        client.force_login(user)
        url = reverse(
            "dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_application.job_seeker.public_id}
        )
        post_data = {
            "title": "M",
            "email": user.email,
            "birthdate": "20/12/1978",
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
            "address_line_1": "",
            "post_code": "35400",
            "city": "Saint-Malo",
        }
        response = client.post(url, data=post_data)
        assertContains(response, "Ce champ est obligatoire.")
        assert response.context["form"].errors["address_for_autocomplete"] == ["Ce champ est obligatoire."]

    @pytest.mark.usefixtures("mock_get_geocoding_data_resolved")
    def test_fields_readonly_with_identity_certified_by_api_particulier(self, client, snapshot):
        selected_criteria = IAESelectedAdministrativeCriteriaFactory(
            # Ensure that the job seeker is not autonomous (i.e. he did not register by himself).
            eligibility_diagnosis__certifiable=True,
            eligibility_diagnosis__job_seeker__created_by=factory.SelfAttribute("..author"),
            eligibility_diagnosis__job_seeker__title=Title.M,
            eligibility_diagnosis__job_seeker__jobseeker_profile__nir="178121111111151",
            eligibility_diagnosis__job_seeker__jobseeker_profile__birthdate=datetime.date(1978, 12, 1),
            eligibility_diagnosis__job_seeker__jobseeker_profile__pole_emploi_id="1234567A",
            criteria_certified=True,
            certifiable_by_api_particulier=True,
        )
        job_seeker = selected_criteria.eligibility_diagnosis.job_seeker

        client.force_login(selected_criteria.eligibility_diagnosis.author)
        url = reverse("dashboard:edit_job_seeker_info", kwargs={"job_seeker_public_id": job_seeker.public_id})
        response = client.get(url)
        assertContains(
            response,
            "Certaines données d’identité sont verrouillées",
            count=1,
        )
        assertContains(
            response,
            (
                "Vous ne pouvez pas modifier les données d'identité de cet usager car son profil "
                "est désormais lié à une certification par les services de l'État."
            ),
            count=1,
        )
        new_birthdate = datetime.date(1978, 12, 20)
        post_data = {
            "title": "M",
            "first_name": "Manuel",
            "last_name": "Calavera",
            "email": job_seeker.email,
            "birthdate": new_birthdate.isoformat(),
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
            "birth_place": (
                Commune.objects.filter(start_date__lte=new_birthdate, end_date__gte=new_birthdate).first().pk
            ),
            "pole_emploi_id": "9876543Z",
            **self.address_form_fields,
        }

        response = client.post(url, data=post_data | {"preview": 1})
        assert pretty_indented(parse_response_to_soup(response, selector="#ask_for_confirmation_modal")) == snapshot(
            name="modal"
        )

        response = client.post(url, data=post_data | {"confirm": 1})
        assertRedirects(response, reverse("dashboard:index"))
        refreshed_job_seeker = User.objects.select_related("jobseeker_profile").get(pk=job_seeker.pk)
        for attr in ["title", "first_name", "last_name"]:
            assert getattr(refreshed_job_seeker, attr) == getattr(job_seeker, attr)
        for attr in ["birthdate", "birth_place", "birth_country", "pole_emploi_id"]:
            assert getattr(refreshed_job_seeker.jobseeker_profile, attr) == getattr(job_seeker.jobseeker_profile, attr)

    @pytest.mark.usefixtures("mock_get_geocoding_data_resolved")
    @pytest.mark.parametrize("identity_provider", [IdentityProvider.FRANCE_CONNECT, IdentityProvider.FT_CONNECT])
    def test_sso_fields_readonly(self, client, identity_provider):
        org = prescribers_factories.PrescriberOrganizationFactory()
        member = prescribers_factories.PrescriberMembershipFactory(organization=org).user
        job_seeker = JobSeekerFactory(identity_provider=identity_provider, created_by=member)
        user_fields = {"email", "title", "first_name", "last_name"}
        profile_fields = {"birthdate"}
        readonly_fields = user_fields | profile_fields

        client.force_login(member)
        url = reverse(
            "dashboard:edit_job_seeker_info",
            kwargs={"job_seeker_public_id": job_seeker.public_id},
        )
        response = client.get(url)
        soup = parse_response_to_soup(response)
        assert readonly_fields <= {field["name"] for field in soup.find_all(attrs={"disabled": ""})}

        new_birthdate = datetime.date(1978, 12, 20)
        response = client.post(
            url,
            {
                "title": "M",
                "first_name": "Manuel",
                "last_name": "Calavera",
                "email": job_seeker.email,
                "birthdate": new_birthdate.isoformat(),
                "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED,
                "birth_place": (
                    Commune.objects.filter(start_date__lte=new_birthdate, end_date__gte=new_birthdate).first().pk
                ),
                "confirm": True,
                **self.address_form_fields,
            },
        )
        assertRedirects(response, reverse("dashboard:index"))
        refreshed_job_seeker = User.objects.select_related("jobseeker_profile").get(pk=job_seeker.pk)
        for attr in user_fields:
            assert getattr(refreshed_job_seeker, attr) == getattr(job_seeker, attr)
        for attr in profile_fields:
            assert getattr(refreshed_job_seeker.jobseeker_profile, attr) == getattr(job_seeker.jobseeker_profile, attr)

    @pytest.mark.parametrize("identity_provider", [IdentityProvider.FRANCE_CONNECT, IdentityProvider.FT_CONNECT])
    def test_edit_job_seeker_sso_alert(self, client, identity_provider):
        ALERT_COMPONENT = {
            IdentityProvider.FRANCE_CONNECT: (
                "Ces informations proviennent du service partenaire avec lequel il s’est connecté (impots.gouv.fr, "
                "Améli, La Poste, …). Invitez-le à effectuer les modifications directement sur le service "
                "partenaire. <br> "
                "Lors de sa prochaine connexion, l'usager devra saisir son <strong>ancienne adresse e-mail</strong> "
                "(celle affichée sur cette page) pour être reconnu par La plateforme, les modifications seront alors "
                "automatiquement répercutées ici."
            ),
            IdentityProvider.FT_CONNECT: (
                "Invitez-le à effectuer les modifications directement sur "
                '<a href="https://candidat.francetravail.fr/espacepersonnel/" '
                'class="has-external-link">France Travail</a>. '
                "Les changements seront automatiquement répercutés ici lors de sa prochaine connexion. <br> "
                "Lors de sa prochaine connexion, l'usager devra saisir son <strong>ancienne adresse e-mail</strong> "
                "(celle affichée sur cette page) pour être reconnu par La plateforme, les modifications seront alors "
                "automatiquement répercutées ici."
            ),
        }

        prescriber = prescribers_factories.PrescriberMembershipFactory(organization__authorized=True).user
        job_seeker = JobSeekerFactory(identity_provider=identity_provider)

        client.force_login(prescriber)
        url = reverse(
            "dashboard:edit_job_seeker_info",
            kwargs={"job_seeker_public_id": job_seeker.public_id},
        )
        response = client.get(url)

        assertContains(response, f"Les informations d’identité de cet usager viennent de {identity_provider.label}")
        normalized_content = " ".join(response.content.decode().split())
        assert ALERT_COMPONENT[identity_provider] in normalized_content
