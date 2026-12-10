from urllib.parse import urlencode

import pytest
from data_inclusion.schema import v1 as data_inclusion_v1
from django.test import override_settings
from django.urls import reverse, reverse_lazy
from itoutils.django.decoupage_administratif.models import Department
from itoutils.django.testing import assertSnapshotQueries
from pytest_django.asserts import assertContains, assertNotContains, assertQuerySetEqual

from itou.insertion.enums import GenericReferenceItemKind
from itou.insertion.models import Service, ServiceSearch
from itou.www.search_views.forms import ServiceSearchForm
from tests.cities.factories import create_city_geispolsheim, create_city_vannes
from tests.insertion.factories import (
    IN_PERSON_RECEPTION_VALUE,
    REMOTE_RECEPTION_VALUE,
    GenericReferenceItemFactory,
    InPersonReceptionFactory,
    RemoteReceptionFactory,
    ServiceFactory,
)
from tests.users.factories import EmployerFactory, JobSeekerFactory, PrescriberFactory
from tests.utils.htmx.testing import assertSoupEqual, update_page_with_htmx
from tests.utils.testing import PAGINATION_PAGE_ONE_MARKUP, parse_response_to_soup, pretty_indented


KEYWORD = "véhicule"

FUNDING_LABELS_FILTER_LABEL = "Financé par"


FUNDING_LABEL_SAVOIE = "Conseil départemental de la Savoie"
FUNDING_LABEL_ESSONNE = "Conseil départemental de l'Essonne"
FUNDING_LABEL_VIENNE = "Conseil départemental de la Vienne"


