from urllib.parse import quote

import pytest
from django.contrib.gis.geos import Point
from django.template.defaultfilters import capfirst, urlencode as urlencode_filter
from django.templatetags.static import static
from django.test import override_settings
from django.urls import reverse, reverse_lazy
from django.utils.html import escape
from django.utils.http import urlencode
from itoutils.django.testing import assertSnapshotQueries
from pytest_django.asserts import assertContains, assertNotContains

from itou.cities.models import City
from itou.companies.enums import POLE_EMPLOI_SIRET, CompanyKind, ContractType, JobSource, JobSourceTag
from itou.companies.models import Company, JobDescription
from itou.job_applications.models import JobApplication
from itou.jobs.models import Appellation, Rome
from itou.prescribers.enums import PrescriberOrganizationCategory, PrescriberOrganizationKind
from itou.utils.templatetags.str_filters import pluralizefr
from tests.cities.factories import create_city_guerande, create_city_saint_andre, create_city_vannes
from tests.companies.factories import (
    CompanyFactory,
    CompanyMembershipFactory,
    JobDescriptionFactory,
)
from tests.job_applications.factories import JobApplicationFactory
from tests.jobs.factories import create_test_romes_and_appellations
from tests.prescribers.factories import PrescriberOrganizationFactory
from tests.users.factories import PrescriberFactory, random_user_kind_factory
from tests.utils.htmx.testing import assertSoupEqual, update_page_with_htmx
from tests.utils.testing import PAGINATION_PAGE_ONE_MARKUP, parse_response_to_soup


DISTRICTS = "Arrondissements de Paris"


def distance_radio(simulated_page, distance, checked: bool):
    """There's two distance radio: one in the horizintal search bar,
    one in the vertical "Tous les filtres", let's use the first.
    """

    for radio in simulated_page.find_all(
        "input",
        attrs={"type": "radio", "name": "distance", "value": f"{distance}"},
    ):
        if checked:
            radio["checked"] = ""
        else:
            del radio["checked"]


