import pytest

from itou.universal_search.decide import (
    Ranking,
    choose_outcome,
    leading_group,
    name_evidence,
    rank_sections,
    section_score,
)
from itou.universal_search.state import Profile, State
from tests.universal_search.fake import fake_sources


def plan(vertical="employers", how="name", prior=0.5, results=(), **extra):
    return {"vertical": vertical, "how": how, "prior": prior, "results": list(results), "params": {}} | extra


def org(strength, distance=None):
    return {"id": "siae:1", "name": "SoliCycle", "strength": strength, "distance": distance}


def test_a_common_word_as_a_name_is_capped():
    assert name_evidence(1.0, common=False) == pytest.approx(1.1)
    assert name_evidence(1.0, common=True) == 0.85


@pytest.mark.parametrize(
    ("searched", "expected"),
    [
        (plan(results=[org(0.4)], prior=0.8), pytest.approx(0.56)),
        (plan(results=[org(1.0)]), pytest.approx(1.1)),
        (plan(results=[org(1.0, distance=80)]), pytest.approx(0.85)),
        (plan(results=[org(1.0)], exact_wins=True), 1.3),
        (plan(results=[org(1.0)], exact_wins=True, common=True), 0.85),
        (plan(results=[], prior=0.9), 0.0),
        (plan(how="kind", prior=1.15, missing_place=True), 1.15),
    ],
    ids=["weak", "exact", "far", "exact-name-beats-a-type", "common-word-never-wins", "nothing", "waiting-for-place"],
)
def test_section_score(searched, expected):
    assert section_score(searched) == expected


def ranking(*plans, sources=None, place=None, home=None, query="mission locale", keyword="mission locale"):
    state = State(query, Profile(), (), sources=sources or fake_sources(), store=None, place=place, home=home,
                  analysis={"keyword": keyword})  # fmt: skip
    by_vertical = {p["vertical"]: p for p in plans}
    return rank_sections(Ranking(state, tuple(plans), by_vertical=by_vertical))


def test_a_section_waiting_for_a_place_leads_only_when_clearly_ahead():
    shown = plan("services", "services", score=1.0, results=[{"id": "s"}])
    waiting = plan("prescribers", "kind", score=1.1, missing_place=True, sure=True)
    assert [p["vertical"] for p in ranking(shown, waiting).sections] == ["services", "prescribers"]
    waiting["score"] = 1.2
    assert [p["vertical"] for p in ranking(shown, waiting).sections] == ["prescribers", "services"]


@pytest.mark.parametrize(
    ("top", "home", "network", "outcome"),
    [
        (plan(score=1.0, results=[org(1.0)]), None, False, "results"),
        (plan("prescribers", "kind", score=1.2, missing_place=True), None, False, "ask_city"),
        (plan(score=1.0, results=[org(1.0)]), None, True, "ask_city"),
        (plan(score=1.0, results=[org(1.0)]), {"org": "Ma structure"}, True, "around_my_organization"),
        (plan(score=1.0, results=[org(1.0)]), {"org": None}, True, "results"),
    ],
    ids=[
        "named",
        "type-without-place",
        "network-without-place",
        "network-around-my-organization",
        "network-near-home",
    ],
)
def test_choose_outcome(top, home, network, outcome):
    sources = fake_sources(is_network=lambda text: network)
    assert choose_outcome(ranking(top, sources=sources, home=home)).outcome == outcome


def test_sections_close_to_the_first_are_mixed():
    sections = [plan("employers", score=1.0, results=[1]), plan("services", score=0.95, results=[1]),
                plan("job_descriptions", score=0.8, results=[1])]  # fmt: skip
    assert leading_group(sections) == ["employers", "services"]
