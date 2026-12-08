import datetime
import random
import uuid

import pytest
from django.template.defaultfilters import urlencode
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from itoutils.urls import add_url_params
from pytest_django.asserts import assertContains, assertNotContains, assertRedirects

from itou.asp.models import Commune, Country, RSAAllocation
from itou.companies.enums import ProSupportReportBarrier
from itou.users.enums import ActionKind, BarriersStatementSource, LackOfPoleEmploiId, Nationality, Title
from itou.users.models import BarriersStatement, JobSeekerAssignment, JobSeekerProfile, User
from itou.utils.session import SessionNamespace
from itou.utils.templatetags.str_filters import mask_unless
from itou.www.apply.views.submit_views import APPLY_SESSION_KIND
from itou.www.job_seekers_views.enums import JobSeekerSessionKinds
from itou.www.job_seekers_views.forms import suggest_barriers
from tests.cities.factories import create_city_geispolsheim, create_test_cities
from tests.companies.factories import CompanyFactory
from tests.eligibility.factories import IAESelectedAdministrativeCriteriaFactory
from tests.insertion.factories import ServiceFactory
from tests.institutions.factories import InstitutionMembershipFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.prescribers.factories import PrescriberOrganizationFactory, PrescriberOrganizationWith2MembershipFactory
from tests.users.factories import ItouStaffFactory, JobSeekerAssignmentFactory, JobSeekerFactory, PrescriberFactory
from tests.utils.testing import get_session_name, parse_response_to_soup, pretty_indented
from tests.www.apply.test_hire_views import fake_session_initialization as fake_hire_session_initialization
from tests.www.apply.test_submit import CONFIRM_RESET_MARKUP, LINK_RESET_MARKUP, fake_session_initialization


class TestGetOrCreateAsOther:
    TUNNELS = ["sender", "hire"]

    def test_labor_inspectors_are_not_allowed_to_get_or_create_job_seeker(self, client):
        company = CompanyFactory()
        institution_member = InstitutionMembershipFactory().user

        client.force_login(institution_member)

        for tunnel in self.TUNNELS:
            params = {
                "tunnel": tunnel,
                "company": company.pk,
                "from_url": reverse("companies_views:card", kwargs={"company_pk": company.pk}),
            }
            if tunnel == "hire":
                params["hire_session_uuid"] = fake_hire_session_initialization(client, company, None, {}).name
            else:
                params["apply_session_uuid"] = fake_session_initialization(client, company, None, {}).name
            start_url = reverse("job_seekers_views:get_or_create_start", query=params)
            response = client.get(start_url)
            assert response.status_code == 403

    def test_itou_staff_are_not_allowed_to_get_or_create_job_seeker(self, client):
        company = CompanyFactory()
        user = ItouStaffFactory()

        client.force_login(user)

        for tunnel in self.TUNNELS:
            params = {
                "tunnel": tunnel,
                "company": company.pk,
                "from_url": reverse("companies_views:card", kwargs={"company_pk": company.pk}),
            }
            if tunnel == "hire":
                params["hire_session_uuid"] = fake_hire_session_initialization(client, company, None, {}).name
            else:
                params["apply_session_uuid"] = fake_session_initialization(client, company, None, {}).name
            start_url = reverse("job_seekers_views:get_or_create_start", query=params)
            response = client.get(start_url)
            assert response.status_code == 403

    def test_anonymous_access(self, client):
        company = CompanyFactory()

        for tunnel in self.TUNNELS:
            params = {
                "tunnel": tunnel,
                "company": company.pk,
                "from_url": reverse("companies_views:card", kwargs={"company_pk": company.pk}),
            }
            start_url = reverse("job_seekers_views:get_or_create_start", query=params)
            response = client.get(start_url)
            assertRedirects(response, reverse("account_login") + f"?next={urlencode(start_url)}")


class TestGetOrCreateForJobSeeker:
    def test_start_create_forbidden_for_job_seekers(self, client):
        TUNNELS = ["sender", "hire"]
        company = CompanyFactory()
        job_seeker = JobSeekerFactory()

        client.force_login(job_seeker)

        for tunnel in TUNNELS:
            params = {
                "tunnel": tunnel,
                "company": company.pk,
                "from_url": reverse("companies_views:card", kwargs={"company_pk": company.pk}),
            }
            if tunnel == "hire":
                params["hire_session_uuid"] = fake_hire_session_initialization(client, company, None, {}).name
            else:
                params["apply_session_uuid"] = fake_session_initialization(client, company, None, {}).name
            start_url = reverse("job_seekers_views:get_or_create_start", query=params)
            response = client.get(start_url)
            assert response.status_code == 403

    def test_create_forbidden_for_job_seekers(self, client):
        TUNNELS = ["sender", "hire"]
        company = CompanyFactory()
        job_seeker = JobSeekerFactory()

        client.force_login(job_seeker)

        for tunnel in TUNNELS:
            # Init session, since a job seeker cannot access the start view this should be impossible
            session = client.session
            session_name = str(uuid.uuid4())
            session[session_name] = {
                "config": {
                    "tunnel": tunnel,
                    "from_url": reverse("companies_views:card", kwargs={"company_pk": company.pk}),
                },
                "apply": {"company_pk": company.pk},
            }
            session[f"{session_name}_session_kind"] = "job-seeker-get-or-create"
            session.save()
            response = client.get(
                reverse("job_seekers_views:check_nir_for_sender", kwargs={"session_uuid": session_name})
            )
            assert response.status_code == 403

            response = client.get(
                reverse("job_seekers_views:check_nir_for_hire", kwargs={"session_uuid": session_name})
            )
            assert response.status_code == 403

    def test_check_nir_with_session(self, client):
        company = CompanyFactory(with_membership=True)
        user = JobSeekerFactory(jobseeker_profile__birthdate=None, jobseeker_profile__nir="")
        reset_url = reverse("companies_views:card", kwargs={"company_pk": company.pk})
        client.force_login(user)

        # Init session
        start_url = reverse("apply:start", kwargs={"company_pk": company.pk})
        response = client.get(start_url, {"back_url": reset_url})
        job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.CHECK_NIR_JOB_SEEKER)

        next_url = reverse(
            "job_seekers_views:check_nir_for_job_seeker", kwargs={"session_uuid": job_seeker_session_name}
        )
        assertRedirects(response, next_url, fetch_redirect_response=False)

        response = client.get(next_url)
        assertContains(response, company.display_name)
        assertContains(response, "Vous n’avez pas de numéro de sécurité sociale ?")
        assertContains(
            response,
            f"""
        <a href="{reset_url}" class="btn btn-link btn-ico ps-lg-0 w-100 w-lg-auto"
           aria-label="Annuler la saisie de ce formulaire">
            <i class="ri-close-line ri-lg" aria-hidden="true"></i>
            <span>Annuler</span>
        </a>""",
            html=True,
        )

    def test_cannot_check_nir_if_already_set(self, client):
        company = CompanyFactory(with_membership=True)
        user = JobSeekerFactory(
            jobseeker_profile__birthdate=datetime.date(1994, 2, 22), jobseeker_profile__nir="194022734304328"
        )
        client.force_login(user)

        # Init session
        start_url = reverse("apply:start", kwargs={"company_pk": company.pk})
        response = client.get(start_url)
        job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.CHECK_NIR_JOB_SEEKER)

        next_url = reverse(
            "job_seekers_views:check_nir_for_job_seeker", kwargs={"session_uuid": job_seeker_session_name}
        )
        assertRedirects(response, next_url, fetch_redirect_response=False)

        # Job seeker cannot modify the NIR if already set
        response = client.post(next_url, data={"nir": "194023456789032"})
        assert response.status_code == 403
        user.jobseeker_profile.refresh_from_db()
        assert user.jobseeker_profile.nir == "194022734304328"

        apply_session_name = get_session_name(client.session, APPLY_SESSION_KIND)
        response = client.get(next_url)
        assertRedirects(
            response,
            reverse(
                "job_seekers_views:check_job_seeker_info",
                kwargs={"session_uuid": apply_session_name},
                query={"job_seeker_public_id": user.public_id},
            ),
        )