class TestSearchServices:
    URL = reverse_lazy("search:services_results")
    FIRST_RESULT_LINK = "#services-search-results > .c-box--results:first-child a"

    def test_home_anonymous(self, client, settings, snapshot):
        settings.PLATEFORME_ACCUEIL_BASE_URL = "https://plateforme.accueil.fr"
        response = client.get(reverse("search:services_home"))
        assertContains(
            response,
            'data-plateforme-accueil="https://plateforme.accueil.fr?host=localhost%3A8000&amp;no_forms=1"',
        )
        soup = parse_response_to_soup(response)
        [tabButton, tabContent] = soup.find_all(class_="active")
        assert list(tabButton.stripped_strings) == ["Un service d’insertion", "Service d’insertion"]
        assert tabContent.prettify() == snapshot

    def test_home_connected(self, client):
        client.force_login(EmployerFactory())
        with pytest.warns(RuntimeWarning, match="Access to 'search_home' while authenticated"):
            client.get(reverse("search:services_home"))

    @pytest.mark.parametrize("loc", ["foo-44", "department:99", "planet:1"])
    def test_invalid_query_parameters(self, client, loc):
        response = client.get(self.URL, {"loc": loc, "categories": ["foobar"]})
        assertContains(response, "Rechercher un service d'insertion")
        assertContains(response, "Sélectionnez un choix valide. Ce choix ne fait pas partie de ceux disponibles.")

    def test_results_html(self, snapshot, client):
        vannes = create_city_vannes()
        mixed = ServiceFactory(
            uid="dora-presentiel",
            name="dora-presentiel",
            structure__name="Une structure",
            source__value="dora",
            coordinates=vannes.coords,
            post_code="56000",
            city="Vannes",
            eligibility_zones=[],
        )
        mixed.receptions.set([InPersonReceptionFactory(), RemoteReceptionFactory()])
        remote_only = ServiceFactory(
            uid="autre-distanciel",
            name="autre-distanciel",
            structure__name="Une structure",
            source__value="autre",
            coordinates=vannes.coords,
            post_code="56000",
            city="Vannes",
            eligibility_zones=["france"],
        )
        remote_only.receptions.set([RemoteReceptionFactory()])
        Service.include_inactive.update_search_index()

        response = client.get(
            self.URL, {"loc": vannes.slug, "keyword": KEYWORD, "reception": ServiceSearchForm.RECEPTION_ALL_VALUE}
        )
        assertContains(response, "2 résultats")
        expected_title = f"Services d'insertion « {KEYWORD} » autour de {vannes} - La plateforme de l’inclusion"
        assertContains(response, f"<title>{expected_title}</title>", html=True, count=1)
        assert pretty_indented(parse_response_to_soup(response, selector="#services-search-results")) == snapshot()

    def test_link_to_local_detail_page(self, client):
        vannes = create_city_vannes()
        service = ServiceFactory(coordinates=vannes.coords, city="Vannes")
        Service.include_inactive.update_search_index()

        response = client.get(self.URL, {"loc": vannes.slug, "keyword": KEYWORD})
        href = parse_response_to_soup(response, selector=self.FIRST_RESULT_LINK)["href"]
        assert href.startswith(reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid}))
        assert "back_url=" in href
        assert "job_seeker_public_id" not in href

    def test_link_carries_job_seeker_for_authorized_prescriber(self, client):
        vannes = create_city_vannes()
        ServiceFactory(coordinates=vannes.coords, city="Vannes")
        Service.include_inactive.update_search_index()
        job_seeker = JobSeekerFactory()
        client.force_login(PrescriberFactory(membership__organization__authorized=True))

        response = client.get(
            self.URL, {"loc": vannes.slug, "keyword": KEYWORD, "job_seeker_public_id": job_seeker.public_id}
        )
        href = parse_response_to_soup(response, selector=self.FIRST_RESULT_LINK)["href"]
        assert f"job_seeker_public_id={job_seeker.public_id}" in href
        assertContains(response, "Vous orientez actuellement")
        assertContains(response, "vers un service")

    def test_no_results(self, client):
        vannes = create_city_vannes()
        response = client.get(self.URL, {"loc": vannes.slug, "keyword": KEYWORD})
        assertContains(response, "Aucun résultat avec les filtres actuels.")

    @override_settings(PAGE_SIZE_SMALL=1)
    def test_pagination(self, client):
        vannes = create_city_vannes()
        ServiceFactory.create_batch(2, coordinates=vannes.coords, city="Vannes")
        Service.include_inactive.update_search_index()

        url = reverse("search:services_results", query={"loc": vannes.slug, "keyword": KEYWORD})
        assertContains(client.get(url), PAGINATION_PAGE_ONE_MARKUP % (url + "&page=1"), html=True)

    def test_htmx_reload_for_filters(self, client, htmx_client):
        vannes = create_city_vannes()
        ServiceFactory(coordinates=vannes.coords, city="Vannes")
        remote = ServiceFactory(coordinates=vannes.coords, city="Vannes", eligibility_zones=["france"])
        remote.receptions.set([RemoteReceptionFactory()])
        Service.include_inactive.update_search_index()

        simulated_page = parse_response_to_soup(
            client.get(self.URL, {"loc": vannes.slug, "keyword": KEYWORD, "reception": IN_PERSON_RECEPTION_VALUE})
        )
        [checkbox] = simulated_page.find_all(
            "input", attrs={"type": "checkbox", "name": "categories", "value": data_inclusion_v1.Categorie.MOBILITE}
        )
        checkbox["checked"] = ""
        [radio_input] = simulated_page.find_all(
            "input", attrs={"type": "radio", "name": "reception", "value": REMOTE_RECEPTION_VALUE}
        )
        radio_input["checked"] = ""
        [radio_input] = simulated_page.find_all(
            "input", attrs={"type": "radio", "name": "reception", "value": IN_PERSON_RECEPTION_VALUE}
        )
        del radio_input.attrs["checked"]
        update_page_with_htmx(
            simulated_page,
            f"form[hx-get='{self.URL}']",
            htmx_client.get(
                self.URL,
                {
                    "loc": vannes.slug,
                    "keyword": KEYWORD,
                    "categories": [data_inclusion_v1.Categorie.MOBILITE],
                    "reception": REMOTE_RECEPTION_VALUE,
                },
            ),
        )

        fresh_page = parse_response_to_soup(
            client.get(
                self.URL,
                {
                    "loc": vannes.slug,
                    "keyword": KEYWORD,
                    "categories": [data_inclusion_v1.Categorie.MOBILITE],
                    "reception": REMOTE_RECEPTION_VALUE,
                },
            )
        )
        assertSoupEqual(simulated_page, fresh_page)

    def test_no_error_when_special_chars_in_uid(self, client):
        vannes = create_city_vannes()
        service = ServiceFactory(
            coordinates=vannes.coords, city="Vannes", uid="fredo--97416_13643-activités / ateliers"
        )  # real case
        Service.include_inactive.update_search_index()

        response = client.get(self.URL, {"loc": vannes.slug, "keyword": KEYWORD})
        assertContains(response, reverse("insertion_views:service_detail", kwargs={"service_uid": service.uid}))

    def test_categories_filter(self, client):
        vannes = create_city_vannes()
        thematic_metier = GenericReferenceItemFactory(
            kind=GenericReferenceItemKind.THEMATIC,
            value="choisir-un-metier--confirmer-son-choix-de-metier",
            label="Confirmer son choix de métier",
        )
        service_mobilite = ServiceFactory(coordinates=vannes.coords, city="Vannes")
        service_metier = ServiceFactory(
            coordinates=vannes.coords,
            city="Vannes",
            name="Explorer les métiers autour du " + KEYWORD,
            thematics=[thematic_metier],
        )
        Service.include_inactive.update_search_index()

        response = client.get(
            self.URL, {"loc": vannes.slug, "keyword": KEYWORD, "categories": [data_inclusion_v1.Categorie.MOBILITE]}
        )
        assertQuerySetEqual(response.context["results"], [service_mobilite])

        response = client.get(
            self.URL,
            {
                "loc": vannes.slug,
                "keyword": KEYWORD,
                "categories": [data_inclusion_v1.Categorie.MOBILITE, data_inclusion_v1.Categorie.CHOISIR_UN_METIER],
            },
        )
        assertQuerySetEqual(response.context["results"], [service_mobilite, service_metier])

        # No category means all categories
        response = client.get(self.URL, {"loc": vannes.slug, "keyword": KEYWORD})
        assertQuerySetEqual(response.context["results"], [service_mobilite, service_metier], ordered=False)

    def test_funding_labels_filter(self, client, snapshot):
        FUNDING_LABEL_FILTER = "#services-funding-labels-filter"
        vannes = create_city_vannes()

        unfunded = ServiceFactory(coordinates=vannes.coords, city="Vannes", extra={"funding_labels": None})
        Service.include_inactive.update_search_index()
        params = {"loc": vannes.slug, "keyword": KEYWORD}
        response = client.get(self.URL, params)
        assertContains(response, "1 résultat")
        assertNotContains(response, FUNDING_LABELS_FILTER_LABEL)

        savoie_service = ServiceFactory(
            coordinates=vannes.coords, city="Vannes", extra={"funding_labels": [FUNDING_LABEL_SAVOIE]}
        )
        savoie_essonne_service = ServiceFactory(
            coordinates=vannes.coords,
            city="Vannes",
            extra={"funding_labels": [FUNDING_LABEL_SAVOIE, FUNDING_LABEL_ESSONNE]},
        )
        # Must not be part of the results (remote only).
        remote = ServiceFactory(
            coordinates=vannes.coords,
            city="Vannes",
            eligibility_zones=["france"],
            extra={"funding_labels": [FUNDING_LABEL_VIENNE]},
        )
        remote.receptions.set([RemoteReceptionFactory()])
        Service.include_inactive.update_search_index()

        def available_choices(response):
            soup = parse_response_to_soup(response, selector=FUNDING_LABEL_FILTER)
            return {
                checkbox["value"]: "checked" in checkbox.attrs
                for checkbox in soup.find_all("input", attrs={"type": "checkbox", "name": "funding_labels"})
            }

        response = client.get(self.URL, params)
        assertContains(response, "3 résultats")
        assertContains(response, FUNDING_LABELS_FILTER_LABEL)
        assert available_choices(response) == {FUNDING_LABEL_ESSONNE: False, FUNDING_LABEL_SAVOIE: False}

        with assertSnapshotQueries(snapshot(name="SQL queries")):
            response = client.get(self.URL, params | {"funding_labels": [FUNDING_LABEL_ESSONNE]})
        assertContains(response, "1 résultat")
        assertContains(response, savoie_essonne_service.name)
        assertNotContains(response, unfunded.name)
        # Other labels remain available.
        assert available_choices(response) == {FUNDING_LABEL_ESSONNE: True, FUNDING_LABEL_SAVOIE: False}

        response = client.get(self.URL, params | {"funding_labels": [FUNDING_LABEL_ESSONNE, FUNDING_LABEL_SAVOIE]})
        assertContains(response, "2 résultats")
        assertContains(response, savoie_service.name)
        assertContains(response, savoie_essonne_service.name)

        response = client.get(
            self.URL,
            params | {"reception": ServiceSearchForm.RECEPTION_ALL_VALUE, "funding_labels": [FUNDING_LABEL_VIENNE]},
        )
        assertContains(response, "1 résultat")
        assertContains(response, remote.name)
        assert available_choices(response) == {
            FUNDING_LABEL_ESSONNE: False,
            FUNDING_LABEL_SAVOIE: False,
            FUNDING_LABEL_VIENNE: True,
        }

        response = client.get(self.URL, params | {"funding_labels": ["unknown"]})
        assertContains(response, "3 résultats")
        assert available_choices(response) == {FUNDING_LABEL_ESSONNE: False, FUNDING_LABEL_SAVOIE: False}

    def test_htmx_reload_funding_labels_filter(self, client, htmx_client):
        vannes = create_city_vannes()
        ServiceFactory(coordinates=vannes.coords, city="Vannes")
        remote = ServiceFactory(
            coordinates=vannes.coords,
            city="Vannes",
            eligibility_zones=["france"],
            extra={"funding_labels": [FUNDING_LABEL_VIENNE]},
        )
        remote.receptions.set([RemoteReceptionFactory()])
        Service.include_inactive.update_search_index()

        params = {"loc": vannes.slug, "keyword": KEYWORD}
        simulated_page = parse_response_to_soup(
            client.get(self.URL, params | {"reception": IN_PERSON_RECEPTION_VALUE})
        )
        assert simulated_page.find("input", attrs={"name": "funding_labels"}) is None
        [radio_input] = simulated_page.find_all(
            "input", attrs={"type": "radio", "name": "reception", "value": REMOTE_RECEPTION_VALUE}
        )
        radio_input["checked"] = ""
        [radio_input] = simulated_page.find_all(
            "input", attrs={"type": "radio", "name": "reception", "value": IN_PERSON_RECEPTION_VALUE}
        )
        del radio_input.attrs["checked"]
        update_page_with_htmx(
            simulated_page,
            f"form[hx-get='{self.URL}']",
            htmx_client.get(self.URL, params | {"reception": REMOTE_RECEPTION_VALUE}),
        )

        fresh_page = parse_response_to_soup(client.get(self.URL, params | {"reception": REMOTE_RECEPTION_VALUE}))
        assert fresh_page.find("input", attrs={"name": "funding_labels"}) is not None
        assertSoupEqual(simulated_page, fresh_page)

    def test_selected_funding_labels_absent_from_results_are_ignored(self, client):
        vannes = create_city_vannes()
        unfunded = ServiceFactory(coordinates=vannes.coords, city="Vannes")
        remote = ServiceFactory(
            coordinates=vannes.coords,
            city="Vannes",
            eligibility_zones=["france"],
            extra={"funding_labels": [FUNDING_LABEL_VIENNE]},
        )
        remote.receptions.set([RemoteReceptionFactory()])
        Service.include_inactive.update_search_index()
        params = {"loc": vannes.slug, "keyword": KEYWORD, "reception": IN_PERSON_RECEPTION_VALUE}

        # The remote service is not part of (in person) results so the funding
        # label selected beforehand must not hide all the results.
        response = client.get(self.URL, params | {"funding_labels": [FUNDING_LABEL_VIENNE]})
        assertContains(response, "1 résultat")
        assertContains(response, unfunded.name)
        assertNotContains(response, FUNDING_LABELS_FILTER_LABEL)

        # Selected labels still appearing in the results remain applied.
        savoie_service = ServiceFactory(
            coordinates=vannes.coords, city="Vannes", extra={"funding_labels": [FUNDING_LABEL_SAVOIE]}
        )
        Service.include_inactive.update_search_index()
        response = client.get(self.URL, params | {"funding_labels": [FUNDING_LABEL_SAVOIE, FUNDING_LABEL_VIENNE]})
        assertContains(response, "1 résultat")
        assertContains(response, FUNDING_LABELS_FILTER_LABEL)
        assertContains(response, savoie_service.name)
        assertNotContains(response, unfunded.name)
        soup = parse_response_to_soup(response, selector="#services-funding-labels-filter")
        [checkbox] = soup.find_all("input", attrs={"type": "checkbox", "name": "funding_labels"})
        assert checkbox["value"] == FUNDING_LABEL_SAVOIE
        assert "checked" in checkbox.attrs

    def test_htmx_funding_labels_filter_not_swapped_when_only_funding_labels_change(self, client, htmx_client):
        FUNDING_LABEL_FILTER = "#services-funding-labels-filter"
        vannes = create_city_vannes()
        ServiceFactory(coordinates=vannes.coords, city="Vannes", extra={"funding_labels": [FUNDING_LABEL_VIENNE]})
        Service.include_inactive.update_search_index()
        params = {"loc": vannes.slug, "keyword": KEYWORD, "reception": IN_PERSON_RECEPTION_VALUE}

        def get(current_params, params):
            current_url = f"http://testserver{self.URL}?{urlencode(current_params, doseq=True)}"
            return htmx_client.get(self.URL, params, headers={"HX-Current-URL": current_url})

        # Otherwise, the dropdown would be closed everytime the user (un)selects something.
        response = get(params, params | {"funding_labels": [FUNDING_LABEL_VIENNE]})
        assertContains(response, "1 résultat")
        assertNotContains(response, FUNDING_LABEL_FILTER[1:])
        response = get(params | {"funding_labels": [FUNDING_LABEL_VIENNE]}, params | {"page": "1"})
        assertNotContains(response, FUNDING_LABEL_FILTER[1:])

        response = get(params, params | {"reception": REMOTE_RECEPTION_VALUE})
        assertContains(response, FUNDING_LABEL_FILTER[1:])
        response = get({"loc": vannes.slug}, params)
        assertContains(response, FUNDING_LABEL_FILTER[1:])
        response = htmx_client.get(self.URL, params)  # No HX-Current-URL header.
        assertContains(response, FUNDING_LABEL_FILTER[1:])

    def test_search_city_only(self, client):
        vannes = create_city_vannes()
        in_person = ServiceFactory(coordinates=vannes.coords, city="Vannes")
        remote = ServiceFactory(coordinates=vannes.coords, city="Vannes")
        remote.receptions.set([RemoteReceptionFactory()])
        ServiceFactory()
        Service.include_inactive.update_search_index()

        params = {"loc": vannes.slug}
        response = client.get(self.URL, params)
        assertQuerySetEqual(response.context["results"], [in_person])

        # Other filters work
        params = {"loc": vannes.slug, "reception": "tous"}
        response = client.get(self.URL, params)
        assertQuerySetEqual(response.context["results"], [in_person, remote])

    def test_search_area(self, client):
        Department.objects.create(code="56", name="Morbihan", region="53")
        vannes = create_city_vannes()
        far_in_area = ServiceFactory(
            coordinates=create_city_geispolsheim().coords,
            post_code="56000",
            city="Vannes",
            insee_city=vannes,
            name=KEYWORD,
        )
        ServiceFactory(coordinates=vannes.coords, city="Vannes", name=KEYWORD)
        Service.include_inactive.update_search_index()

        response = client.get(self.URL, {"loc": "department:56", "keyword": KEYWORD})
        assertQuerySetEqual(response.context["results"], [far_in_area])
        assertContains(response, f"«\N{NO-BREAK SPACE}{KEYWORD}\N{NO-BREAK SPACE}» autour de Morbihan (56)")
        assertContains(response, '<option value="department:56" selected>Morbihan (département)</option>', html=True)
        assertContains(response, '<address class="m-0">56000 Vannes</address>', html=True)
        assertNotContains(response, "de votre lieu de recherche")

    def test_search_keyword_only(self, client):
        vannes = create_city_vannes()
        thematic_metier = GenericReferenceItemFactory(
            kind=GenericReferenceItemKind.THEMATIC,
            value="choisir-un-metier--confirmer-son-choix-de-metier",
            label="Confirmer son choix de métier",
        )

        in_person = ServiceFactory(coordinates=vannes.coords, city="Vannes", name=KEYWORD)
        remote = ServiceFactory(coordinates=vannes.coords, city="Vannes", structure__name=KEYWORD)
        remote.receptions.set([RemoteReceptionFactory()])
        no_coords = ServiceFactory(city="", coordinates=None)  # thematic value contains KEYWORD
        ServiceFactory(thematics=[thematic_metier])
        Service.include_inactive.update_search_index()

        params = {"keyword": KEYWORD}
        response = client.get(self.URL, params)
        assertQuerySetEqual(response.context["results"], [in_person, no_coords])

        # Other filters work
        params = {"keyword": KEYWORD, "reception": "tous"}
        response = client.get(self.URL, params)
        assertQuerySetEqual(response.context["results"], [in_person, remote, no_coords])


