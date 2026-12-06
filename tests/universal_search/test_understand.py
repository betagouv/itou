import pytest

from itou.universal_search.pipeline import NoStore
from itou.universal_search.rules import DEFAULT_BRICKS
from itou.universal_search.state import Profile, State
from itou.universal_search.understand import detect_place, read_intent, type_scores, understand
from tests.universal_search.fake import fake_sources, with_places


def state(query, sources, profile=None):
    bricks = tuple(sorted(DEFAULT_BRICKS.items()))
    return State(query, profile or Profile(), bricks, sources=sources, store=NoStore())


@pytest.mark.parametrize(
    ("query", "intents", "rest"),
    [
        ("boulot cariste", {"employment"}, "cariste"),
        ("qui peut m'accompagner pour le logement", {"support"}, "peut logement"),
        ("garage pas cher", {"services"}, "garage pas cher"),
        ("aller au travail", set(), "mobilite"),
    ],
)
def test_read_intent_takes_out_the_words_that_say_what_is_searched(query, intents, rest):
    assert read_intent(query) == (intents, rest)


def test_read_intent_keeps_a_protected_name_whole():
    assert read_intent("france travail", protected=("france travail",)) == (set(), "france travail")


def test_detect_place_finds_the_place_and_keeps_the_rest():
    found = detect_place(with_places(), ["cariste", "lyon"])
    assert (found["name"], found["rest"], found["whole"]) == ("Lyon", "cariste", False)


@pytest.mark.parametrize(
    ("words", "frequency", "found"),
    [
        (["couture"], 10.0, None),
        (["emploi", "a", "couture"], 10.0, "Couture"),
        (["cours", "de", "couture"], 40.0, None),
        (["garage", "pas", "cher"], 0.0, None),
    ],
)
def test_detect_place_reads_a_frequent_word_as_a_word_unless_a_preposition_says_place(words, frequency, found):
    known = {
        "couture": ("couture", "16114", "Couture", 300, "city", frequency),
        "cher": ("cher", "dep:18", "Cher", 300_000, "department", 0.0),
    }
    sources = fake_sources(place_forms=lambda forms: [known[f] for f in forms if f in known])
    assert (detect_place(sources, words) or {}).get("name") == found


def candidate(entity_type, closeness, kind=None):
    return {"type": entity_type, "kind": kind, "closeness": closeness}


@pytest.mark.parametrize(
    ("generic", "expected"),
    [
        ({"mention_rate": 200.0, "job_titles": 0}, ("need", 0.95)),
        ({"mention_rate": 1.0, "job_titles": 8}, ("job", 0.9)),
    ],
)
def test_a_common_word_names_a_need_or_a_trade_rather_than_an_organisation(generic, expected):
    scores = type_scores([candidate("organization", 1.0)], None, "logement", "anonymous", [], generic)
    assert max(scores, key=scores.get) == expected[0]
    assert scores[expected[0]] >= expected[1]
    assert scores["organization"] <= 0.75 + 0.07


def test_a_place_typed_alone_is_read_as_a_place():
    scores = type_scores([], {"whole": True, "popularity": 520_000}, "lyon", "anonymous", [])
    assert max(scores, key=scores.get) == "place"


def test_a_job_seeker_cannot_find_job_seekers():
    scores = type_scores([candidate("job_seeker", 1.0)], None, "martin", "job_seeker", [])
    assert scores["job_seeker"] == 0.0


def test_understand_plans_jobs_around_the_place_typed():
    sources = with_places(
        describe=lambda keyword, ids: [
            ("rome:N1101", "job", "appellation", "Cariste", 50, {"rome": "N1101"}, 1.0, 1.0)
        ],
        exact_entities=lambda texts: ["rome:N1101"],
        genericity=lambda words, keyword: (1.0, 6, 0),
    )
    understood = understand(state("cariste lyon", sources, Profile("job_seeker")))
    plans = {(p["vertical"], p["how"]): p for p in understood.plans}
    assert understood.analysis["primary"] == "job"
    assert understood.place["name"] == "Lyon"
    assert plans[("job_descriptions", "jobs")]["params"] == {"romes": ["N1101"]}
    assert not plans[("job_descriptions", "jobs")].get("missing_place")


def test_understand_asks_for_a_place_when_a_type_is_typed_without_one():
    sources = fake_sources(structure_type_names=lambda: {"mission locale": ("ML", "prescriber")})
    plans = understand(state("mission locale", sources)).plans
    kind = next(p for p in plans if p["how"] == "kind")
    assert kind["params"]["kinds"] == ["ML"]
    assert kind["missing_place"]


def test_a_place_typed_alone_opens_a_selector():
    understood = understand(state("lyon", with_places()))
    assert understood.outcome == "selector"
    assert {p["vertical"] for p in understood.plans} == {"employers", "prescribers"}