class TestSearchCompany:
    URL = reverse_lazy("search:employers_results")
    no_spontaneous_applications_str = "Cet employeur ne souhaite pas recevoir de candidatures pour le moment"
    applications_open_str = "Cette structure vous intéresse ?"

    def test_home_connected(self, client):
        client.force_login(random_user_kind_factory())

        with pytest.warns(RuntimeWarning, match="Access to 'search_home' while authenticated"):
            client.get(reverse("search:employers_home"))

    def test_not_existing(self, client):
        response = client.get(self.URL, {"city": "foo-44"})
        assertContains(response, "Aucun résultat avec les filtres actuels.")
        # The optional company filter isn't visible when no result is available
        assert "company" not in response.context["form"]

    @override_settings(MATOMO_BASE_URL="https://matomo.example.com")
    def test_district(self, client, snapshot):
        city_slug = "paris-75"
        paris_city = City.objects.create(
            name="Paris",
            slug=city_slug,
            department="75",
            post_codes=["75001"],
            coords=Point(5, 23),
            code_insee="75056",
        )

        City.objects.create(
            name="Paris 10eme", slug="paris-10eme-75", department="75", post_codes=["75010"], coords=Point(5, 23)
        )

        company_1 = CompanyFactory(department="75", coords=paris_city.coords, post_code="75001")
        CompanyFactory(department="75", coords=paris_city.coords, post_code="75002")

        # Filter on city
        with assertSnapshotQueries(snapshot):
            response = client.get(self.URL, {"city": city_slug})

        assertContains(response, "Emplois inclusifs à 25 km du centre de Paris (75)")
        # look for the matomo_custom_title
        assertContains(response, "Rechercher un emploi inclusif")
        assertContains(
            response,
            '<span>Employeurs</span><span class="badge badge-sm rounded-pill ms-2">2</span>',
            html=True,
        )
        assertContains(response, DISTRICTS)

        # Filter on district
        response = client.get(self.URL, {"city": city_slug, "districts_75": ["75001"]})
        assertContains(
            response,
            '<span>Employeur</span><span class="badge badge-sm rounded-pill ms-2">1</span>',
            html=True,
        )
        assertContains(response, company_1.display_name)

        # Do not get arrondissements when searching the arrondissement directly
        response = client.get(self.URL, {"city": "paris-10eme-75"})
        assertNotContains(response, DISTRICTS)

    @override_settings(PAGE_SIZE_SMALL=1)
    def test_pagination(self, client):
        vannes = create_city_vannes()
        CompanyFactory.create_batch(2, department="56", coords=vannes.coords, post_code="56760", kind=CompanyKind.AI)
        url = reverse("search:employers_results", query={"city": vannes.slug, "distance": 100})
        response = client.get(url)
        assertContains(response, PAGINATION_PAGE_ONE_MARKUP % (url + "&page=1"), html=True)

    def test_kind(self, client):
        city = create_city_saint_andre()
        CompanyFactory(department="44", coords=city.coords, post_code="44117", kind=CompanyKind.AI)

        response = client.get(self.URL, {"city": city.slug, "kinds": [CompanyKind.AI]})
        assertContains(
            response,
            '<span>Employeur</span><span class="badge badge-sm rounded-pill ms-2">1</span>',
            html=True,
            count=1,
        )

        response = client.get(self.URL, {"city": city.slug, "kinds": [CompanyKind.EI]})
        assertContains(response, "Aucun résultat")

    def test_kinds_ea_eatt_custom_error_on_employer_tab(self, client):
        city = create_city_saint_andre()
        custom_message = (
            'Les filtres EA et EATT sont disponibles uniquement dans l\'onglet "Poste(s) ouvert(s) au recrutement".'
        )
        default_message = "Sélectionnez un choix valide"

        for kind in [CompanyKind.EA, CompanyKind.EATT]:
            response = client.get(self.URL, {"city": city.slug, "kinds": [kind.value]})
            assertContains(response, escape(custom_message))
            assertNotContains(response, default_message)

        # An invalid kind that is not EA/EATT keeps Django's default message
        response = client.get(self.URL, {"city": city.slug, "kinds": ["BOGUS"]})
        assertContains(response, default_message)
        assertNotContains(response, escape(custom_message))

        # The job-descriptions tab still accepts EA and shows no error
        response = client.get(
            reverse("search:job_descriptions_results"),
            {"city": city.slug, "kinds": [CompanyKind.EA.value]},
        )
        assertNotContains(response, escape(custom_message))
        assertNotContains(response, default_message)

    def test_distance(self, client):
        # 3 companies in two departments to test distance and department filtering
        vannes = create_city_vannes()
        COMPANY_VANNES = "Entreprise Vannes"
        CompanyFactory(
            name=COMPANY_VANNES, department="56", coords=vannes.coords, post_code="56760", kind=CompanyKind.AI
        )

        guerande = create_city_guerande()
        COMPANY_GUERANDE = "Entreprise Guérande"
        CompanyFactory(
            name=COMPANY_GUERANDE, department="44", coords=guerande.coords, post_code="44350", kind=CompanyKind.AI
        )
        saint_andre = create_city_saint_andre()
        COMPANY_SAINT_ANDRE = "Entreprise Saint André des Eaux"
        CompanyFactory(
            name=COMPANY_SAINT_ANDRE,
            department="44",
            coords=saint_andre.coords,
            post_code="44117",
            kind=CompanyKind.AI,
        )

        # 100 km
        response = client.get(self.URL, {"city": guerande.slug, "distance": 100})
        assertContains(
            response,
            '<span>Employeurs</span><span class="badge badge-sm rounded-pill ms-2">3</span>',
            html=True,
            count=1,
        )
        assertContains(response, COMPANY_VANNES)
        assertContains(response, COMPANY_GUERANDE)
        assertContains(response, COMPANY_SAINT_ANDRE)

        # 15 km
        response = client.get(self.URL, {"city": guerande.slug, "distance": 15})
        assertContains(
            response,
            '<span>Employeurs</span><span class="badge badge-sm rounded-pill ms-2">2</span>',
            html=True,
            count=1,
        )
        assertContains(response, COMPANY_GUERANDE)
        assertContains(response, COMPANY_SAINT_ANDRE)

        # 100 km and 44
        response = client.get(self.URL, {"city": guerande.slug, "distance": 100, "departments": ["44"]})
        assertContains(
            response,
            '<span>Employeurs</span><span class="badge badge-sm rounded-pill ms-2">2</span>',
            html=True,
            count=1,
        )
        assertContains(response, COMPANY_GUERANDE)
        assertContains(response, COMPANY_SAINT_ANDRE)

        # 100 km and 56
        response = client.get(self.URL, {"city": vannes.slug, "distance": 100, "departments": ["56"]})
        assertContains(
            response,
            '<span>Employeur</span><span class="badge badge-sm rounded-pill ms-2">1</span>',
            html=True,
        )
        assertContains(response, COMPANY_VANNES)

    def test_departments_without_neighbors(self, client):
        kourou_coords = Point(5.1614382, -52.6482039)
        kourou = City.objects.create(
            name="Kourou",
            slug="kourou-973",
            department="973",
            coords=kourou_coords,
            post_codes=["97310"],
            code_insee="97304",
        )
        CompanyFactory(name="Rocket Science", department="973", coords=kourou_coords, post_code="97310")

        response = client.get(self.URL, {"city": kourou.slug, "distance": 100})
        # Department has no adjacent departments.
        assertContains(
            response,
            '<span>Employeur</span><span class="badge badge-sm rounded-pill ms-2">1</span>',
            html=True,
            count=1,
        )

    def test_order_by(self, client, snapshot):
        """
        Check company results sorting.
        Don't test sorting by active members to avoid creating too much data.
        """
        guerande = create_city_guerande()
        created_companies = []

        # Several job descriptions but no job application.
        company = CompanyFactory(with_jobs=True, department="44", coords=guerande.coords, post_code="44350")
        created_companies.append(company)

        # Many job descriptions and job applications.
        company = CompanyFactory(with_jobs=True, department="44", coords=guerande.coords, post_code="44350")
        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company)
        created_companies.append(company)

        # Many job descriptions and more job applications than the first one.
        company = CompanyFactory(with_jobs=True, department="44", coords=guerande.coords, post_code="44350")
        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company)
        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company)
        created_companies.append(company)

        # No job description, no job application.
        company = CompanyFactory(department="44", coords=guerande.coords, post_code="44350")
        created_companies.append(company)

        # Does not want to receive any job application.
        company = CompanyFactory(
            department="44", coords=guerande.coords, post_code="44350", block_job_applications=True
        )
        created_companies.append(company)

        with assertSnapshotQueries(snapshot):
            response = client.get(self.URL, {"city": guerande.slug})
        companies_results = response.context["results_page"]

        assert [company.pk for company in companies_results] == [company.pk for company in created_companies]

    def test_opcs_displays_card_differently(self, client):
        city = create_city_saint_andre()
        CompanyFactory(department="44", coords=city.coords, post_code="44117", kind=CompanyKind.OPCS)

        response = client.get(self.URL, {"city": city.slug})
        assertContains(
            response,
            '<span>Employeur</span><span class="badge badge-sm rounded-pill ms-2">1</span>',
            html=True,
            count=1,
        )
        assertContains(response, "Offres clauses sociales")

    def test_is_unpopular(self, client):
        create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))
        city = create_city_saint_andre()
        company = CompanyFactory(department="44", coords=city.coords, post_code="44117", with_membership=True)
        job = JobDescriptionFactory(company=company)
        JobApplicationFactory.create_batch(
            JobDescription.UNPOPULAR_THRESHOLD,
            sent_by_prescriber_alone=True,
            to_company=company,
            selected_jobs=[job],
            state="new",
        )
        response = client.get(self.URL, {"city": city.slug})
        unpopular_badge = """
            <span class="badge badge-sm rounded-pill bg-info text-white">
                <i class="ri-mail-send-line me-1" aria-hidden="true"></i>
                <span class="ms-1">Soyez parmi les premiers à postuler</span>
            </span>
            """
        assertContains(response, unpopular_badge, html=True)

        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company, selected_jobs=[job], state="new")
        response = client.get(self.URL, {"city": city.slug})
        assertNotContains(response, unpopular_badge, html=True)

    def test_has_no_active_members(self, client):
        create_test_romes_and_appellations(["N1101"], appellations_per_rome=1)
        no_hiring_str = (
            "Cet employeur n'est actuellement pas inscrit sur le site de La plateforme de l’inclusion, "
            "vous ne pouvez pas déposer de candidature en ligne"
        )
        city = create_city_saint_andre()
        company = CompanyFactory(department="44", coords=city.coords, post_code="44117")
        job_description = JobDescriptionFactory(company=company)
        job_description_str = job_description.get_absolute_url()
        response = client.get(self.URL, {"city": city.slug})
        assertNotContains(response, job_description_str)
        assertContains(response, no_hiring_str)

        CompanyMembershipFactory(company=company)
        response = client.get(self.URL, {"city": city.slug})
        assertContains(response, job_description_str)
        assertNotContains(response, no_hiring_str)

    def test_company(self, client, snapshot):
        create_test_romes_and_appellations(["N1101"], appellations_per_rome=1)
        # 3 companies in two departments to test distance and department filtering
        vannes = create_city_vannes()
        COMPANY_VANNES = "Entreprise Vannes"
        CompanyFactory(
            name=COMPANY_VANNES, department="56", coords=vannes.coords, post_code="56760", kind=CompanyKind.AI
        )

        guerande = create_city_guerande()
        COMPANY_GUERANDE = "Entreprise Guérande"
        guerande_company = CompanyFactory(
            name=COMPANY_GUERANDE,
            department="44",
            coords=guerande.coords,
            post_code="44350",
            kind=CompanyKind.AI,
            with_membership=True,
        )
        job_description = JobDescriptionFactory(company=guerande_company, location=guerande)
        saint_andre = create_city_saint_andre()
        COMPANY_SAINT_ANDRE = "Entreprise Saint André des Eaux"
        CompanyFactory(
            name=COMPANY_SAINT_ANDRE,
            department="44",
            coords=saint_andre.coords,
            post_code="44117",
            kind=CompanyKind.AI,
        )

        with assertSnapshotQueries(snapshot(name="SQL queries without company filter")):
            response = client.get(self.URL, {"city": guerande.slug, "distance": 100})
        assertContains(
            response,
            '<span>Employeurs</span><span class="badge badge-sm rounded-pill ms-2">3</span>',
            html=True,
            count=1,
        )
        with assertSnapshotQueries(snapshot(name="SQL queries with company filter")):
            response = client.get(self.URL, {"city": guerande.slug, "distance": 100, "company": guerande_company.pk})
        assertContains(
            response,
            '<span>Employeur</span><span class="badge badge-sm rounded-pill ms-2">1</span>',
            html=True,
            count=1,
        )

        # Has link to company card with back_url
        company_url = (
            f"{guerande_company.get_card_url()}?back_url={urlencode_filter(response.wsgi_request.get_full_path())}"
        )
        assertContains(response, company_url)

        # Has link to job description with back_url
        job_description_url = (
            f"{job_description.get_absolute_url()}?back_url={urlencode_filter(response.wsgi_request.get_full_path())}"
        )
        assertContains(response, self.applications_open_str)
        assertContains(response, job_description_url)

        # Check that invalid value doesn't crash
        response = client.get(self.URL, {"city": guerande.slug, "distance": 100, "company": "foobar"})
        assertContains(
            response,
            '<span>Employeurs</span><span class="badge badge-sm rounded-pill ms-2">3</span>',
            html=True,
            count=1,
        )

    def test_htmx_reloads_departments(self, client):
        vannes = create_city_vannes()
        company_vannes = CompanyFactory(
            name="Entreprise Vannes", department="56", coords=vannes.coords, post_code="56760", kind=CompanyKind.AI
        )
        guerande = create_city_guerande()
        company_guerande = CompanyFactory(
            name="Entreprise Guérande", department="44", coords=guerande.coords, post_code="44350"
        )

        # Using CompanySearchForm.DISTANCE_DEFAULT.
        response = client.get(self.URL, {"city": guerande.slug})
        guerande_opt = f'<option value="{company_guerande.pk}">{company_guerande.name}</option>'
        vannes_opt = f'<option value="{company_vannes.pk}">{company_vannes.name}</option>'
        assertContains(response, guerande_opt, html=True, count=1)
        assertNotContains(response, vannes_opt, html=True)
        simulated_page = parse_response_to_soup(response)

        distance_radio(simulated_page, 100, checked=True)
        distance_radio(simulated_page, 25, checked=False)
        response = client.get(
            self.URL,
            {"city": guerande.slug, "distance": 100},
            headers={"HX-Request": "true"},
        )
        update_page_with_htmx(simulated_page, f"form[hx-get='{self.URL}']", response)
        response = client.get(self.URL, {"city": guerande.slug, "distance": 100})
        fresh_page = parse_response_to_soup(response)
        assertSoupEqual(simulated_page, fresh_page)
        # Companies in the select2 were reloaded as well.
        assertContains(response, guerande_opt, html=True, count=1)
        assertContains(response, vannes_opt, html=True, count=1)

    def test_is_searchable(self, client):
        city = create_city_saint_andre()
        searchable_company = CompanyFactory(name="Lycos", department="44", coords=city.coords, post_code="44117")
        unsearchable_company = CompanyFactory(
            name="Altavista", department="44", coords=city.coords, post_code="44117", is_searchable=False
        )

        # A searchable company (default) should appear in the results
        response = client.get(self.URL, {"city": city.slug})
        assertContains(
            response,
            '<span>Employeur</span><span class="badge badge-sm rounded-pill ms-2">1</span>',
            html=True,
            count=1,
        )
        assertContains(response, f"<h3>{searchable_company.display_name}</h3>")
        assertNotContains(response, f"<h3>{unsearchable_company.display_name}</h3>")

    def test_is_not_open_to_spontaneous_applications(self, client):
        """A company has no open positions and is not open to spontaneous applications"""
        guerande = create_city_guerande()
        company = CompanyFactory(
            department="44",
            coords=guerande.coords,
            post_code="44350",
            spontaneous_applications_open_since=None,
            with_membership=True,
        )

        response = client.get(self.URL, {"city": guerande.slug})
        assertContains(response, f"<h3>{company.display_name}</h3>")
        assertContains(response, self.no_spontaneous_applications_str)
        assertNotContains(response, self.applications_open_str)
        apply_url = f"{reverse('apply:start', kwargs={'company_pk': company.pk})}"
        assertNotContains(response, apply_url)

    def test_is_not_open_to_spontaneous_applications_but_has_jobs(self, client):
        guerande = create_city_guerande()
        searchable_company = CompanyFactory(
            department="44",
            coords=guerande.coords,
            post_code="44350",
            spontaneous_applications_open_since=None,
            with_membership=True,
            with_jobs=True,
        )

        response = client.get(self.URL, {"city": guerande.slug})
        assertContains(response, f"<h3>{searchable_company.display_name}</h3>")
        assertNotContains(response, self.no_spontaneous_applications_str)
        assertContains(response, self.applications_open_str)

        # If the employer closes the jobs that are available, it should be as though none are available
        searchable_company.job_description_through.update(is_active=False)

        response = client.get(self.URL, {"city": guerande.slug})
        assertContains(response, f"<h3>{searchable_company.display_name}</h3>")
        assertContains(response, self.no_spontaneous_applications_str)
        assertNotContains(response, self.applications_open_str)
        apply_url = reverse("apply:start", kwargs={"company_pk": searchable_company.pk})
        assertNotContains(response, apply_url)

    def test_apply_button_is_not_shown_when_applications_are_blocked(self, client):
        guerande = create_city_guerande()

        company = CompanyFactory(
            department="44",
            coords=guerande.coords,
            post_code="44350",
            block_job_applications=True,
            with_membership=True,
            with_jobs=True,
        )
        response = client.get(self.URL, {"city": guerande.slug})

        apply_url = f"{reverse('apply:start', kwargs={'company_pk': company.pk})}"
        assertNotContains(response, apply_url)

    def test_results_links_from_job_seeker_list(self, client):
        """
        When applying from "Mes usagers"
        """
        job_application = JobApplicationFactory(
            sent_by_prescriber_alone=True,
            job_seeker__first_name="Alain",
            job_seeker__last_name="Zorro",
            job_seeker__public_id="11111111-2222-3333-4444-555566667777",
        )
        job_seeker_public_id = job_application.job_seeker.public_id
        prescriber = PrescriberFactory(membership__organization__authorized=True)

        create_test_romes_and_appellations(["N1101"], appellations_per_rome=1)
        guerande = create_city_guerande()
        COMPANY_GUERANDE = "Entreprise Guérande"
        guerande_company = CompanyFactory(
            name=COMPANY_GUERANDE,
            department="44",
            coords=guerande.coords,
            post_code="44350",
            kind=CompanyKind.AI,
            with_membership=True,
        )

        job_description = JobDescriptionFactory(company=guerande_company, location=guerande)
        client.force_login(prescriber)

        response = client.get(
            self.URL,
            {"city": guerande.slug, "distance": 100, "job_seeker_public_id": job_application.job_seeker.public_id},
        )
        assertContains(
            response, f"Vous postulez actuellement pour {job_application.job_seeker.get_inverted_full_name()}"
        )

        # Has link to company card with job_seeker public_id
        company_url_with_job_seeker_id = (
            f"{guerande_company.get_card_url()}?job_seeker_public_id={job_seeker_public_id}"
            f"&amp;back_url={quote(response.wsgi_request.get_full_path())}"
        )
        assertContains(
            response,
            company_url_with_job_seeker_id,
        )

        # Has link to job description with job_seeker public_id
        job_description_url_with_job_seeker_id = (
            f"{job_description.get_absolute_url()}?job_seeker_public_id={job_seeker_public_id}"
            f"&amp;back_url={quote(response.wsgi_request.get_full_path())}"
        )
        assertContains(response, job_description_url_with_job_seeker_id)

        # Has link to apply to company with job_seeker public_id
        apply_url_with_job_seeker_id = (
            f"{reverse('apply:start', kwargs={'company_pk': guerande_company.pk})}"
            f"?job_seeker_public_id={job_seeker_public_id}"
        )
        assertContains(response, apply_url_with_job_seeker_id)

        # Has button to reset filters with job_seeker public_id
        reset_button = (
            f'<a href="{reverse("search:employers_results")}?city={guerande.slug}'
            f'&job_seeker_public_id={job_seeker_public_id}" '
            'class="btn btn-ico btn-dropdown-filter" aria-label="Réinitialiser les filtres actifs">'
            '<i class="ri-eraser-line fw-medium" aria-hidden="true"></i>'
            "<span>Effacer tout</span></a>"
        )
        assertContains(response, reset_button, html=True)

    def test_handle_nul_bytes(self, client):
        response = client.get(self.URL, {"city": "something\x00whatever"})
        assertContains(response, "Aucun résultat avec les filtres actuels.")

    def test_find_matching_city_despite_distance(self, client):
        city = create_city_vannes()
        search = {"city": city.slug, "distance": 25}
        company = CompanyFactory(
            department="56",
            coords=city.coords,
            post_code="56760",
            kind=CompanyKind.AI,
            insee_city=None,
        )
        # Now move the city center a lot to simulate large commune like Maripasoula
        city.coords = Point(0, 0)
        city.save(update_fields={"coords"})
        company_marker = f"<h3>{company.display_name}</h3>"
        # If the company is not linked to the city it cannot be found
        response = client.get(self.URL, search)
        assertNotContains(response, company_marker)

        # When linked to the city it should be findable despite its coords being more than 25 km away
        # from the city center
        company.insee_city = city
        company.save(update_fields={"insee_city", "updated_at"})
        response = client.get(self.URL, search)
        assertContains(response, company_marker)