class TestServiceSearchTracking:
    URL = reverse_lazy("search:services_results")

    @override_settings(PAGE_SIZE_SMALL=1)
    @pytest.mark.parametrize(
        "loc,loc_kind,loc_code",
        [
            pytest.param("department:56", "department", "56", id="department"),
            pytest.param("vannes-56", "city", "56260", id="city"),
        ],
    )
    def test_records_search(self, client, mocker, loc, loc_kind, loc_code):
        Department.objects.create(code="56", name="Morbihan", region="53")
        vannes = create_city_vannes()
        ServiceFactory.create_batch(
            2,
            coordinates=vannes.coords,
            city="Vannes",
            insee_city=vannes,
            name=KEYWORD,
            extra={"funding_labels": [FUNDING_LABEL_SAVOIE]},
        )
        Service.include_inactive.update_search_index()

        response = client.get(
            self.URL,
            {
                "loc": loc,
                "keyword": KEYWORD,
                "categories": ["mobilite"],
                "reception": "tous",
                "funding_labels": [FUNDING_LABEL_SAVOIE, FUNDING_LABEL_VIENNE],
                "page": 2,
            },
        )

        assert ServiceSearch.objects.values().get() == {
            "id": mocker.ANY,
            "visit_id": mocker.ANY,
            "user_id": None,
            "prescriber_organization_id": None,
            "company_id": None,
            "job_seeker_id": None,
            "loc_kind": loc_kind,
            "loc_code": loc_code,
            "keyword": KEYWORD,
            "categories": ["mobilite"],
            "reception": "tous",
            "services": [],
            "funding_labels": [FUNDING_LABEL_SAVOIE],
            "page": 2,
            "num_results": 2,
            "result_uids": [response.context["results"][0].uid],
            "created_at": mocker.ANY,
        }

    @pytest.mark.parametrize(
        "user_factory",
        [pytest.param(PrescriberFactory, id="prescriber"), pytest.param(EmployerFactory, id="employer")],
    )
    def test_records_user_context(self, client, user_factory):
        user = user_factory()
        job_seeker = JobSeekerFactory()
        client.force_login(user)

        client.get(self.URL, {"keyword": KEYWORD, "job_seeker_public_id": job_seeker.public_id})

        search = ServiceSearch.objects.get()
        assert search.user == user
        assert search.prescriber_organization == user.prescriberorganization_set.first()
        assert search.company == user.company_set.first()
        assert search.job_seeker == job_seeker

    @pytest.mark.parametrize(
        "params,loc_kind,loc_code,keyword",
        [
            pytest.param({"loc": "vannes-56"}, "city", "56260", "", id="without_keyword"),
            pytest.param({"keyword": KEYWORD}, "", "", KEYWORD, id="without_loc"),
        ],
    )
    def test_records_search_without_results(self, client, params, loc_kind, loc_code, keyword):
        create_city_vannes()

        client.get(self.URL, params)

        search = ServiceSearch.objects.get()
        assert search.loc_kind == loc_kind
        assert search.loc_code == loc_code
        assert search.keyword == keyword
        assert search.num_results == 0
        assert search.result_uids == []

    def test_visit_id_is_kept_across_searches_and_login(self, client):
        client.get(self.URL, {"keyword": KEYWORD})
        client.force_login(PrescriberFactory())
        client.get(self.URL, {"keyword": "autre"})

        first, second = ServiceSearch.objects.order_by("pk")
        assert first.visit_id == second.visit_id
        assert first.user is None
        assert second.user is not None

    @pytest.mark.parametrize("params", [{}, {"loc": "department:99"}])
    def test_invalid_search_is_not_recorded(self, client, params):
        client.get(self.URL, params)

        assert not ServiceSearch.objects.exists()
