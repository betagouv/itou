import pytest
from django.urls import reverse
from pytest_django.asserts import assertContains, assertNotContains, assertRedirects

from itou.companies.enums import CompanyKind
from itou.search.models import SavedSearch
from itou.universal_search import index as universal_search_index
from tests.cities.factories import create_city_vannes
from tests.companies.factories import CompanyFactory
from tests.universal_search.worlds import services_around_vannes
from tests.users.factories import JobSeekerAssignmentFactory, JobSeekerFactory, PrescriberFactory
from tests.utils.testing import parse_response_to_soup, pretty_indented


@pytest.mark.parametrize("url_name", ["home", "employers_home", "prescribers_home", "services_home"])
def test_every_landing_page_shows_the_universal_search_box(client, url_name):
    response = client.get(reverse(f"search:{url_name}"))
    assertContains(response, "data-it-universal-search")
    assertNotContains(response, 'id="searchTab"')


def test_the_box(client, snapshot):
    response = client.get(reverse("search:home"))
    assert pretty_indented(parse_response_to_soup(response, "form[data-it-universal-search]")) == snapshot


def company_in_vannes(**kwargs):
    vannes = create_city_vannes()
    return CompanyFactory(
        kind=CompanyKind.ACI, coords=vannes.coords, insee_city=vannes, city="Vannes", department="56", **kwargs
    )


def test_results_show_la_plateforme_cards(client):
    company = company_in_vannes(name="Le Jardin d'insertion")
    universal_search_index.rebuild()
    response = client.get(reverse("search:results"), {"q": "aci vannes"})
    assertContains(response, "Le Jardin d&#x27;insertion")
    assertContains(response, company.get_card_url())
    assertContains(response, "Employeurs inclusifs")


@pytest.mark.parametrize(
    "place",
    [{"place": "56260", "where": "Vannes (56)"}, {"where": "vannes"}, {"city": "vannes-56"}],
    ids=["picked", "typed", "former_page"],
)
def test_the_place_beside_the_box_is_where_the_search_happens(client, place):
    company = company_in_vannes(name="Le Jardin d'insertion")
    universal_search_index.rebuild()
    response = client.get(reverse("search:results"), {"q": "aci"} | place)
    assertContains(response, company.get_card_url())
    assert parse_response_to_soup(response, "form[data-it-universal-search]").select_one('input[name="where"]')[
        "value"
    ] in ("Vannes (56)", "vannes")


def test_the_field_of_the_place_suggests_places(client):
    company_in_vannes()
    universal_search_index.rebuild()
    response = client.get(reverse("search:place_suggestions"), {"where": "vann"})
    assertContains(response, 'data-it-place-id="56260"')
    assertContains(response, 'data-it-place-label="Vannes (56)"')


def test_without_a_place_a_type_asks_for_a_town_beside_the_box(client):
    company_in_vannes()
    universal_search_index.rebuild()
    response = client.get(reverse("search:results"), {"q": "mission locale"})
    assertContains(response, "Où cherchez-vous ?")
    assert parse_response_to_soup(response, "form[data-it-universal-search]").select('input[name="where"]')
    response = client.get(reverse("search:results"), {"q": "aci vannes"})
    assertNotContains(response, 'name="where"')


def test_an_employer_finds_their_job_seekers_by_name(client):
    company = company_in_vannes(with_membership=True)
    job_seeker = JobSeekerFactory(first_name="Camille", last_name="Martinez")
    JobSeekerAssignmentFactory(job_seeker=job_seeker, company=company, prescriber_organization=None)
    universal_search_index.rebuild()
    client.force_login(company.members.first())
    response = client.get(reverse("search:results"), {"q": "camille martinez"})
    assertContains(response, reverse("job_seekers_views:details", kwargs={"public_id": job_seeker.public_id}))


def test_applying_for_a_job_seeker_searches_around_their_town_in_its_own_field(client):
    company = company_in_vannes(name="Le Jardin d'insertion", with_membership=True)
    job_seeker = JobSeekerFactory(insee_city=company.insee_city)
    universal_search_index.rebuild()
    client.force_login(company.members.first())
    params = {"tab": "employers", "job_seeker_public_id": job_seeker.public_id}
    response = client.get(reverse("search:results"), params)
    assertContains(response, company.get_card_url())
    box = parse_response_to_soup(response, "form[data-it-universal-search]")
    assert box.select_one('input[name="place"]')["value"] == "56260"
    assert box.select_one('input[name="where"]')["value"] == "Vannes (56)"
    assert box.select_one('input[name="q"]')["value"] == ""
    response = client.get(reverse("search:results"), params | {"place": "", "where": ""})
    assertNotContains(response, company.get_card_url())


