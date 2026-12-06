"""The universal search on les-emplois' database: the index the command builds, and searches through it."""

import pytest

from itou.companies.enums import CompanyKind
from itou.universal_search import index as universal_search_index
from itou.universal_search.api import search
from itou.universal_search.models import Entity, EntityForm, Organization, Suggestion
from itou.universal_search.pipeline import NoStore
from itou.universal_search.sources import DatabaseSources
from itou.universal_search.state import Profile
from itou.universal_search.suggest import suggest
from tests.cities.factories import create_city_vannes
from tests.companies.factories import CompanyFactory
from tests.prescribers.factories import PrescriberOrganizationFactory
from tests.universal_search.worlds import services_around_vannes
from tests.users.factories import JobSeekerAssignmentFactory, JobSeekerFactory


SOLICYCLE = "SoliCycle Vannes - ACI mécanique cycle - Etudes et Chantiers"


def world():
    vannes = create_city_vannes()
    company = CompanyFactory(
        name=SOLICYCLE, kind=CompanyKind.ACI, coords=vannes.coords, insee_city=vannes, city="Vannes", department="56"
    )
    other = CompanyFactory(
        name="Le Jardin d'insertion", kind=CompanyKind.ACI, coords=vannes.coords, insee_city=vannes, department="56"
    )
    prescriber = PrescriberOrganizationFactory(
        authorized=True, name="Mission locale du pays de Vannes", coords=vannes.coords, insee_city=vannes
    )
    universal_search_index.rebuild()
    return vannes, company, other, prescriber


def run(query, profile=None, sources=None, focus=None):
    return search(
        query, profile or Profile(), sources or DatabaseSources(), store=NoStore(), parallel=False, focus=focus
    )


def test_the_index_holds_what_an_input_may_name():
    _, company, _, prescriber = world()
    assert Entity.objects.filter(id="56260", type="place", kind="city").exists()
    assert {"chantier d insertion", "aci"} <= set(
        EntityForm.objects.filter(entity_id="type:ACI").values_list("form", flat=True)
    )
    assert set(Organization.objects.values_list("id", flat=True)) >= {f"siae:{company.pk}", f"presc:{prescriber.pk}"}
    assert Suggestion.objects.filter(id=f"siae:{company.pk}", kind="organization").exists()


def test_a_type_with_a_place_lists_the_structures_of_that_type_around():
    _, company, other, _ = world()
    first = run("aci vannes")["sections"][0]
    assert (first["vertical"], first["how"]) == ("employers", "kind")
    assert {r["id"] for r in first["results"]} == {f"siae:{company.pk}", f"siae:{other.pk}"}


def test_a_structure_named_in_full_comes_first_even_with_a_type_in_its_name():
    _, company, _, _ = world()
    first = run(SOLICYCLE)["sections"][0]
    assert (first["how"], first["results"][0]["id"]) == ("name", f"siae:{company.pk}")


@pytest.mark.parametrize("focus,outcome", [(None, "selector"), ("employers", "results"), ("services", "results")])
def test_a_place_alone_opened_on_a_tab_lists_that_kind_around_instead_of_asking_what(focus, outcome):
    vannes, *_ = world()
    services_around_vannes(vannes)
    found = run("vannes", focus=focus)
    assert found["outcome"] == outcome
    assert {"employers", "prescribers"} | ({focus} if focus else set()) <= {s["vertical"] for s in found["sections"]}


def test_a_type_without_a_place_asks_for_one():
    world()
    assert run("mission locale")["outcome"] == "ask_city"


def test_a_professional_finds_their_own_job_seekers_and_no_one_else_does():
    _, company, _, _ = world()
    followed = JobSeekerFactory(first_name="Camille", last_name="Martinez")
    JobSeekerAssignmentFactory(job_seeker=followed, company=company, prescriber_organization=None)
    JobSeekerFactory(first_name="Camille", last_name="Martinez")
    profile = Profile("professional", organization_id=f"siae:{company.pk}")
    found = [s for s in run("camille martinez", profile)["sections"] if s["vertical"] == "job_seekers"]
    assert [r["id"] for r in found[0]["results"]] == [str(followed.public_id)]
    assert not [s for s in run("camille martinez")["sections"] if s["vertical"] == "job_seekers"]
    hidden = run("camille martinez", profile, DatabaseSources(job_seekers=False))
    assert not [s for s in hidden["sections"] if s["results"] and s["vertical"] == "job_seekers"]