class TestSearchPrescriber:
    def test_home_connected(self, client):
        client.force_login(random_user_kind_factory())

        with pytest.warns(RuntimeWarning, match="Access to 'search_home' while authenticated"):
            client.get(reverse("search:prescribers_home"))

    def test_invalid(self, client):
        response = client.get(reverse("search:prescribers_results"), {"city": "foo-44"})
        assertContains(response, "Rechercher un accompagnement")
        assertContains(response, "Sélectionnez un choix valide. Ce choix ne fait pas partie de ceux disponibles.")

    def test_results(self, client):
        url = reverse("search:prescribers_results")

        vannes = create_city_vannes()
        guerande = create_city_guerande()
        organization_1 = PrescriberOrganizationFactory(
            authorized=True, kind=PrescriberOrganizationKind.ML, coords=guerande.coords
        )
        PrescriberOrganizationFactory(authorized=True, kind=PrescriberOrganizationKind.FT, coords=vannes.coords)

        response = client.get(url, {"city": guerande.slug, "distance": 100})
        assertContains(response, "2 résultats")
        assertContains(response, "Jeunesse")
        assertContains(response, "France Travail")

        # Has link to organization card with back_url
        organization_url = f"{organization_1.get_card_url()}?back_url={urlencode_filter(url)}"
        assertContains(response, organization_url)

        response = client.get(url, {"city": guerande.slug, "distance": 15})
        assertContains(response, "1 résultat")

        assertContains(
            response,
            "<title>Accompagnement à 15 km du centre de Guérande (44) - La plateforme de l’inclusion</title>",
            html=True,
            count=1,
        )

    def test_category_filter(self, client):
        guerande = create_city_guerande()
        mission_locale = PrescriberOrganizationFactory(
            authorized=True,
            kind=PrescriberOrganizationKind.ML,
            coords=guerande.coords,
            name="Mission Locale Test",
        )
        france_travail = PrescriberOrganizationFactory(
            authorized=True,
            kind=PrescriberOrganizationKind.FT,
            coords=guerande.coords,
            name="Agence FT Test",
        )
        PrescriberOrganizationFactory(
            authorized=True,
            kind=PrescriberOrganizationKind.AFPA,
            coords=guerande.coords,
            name="AFPA Test",
        )
        foyer = PrescriberOrganizationFactory(
            authorized=True,
            kind=PrescriberOrganizationKind.RS_FJT,
            coords=guerande.coords,
            name="FJT Test",
        )
        authorized_ccas = PrescriberOrganizationFactory(
            authorized=True,
            kind=PrescriberOrganizationKind.CCAS,
            coords=guerande.coords,
            name="CCAS Habilité",
        )
        unauthorized_ccas = PrescriberOrganizationFactory(
            kind=PrescriberOrganizationKind.CCAS,
            coords=guerande.coords,
            name="CCAS Non Habilité",
        )
        spip = PrescriberOrganizationFactory(
            authorized=True,
            kind=PrescriberOrganizationKind.SPIP,
            coords=guerande.coords,
            name="SPIP Test",
        )
        url = reverse("search:prescribers_results")
        params = {"city": guerande.slug, "distance": 5}

        response = client.get(url, params)
        assertContains(response, "6 résultats")
        assertContains(response, spip.name)
        assertContains(response, mission_locale.name)
        assertContains(response, france_travail.name)
        assertContains(response, "AFPA Test")
        assertContains(response, foyer.name)
        assertContains(response, authorized_ccas.name)
        assertNotContains(response, unauthorized_ccas.name)
        assertContains(response, "Prescripteur habilité emploi inclusif")

        response = client.get(url, {**params, "category": PrescriberOrganizationCategory.JEUNESSE})
        assertContains(response, "2 résultats")
        assertContains(response, mission_locale.name)
        assertContains(response, foyer.name)
        assertNotContains(response, france_travail.name)
        assertNotContains(response, "AFPA Test")
        assertNotContains(response, spip.name)

        response = client.get(url, {**params, "category": PrescriberOrganizationCategory.HEBERGEMENT})
        assertContains(response, "1 résultat")
        assertContains(response, foyer.name)
        assertNotContains(response, mission_locale.name)

        response = client.get(url, {**params, "category": PrescriberOrganizationCategory.FRANCE_TRAVAIL})
        assertContains(response, "1 résultat")
        assertContains(response, france_travail.name)
        assertNotContains(response, mission_locale.name)

        response = client.get(url, {**params, "category": PrescriberOrganizationCategory.SOCIAL})
        assertContains(response, "1 résultat")
        assertContains(response, authorized_ccas.name)
        assertNotContains(response, unauthorized_ccas.name)
        assertContains(response, "Prescripteur habilité emploi inclusif")

        response = client.get(url, {**params, "category": PrescriberOrganizationCategory.JUSTICE})
        assertContains(response, "1 résultat")
        assertContains(response, spip.name)
        assertNotContains(response, mission_locale.name)

    @override_settings(PAGE_SIZE_SMALL=1)
    def test_pagination(self, client):
        vannes = create_city_vannes()
        PrescriberOrganizationFactory.create_batch(
            2, department="56", coords=vannes.coords, post_code="56760", authorized=True
        )
        url = reverse("search:prescribers_results", query={"city": vannes.slug, "distance": 100})
        response = client.get(url)
        assertContains(response, PAGINATION_PAGE_ONE_MARKUP % (url + "&page=1"), html=True)

    def test_form_invalid(self, client):
        url = reverse("search:prescribers_results")
        response = client.get(url)
        assertContains(
            response,
            "<title>Rechercher un accompagnement - La plateforme de l’inclusion</title>",
            html=True,
            count=1,
        )

    def test_htmx_reload(self, client):
        url = reverse("search:prescribers_results")

        vannes = create_city_vannes()
        guerande = create_city_guerande()
        PrescriberOrganizationFactory(authorized=True, coords=guerande.coords)
        PrescriberOrganizationFactory(authorized=True, coords=vannes.coords)

        response = client.get(url, {"city": guerande.slug, "distance": 50})
        simulated_page = parse_response_to_soup(response)

        distance_radio(simulated_page, 100, checked=True)
        distance_radio(simulated_page, 50, checked=False)
        response = client.get(url, {"city": guerande.slug, "distance": 100}, headers={"HX-Request": "true"})
        update_page_with_htmx(simulated_page, f"form[hx-get='{url}']", response)
        response = client.get(url, {"city": guerande.slug, "distance": 100})
        fresh_page = parse_response_to_soup(response)
        assertSoupEqual(simulated_page, fresh_page)

    def test_is_searchable(self, client):
        city = create_city_vannes()
        url = reverse("search:prescribers_results", query={"city": city.slug})
        searchable_org = PrescriberOrganizationFactory(
            department="44", coords=city.coords, post_code="44117", authorized=True
        )
        unsearchable_org = PrescriberOrganizationFactory(
            department="44", coords=city.coords, post_code="44117", is_searchable=False, authorized=True
        )

        # A searchable authorized prescriber organization (default) should appear in the results
        response = client.get(url)
        assertContains(response, f"<h3>{searchable_org.display_name}</h3>")
        assertNotContains(response, f"<h3>{unsearchable_org.display_name}</h3>")

    def test_find_matching_city_despite_distance(self, client):
        city = create_city_vannes()
        url = reverse("search:prescribers_results", query={"city": city.slug, "distance": 25})
        searchable_org = PrescriberOrganizationFactory(
            department="44",
            coords=city.coords,
            post_code="44117",
            authorized=True,
            insee_city=None,
        )
        # Now move the city center a lot to simulate large commune like Maripasoula
        city.coords = Point(0, 0)
        city.save(update_fields={"coords"})
        organization_marker = f"<h3>{searchable_org.display_name}</h3>"
        # If the organization is not linked to the city it cannot be found
        response = client.get(url)
        assertNotContains(response, organization_marker)

        # When linked to the city it should be findable despite its coords being more than 25 km away
        # from the city center
        searchable_org.insee_city = city
        searchable_org.save(update_fields={"insee_city", "updated_at"})
        response = client.get(url)
        assertContains(response, organization_marker)