class TestGetOrCreateForSender:
    @pytest.mark.parametrize(
        "company_value, tunnel_value, from_url_value, expected_status_code",
        [
            # Valid parameters
            pytest.param("valid", "valid", "valid", 302, id="valid_values"),
            pytest.param("valid", "valid_hire", "valid", 302, id="valid_values_hire"),
            pytest.param(None, "valid_standalone", "valid", 302, id="valid_values_standalone"),
            pytest.param("valid", "valid_standalone", "valid", 302, id="valid_values_standalone"),
            # Invalid parameters
            pytest.param(None, "valid", "valid", 404, id="missing_company"),
            pytest.param(None, "valid", "valid_hire", 404, id="missing_company_hire"),
            pytest.param("invalid", "valid", "valid", 404, id="invalid_company"),
            pytest.param("valid", "invalid", "valid", 404, id="invalid_tunnel"),
            pytest.param("valid", None, "valid", 404, id="missing_tunnel"),
            pytest.param("valid", "valid", None, 404, id="missing_from_url"),
        ],
    )
    def test_start_get_or_create_sender(
        self,
        company_value,
        tunnel_value,
        from_url_value,
        expected_status_code,
        client,
    ):
        job_seeker = JobSeekerFactory()
        company = CompanyFactory(with_membership=True)
        user = company.members.get()
        client.force_login(user)

        match company_value:
            case "valid":
                company_pk = company.pk
            case "invalid":
                company_pk = "invalid_pk"
            case _:
                company_pk = None

        match tunnel_value:
            case "valid":
                tunnel = "sender"
            case "valid_hire":
                tunnel = "hire"
            case "valid_standalone":
                tunnel = "standalone"
            case "invalid":
                tunnel = "invalid-tunnel"
            case _:
                tunnel = None
        if tunnel == "hire":
            apply_session = fake_hire_session_initialization(client, company, job_seeker, {})
        else:
            apply_session = fake_session_initialization(client, company, job_seeker, {})

        if from_url_value == "valid":
            from_url = reverse("apply:application_jobs", kwargs={"session_uuid": apply_session.name})
        else:
            from_url = None

        params = {
            "tunnel": tunnel,
            "company": company_pk,
            "from_url": from_url,
        }
        if tunnel == "hire":
            params["hire_session_uuid"] = apply_session.name
        else:
            params["apply_session_uuid"] = apply_session.name
        start_url = add_url_params(reverse("job_seekers_views:get_or_create_start"), params)

        response = client.get(start_url)
        assert response.status_code == expected_status_code

        if expected_status_code == 302:
            job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.GET_OR_CREATE)
            view_name = (
                "job_seekers_views:check_nir_for_hire"
                if tunnel == "hire"
                else "job_seekers_views:check_nir_for_sender"
            )
            next_url = reverse(
                view_name,
                kwargs={"session_uuid": job_seeker_session_name},
            )

            assertRedirects(response, next_url)
            assert client.session[job_seeker_session_name].get("config").get("from_url") == from_url
            response = client.get(next_url)
            assertContains(
                response,
                f"""
                    <a href="{from_url}"
                    class="btn btn-link btn-ico ps-lg-0 w-100 w-lg-auto"
                    aria-label="Annuler la saisie de ce formulaire">
                      <i class="ri-close-line ri-lg" aria-hidden="true"></i>
                      <span>Annuler</span>
                    </a>
                """,
                html=True,
            )

    def test_check_nir_for_jobseeker_forbidden_for_sender(self, client):
        company = CompanyFactory(with_membership=True)
        user = company.members.get()
        client.force_login(user)

        # Init a job_seeker session for a sender (should be impossible, the tunnels
        # are well separated in apply StartView)
        session = client.session
        session_name = str(uuid.uuid4())
        session[session_name] = {
            "config": {
                "from_url": reverse("companies_views:card", kwargs={"company_pk": company.pk}),
            },
            "apply": {"company_pk": company.pk},
        }
        session[f"{session_name}_session_kind"] = "job-seeker-check-nir-job-seeker"
        session.save()
        response = client.get(
            reverse("job_seekers_views:check_nir_for_job_seeker", kwargs={"session_uuid": session_name})
        )
        assert response.status_code == 403

    def test_check_nir_with_session(self, client):
        company = CompanyFactory(with_membership=True)
        client.force_login(company.members.get())

        # Init session
        start_url = reverse("apply:start", kwargs={"company_pk": company.pk})
        client.get(start_url, follow=True)
        job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.GET_OR_CREATE)

        response = client.get(
            reverse("job_seekers_views:check_nir_for_sender", kwargs={"session_uuid": job_seeker_session_name})
        )

        assertContains(response, company.display_name)
        assertContains(response, "L’usager n’a pas de numéro de sécurité sociale ?")

    @pytest.mark.parametrize(
        "born_in_france", [pytest.param(True, id="born_in_france"), pytest.param(False, id="born_outside_france")]
    )
    def test_create_step_1(self, born_in_france, client):
        company = CompanyFactory(with_membership=True)
        client.force_login(company.members.get())

        # Init session
        client.get(reverse("apply:start", kwargs={"company_pk": company.pk}), follow=True)
        job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.GET_OR_CREATE)

        birthdate = datetime.date(1933, 11, 1)
        response = client.post(
            reverse(
                "job_seekers_views:create_job_seeker_step_1_for_sender",
                kwargs={"session_uuid": job_seeker_session_name},
            ),
            {
                "title": Title.M,
                "first_name": "Manuel",
                "last_name": "Calavera",
                "nir": "133116411111133",
                "birthdate": birthdate.isoformat(),
                **(
                    {
                        "birth_place": Commune.objects.by_insee_code_and_period("64483", birthdate).pk,
                        "birth_country": Country.FRANCE_ID,
                    }
                    if born_in_france
                    else {"birth_country": Country.objects.exclude(pk=Country.FRANCE_ID).first().pk}
                ),
            },
        )
        assertRedirects(
            response,
            reverse(
                "job_seekers_views:create_job_seeker_step_2_for_sender",
                kwargs={"session_uuid": job_seeker_session_name},
            ),
        )

    def test_birth_country_not_france_and_birthplace(self, client):
        company = CompanyFactory(with_membership=True)
        client.force_login(company.members.get())

        # Init session
        client.get(reverse("apply:start", kwargs={"company_pk": company.pk}), follow=True)
        job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.GET_OR_CREATE)

        birthdate = datetime.date(1933, 11, 1)
        response = client.post(
            reverse(
                "job_seekers_views:create_job_seeker_step_1_for_sender",
                kwargs={"session_uuid": job_seeker_session_name},
            ),
            {
                "title": Title.M,
                "first_name": "Manuel",
                "last_name": "Calavera",
                "nir": "133116411111133",
                "birthdate": birthdate.isoformat(),
                "birth_place": Commune.objects.by_insee_code_and_period("64483", birthdate).pk,
                "birth_country": Country.objects.exclude(pk=Country.FRANCE_ID).order_by("?").first().pk,
            },
        )
        assertContains(
            response,
            """
            <div class="alert alert-danger" role="alert" tabindex="0" data-emplois-give-focus-if-exist>
                <p class="mb-2">
                    <strong>Votre formulaire contient une erreur</strong>
                </p>
                <ul class="mb-0">
                    <li>
                        La commune de naissance doit être spécifiée si et seulement si le pays de naissance
                        est la France.
                    </li>
                </ul>
            </div>""",
            html=True,
            count=1,
        )

    def test_birth_country_france_and_no_birthplace(self, client):
        company = CompanyFactory(with_membership=True)
        client.force_login(company.members.get())

        # Init session
        client.get(reverse("apply:start", kwargs={"company_pk": company.pk}), follow=True)
        job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.GET_OR_CREATE)

        response = client.post(
            reverse(
                "job_seekers_views:create_job_seeker_step_1_for_sender",
                kwargs={"session_uuid": job_seeker_session_name},
            ),
            {
                "title": Title.M,
                "first_name": "Manuel",
                "last_name": "Calavera",
                "nir": "133111111111109",
                "birthdate": "1933-11-01",
                # No birth_place
                "birth_country": Country.FRANCE_ID,
            },
        )
        assertContains(
            response,
            """
            <div class="alert alert-danger" role="alert" tabindex="0" data-emplois-give-focus-if-exist>
                <p class="mb-2">
                    <strong>Votre formulaire contient une erreur</strong>
                </p>
                <ul class="mb-0">
                    <li>
                        La commune de naissance doit être spécifiée si et seulement si le pays de naissance
                        est la France.
                    </li>
                </ul>
            </div>""",
            html=True,
            count=1,
        )


