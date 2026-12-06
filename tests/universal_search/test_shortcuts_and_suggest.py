import pytest

from itou.universal_search.shortcuts import match_shortcuts
from itou.universal_search.state import Profile
from itou.universal_search.suggest import grouped, searches_in_a_place, suggest, suggest_places
from tests.universal_search.fake import fake_sources


@pytest.mark.parametrize(
    ("query", "kind", "first"),
    [
        ("mot de passe", "anonymous", None),
        ("mot de passe", "job_seeker", "Modifier mon mot de passe"),
        ("candidatures recues", "professional", "Candidatures reçues"),
        ("candidatures recues", "job_seeker", None),
        ("deconnex", "professional", "Déconnexion"),
        ("lo", "professional", None),
    ],
)
def test_shortcuts_are_shown_to_whom_they_concern(query, kind, first):
    found = match_shortcuts(query, kind)
    assert (found[0]["label"] if found else None) == first


def item(kind, label, score, match=1.0, sublabel=None):
    return {"id": label, "kind": kind, "label": label, "sublabel": sublabel, "score": score, "match": match}


def test_grouped_keeps_the_best_group_first_and_drops_poor_matches():
    items = [item("place", "Lyon", 0.9), item("organization", "SoliCycle", 1.2), item("need", "Logement", 1.0),
             item("job", "Cariste", 0.5, match=0.3)]  # fmt: skip
    groups = grouped(items, limit=8)
    assert [(g["group"], [i["label"] for i in g["items"]]) for g in groups] == [
        ("organizations", ["SoliCycle"]), ("searches", ["Logement"]), ("places", ["Lyon"])
    ]  # fmt: skip


def test_grouped_shows_one_organisation_registered_twice_once():
    items = [item("organization", "Mission locale", 1.0, sublabel="Lyon"),
             item("organization", "MISSION LOCALE", 0.9, sublabel="Lyon")]  # fmt: skip
    assert len(grouped(items, limit=8)[0]["items"]) == 1


def candidate_row(kind, label, match, popularity=1000):
    return (label, kind, label, None, None, {"q": label}, popularity, 0, label.lower(), match)


def test_the_end_of_the_input_may_be_a_place_being_typed():
    def candidates(text, kinds=None):
        if text == "cariste" and "job" in kinds:
            return [candidate_row("job", "Cariste", 1.0)]
        if text == "ly" and kinds == ["place"]:
            return [candidate_row("place", "Lyon (69)", 0.9, 520_000)]
        return []

    found = searches_in_a_place(fake_sources(suggestion_candidates=candidates), "cariste ly", [])
    assert [(i["kind"], i["label"]) for i in found] == [("place_search", "cariste à Lyon")]


def test_suggest_waits_for_two_characters():
    assert suggest("c", Profile(), fake_sources())["groups"] == []


def test_the_field_of_the_place_suggests_the_most_populated_places_first_and_no_poor_match():
    rows = [
        candidate_row("place", "Saint-Jean (31)", 0.8, 11_000),
        candidate_row("place", "Saint-Jean-de-Luz (64)", 0.8, 14_000),
        candidate_row("place", "Mont-Saint-Jean (72)", 0.3, 600),
    ]
    sources = fake_sources(suggestion_candidates=lambda text, kinds=None: rows if kinds == ["place"] else [])
    assert [p["label"] for p in suggest_places("saint jean", sources)] == ["Saint-Jean-de-Luz (64)", "Saint-Jean (31)"]
    assert suggest_places("s", sources) == []
