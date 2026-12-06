from itou.universal_search.api import search
from itou.universal_search.pipeline import NoStore
from itou.universal_search.state import Profile
from tests.universal_search.fake import fake_sources, with_places


SOLICYCLE = "SoliCycle Paris - ACI mécanique cycle - Etudes et Chantiers IDF"


def run(query, sources, profile=None):
    return search(query, profile, sources, store=NoStore(), parallel=False)


def test_a_structure_named_in_full_wins_over_a_type_read_inside_its_name():
    """The suggestion of a structure searches its full name: the structure itself must come first."""
    sources = with_places(
        structure_type_names=lambda: {"aci": ("ACI", "employer")},
        named_organizations=lambda text, family, common, lat, lon, deps, near_only, kinds=None: (
            [("siae:6142", "ACI", SOLICYCLE, "Évry", 1.0, 28.0)] if family == "employer" else []
        ),
        nearby_organizations=lambda family, kinds, authorized, radius, lat, lon, deps: [
            ("siae:1", "ACI", "Restos du cœur", "Paris", 0.0, 2.0)
        ],
    )
    first = run(SOLICYCLE, sources)["sections"][0]
    assert (first["vertical"], first["how"], first["results"][0]["id"]) == ("employers", "name", "siae:6142")


def test_a_type_typed_with_a_place_lists_the_structures_of_that_type():
    sources = with_places(
        structure_type_names=lambda: {"aci": ("ACI", "employer")},
        nearby_organizations=lambda family, kinds, authorized, radius, lat, lon, deps: (
            [("siae:1", "ACI", "Restos du cœur", "Paris", 0.0, 2.0)] if kinds == ["ACI"] else []
        ),
    )
    first = run("aci paris", sources)["sections"][0]
    assert (first["how"], first["params"]["kinds"]) == ("kind", ["ACI"])


def test_a_professional_finds_their_own_job_seekers():
    sources = fake_sources(people=lambda text, organization_id: [("u1", "Camille Martin", 1.0)])
    r = run("camille martin", sources, Profile("professional", organization_id="presc:1"))
    assert r["sections"][0]["vertical"] == "job_seekers"


def test_nobody_else_sees_job_seekers():
    sources = fake_sources(people=lambda text, organization_id: [("u1", "Camille Martin", 1.0)])
    assert all(s["vertical"] != "job_seekers" for s in run("camille martin", sources)["sections"])


def test_shortcuts_come_with_the_results():
    assert [s["label"] for s in run("mot de passe", fake_sources(), Profile("job_seeker"))["shortcuts"]] == [
        "Modifier mon mot de passe"
    ]


def test_filters_narrow_the_searches_and_a_chosen_distance_is_never_widened():
    asked = []
    sources = with_places(
        structure_type_names=lambda: {"aci": ("ACI", "employer")},
        nearby_organizations=lambda family, kinds, authorized, radius, lat, lon, deps: (
            asked.append((kinds, radius)) or []
        ),
    )
    search("aci paris", Profile(), sources, store=NoStore(), parallel=False, filters={"distance": 10, "kinds": ["EI"]})
    assert asked == [(["EI"], 10)]