@pytest.mark.usefixtures("mock_get_geocoding_data_resolved")
class TestStandaloneCreateAsPrescriber:
    @pytest.fixture(autouse=True)
    def setup_method(self, settings):
        [self.city] = create_test_cities(["67"], num_per_department=1)
        settings.API_GEOPF_BASE_URL = "http://ban-api"

    @freeze_time("2024-08-30")
    @pytest.mark.parametrize("case", ["not_in_list", "in_list_user", "in_list_organization", "in_list_application"])
    def test_standalone_creation_as_prescriber_existing_nir(self, client, snapshot, case):
        from_url = reverse("job_seekers_views:list")
        prescriber_organization = PrescriberOrganizationWith2MembershipFactory(authorized=True)
        other_organization = PrescriberOrganizationFactory(with_membership=True)
        user = prescriber_organization.members.first()
        other_user = prescriber_organization.members.last()
        other_user_in_other_organization = other_organization.members.first()
        client.force_login(user)

        existing_job_seeker = JobSeekerFactory(for_snapshot=True)

        match case:
            case "in_list_user":
                existing_job_seeker.created_by = user
                assignment = JobSeekerAssignmentFactory(
                    job_seeker=existing_job_seeker,
                    professional=user,
                    prescriber_organization=prescriber_organization,
                    updated_at=timezone.now() - datetime.timedelta(days=1),  # used to check that it is not updated
                )
                next_url = reverse(
                    "job_seekers_views:edit_assignment",
                    kwargs={"public_id": existing_job_seeker.public_id, "assignment_pk": assignment.pk},
                )
            case "in_list_organization":
                existing_job_seeker.created_by = other_user
                JobSeekerAssignmentFactory(
                    job_seeker=existing_job_seeker,
                    professional=other_user,
                    prescriber_organization=prescriber_organization,
                    updated_at=timezone.now() - datetime.timedelta(days=1),  # used to check that it is not updated
                )
                next_url = reverse(
                    "job_seekers_views:create_assignment", kwargs={"public_id": existing_job_seeker.public_id}
                )
            case "in_list_application":
                existing_job_seeker.created_by = other_user_in_other_organization
                JobApplicationFactory(
                    sent_by_prescriber_alone=True,
                    job_seeker=existing_job_seeker,
                    sender=user,
                    sender_prescriber_organization=prescriber_organization,
                    updated_at=timezone.now() - datetime.timedelta(days=1),
                    created_at=timezone.now() - datetime.timedelta(days=1),  # to set assignment's updated at
                    with_job_seeker_assignment=True,
                )
                assignment = JobSeekerAssignment.objects.get()
                next_url = reverse(
                    "job_seekers_views:edit_assignment",
                    kwargs={"public_id": existing_job_seeker.public_id, "assignment_pk": assignment.pk},
                )
            case _:
                # Not in list
                existing_job_seeker.created_by = other_user_in_other_organization
                JobSeekerAssignmentFactory(
                    job_seeker=existing_job_seeker,
                    professional=other_user_in_other_organization,
                    prescriber_organization=other_organization,
                    updated_at=timezone.now() - datetime.timedelta(days=1),  # used to check that it is not updated
                )
                next_url = reverse(
                    "job_seekers_views:create_assignment", kwargs={"public_id": existing_job_seeker.public_id}
                )
        existing_job_seeker.save()
        existing_job_seeker.jobseeker_profile.save()
        existing_assignment = JobSeekerAssignment.objects.get()

        # Entry point.
        # ----------------------------------------------------------------------

        params = {"tunnel": "standalone", "from_url": from_url}
        start_url = reverse("job_seekers_views:get_or_create_start", query=params)
        client.get(start_url)
        job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.GET_OR_CREATE)
        check_nir_url = reverse(
            "job_seekers_views:check_nir_for_sender", kwargs={"session_uuid": job_seeker_session_name}
        )

        # Step determine the job seeker with a NIR.
        # ----------------------------------------------------------------------

        response = client.post(check_nir_url, data={"nir": existing_job_seeker.jobseeker_profile.nir, "preview": 1})
        modal = parse_response_to_soup(response, selector="#nir-confirmation-modal")
        assert pretty_indented(modal) == snapshot()

        response = client.post(check_nir_url, data={"nir": existing_job_seeker.jobseeker_profile.nir, "confirm": 1})
        assertRedirects(response, next_url)

        # Check JobSeekerAssignment: the assignment was not updated
        # ----------------------------------------------------------------------
        assert JobSeekerAssignment.objects.filter(
            job_seeker=existing_assignment.job_seeker,
            professional=existing_assignment.professional,
            prescriber_organization=existing_assignment.prescriber_organization,
            company=None,
            last_action_at=existing_assignment.last_action_at,
            last_action_kind=existing_assignment.last_action_kind,
        ).exists()

    @freeze_time("2024-08-30")
    @pytest.mark.parametrize("case", ["not_in_list", "in_list_user", "in_list_organization", "in_list_application"])
    def test_standalone_creation_as_prescriber_existing_email(self, client, snapshot, case):
        from_url = reverse("job_seekers_views:list")
        prescriber_organization = PrescriberOrganizationWith2MembershipFactory(authorized=True)
        other_organization = PrescriberOrganizationFactory(with_membership=True)
        user = prescriber_organization.members.first()
        other_user = prescriber_organization.members.last()
        other_user_in_other_organization = other_organization.members.first()
        client.force_login(user)

        existing_job_seeker = JobSeekerFactory(for_snapshot=True)

        match case:
            case "in_list_user":
                existing_job_seeker.created_by = user
                assignment = JobSeekerAssignmentFactory(
                    job_seeker=existing_job_seeker,
                    professional=user,
                    prescriber_organization=prescriber_organization,
                    updated_at=timezone.now() - datetime.timedelta(days=1),  # used to check that it is not updated
                )
                next_url = reverse(
                    "job_seekers_views:edit_assignment",
                    kwargs={"public_id": existing_job_seeker.public_id, "assignment_pk": assignment.pk},
                )
            case "in_list_organization":
                existing_job_seeker.created_by = other_user
                JobSeekerAssignmentFactory(
                    job_seeker=existing_job_seeker,
                    professional=other_user,
                    prescriber_organization=prescriber_organization,
                    updated_at=timezone.now() - datetime.timedelta(days=1),  # used to check that it is not updated
                )
                next_url = reverse(
                    "job_seekers_views:create_assignment", kwargs={"public_id": existing_job_seeker.public_id}
                )
            case "in_list_application":
                existing_job_seeker.created_by = other_user_in_other_organization
                JobApplicationFactory(
                    sent_by_prescriber_alone=True,
                    job_seeker=existing_job_seeker,
                    sender=user,
                    sender_prescriber_organization=prescriber_organization,
                    updated_at=timezone.now() - datetime.timedelta(days=1),
                    created_at=timezone.now() - datetime.timedelta(days=1),  # to set assignment's updated at
                    with_job_seeker_assignment=True,
                )
                assignment = JobSeekerAssignment.objects.get()
                next_url = reverse(
                    "job_seekers_views:edit_assignment",
                    kwargs={"public_id": existing_job_seeker.public_id, "assignment_pk": assignment.pk},
                )
            case _:
                # Not in list
                existing_job_seeker.created_by = other_user_in_other_organization
                JobSeekerAssignmentFactory(
                    job_seeker=existing_job_seeker,
                    professional=other_user_in_other_organization,
                    prescriber_organization=other_organization,
                    updated_at=timezone.now() - datetime.timedelta(days=1),  # used to check that it is not updated
                )
                next_url = reverse(
                    "job_seekers_views:create_assignment", kwargs={"public_id": existing_job_seeker.public_id}
                )
        existing_job_seeker.save()
        existing_job_seeker.jobseeker_profile.save()
        existing_assignment = JobSeekerAssignment.objects.get()

        # Entry point.
        # ----------------------------------------------------------------------

        params = {"tunnel": "standalone", "from_url": from_url}
        start_url = reverse("job_seekers_views:get_or_create_start", query=params)
        client.get(start_url)
        job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.GET_OR_CREATE)
        search_by_email_url = reverse(
            "job_seekers_views:search_by_email_for_sender", kwargs={"session_uuid": job_seeker_session_name}
        )

        # Step determine the job seeker with an email (skipping the NIR)
        # ----------------------------------------------------------------------

        response = client.post(search_by_email_url, data={"email": existing_job_seeker.email, "preview": 1})
        modal = parse_response_to_soup(response, selector="#email-confirmation-modal")
        assert pretty_indented(modal) == snapshot()

        response = client.post(search_by_email_url, data={"email": existing_job_seeker.email, "confirm": 1})
        assertRedirects(response, next_url)

        # Check JobSeekerAssignment: the assignment was not updated
        # ----------------------------------------------------------------------
        assert JobSeekerAssignment.objects.filter(
            job_seeker=existing_assignment.job_seeker,
            professional=existing_assignment.professional,
            prescriber_organization=existing_assignment.prescriber_organization,
            company=None,
            last_action_at=existing_assignment.last_action_at,
            last_action_kind=existing_assignment.last_action_kind,
        ).exists()

    @pytest.mark.parametrize(
        "check_view, selector",
        (
            ("job_seekers_views:check_nir_for_sender", "#nir-confirmation-modal"),
            ("job_seekers_views:search_by_email_for_sender", "#email-confirmation-modal"),
        ),
    )
    def test_standalone_creation_as_prescriber_existing_user_modal_content(
        self, client, check_view, selector, snapshot
    ):
        from_url = reverse("job_seekers_views:list_organization")
        job_seeker = JobSeekerFactory(for_snapshot=True)
        prescriber_organization = PrescriberOrganizationFactory(for_snapshot=True)
        prescriber = PrescriberFactory(for_snapshot=True, membership__organization=prescriber_organization)

        client.force_login(prescriber)

        params = {"tunnel": "standalone", "from_url": from_url}
        start_url = reverse("job_seekers_views:get_or_create_start", query=params)
        client.get(start_url)
        job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.GET_OR_CREATE)

        # Entry point.
        # ----------------------------------------------------------------------
        check_url = reverse(check_view, kwargs={"session_uuid": job_seeker_session_name})
        data = {"nir": job_seeker.jobseeker_profile.nir, "email": job_seeker.email, "preview": 1}

        # No active assignment
        # ----------------------------------------------------------------------
        response = client.post(check_url, data=data)
        modal = parse_response_to_soup(response, selector=selector)
        assert pretty_indented(modal) == snapshot()

        # Active assignment of organization
        # ----------------------------------------------------------------------
        assignment = JobSeekerAssignmentFactory(job_seeker=job_seeker, prescriber_organization=prescriber_organization)
        response = client.post(check_url, data=data)
        modal = parse_response_to_soup(response, selector=selector)
        assert pretty_indented(modal) == snapshot()

        # Active assignment
        # ----------------------------------------------------------------------
        assignment.professional = prescriber
        assignment.save()
        response = client.post(check_url, data=data)
        modal = parse_response_to_soup(response, selector=selector)
        assert pretty_indented(modal) == snapshot()

    def test_search_by_email_nir_banner_and_no_nir_banner(self, client):
        client.force_login(PrescriberFactory())
        client.get(reverse("job_seekers_views:get_or_create_start", query={"tunnel": "standalone", "from_url": "/"}))
        kwargs = {"session_uuid": get_session_name(client.session, JobSeekerSessionKinds.GET_OR_CREATE)}
        banner_to_find = "Aucun utilisateur n'est inscrit avec ce numéro de sécurité sociale."
        response = client.get(reverse("job_seekers_views:search_by_email_for_sender", kwargs=kwargs))
        assertNotContains(response, banner_to_find)
        assertNotContains(response, "Créer un compte pour votre usager")
        assertContains(
            response, '<div class="form-text mt-n2 mb-2">Par exemple\xa0: julie@example.com</div>', html=True
        )
        client.post(
            reverse("job_seekers_views:check_nir_for_sender", kwargs=kwargs),
            data={"nir": "178128619400507", "confirm": 1},
        )
        assertContains(
            client.get(reverse("job_seekers_views:search_by_email_for_sender", kwargs=kwargs)),
            banner_to_find,
        )

    def test_standalone_creation_as_prescriber(self, client):
        from_url = reverse("job_seekers_views:list")
        prescriber_organization = PrescriberOrganizationFactory(with_membership=True)
        user = prescriber_organization.members.first()
        client.force_login(user)
        with_nia = random.choice([True, False])  # NIA = numéro d'immatriculation d'attente

        dummy_job_seeker = JobSeekerFactory.build(
            jobseeker_profile__with_hexa_address=True,
            jobseeker_profile__with_education_level=True,
            with_ban_geoloc_address=True,
            jobseeker_profile__nir="714618619455570" if with_nia else "178128619400507",
            jobseeker_profile__birthdate=datetime.date(1978, 12, 20),
            title="M",
        )

        # Entry point.
        # ----------------------------------------------------------------------

        params = {"tunnel": "standalone", "from_url": from_url}
        start_url = reverse("job_seekers_views:get_or_create_start", query=params)
        client.get(start_url)
        job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.GET_OR_CREATE)
        next_url = reverse("job_seekers_views:check_nir_for_sender", kwargs={"session_uuid": job_seeker_session_name})

        # Step determine the job seeker with a NIR.
        # ----------------------------------------------------------------------

        response = client.get(next_url)
        assertContains(response, LINK_RESET_MARKUP % from_url, html=True)

        response = client.post(next_url, data={"nir": dummy_job_seeker.jobseeker_profile.nir, "confirm": 1})

        next_url = reverse(
            "job_seekers_views:search_by_email_for_sender",
            kwargs={"session_uuid": job_seeker_session_name},
        )
        assertRedirects(response, next_url)

        expected_job_seeker_session = {
            "config": {
                "tunnel": "standalone",
                "from_url": from_url,
            },
            "profile": {"nir": dummy_job_seeker.jobseeker_profile.nir},
        }

        assert client.session[job_seeker_session_name] == expected_job_seeker_session

        # Step get job seeker e-mail.
        # ----------------------------------------------------------------------

        response = client.get(next_url)
        assertContains(response, CONFIRM_RESET_MARKUP % from_url)

        response = client.post(next_url, data={"email": dummy_job_seeker.email, "confirm": "1"})

        expected_job_seeker_session |= {
            "user": {
                "email": dummy_job_seeker.email,
            },
        }
        assert client.session[job_seeker_session_name] == expected_job_seeker_session

        next_url = reverse(
            "job_seekers_views:create_job_seeker_step_1_for_sender",
            kwargs={"session_uuid": job_seeker_session_name},
        )
        assertRedirects(response, next_url)

        # Step create a job seeker.
        # ----------------------------------------------------------------------

        response = client.get(next_url)
        # The NIR is prefilled
        assertContains(response, dummy_job_seeker.jobseeker_profile.nir)
        # Birth place is prefilled from NIR (not from NIA)
        assert_ = assertNotContains if with_nia else assertContains
        assert_(response, " selected>FRANCE</option>")
        assert_(response, " selected>POITIERS (086)</option>")
        # Check that the back url is correct
        assertContains(
            response,
            reverse(
                "job_seekers_views:search_by_email_for_sender",
                kwargs={"session_uuid": job_seeker_session_name},
            ),
        )
        assertContains(response, CONFIRM_RESET_MARKUP % from_url)

        geispolsheim = create_city_geispolsheim()
        birthdate = dummy_job_seeker.jobseeker_profile.birthdate

        # Let's check for consistency between the NIR, the birthdate and the title.
        # ----------------------------------------------------------------------

        post_data = {
            "title": "MME",  # inconsistent title
            "first_name": dummy_job_seeker.first_name,
            "last_name": dummy_job_seeker.last_name,
            "birthdate": birthdate,
            "lack_of_nir": False,
            "lack_of_nir_reason": "",
        }
        response = client.post(next_url, data=post_data)
        assertContains(response, JobSeekerProfile.ERROR_JOBSEEKER_INCONSISTENT_NIR_TITLE % "")

        post_data = {
            "title": "M",
            "first_name": dummy_job_seeker.first_name,
            "last_name": dummy_job_seeker.last_name,
            "birthdate": datetime.date(1978, 11, 20),  # inconsistent birthdate
            "lack_of_nir": False,
            "lack_of_nir_reason": "",
        }
        response = client.post(next_url, data=post_data)
        assertion = assertNotContains if with_nia else assertContains
        assertion(response, JobSeekerProfile.ERROR_JOBSEEKER_INCONSISTENT_NIR_BIRTHDATE % "")

        # Resume to valid data and proceed with "normal" flow.
        # ----------------------------------------------------------------------

        post_data = {
            "title": dummy_job_seeker.title,
            "first_name": dummy_job_seeker.first_name,
            "last_name": dummy_job_seeker.last_name,
            "birthdate": birthdate,
            "lack_of_nir": False,
            "lack_of_nir_reason": "",
            "birth_place": Commune.objects.by_insee_code_and_period(geispolsheim.code_insee, birthdate).id,
            "birth_country": Country.FRANCE_ID,
            "nationality": Nationality.FR.value,
        }
        response = client.post(next_url, data=post_data)
        expected_job_seeker_session["profile"]["birthdate"] = post_data.pop("birthdate")
        expected_job_seeker_session["profile"]["lack_of_nir_reason"] = post_data.pop("lack_of_nir_reason")
        expected_job_seeker_session["profile"]["birth_place"] = post_data.pop("birth_place")
        expected_job_seeker_session["profile"]["birth_country"] = post_data.pop("birth_country")
        expected_job_seeker_session["profile"]["nationality"] = post_data.pop("nationality")
        expected_job_seeker_session["user"] |= post_data
        assert client.session[job_seeker_session_name] == expected_job_seeker_session

        next_url = reverse(
            "job_seekers_views:create_job_seeker_step_2_for_sender",
            kwargs={"session_uuid": job_seeker_session_name},
        )
        assertRedirects(response, next_url)

        response = client.get(next_url)
        assertContains(response, CONFIRM_RESET_MARKUP % from_url)

        post_data = {
            "ban_api_resolved_address": dummy_job_seeker.geocoding_address,
            "address_line_1": dummy_job_seeker.address_line_1,
            "post_code": self.city.post_codes[0],
            "insee_code": self.city.code_insee,
            "city": self.city.name,
            "phone": dummy_job_seeker.phone,
            "fill_mode": "ban_api",
        }
        response = client.post(next_url, data=post_data)
        expected_job_seeker_session["user"] |= post_data | {"address_line_2": "", "address_for_autocomplete": None}
        assert client.session[job_seeker_session_name] == expected_job_seeker_session

        next_url = reverse(
            "job_seekers_views:create_job_seeker_step_3_for_sender",
            kwargs={"session_uuid": job_seeker_session_name},
        )
        assertRedirects(response, next_url)

        response = client.get(next_url)
        assertContains(response, CONFIRM_RESET_MARKUP % from_url)

        boolean_fields = [
            "ase_exit",
            "isolated_parent",
            "housing_issue",
            "refugee",
            "detention_exit_or_ppsmj",
            "low_level_in_french",
            "mobility_issue",
        ]
        true_fields = [field for field in boolean_fields if random.choice([True, False])]
        post_data = {
            "education_level": dummy_job_seeker.jobseeker_profile.education_level,
            **{field: field in true_fields for field in boolean_fields},
        }
        response = client.post(next_url, data=post_data)
        expected_job_seeker_session["profile"] |= post_data | {
            "pole_emploi_id": "",
            "lack_of_pole_emploi_id_reason": LackOfPoleEmploiId.REASON_NOT_REGISTERED.value,
            "resourceless": False,
            "rqth_employee": False,
            "oeth_employee": False,
            "pole_emploi": False,
            "pole_emploi_id_forgotten": "",
            "pole_emploi_since": "",
            "unemployed": False,
            "unemployed_since": "",
            "rsa_allocation": False,
            "has_rsa_allocation": RSAAllocation.NO.value,
            "rsa_allocation_since": "",
            "ass_allocation": False,
            "ass_allocation_since": "",
            "aah_allocation": False,
            "aah_allocation_since": "",
            "ase_exit": "ase_exit" in true_fields,
            "isolated_parent": "isolated_parent" in true_fields,
            "housing_issue": "housing_issue" in true_fields,
            "refugee": "refugee" in true_fields,
            "detention_exit_or_ppsmj": "detention_exit_or_ppsmj" in true_fields,
            "low_level_in_french": "low_level_in_french" in true_fields,
            "mobility_issue": "mobility_issue" in true_fields,
        }
        assert client.session[job_seeker_session_name] == expected_job_seeker_session

        next_url = reverse(
            "job_seekers_views:create_job_seeker_step_4_for_sender",
            kwargs={"session_uuid": job_seeker_session_name},
        )
        assertRedirects(response, next_url)

        # Step peripheral barriers.
        # ----------------------------------------------------------------------

        response = client.get(next_url)
        assertContains(response, "L’usager a-t-il des freins périphériques identifiés ?")
        assertNotContains(response, "champs obligatoires")  # Every answer is optional
        assertContains(response, CONFIRM_RESET_MARKUP % from_url)

        response = client.post(
            next_url, data={"barriers": [ProSupportReportBarrier.HEALTH, ProSupportReportBarrier.MOBILITY]}
        )
        expected_job_seeker_session["barriers"] = ["HEALTH", "MOBILITY"]
        # The situation is random: every suggestion is remembered, ticked or not.
        expected_job_seeker_session["suggested_barriers"] = sorted(
            suggest_barriers(expected_job_seeker_session["profile"])
        )
        assert client.session[job_seeker_session_name] == expected_job_seeker_session

        next_url = reverse(
            "job_seekers_views:create_job_seeker_step_end_for_sender",
            kwargs={"session_uuid": job_seeker_session_name},
        )
        assertRedirects(response, next_url)

        response = client.get(next_url)
        assertContains(response, "Créer le compte usager")
        assertContains(response, "<ul><li>Santé</li><li>Mobilité</li></ul>", html=True)

        response = client.post(next_url)
        assert job_seeker_session_name not in client.session
        new_job_seeker = User.objects.get(email=dummy_job_seeker.email)
        assert new_job_seeker.jobseeker_profile.nationality == Nationality.FR

        next_url = reverse(
            "job_seekers_views:details",
            kwargs={"public_id": new_job_seeker.public_id},
        )
        assertRedirects(response, next_url)

        statement = BarriersStatement.objects.get(job_seeker=new_job_seeker)
        assert statement.barriers == ["HEALTH", "MOBILITY"]
        assert statement.source == BarriersStatementSource.JOB_SEEKER_CREATION
        assert statement.author == user
        assert statement.author_prescriber_organization == prescriber_organization
        assert statement.author_company is None

        assert JobSeekerAssignment.objects.filter(
            job_seeker=new_job_seeker,
            professional=user,
            prescriber_organization=prescriber_organization,
            last_action_kind=ActionKind.CREATE,
        ).exists()
        for field in boolean_fields:
            assert getattr(new_job_seeker.jobseeker_profile, field) == (field in true_fields)
        assert new_job_seeker.jobseeker_profile.creation_source == "standalone"