class TestJobDescriptionSearchView:
    URL = reverse_lazy("search:job_descriptions_results")
    URL_EMPLOYERS = reverse_lazy("search:employers_results")

    def test_not_existing(self, client):
        response = client.get(self.URL, {"city": "foo-44"})
        assertContains(response, "Aucun résultat avec les filtres actuels.")

    def test_results(self, client, snapshot):
        create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))
        city_slug = "paris-75"
        paris_city = City.objects.create(
            name="Paris", slug=city_slug, department="75", post_codes=["75001"], coords=Point(5, 23)
        )
        filters_param = {"city": city_slug, "distance": 25}

        company = CompanyFactory(department="75", coords=paris_city.coords, post_code="75001")
        job = JobDescriptionFactory(company=company)

        # Filter on city
        with assertSnapshotQueries(snapshot):
            response = client.get(self.URL, {"city": city_slug})

        assertContains(response, "Emplois inclusifs à 25 km du centre de Paris (75)")
        assertContains(
            response,
            f"""
            <a class="nav-link active"
                data-matomo-event="true" data-matomo-category="candidature" data-matomo-action="clic"
                data-matomo-option="clic-onglet-fichesdeposte"
                href="{self.URL}?{escape(urlencode(filters_param))}">
                <i class="ri-briefcase-4-line fw-normal me-1" aria-hidden="true"></i>
                <span>Poste <span class="d-none d-md-inline">ouvert au recrutement</span></span>
                <span class="badge badge-sm rounded-pill ms-2">1</span>
            </a>
            """,
            html=True,
            count=1,
        )
        assertContains(
            response,
            f"""
            <a class="nav-link"
                data-matomo-event="true" data-matomo-category="candidature"
                data-matomo-action="clic" data-matomo-option="clic-onglet-employeur"
                href="{self.URL_EMPLOYERS}?{escape(urlencode(filters_param))}">
                <i class="ri-hotel-line fw-normal me-1" aria-hidden="true"></i>
                <span>Employeur</span>
                <span class="badge badge-sm rounded-pill ms-2">1</span>
            </a>
            """,
            html=True,
        )

        assertContains(response, capfirst(job.display_name), html=True)

        job_url = f"{job.get_absolute_url()}?back_url={urlencode_filter(response.wsgi_request.get_full_path())}"
        assertContains(response, job_url)

        company_url = f"{company.get_card_url()}?back_url={urlencode_filter(response.wsgi_request.get_full_path())}"
        assertContains(response, company_url)

    def test_district(self, client, snapshot):
        create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))
        city_slug = "paris-75"
        paris_city = City.objects.create(
            name="Paris", slug=city_slug, department="75", post_codes=["75001"], coords=Point(5, 23)
        )
        filters_param = {"city": city_slug, "distance": 25}

        company = CompanyFactory(department="75", coords=paris_city.coords, post_code="75001")
        job = JobDescriptionFactory(company=company)

        # Filter on city
        with assertSnapshotQueries(snapshot):
            response = client.get(self.URL, {"city": city_slug})

        assertContains(response, "Emplois inclusifs à 25 km du centre de Paris (75)")
        assertContains(
            response,
            f"""
            <a class="nav-link active"
                data-matomo-event="true" data-matomo-category="candidature" data-matomo-action="clic"
                data-matomo-option="clic-onglet-fichesdeposte"
                href="{self.URL}?{escape(urlencode(filters_param))}">
                <i class="ri-briefcase-4-line fw-normal me-1" aria-hidden="true"></i>
                <span>Poste <span class="d-none d-md-inline">ouvert au recrutement</span></span>
                <span class="badge badge-sm rounded-pill ms-2">1</span>
            </a>
            """,
            html=True,
            count=1,
        )
        assertContains(
            response,
            f"""
            <a class="nav-link"
                data-matomo-event="true" data-matomo-category="candidature"
                data-matomo-action="clic" data-matomo-option="clic-onglet-employeur"
                href="{self.URL_EMPLOYERS}?{escape(urlencode(filters_param))}">
                <i class="ri-hotel-line fw-normal me-1" aria-hidden="true"></i>
                <span>Employeur</span>
                <span class="badge badge-sm rounded-pill ms-2">1</span>
            </a>
            """,
            html=True,
        )

        # We can't support the city districts for now.
        assertNotContains(response, DISTRICTS)

        assertContains(response, capfirst(job.display_name), html=True)

    def test_kind(self, client):
        create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))
        city = create_city_saint_andre()
        CompanyFactory(department="44", coords=city.coords, post_code="44117", kind=CompanyKind.AI)

        response = client.get(
            self.URL,
            {
                "city": city.slug,
                "distance": 25,
                "kinds": [CompanyKind.AI, CompanyKind.ETTI],
            },
        )
        assertContains(
            response,
            f"""
            <a class="nav-link"
                data-matomo-event="true" data-matomo-category="candidature"
                data-matomo-action="clic" data-matomo-option="clic-onglet-employeur"
                href="{self.URL_EMPLOYERS}?{escape(urlencode(response.wsgi_request.GET, doseq=True))}">
                <i class="ri-hotel-line fw-normal me-1" aria-hidden="true"></i>
                <span>Employeur</span>
                <span class="badge badge-sm rounded-pill ms-2">1</span>
            </a>
            """,
            html=True,
            count=1,
        )
        response = client.get(self.URL, {"city": city.slug, "kinds": [CompanyKind.EI]})
        assertContains(response, "Aucun résultat")

    def test_distance(self, client):
        create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))
        # 3 companies in two departments to test distance and department filtering
        vannes = create_city_vannes()
        COMPANY_VANNES = "Entreprise Vannes"
        CompanyFactory(
            name=COMPANY_VANNES,
            department="56",
            coords=vannes.coords,
            post_code="56760",
            kind=CompanyKind.AI,
            with_jobs=True,
        )

        guerande = create_city_guerande()
        COMPANY_GUERANDE = "Entreprise Guérande"
        CompanyFactory(
            name=COMPANY_GUERANDE,
            department="44",
            coords=guerande.coords,
            post_code="44350",
            kind=CompanyKind.AI,
            with_jobs=True,
        )
        saint_andre = create_city_saint_andre()
        COMPANY_SAINT_ANDRE = "Entreprise Saint André des Eaux"
        CompanyFactory(
            name=COMPANY_SAINT_ANDRE,
            department="44",
            coords=saint_andre.coords,
            post_code="44117",
            kind=CompanyKind.AI,
            with_jobs=True,
        )

        # 100 km
        response = client.get(self.URL, {"city": guerande.slug, "distance": 100})
        assertContains(
            response,
            '<span>Employeurs</span><span class="badge badge-sm rounded-pill ms-2">3</span>',
            html=True,
        )
        assertContains(response, COMPANY_VANNES)
        assertContains(response, COMPANY_GUERANDE)
        assertContains(response, COMPANY_SAINT_ANDRE)

        # 15 km
        response = client.get(self.URL, {"city": guerande.slug, "distance": 15})
        assertContains(
            response,
            '<span>Employeurs</span><span class="badge badge-sm rounded-pill ms-2">2</span>',
            html=True,
        )
        assertContains(response, COMPANY_GUERANDE)
        assertContains(response, COMPANY_SAINT_ANDRE)

        # 100 km and 44
        response = client.get(self.URL, {"city": guerande.slug, "distance": 100, "departments": ["44"]})
        assertContains(
            response,
            '<span>Employeurs</span><span class="badge badge-sm rounded-pill ms-2">2</span>',
            html=True,
        )
        assertContains(response, COMPANY_GUERANDE)
        assertContains(response, COMPANY_SAINT_ANDRE)
        assertContains(response, "56 - Morbihan")  # the other department is still visible in the filters

        # 100 km and 56
        response = client.get(self.URL, {"city": vannes.slug, "distance": 100, "departments": ["56"]})
        assertContains(
            response,
            '<span>Employeur</span><span class="badge badge-sm rounded-pill ms-2">1</span>',
            html=True,
        )
        assertContains(response, COMPANY_VANNES)

    def test_order_by(self, client):
        create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))
        guerande = create_city_guerande()

        company = CompanyFactory(department="44", coords=guerande.coords, post_code="44350")
        appellations = Appellation.objects.all()
        # get a different appellation for every job description, since they share the same
        job1 = JobDescriptionFactory(company=company, appellation=appellations[0])
        job2 = JobDescriptionFactory(company=company, appellation=appellations[1])
        job3 = JobDescriptionFactory(company=company, appellation=appellations[2])

        response = client.get(self.URL, {"city": guerande.slug})
        jobs_results = response.context["results_page"]

        assert list(jobs_results) == [job3, job2, job1]

        # check updated_at sorting also works
        job2.save()
        response = client.get(self.URL, {"city": guerande.slug})
        jobs_results = response.context["results_page"]
        assert list(jobs_results) == [job2, job3, job1]

        job1.save()
        response = client.get(self.URL, {"city": guerande.slug})
        jobs_results = response.context["results_page"]
        assert list(jobs_results) == [job1, job2, job3]

    def test_is_unpopular(self, client):
        create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))
        city = create_city_saint_andre()
        company = CompanyFactory(department="44", coords=city.coords, post_code="44117")
        job = JobDescriptionFactory(company=company)
        JobApplicationFactory.create_batch(
            JobDescription.UNPOPULAR_THRESHOLD,
            sent_by_prescriber_alone=True,
            to_company=company,
            selected_jobs=[job],
            state="new",
        )
        response = client.get(self.URL, {"city": city.slug})
        unpopular_badge = """
            <span class="badge badge-sm rounded-pill bg-info text-white">
                <i class="ri-mail-send-line me-1" aria-hidden="true"></i>
                <span class="ms-1">Soyez parmi les premiers à postuler</span>
            </span>
            """
        assertContains(response, unpopular_badge, html=True)

        JobApplicationFactory(sent_by_prescriber_alone=True, to_company=company, selected_jobs=[job], state="new")
        response = client.get(self.URL, {"city": city.slug})
        assertNotContains(response, unpopular_badge, html=True)

        # Make the job external (and thus, without any application)
        job.source_kind = JobSource.PE_API
        job.source_url = "https.//example.com/job/12345"
        job.save(update_fields=["source_kind", "source_url", "updated_at"])
        JobApplication.objects.filter(selected_jobs=job).delete()
        response = client.get(self.URL, {"city": city.slug})
        # It should not have the unpopular badge
        assertNotContains(response, unpopular_badge, html=True)

    def test_no_department(self, client):
        create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))
        st_andre = create_city_saint_andre()
        company_without_dpt = CompanyFactory(
            department="", coords=st_andre.coords, post_code="44117", kind=CompanyKind.AI
        )
        company = CompanyFactory(department="44", coords=st_andre.coords, post_code="44117", kind=CompanyKind.AI)
        JobDescriptionFactory(company=company_without_dpt, location=None)
        JobDescriptionFactory(company=company)
        response = client.get(self.URL, {"city": st_andre.slug})
        assert response.status_code == 200

    def test_contract_type(self, client):
        create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))
        city = create_city_saint_andre()
        company = CompanyFactory(department="44", coords=city.coords, post_code="44117")
        appellations = Appellation.objects.filter(code__in=["10357", "10386", "10479"])

        job1 = JobDescriptionFactory(
            company=company, appellation=appellations[0], contract_type=ContractType.APPRENTICESHIP
        )
        job2 = JobDescriptionFactory(
            company=company, appellation=appellations[1], contract_type=ContractType.BUSINESS_CREATION
        )

        # Start active to verify it appears in search results.
        other_company = CompanyFactory(department="45", coords=city.coords, post_code="44117", kind=CompanyKind.EI)
        job3 = JobDescriptionFactory(
            company=other_company,
            appellation=appellations[2],
            contract_type=ContractType.APPRENTICESHIP,
        )

        job1_name = capfirst(job1.display_name)
        job2_name = capfirst(job2.display_name)
        job3_name = capfirst(job3.display_name)

        response = client.get(self.URL, {"city": city.slug})
        assertContains(
            response,
            """
            <span>Postes <span class="d-none d-md-inline">ouverts au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">3</span>
            """,
            html=True,
            count=1,
        )
        assertContains(response, job1_name, html=True)
        assertContains(response, job2_name, html=True)
        assertContains(response, job3_name, html=True)

        other_company.convention = None
        other_company.save(update_fields=["convention", "updated_at"])

        # no filter: returns everything.
        response = client.get(
            self.URL,
            {"city": city.slug},
        )
        assertContains(
            response,
            """
            <span>Postes <span class="d-none d-md-inline">ouverts au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">2</span>
            """,
            html=True,
            count=1,
        )
        assertContains(response, job1_name, html=True)
        assertContains(response, job2_name, html=True)
        assertNotContains(response, job3_name, html=True)

        # pass both contract types, should have the same result.
        response = client.get(
            self.URL,
            {"city": city.slug, "contract_types": [ContractType.APPRENTICESHIP, ContractType.BUSINESS_CREATION]},
        )
        assertContains(
            response,
            """
            <span>Postes <span class="d-none d-md-inline">ouverts au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">2</span>
            """,
            html=True,
            count=1,
        )
        assertContains(response, job1_name, html=True)
        assertContains(response, job2_name, html=True)
        assertNotContains(response, job3_name, html=True)

        # filter it down.
        response = client.get(
            self.URL,
            {"city": city.slug, "contract_types": [ContractType.APPRENTICESHIP]},
        )
        assertContains(
            response,
            """
            <span>Poste <span class="d-none d-md-inline">ouvert au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">1</span>
            """,
            html=True,
            count=1,
        )
        assertContains(response, job1_name, html=True)
        assertNotContains(response, job2_name, html=True)
        assertNotContains(response, job3_name, html=True)

        response = client.get(
            self.URL,
            {"city": city.slug, "contract_types": [ContractType.OTHER]},
        )
        assertContains(response, "Aucun résultat")
        assertNotContains(response, job1_name, html=True)
        assertNotContains(response, job2_name, html=True)
        assertNotContains(response, job3_name, html=True)

    def test_domains(self, client):
        create_test_romes_and_appellations(("N1101", "M1805"))
        city = create_city_saint_andre()
        company = CompanyFactory(department="44", coords=city.coords, post_code="44117")
        romes = Rome.objects.all().order_by("code")
        job1 = JobDescriptionFactory(
            company=company,
            appellation=romes[0].appellations.first(),
            contract_type=ContractType.APPRENTICESHIP,
            custom_name="Eviteur de Flakyness",
        )
        job2 = JobDescriptionFactory(
            company=company,
            appellation=romes[1].appellations.first(),
            contract_type=ContractType.BUSINESS_CREATION,
            custom_name="Forceur de Nom de Métier",
        )

        # Start active to verify it appears in search results.
        other_company = CompanyFactory(department="45", coords=city.coords, post_code="44117", kind=CompanyKind.EI)
        job3 = JobDescriptionFactory(
            company=other_company, contract_type=ContractType.APPRENTICESHIP, custom_name="Métier Inutilisé"
        )

        displayed_job_name_1 = capfirst(job1.display_name)
        displayed_job_name_2 = capfirst(job2.display_name)
        displayed_job_name_3 = capfirst(job3.display_name)

        response = client.get(self.URL, {"city": city.slug})
        assertContains(
            response,
            """
            <span>Postes <span class="d-none d-md-inline">ouverts au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">3</span>
            """,
            html=True,
            count=1,
        )
        assertContains(response, displayed_job_name_1, html=True)
        assertContains(response, displayed_job_name_2, html=True)
        assertContains(response, displayed_job_name_3, html=True)

        other_company.convention = None
        other_company.save(update_fields=["convention", "updated_at"])

        # no filter: returns everything.
        response = client.get(
            self.URL,
            {"city": city.slug},
        )
        assertContains(
            response,
            """
            <span>Postes <span class="d-none d-md-inline">ouverts au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">2</span>
            """,
            html=True,
            count=1,
        )
        assertContains(response, displayed_job_name_1, html=True)
        assertContains(response, displayed_job_name_2, html=True)
        assertNotContains(response, displayed_job_name_3, html=True)

        # pass both domains
        response = client.get(self.URL, {"city": city.slug, "domains": ["N", "M"]})
        assertContains(
            response,
            """
            <span>Postes <span class="d-none d-md-inline">ouverts au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">2</span>
            """,
            html=True,
            count=1,
        )
        assertContains(response, displayed_job_name_1, html=True)
        assertContains(response, displayed_job_name_2, html=True)
        assertNotContains(response, displayed_job_name_3, html=True)

        # filter it down.
        response = client.get(self.URL, {"city": city.slug, "domains": ["M"]})
        assertContains(
            response,
            """
            <span>Poste <span class="d-none d-md-inline">ouvert au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">1</span>
            """,
            html=True,
            count=1,
        )
        assertContains(response, displayed_job_name_1, html=True)
        assertNotContains(response, displayed_job_name_2, html=True)
        assertNotContains(response, displayed_job_name_3, html=True)

        response = client.get(
            self.URL,
            {"city": city.slug, "domains": ["WAT"]},
        )
        assertContains(response, "Aucun résultat")
        assertNotContains(response, displayed_job_name_1, html=True)
        assertNotContains(response, displayed_job_name_2, html=True)
        assertNotContains(response, displayed_job_name_3, html=True)

    def test_pec_display(self, client):
        create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))
        city = create_city_saint_andre()
        company = CompanyFactory(department="44", coords=city.coords, post_code="44117")
        appellations = Appellation.objects.all()
        job1 = JobDescriptionFactory(
            company=company, appellation=appellations[0], contract_type=ContractType.APPRENTICESHIP
        )
        pe_company = Company.unfiltered_objects.get(siret=POLE_EMPLOI_SIRET)
        job_pec = JobDescriptionFactory(
            company=pe_company,
            location=city,
            source_kind=JobSource.PE_API,
            source_id="fuuuuuuuu",
            source_url="https://external.pec.link/fuuuu",
            appellation=appellations[2],
            contract_type=ContractType.FIXED_TERM,
            other_contract_type="Super catégorie de genre de job",
            market_context_description="",
        )

        displayed_job_name_1 = capfirst(job1.display_name)
        displayed_job_pec = capfirst(job_pec.display_name)

        # no filter: returns everything.
        response = client.get(
            self.URL,
            {"city": city.slug},
        )

        assertContains(
            response,
            """
            <span>Postes <span class="d-none d-md-inline">ouverts au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">2</span>
            """,
            html=True,
            count=1,
        )
        assert list(response.context["results_page"]) == [job1, job_pec]
        assertContains(response, displayed_job_name_1)
        assertContains(response, displayed_job_pec)

        assertContains(response, "Contrat PEC - Parcours Emploi Compétences")
        assertContains(response, static("img/logo-france-travail.svg"))
        assertContains(
            response,
            '<span>Offre proposée et gérée par <span class="visually-hidden">France Travail</span></span>',
            html=True,
        )
        assertContains(response, "https://external.pec.link/fuuuu")

        assertContains(response, "Entreprise anonyme")
        assertContains(response, "Super catégorie de genre de job")
        RESERVED_PEC = "Réservé au public éligible au contrat PEC"
        assertNotContains(response, RESERVED_PEC)

        job_pec.source_tags = [JobSourceTag.FT_PEC_OFFER]
        job_pec.save(update_fields=["source_tags", "updated_at"])
        response = client.get(
            self.URL,
            {"city": city.slug},
        )
        assertContains(response, RESERVED_PEC)

        # filter with "PEC offer" contract type: only returns the PEC offers
        # (whatever the actual contract_type of those)
        # no filter: returns everything.
        response = client.get(
            self.URL,
            {"city": city.slug, "contract_types": ["FT_PEC_OFFER"]},
        )
        assertContains(
            response,
            """
            <span>Poste <span class="d-none d-md-inline">ouvert au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">1</span>
            """,
            html=True,
            count=1,
        )
        assertNotContains(response, displayed_job_name_1)
        assertContains(response, displayed_job_pec)

        # filter with PEC offer, apprenticeship: returns both
        response = client.get(
            self.URL,
            {"city": city.slug, "contract_types": ["FT_PEC_OFFER", "APPRENTICESHIP"]},
        )
        assertContains(
            response,
            """
            <span>Postes <span class="d-none d-md-inline">ouverts au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">2</span>
            """,
            html=True,
            count=1,
        )
        assertContains(response, displayed_job_name_1)
        assertContains(response, displayed_job_pec)

        # filter with only apprenticeship: PEC offer not displayed (it's fixed term)
        response = client.get(
            self.URL,
            {"city": city.slug, "contract_types": ["APPRENTICESHIP"]},
        )
        assertContains(
            response,
            """
            <span>Poste <span class="d-none d-md-inline">ouvert au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">1</span>
            """,
            html=True,
            count=1,
        )
        assertContains(response, displayed_job_name_1)
        assertNotContains(response, displayed_job_pec)

        # filter with FIXED_TERM : PEC offer displayed because of its underlying contract type
        response = client.get(
            self.URL,
            {"city": city.slug, "contract_types": ["FIXED_TERM"]},
        )
        assertContains(
            response,
            """
            <span>Poste <span class="d-none d-md-inline">ouvert au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">1</span>
            """,
            html=True,
            count=1,
        )
        assertNotContains(response, displayed_job_name_1)
        assertContains(response, displayed_job_pec)

        # Show external company name
        job_pec.market_context_description = "MaPetiteEntreprise"
        job_pec.save(update_fields=["market_context_description", "updated_at"])
        response = client.get(
            self.URL,
            {"city": city.slug},
        )
        assertContains(
            response,
            """
            <span>Postes <span class="d-none d-md-inline">ouverts au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">2</span>
            """,
            html=True,
            count=1,
        )
        assertContains(response, displayed_job_pec)
        assertContains(response, "MaPetiteEntreprise")

    def test_htmx_reload(self, client):
        create_test_romes_and_appellations(("N1101",))
        guerande = create_city_guerande()
        company_guerande = CompanyFactory(
            name="Entreprise Guérande", department="44", coords=guerande.coords, post_code="44350"
        )
        JobDescriptionFactory(company=company_guerande)

        # Using CompanySearchForm.DISTANCE_DEFAULT.
        response = client.get(self.URL, {"city": guerande.slug})
        simulated_page = parse_response_to_soup(response)

        distance_radio(simulated_page, 100, checked=True)
        distance_radio(simulated_page, 25, checked=False)
        response = client.get(
            self.URL,
            {"city": guerande.slug, "distance": 100},
            headers={"HX-Request": "true"},
        )
        update_page_with_htmx(simulated_page, f"form[hx-get='{self.URL}']", response)
        response = client.get(self.URL, {"city": guerande.slug, "distance": 100})
        fresh_page = parse_response_to_soup(response)
        assertSoupEqual(simulated_page, fresh_page)

    def test_ft_ea_offer_display(self, client):
        create_test_romes_and_appellations(("N1101", "N1105", "N1103", "N4105"))
        city = create_city_saint_andre()
        company = CompanyFactory(department="44", coords=city.coords, post_code="44117", kind=CompanyKind.EI)
        appellations = Appellation.objects.all()
        job1 = JobDescriptionFactory(
            company=company, appellation=appellations[0], contract_type=ContractType.APPRENTICESHIP
        )
        pe_company = Company.unfiltered_objects.get(siret=POLE_EMPLOI_SIRET)
        job_ea = JobDescriptionFactory(
            company=pe_company,
            location=city,
            source_kind=JobSource.PE_API,
            source_id="ABCDEF",
            source_url="https://external.pec.link/",
            source_tags=[JobSourceTag.FT_EA_OFFER.value],
            appellation=appellations[2],
            contract_type=ContractType.FIXED_TERM,
            other_contract_type="Super catégorie de genre de job",
            market_context_description="",
        )

        displayed_job_name_1 = capfirst(job1.display_name)
        displayed_job_ea = capfirst(job_ea.display_name)

        # no filter: returns everything.
        response = client.get(
            self.URL,
            {"city": city.slug},
        )

        assertContains(
            response,
            """
            <span>Postes <span class="d-none d-md-inline">ouverts au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">2</span>
            """,
            html=True,
            count=1,
        )
        assert list(response.context["results_page"]) == [job1, job_ea]
        assertContains(response, displayed_job_name_1)
        assertContains(response, displayed_job_ea)

        assertContains(response, static("img/logo-france-travail.svg"), count=1)
        assertContains(
            response,
            '<span>Offre proposée et gérée par <span class="visually-hidden">France Travail</span></span>',
            html=True,
            count=1,
        )
        assertContains(response, "https://external.pec.link/")

        assertContains(response, "Entreprise anonyme")
        assertContains(response, "Super catégorie de genre de job")

        def assertFilterResults(extra_filter, expected_jobs):
            response = client.get(
                self.URL,
                {"city": city.slug, **extra_filter},
            )
            s = pluralizefr(len(expected_jobs))
            assertContains(
                response,
                f"""
                <span>Poste{s} <span class="d-none d-md-inline">ouvert{s} au recrutement</span></span>
                <span class="badge badge-sm rounded-pill ms-2">{len(expected_jobs)}</span>
                """,
                html=True,
                count=1,
            )
            for displayed_job in [displayed_job_name_1, displayed_job_ea]:
                if displayed_job in expected_jobs:
                    assertContains(response, displayed_job)
                else:
                    assertNotContains(response, displayed_job)
            RQTH_PRIORITY = """
            <span class="badge badge-sm rounded-pill bg-accent-01-lightest text-accent-01">
                Priorité aux bénéficiaires de la RQTH
            </span>
            """
            if displayed_job_ea in expected_jobs:
                assertContains(response, RQTH_PRIORITY, html=True)
            else:
                assertNotContains(response, RQTH_PRIORITY, html=True)

        # no filter: returns everything.
        assertFilterResults(
            extra_filter={},
            expected_jobs=[displayed_job_name_1, displayed_job_ea],
        )

        # filter with "EA" company kind: only returns the EA offers
        assertFilterResults(
            extra_filter={"kinds": [CompanyKind.EA.value]},
            expected_jobs=[displayed_job_ea],
        )

        # filter with EA & EI: returns both
        assertFilterResults(
            extra_filter={"kinds": [CompanyKind.EA.value, CompanyKind.EI.value]},
            expected_jobs=[displayed_job_name_1, displayed_job_ea],
        )

        # filter with only EI: EA offer not displayed
        assertFilterResults(
            extra_filter={"kinds": [CompanyKind.EI.value]},
            expected_jobs=[displayed_job_name_1],
        )

        # filter with FIXED_TERM : EA offer displayed because of its underlying contract type
        assertFilterResults(
            extra_filter={"contract_types": ["FIXED_TERM"]},
            expected_jobs=[displayed_job_ea],
        )

        # Switch EI company to EA: only the FT EA offer remains visible,
        # EA/EATT companies are hidden from the application as of 11/05/2026
        company.kind = CompanyKind.EA
        company.save(update_fields=["kind", "updated_at"])
        assertFilterResults(
            extra_filter={"kinds": [CompanyKind.EA.value]},
            expected_jobs=[displayed_job_ea],
        )

        # Show external company name
        job_ea.market_context_description = "MaPetiteEntreprise"
        job_ea.save(update_fields=["market_context_description", "updated_at"])
        response = client.get(self.URL, {"city": city.slug})
        assertContains(
            response,
            """
            <span>Poste <span class="d-none d-md-inline">ouvert au recrutement</span></span>
            <span class="badge badge-sm rounded-pill ms-2">1</span>
            """,
            html=True,
            count=1,
        )
        assertContains(response, displayed_job_ea)
        assertContains(response, "MaPetiteEntreprise")

    def test_results_links_from_job_seeker_list(self, client):
        """
        When applying from "Mes usagers"
        """
        job_application = JobApplicationFactory(
            sent_by_prescriber_alone=True,
            job_seeker__first_name="Alain",
            job_seeker__last_name="Zorro",
            job_seeker__public_id="11111111-2222-3333-4444-555566667777",
        )
        job_seeker_public_id = job_application.job_seeker.public_id
        prescriber = PrescriberFactory(membership__organization__authorized=True)

        create_test_romes_and_appellations(["N1101"], appellations_per_rome=1)
        guerande = create_city_guerande()
        COMPANY_GUERANDE = "Entreprise Guérande"
        guerande_company = CompanyFactory(
            name=COMPANY_GUERANDE,
            department="44",
            coords=guerande.coords,
            post_code="44350",
            kind=CompanyKind.AI,
            with_membership=True,
        )

        job_description = JobDescriptionFactory(company=guerande_company, location=guerande)
        client.force_login(prescriber)

        response = client.get(
            self.URL,
            {"city": guerande.slug, "distance": 100, "job_seeker_public_id": job_application.job_seeker.public_id},
        )
        assertContains(
            response, f"Vous postulez actuellement pour {job_application.job_seeker.get_inverted_full_name()}"
        )

        # Has link to company card with job_seeker public_id
        company_url_with_job_seeker_id = (
            f"{guerande_company.get_card_url()}?job_seeker_public_id={job_seeker_public_id}"
            f"&amp;back_url={quote(response.wsgi_request.get_full_path())}"
        )
        assertContains(
            response,
            company_url_with_job_seeker_id,
        )

        # Has link to job description with job_seeker public_id
        job_description_url_with_job_seeker_id = (
            f"{job_description.get_absolute_url()}?job_seeker_public_id={job_seeker_public_id}"
            f"&amp;back_url={quote(response.wsgi_request.get_full_path())}"
        )
        assertContains(response, job_description_url_with_job_seeker_id)

        # Has button to reset filters with job_seeker public_id
        reset_button = (
            f'<a href="{reverse("search:job_descriptions_results")}?city={guerande.slug}'
            f'&job_seeker_public_id={job_seeker_public_id}" '
            'class="btn btn-ico btn-dropdown-filter" aria-label="Réinitialiser les filtres actifs">'
            '<i class="ri-eraser-line fw-medium" aria-hidden="true"></i>'
            "<span>Effacer tout</span></a>"
        )
        assertContains(response, reset_button, html=True)

    @pytest.mark.parametrize("city_link", ["company", "job_description"])
    def test_find_matching_city_despite_distance(self, client, city_link):
        create_test_romes_and_appellations(["N1101"], appellations_per_rome=1)
        city = create_city_vannes()
        search = {"city": city.slug, "distance": 25}
        company = CompanyFactory(
            department="56",
            coords=city.coords,
            post_code="56760",
            kind=CompanyKind.AI,
            insee_city=None,
        )
        job_description = JobDescriptionFactory(company=company, location=None)
        # Now move the city center a lot to simulate large commune like Maripasoula
        city.coords = Point(0, 0)
        city.save(update_fields={"coords"})
        company_marker = f"<span>{company.kind} - {company.display_name}</span>"
        # If the company/job is not linked to the city it cannot be found
        response = client.get(self.URL, search)
        assertNotContains(response, company_marker)

        # When linked to the city it should be findable despite its coords being more than 25 km away
        # from the city center
        match city_link:
            case "company":
                company.insee_city = city
                company.save(update_fields={"insee_city", "updated_at"})
            case "job_description":
                job_description.location = city
                job_description.save(update_fields={"location", "updated_at"})
            case _:
                raise ValueError("Unexpected value")

        response = client.get(self.URL, search)
        assertContains(response, company_marker)


class TestSearchWithoutCity:
    @pytest.mark.parametrize(
        "url_name,empty_text",
        [
            ("search:employers_results", "Renseignez une ville pour lancer la recherche."),
            ("search:job_descriptions_results", "Renseignez une ville pour lancer la recherche."),
            ("search:prescribers_results", "Renseignez une ville pour lancer la recherche."),
        ],
    )
    def test_unsearched_page_does_not_claim_empty_results(self, client, url_name, empty_text):
        url = reverse(url_name)
        response = client.get(url)
        no_results_text = "Aucun résultat avec les filtres actuels"
        assertContains(response, empty_text)
        assertNotContains(response, no_results_text)
        response = client.get(url, {"city": "foo", "thematique": "bar"})
        assertContains(response, no_results_text)