def test_suggestions(client):
    company_in_vannes(name="Le Jardin d'insertion")
    universal_search_index.rebuild()
    response = client.get(reverse("search:suggestions"), {"q": "jardin d ins"})
    assertContains(response, 'role="option"')
    assertContains(response, "Le Jardin d&#x27;insertion")


def test_the_searches_suggested_keep_the_place_beside_the_box(client):
    company_in_vannes()
    universal_search_index.rebuild()
    response = client.get(reverse("search:suggestions"), {"q": "chantier", "place": "56260", "where": "Vannes (56)"})
    assertContains(response, "place=56260")


def test_suggestions_wait_for_three_characters(client):
    response = client.get(reverse("search:suggestions"), {"q": "ja"})
    assertNotContains(response, 'role="option"')


def test_typing_does_not_use_up_the_pages_rate_limit(client, mocker):
    mocker.patch("itou.utils.throttling.FailSafeAnonRateThrottle.rate", "1/minute")
    mocker.patch("itou.utils.throttling.FailSafeUserRateThrottle.rate", "1/minute")
    client.force_login(PrescriberFactory())
    for _ in range(3):
        assert client.get(reverse("search:suggestions"), {"q": "jardin"}).status_code == 200
    assert client.get(reverse("search:results"), {"q": "jardin"}).status_code == 200
    assert client.get(reverse("search:results"), {"q": "jardin"}).status_code == 429


@pytest.mark.parametrize(
    "url_name, params, expected",
    [
        ("employers_results", {"city": "vannes-56", "kinds": ["EI"], "distance": "10"},
         "city=vannes-56&distance=10&kinds=EI&tab=employers"),
        ("job_descriptions_results", {"city": "vannes-56", "domains": ["N"]},
         "city=vannes-56&domains=N&tab=job_descriptions"),
        ("prescribers_results", {"city": "vannes-56"}, "city=vannes-56&tab=prescribers"),
        ("services_results", {"city": "vannes-56", "keyword": "permis"}, "q=permis&city=vannes-56&tab=services"),
    ],
)  # fmt: skip
def test_former_results_pages_lead_to_the_universal_search_on_their_tab_with_their_filters(
    client, url_name, params, expected
):
    create_city_vannes()
    response = client.get(reverse(f"search:{url_name}"), params)
    assertRedirects(response, f"{reverse('search:results')}?{expected}", fetch_redirect_response=False)


def test_the_kinds_filter_keeps_only_those_kinds(client):
    vannes = create_city_vannes()
    for kind, name in ((CompanyKind.ACI, "Atelier Velo"), (CompanyKind.EI, "Entreprise Bois")):
        CompanyFactory(kind=kind, name=name, coords=vannes.coords, insee_city=vannes, department="56")
    universal_search_index.rebuild()
    response = client.get(reverse("search:results"), {"q": "vannes", "tab": "employers", "kinds": ["EI"]})
    assertContains(response, "Entreprise Bois")
    assertNotContains(response, "Atelier Velo")


def test_the_services_tab_shows_the_services_met_nearby_then_those_followed_remotely(client):
    _, near, remote, far = services_around_vannes()
    universal_search_index.rebuild()
    response = client.get(reverse("search:results"), {"q": "permis vannes", "tab": "services"})
    soup = parse_response_to_soup(response)
    assert [h.get_text(strip=True) for h in soup.select("h3.h5")] == ["Sur place, à proximité", "À distance"]
    content = response.content.decode()
    assert content.index(near.name) < content.index(remote.name)
    assertNotContains(response, far.name)
    assertContains(response, "Toute la France")
    assertContains(response, "Gratuit")
    assertContains(response, 'name="reception"')
    assertContains(response, '<input type="hidden" name="tab" value="services">', html=True)


def test_the_services_filters_are_kept_from_page_to_page(client):
    services_around_vannes()
    universal_search_index.rebuild()
    response = client.get(
        reverse("search:results"),
        {"q": "permis vannes", "tab": "services", "reception": "remote", "criteria": "free"},
    )
    assertContains(response, "Aucun résultat")
    assert "reception=remote&criteria=free" in response.context["all_url"]


def test_a_saved_universal_search_leads_back_to_it():
    [saved] = SavedSearch.add_city_name_attr(
        [SavedSearch(name="Vannes", query_params="q=Vannes&only=employers&kinds=EI")]
    )
    assert saved.url == f"{reverse('search:results')}?q=Vannes&only=employers&kinds=EI"
    assert saved.display_details.startswith("Vannes")


def test_a_saved_search_counts_the_services_filters_but_not_its_tab():
    [saved] = SavedSearch.add_city_name_attr(
        [SavedSearch(name="Permis", query_params="q=permis+Vannes&tab=services&reception=remote&criteria=free")]
    )
    assert saved.display_details == "permis Vannes + 2 filtres"