class TestBarriersStep:
    EMAIL = "jeandujardin@inclusion.gouv.fr"

    def _init_session(self, client, from_url):
        """A standalone creation session, filled up to the barriers step."""
        session = client.session
        session_name = str(uuid.uuid4())
        session[session_name] = {
            "config": {"tunnel": "standalone", "from_url": from_url},
            "user": {
                "email": self.EMAIL,
                "title": "M",
                "first_name": "Jean",
                "last_name": "Dujardin",
                "lack_of_nir": True,
                "address_line_1": "Moullé",
                "address_line_2": "",
                "post_code": "32150",
                "city": "Cazaubon",
                "ban_api_resolved_address": "Moullé 32150 Cazaubon",
                "phone": "",
                "insee_code": "32096",
                "fill_mode": "ban_api",
                "address_for_autocomplete": "32096_quuf69",
            },
            "profile": {
                "nir": "",
                "birth_country": Country.FRANCE_ID,
                "birth_place": Commune.objects.by_insee_code_and_period("64483", datetime.date(2000, 1, 1)).pk,
                "birthdate": datetime.date(2000, 1, 1),
                "lack_of_nir_reason": "NO_NIR",
                "education_level": "00",
                "resourceless": True,
                "pole_emploi_id": "",
                "pole_emploi_since": "",
                "unemployed_since": "",
                "rqth_employee": False,
                "oeth_employee": False,
                "has_rsa_allocation": "NON",
                "rsa_allocation_since": "",
                "ass_allocation_since": "",
                "aah_allocation_since": "",
                "pole_emploi": False,
                "unemployed": False,
                "rsa_allocation": False,
                "ass_allocation": False,
                "aah_allocation": False,
                "pole_emploi_id_forgotten": "",
                "lack_of_pole_emploi_id_reason": "NOT_REGISTERED",
            },
        }
        session[f"{session_name}_session_kind"] = JobSeekerSessionKinds.GET_OR_CREATE
        session.save()
        return session_name

    def _urls(self, session_name):
        return (
            reverse("job_seekers_views:create_job_seeker_step_4_for_sender", kwargs={"session_uuid": session_name}),
            reverse("job_seekers_views:create_job_seeker_step_end_for_sender", kwargs={"session_uuid": session_name}),
        )

    @staticmethod
    def _displayed_barriers(response):
        label = parse_response_to_soup(response).find("small", string="Freins identifiés")
        return label.find_next_sibling().get_text(strip=True)

    def test_no_barrier_identified(self, client):
        prescriber = PrescriberOrganizationFactory(with_membership=True).members.first()
        client.force_login(prescriber)
        session_name = self._init_session(client, reverse("job_seekers_views:list"))
        step_url, end_url = self._urls(session_name)

        response = client.post(step_url, data={})
        assertRedirects(response, end_url)
        assert client.session[session_name]["barriers"] == []

        response = client.get(end_url)
        assert self._displayed_barriers(response) == "Aucun frein identifié"

        client.post(end_url)
        statement = BarriersStatement.objects.get(job_seeker__email=self.EMAIL)
        assert statement.barriers == []

    def test_answer_is_kept_when_coming_back(self, client):
        prescriber = PrescriberOrganizationFactory(with_membership=True).members.first()
        client.force_login(prescriber)
        session_name = self._init_session(client, reverse("job_seekers_views:list"))
        step_url, end_url = self._urls(session_name)

        client.post(step_url, data={"barriers": [ProSupportReportBarrier.DIGITAL]})
        response = client.get(end_url)
        assert self._displayed_barriers(response) == "Situation numérique"
        assertContains(response, step_url)  # The back button

        response = client.get(step_url)
        checkbox = parse_response_to_soup(response, selector="input[value=DIGITAL]")
        assert checkbox.has_attr("checked")

    def test_suggested_barriers(self, client):
        prescriber = PrescriberOrganizationFactory(with_membership=True).members.first()
        client.force_login(prescriber)
        session_name = self._init_session(client, reverse("job_seekers_views:list"))
        session = client.session
        session[session_name]["profile"] |= {"resourceless": True, "rsa_allocation": True, "mobility_issue": True}
        session.save()
        step_url, end_url = self._urls(session_name)

        response = client.get(step_url)
        soup = parse_response_to_soup(response, selector="fieldset")
        checked = {checkbox["value"] for checkbox in soup.select("input[checked]")}
        assert checked == {"FINANCIAL", "MOBILITY"}
        assert soup.select_one("#id_barriers_3-helptext").get_text(strip=True) == (
            "Présélectionné d’après la situation de l’usager : Sans ressources, Bénéficiaire du RSA."
        )
        assert soup.select_one("#id_barriers_1-helptext").get_text(strip=True) == (
            "Présélectionné d’après la situation de l’usager : Problème de mobilité."
        )
        assert soup.select_one("#id_barriers_0-helptext") is None
        assertNotContains(response, "Ne cochez rien")

        # Unticking a suggestion is kept: it is not suggested again.
        client.post(step_url, data={"barriers": ["MOBILITY"]})
        assert client.session[session_name]["suggested_barriers"] == ["FINANCIAL", "MOBILITY"]
        response = client.get(step_url)
        soup = parse_response_to_soup(response, selector="fieldset")
        assert {checkbox["value"] for checkbox in soup.select("input[checked]")} == {"MOBILITY"}
        assert soup.select_one("#id_barriers_3-helptext") is None

        # Back to the situation step: only a new suggestion is ticked on top of the answer.
        session = client.session
        session[session_name]["profile"]["rqth_employee"] = True
        session.save()
        response = client.get(step_url)
        soup = parse_response_to_soup(response, selector="fieldset")
        assert {checkbox["value"] for checkbox in soup.select("input[checked]")} == {"HEALTH", "MOBILITY"}
        assert soup.select_one("#id_barriers_0-helptext").get_text(strip=True) == (
            "Présélectionné d’après la situation de l’usager : Titulaire de la RQTH."
        )

        client.post(step_url, data={"barriers": ["HEALTH", "MOBILITY"]})
        client.post(end_url)
        statement = BarriersStatement.objects.get(job_seeker__email=self.EMAIL)
        assert statement.barriers == ["HEALTH", "MOBILITY"]
        assert statement.suggested_barriers == ["FINANCIAL", "HEALTH", "MOBILITY"]

    def test_no_suggestion(self, client):
        prescriber = PrescriberOrganizationFactory(with_membership=True).members.first()
        client.force_login(prescriber)
        session_name = self._init_session(client, reverse("job_seekers_views:list"))
        session = client.session
        session[session_name]["profile"]["resourceless"] = False
        session.save()
        step_url, _end_url = self._urls(session_name)

        response = client.get(step_url)
        soup = parse_response_to_soup(response, selector="fieldset")
        assert soup.select("input[checked]") == []
        assertNotContains(response, "Présélectionné")

    def test_invalid_barrier(self, client):
        prescriber = PrescriberOrganizationFactory(with_membership=True).members.first()
        client.force_login(prescriber)
        session_name = self._init_session(client, reverse("job_seekers_views:list"))
        step_url, _end_url = self._urls(session_name)

        response = client.post(step_url, data={"barriers": ["UNKNOWN"]})
        assert response.status_code == 200
        assert "barriers" not in client.session[session_name]

    def test_employer_is_the_author(self, client):
        company = CompanyFactory(with_membership=True)
        employer = company.members.first()
        client.force_login(employer)
        session_name = self._init_session(client, reverse("dashboard:index"))
        step_url, end_url = self._urls(session_name)

        client.post(step_url, data={"barriers": [ProSupportReportBarrier.FINANCIAL]})
        client.post(end_url)
        statement = BarriersStatement.objects.get(job_seeker__email=self.EMAIL)
        assert statement.barriers == ["FINANCIAL"]
        assert statement.author == employer
        assert statement.author_company == company
        assert statement.author_prescriber_organization is None