def test_suggestions_complete_a_name_whose_words_are_typed_in_any_order():
    _, company, _, _ = world()
    found = suggest("solicycle etudes et chan", Profile(), DatabaseSources())
    assert found["groups"][0]["items"][0]["id"] == f"siae:{company.pk}"


def test_an_organisation_is_kept_in_step_as_soon_as_it_is_saved(django_capture_on_commit_callbacks):
    vannes = create_city_vannes()
    with django_capture_on_commit_callbacks(execute=True):
        company = CompanyFactory(name="Atelier Velo", kind=CompanyKind.ACI, coords=vannes.coords, insee_city=vannes)
    assert Suggestion.objects.get(id=f"siae:{company.pk}").label == "Atelier Velo"
    with django_capture_on_commit_callbacks(execute=True):
        company.name = "Atelier Cycles Solidaires"
        company.save()
    assert Organization.objects.get(id=f"siae:{company.pk}").norm == "atelier cycles solidaires"
    assert EntityForm.objects.filter(entity_id=f"siae:{company.pk}", form="atelier cycles solidaires").exists()
    with django_capture_on_commit_callbacks(execute=True):
        company.is_searchable = False
        company.save()
    assert not Organization.objects.filter(id=f"siae:{company.pk}").exists()
    assert not Suggestion.objects.filter(id=f"siae:{company.pk}").exists()


def found_services(reach_mode, filters=(), placed=True):
    vannes, *_ = services_around_vannes()
    center = (vannes.coords.y, vannes.coords.x, vannes.code_insee) if placed else None
    found = DatabaseSources().services("permis", (), 10, False, center, True, False, reach_mode, None, filters)
    return {s["name"] for s in found}


@pytest.mark.parametrize(
    "reach_mode,expected",
    [
        ("in_person", {"Permis de conduire solidaire"}),
        ("remote", {"Code de la route en ligne pour le permis"}),
        ("any", {"Permis de conduire solidaire", "Code de la route en ligne pour le permis",
                 "Permis de conduire à Paris"}),
    ],
)  # fmt: skip
def test_around_a_town_services_are_met_there_or_followed_remotely_from_anywhere_in_france(reach_mode, expected):
    assert found_services(reach_mode) == expected


@pytest.mark.parametrize(
    "filters,expected",
    [
        ((("criteria", ("free",)),), {"Permis de conduire solidaire"}),
        ((("publics", ("jeunes",)),), {"Permis de conduire solidaire"}),
        ((("criteria", ("no_conditions",)),), {"Permis de conduire solidaire", "Permis de conduire à Paris"}),
        ((("service_kinds", ("formation",)),), {"Code de la route en ligne pour le permis"}),
        ((("categories", ("sante",)),), {"Code de la route en ligne pour le permis"}),
    ],
)  # fmt: skip
def test_the_services_filters_narrow_the_services(filters, expected):
    assert found_services("any", filters, placed=False) == expected


def test_services_of_a_thematic_are_split_in_the_same_way():
    vannes, near, remote, _ = services_around_vannes()
    sources = DatabaseSources()
    found = {
        mode: {s["name"] for s in sources.services_by_themes(
            ["mobilite", "sante"], "", vannes.coords.y, vannes.coords.x, None, vannes.code_insee, mode, None, ()
        )}
        for mode in ("in_person", "remote")
    }  # fmt: skip
    assert found == {"in_person": {near.name}, "remote": {remote.name}}


def test_a_search_around_a_town_lists_the_services_met_there_then_those_followed_remotely():
    services_around_vannes()
    universal_search_index.rebuild()
    [services] = [s for s in run("permis vannes")["sections"] if s["vertical"] == "services"]
    assert [(r["name"], r["remote"]) for r in services["results"]] == [
        ("Permis de conduire solidaire", False),
        ("Code de la route en ligne pour le permis", True),
    ]