class TestCreateForOrientation:
    def _start(self, client, service):
        client.get(
            reverse(
                "job_seekers_views:get_or_create_start",
                query={
                    "tunnel": "orientation",
                    "from_url": reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid}),
                    "service_uid": service.uid,
                },
            )
        )
        return get_session_name(client.session, JobSeekerSessionKinds.GET_OR_CREATE)

    @pytest.mark.parametrize("complete", [False, True])
    def test_create(self, client, complete):
        prescriber_organization = PrescriberOrganizationFactory(with_membership=True)
        prescriber = prescriber_organization.members.get()
        service = ServiceFactory()
        client.force_login(prescriber)
        session_name = self._start(client, service)

        response = client.post(
            reverse("job_seekers_views:search_by_email_for_sender", kwargs={"session_uuid": session_name}),
            data={"email": "michel.durant@example.com", "preview": "1"},
        )
        step_1_url = reverse(
            "job_seekers_views:create_job_seeker_step_1_for_orientation", kwargs={"session_uuid": session_name}
        )
        assertRedirects(response, step_1_url)

        response = client.get(step_1_url)
        assertContains(response, "<h1>Orienter vers un service d'insertion</h1>", html=True)
        assertNotContains(response, "Étape 1")
        assertNotContains(response, "michel.durant@example.com")
        assertContains(response, 'id="id_first_name"')
        assertContains(response, 'id="id_last_name"')
        assertContains(response, 'name="birthdate"')
        assertNotContains(response, 'id="id_email"')
        assertNotContains(response, 'id="id_title"')
        assertNotContains(response, 'id="id_nir"')

        response = client.post(
            step_1_url,
            data={"first_name": "Michel", "last_name": "Durant", "birthdate": datetime.date(1978, 12, 20)},
        )
        step_2_url = reverse(
            "job_seekers_views:create_job_seeker_step_2_for_orientation", kwargs={"session_uuid": session_name}
        )
        assertRedirects(response, step_2_url)

        response = client.get(step_2_url)
        assertContains(response, "<h1>Orienter vers un service d'insertion</h1>", html=True)
        assertNotContains(response, "Étape 2")
        assertNotContains(response, "Compléter les informations de l’usager")
        assertNotContains(response, 'id="id_birthdate"')

        geispolsheim = create_city_geispolsheim()
        response = client.post(
            step_2_url,
            data={
                "title": Title.M,
                "birth_place": Commune.objects.by_insee_code_and_period(
                    geispolsheim.code_insee, datetime.date(1978, 12, 20)
                ).pk,
                "birth_country": Country.FRANCE_ID,
                "phone": "0612345678",
                "pole_emploi_id": "1234567A",
            }
            if complete
            else {"title": ""},
        )

        job_seeker = User.objects.get(email="michel.durant@example.com")
        assertRedirects(
            response,
            reverse(
                "insertion_views:start_orientation",
                kwargs={"service_uid": service.uid},
                query={"job_seeker_public_id": job_seeker.public_id},
            ),
            fetch_redirect_response=False,
        )
        assert session_name not in client.session
        assert (job_seeker.first_name, job_seeker.last_name) == ("Michel", "Durant")
        assert job_seeker.created_by == prescriber
        assert job_seeker.jobseeker_profile.birthdate == datetime.date(1978, 12, 20)
        assert job_seeker.jobseeker_profile.nir == ""
        assert job_seeker.jobseeker_profile.creation_source == "orientation"
        assert (
            job_seeker.title,
            job_seeker.phone,
            job_seeker.jobseeker_profile.birth_country_id,
            job_seeker.jobseeker_profile.pole_emploi_id,
        ) == ((Title.M, "0612345678", Country.FRANCE_ID, "1234567A") if complete else ("", "", None, ""))
        assert JobSeekerAssignment.objects.filter(
            job_seeker=job_seeker,
            professional=prescriber,
            prescriber_organization=prescriber_organization,
            last_action_kind=ActionKind.CREATE,
        ).exists()

    def test_existing_email(self, client):
        job_seeker = JobSeekerFactory()
        client.force_login(PrescriberFactory())
        session_name = self._start(client, ServiceFactory())

        response = client.post(
            reverse("job_seekers_views:search_by_email_for_sender", kwargs={"session_uuid": session_name}),
            data={"email": job_seeker.email, "preview": "1"},
        )

        assertContains(response, "Email existant")
        assertContains(response, "<h1>Orienter vers un service d'insertion</h1>", html=True)
        assertContains(
            response,
            f"""
            <p>
                Si votre usager n'est pas <b>{mask_unless(job_seeker.get_inverted_full_name(), False)}</b>,
                cliquez sur « Ce n'est pas mon usager » afin de saisir l’adresse email de l’usager
                que vous souhaitez orienter.
            </p>
            """,
            html=True,
        )
        assertNotContains(response, "information clé pour la structure")

    def test_existing_identity(self, client):
        job_seeker = JobSeekerFactory(jobseeker_profile__birthdate=datetime.date(1978, 12, 20))
        client.force_login(PrescriberFactory())
        session_name = self._start(client, ServiceFactory())
        client.post(
            reverse("job_seekers_views:search_by_email_for_sender", kwargs={"session_uuid": session_name}),
            data={"email": "other@example.com", "preview": "1"},
        )

        response = client.post(
            reverse(
                "job_seekers_views:create_job_seeker_step_1_for_orientation", kwargs={"session_uuid": session_name}
            ),
            data={
                "first_name": job_seeker.first_name,
                "last_name": job_seeker.last_name,
                "birthdate": datetime.date(1978, 12, 20),
            },
        )

        assertContains(response, "Compte usager déjà existant")
        assert not User.objects.filter(email="other@example.com").exists()


class TestUpdateAsOther:
    def test_labor_inspectors_are_not_allowed_update_job_seeker(self, client):
        institution_member = InstitutionMembershipFactory().user
        job_seeker = JobSeekerFactory()

        client.force_login(institution_member)

        params = {
            "job_seeker_public_id": job_seeker.public_id,
            "from_url": reverse("dashboard:index"),
        }
        start_url = reverse("job_seekers_views:update_job_seeker_start", query=params)
        response = client.get(start_url)
        assert response.status_code == 403

    def test_itou_staff_are_not_allowed_to_update_job_seeker(self, client):
        user = ItouStaffFactory()
        job_seeker = JobSeekerFactory()

        client.force_login(user)

        params = {
            "job_seeker_public_id": job_seeker.public_id,
            "from_url": reverse("dashboard:index"),
        }
        start_url = reverse("job_seekers_views:update_job_seeker_start", query=params)
        response = client.get(start_url)
        assert response.status_code == 403

    def test_anonymous_access(self, client):
        job_seeker = JobSeekerFactory()

        params = {
            "job_seeker_public_id": job_seeker.public_id,
            "from_url": reverse("dashboard:index"),
        }
        start_url = reverse("job_seekers_views:update_job_seeker_start", query=params)
        response = client.get(start_url)
        assertRedirects(response, reverse("account_login") + f"?next={urlencode(start_url)}")


class TestUpdateForJobSeeker:
    def test_start_update_job_seeker_forbidden(self, client):
        job_seeker = JobSeekerFactory(jobseeker_profile__birthdate=None, jobseeker_profile__nir="")
        company = CompanyFactory(with_membership=True)
        client.force_login(job_seeker)
        apply_session = fake_session_initialization(client, company, job_seeker, {})

        company_pk = company.pk

        from_url = reverse("apply:application_jobs", kwargs={"session_uuid": apply_session.name})
        params = {
            "job_seeker_public_id": job_seeker.public_id,
            "company": company_pk,
            "from_url": from_url,
        }
        start_url = reverse("job_seekers_views:update_job_seeker_start", query=params)

        response = client.get(start_url)
        assert response.status_code == 403


class TestUpdateForSender:
    @pytest.mark.parametrize(
        "job_seeker_value, from_url_value, expected_status_code",
        [
            # Valid parameters
            pytest.param("valid", "valid", 302, id="valid_values"),
            # Invalid parameters
            pytest.param("invalid_uuid", "valid", 404, id="invalid_job_seeker_not_a_uuid"),
            pytest.param("invalid", "valid", 404, id="invalid_job_seeker_not_found"),
            pytest.param(None, "valid", 404, id="missing_job_seeker"),
            pytest.param("valid", None, 404, id="missing_from_url"),
        ],
    )
    def test_start_update(self, job_seeker_value, from_url_value, expected_status_code, client):
        job_seeker = JobSeekerFactory()
        company = CompanyFactory(with_membership=True)
        user = company.members.get()
        client.force_login(user)
        apply_session = fake_session_initialization(client, company, None, {})

        match job_seeker_value:
            case "valid":
                job_seeker_public_id = job_seeker.public_id
            case "invalid_uuid":
                job_seeker_public_id = "invalid_uuid_value"
            case "invalid":
                job_seeker_public_id = uuid.uuid4()
            case _:
                job_seeker_public_id = None

        if from_url_value == "valid":
            from_url = reverse("apply:application_jobs", kwargs={"session_uuid": apply_session.name})
        else:
            from_url = None

        params = {
            "job_seeker_public_id": job_seeker_public_id,
            "from_url": from_url,
        }
        start_url = add_url_params(reverse("job_seekers_views:update_job_seeker_start"), params)

        response = client.get(start_url)
        assert response.status_code == expected_status_code

        if expected_status_code == 302:
            job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.UPDATE)
            step_1_url = reverse(
                "job_seekers_views:update_job_seeker_step_1",
                kwargs={"session_uuid": job_seeker_session_name},
            )

            assertRedirects(response, step_1_url)
            assert client.session[job_seeker_session_name].get("config").get("from_url") == from_url
            response = client.get(step_1_url)
            assertContains(
                response,
                f"""
                    <a href="{from_url}"
                    class="btn btn-link btn-ico ps-lg-0 w-100 w-lg-auto"
                    aria-label="Annuler la saisie de ce formulaire">
                      <i class="ri-close-line ri-lg" aria-hidden="true"></i>
                      <span>Annuler</span>
                    </a>
                """,
                html=True,
            )

    def test_update_with_wrong_session(self, client):
        job_seeker = JobSeekerFactory()
        company = CompanyFactory(with_membership=True)
        prescriber = PrescriberOrganizationFactory(authorized=True, with_membership=True).members.first()
        client.force_login(prescriber)

        # Create a session with a wrong tunnel key
        job_seeker_session = SessionNamespace.create(
            client.session,
            JobSeekerSessionKinds.GET_OR_CREATE,
            data={
                "config": {
                    "from_url": reverse("dashboard:index"),
                },
                "job_seeker_pk": job_seeker.pk,
                "apply": {"company_pk": company.pk},
            },
        )
        job_seeker_session.save()

        url = reverse("job_seekers_views:update_job_seeker_step_1", kwargs={"session_uuid": job_seeker_session.name})
        response = client.get(url)

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "born_in_france", [pytest.param(True, id="born_in_france"), pytest.param(False, id="born_outside_france")]
    )
    def test_update_step_1(self, born_in_france, client):
        company = CompanyFactory(with_membership=True)
        user = company.members.get()
        job_seeker = JobSeekerFactory(created_by=user, title=Title.M, jobseeker_profile__nir="133116411111133")
        client.force_login(user)

        # Init session
        apply_session = fake_session_initialization(client, company, job_seeker, {})
        params = {
            "job_seeker_public_id": job_seeker.public_id,
            "from_url": reverse("apply:application_jobs", kwargs={"session_uuid": apply_session.name}),
        }
        start_url = reverse("job_seekers_views:update_job_seeker_start", query=params)
        client.get(start_url)
        job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.UPDATE)

        url = reverse("job_seekers_views:update_job_seeker_step_1", kwargs={"session_uuid": job_seeker_session_name})
        response = client.get(url)
        birthdate = datetime.date(1933, 11, 1)
        response = client.post(
            url,
            {
                "title": Title.M,
                "first_name": "Manuel",
                "last_name": "Calavera",
                "birthdate": birthdate.isoformat(),
                **(
                    {
                        "birth_place": Commune.objects.by_insee_code_and_period("64483", birthdate).pk,
                        "birth_country": Country.FRANCE_ID,
                    }
                    if born_in_france
                    else {"birth_country": Country.objects.exclude(pk=Country.FRANCE_ID).first().pk}
                ),
            },
        )
        assertRedirects(
            response,
            reverse(
                "job_seekers_views:update_job_seeker_step_2",
                kwargs={"session_uuid": job_seeker_session_name},
            ),
        )

    def test_birth_country_not_france_and_birthplace(self, client):
        company = CompanyFactory(with_membership=True)
        user = company.members.get()
        job_seeker = JobSeekerFactory(created_by=user, title=Title.M, jobseeker_profile__nir="133116411111133")
        client.force_login(user)

        # Init session
        apply_session = fake_session_initialization(client, company, job_seeker, {})
        params = {
            "job_seeker_public_id": job_seeker.public_id,
            "from_url": reverse("apply:application_jobs", kwargs={"session_uuid": apply_session.name}),
        }
        start_url = reverse("job_seekers_views:update_job_seeker_start", query=params)
        client.get(start_url)
        job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.UPDATE)

        birthdate = datetime.date(1933, 11, 1)
        response = client.post(
            reverse(
                "job_seekers_views:update_job_seeker_step_1",
                kwargs={"session_uuid": job_seeker_session_name},
            ),
            {
                "title": Title.M,
                "first_name": "Manuel",
                "last_name": "Calavera",
                "birthdate": birthdate.isoformat(),
                "birth_place": Commune.objects.by_insee_code_and_period("64483", birthdate).pk,
                "birth_country": Country.objects.exclude(pk=Country.FRANCE_ID).order_by("?").first().pk,
            },
        )
        assertContains(
            response,
            """
            <div class="alert alert-danger" role="alert" tabindex="0" data-emplois-give-focus-if-exist>
                <p class="mb-2">
                    <strong>Votre formulaire contient une erreur</strong>
                </p>
                <ul class="mb-0">
                    <li>
                        La commune de naissance doit être spécifiée si et seulement si le pays de naissance
                        est la France.
                    </li>
                </ul>
            </div>""",
            html=True,
            count=1,
        )

    def test_birth_country_france_and_no_birthplace(self, client):
        company = CompanyFactory(with_membership=True)
        user = company.members.get()
        job_seeker = JobSeekerFactory(created_by=user, title=Title.M, jobseeker_profile__nir="133116411111133")
        client.force_login(user)

        # Init session
        apply_session = fake_session_initialization(client, company, job_seeker, {})
        params = {
            "job_seeker_public_id": job_seeker.public_id,
            "from_url": reverse("apply:application_jobs", kwargs={"session_uuid": apply_session.name}),
        }
        start_url = reverse("job_seekers_views:update_job_seeker_start", query=params)
        client.get(start_url)
        job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.UPDATE)

        response = client.post(
            reverse(
                "job_seekers_views:update_job_seeker_step_1",
                kwargs={"session_uuid": job_seeker_session_name},
            ),
            {
                "title": Title.M,
                "first_name": "Manuel",
                "last_name": "Calavera",
                "birthdate": "1933-11-01",
                # No birth_place
                "birth_country": Country.FRANCE_ID,
            },
        )
        assertContains(
            response,
            """
            <div class="alert alert-danger" role="alert" tabindex="0" data-emplois-give-focus-if-exist>
                <p class="mb-2">
                    <strong>Votre formulaire contient une erreur</strong>
                </p>
                <ul class="mb-0">
                    <li>
                        La commune de naissance doit être spécifiée si et seulement si le pays de naissance
                        est la France.
                    </li>
                </ul>
            </div>""",
            html=True,
            count=1,
        )

    def test_fields_readonly_with_identity_certified_by_api_particulier(self, client):
        company = CompanyFactory(with_membership=True)
        user = company.members.get()
        job_seeker = JobSeekerFactory(
            created_by=user,
            title=Title.M,
            born_in_france=True,
            jobseeker_profile__birthdate=datetime.date(1978, 12, 20),
            jobseeker_profile__nir="178122978200508",
        )
        IAESelectedAdministrativeCriteriaFactory(
            eligibility_diagnosis__job_seeker=job_seeker,
            criteria_not_certified=True,
            certifiable_by_api_particulier=True,
        )

        client.force_login(user)
        apply_session = fake_session_initialization(client, company, job_seeker, {})
        params = {
            "job_seeker_public_id": job_seeker.public_id,
            "from_url": reverse("apply:application_jobs", kwargs={"session_uuid": apply_session.name}),
        }
        response = client.get(reverse("job_seekers_views:update_job_seeker_start"), params)
        job_seeker_session_name = get_session_name(client.session, JobSeekerSessionKinds.UPDATE)
        new_birth_date = datetime.date(1978, 12, 1)
        url = reverse(
            "job_seekers_views:update_job_seeker_step_1",
            kwargs={"session_uuid": job_seeker_session_name},
        )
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
        response = client.post(
            url,
            {
                "title": Title.M,
                "first_name": "Bob",
                "last_name": "Saint Clair",
                "birthdate": new_birth_date.isoformat(),
                "birth_place": Commune.objects.by_insee_code_and_period("64483", new_birth_date).pk,
                "birth_country": Country.FRANCE_ID,
            },
        )
        assertRedirects(
            response,
            reverse(
                "job_seekers_views:update_job_seeker_step_2",
                kwargs={"session_uuid": job_seeker_session_name},
            ),
        )
        session_data = client.session[job_seeker_session_name]
        session_user = session_data["user"]
        for attr in ["title", "first_name", "last_name"]:
            assert session_user[attr] == getattr(job_seeker, attr)
        session_profile = session_data["profile"]
        assert session_profile["birthdate"] == job_seeker.jobseeker_profile.birthdate
        assert session_profile["birth_place"] == job_seeker.jobseeker_profile.birth_place_id
        assert session_profile["birth_country"] == job_seeker.jobseeker_profile.birth_country_id
