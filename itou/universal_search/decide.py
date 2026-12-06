"""Deciding the page from the sections found: rule after rule, each one returns a new ranking (the reduce)."""

from dataclasses import dataclass, replace

from itou.universal_search.pipeline import pipe
from itou.universal_search.rules import (
    AFTER_STRUCTURE,
    COMMON_NAME_CAP,
    EVERYDAY_SERVICES,
    EXACT_NAME,
    EXACT_NAME_SCORE,
    FAR_PENALTY,
    MIX_MARGIN,
    NAME_BASE,
    NAME_PRIOR_FACTOR,
    NAME_WEIGHT,
    NEAR_KM,
    STRUCTURE_MATCH,
    USAGER_BONUS,
    WAITING_FOR_PLACE_PENALTY,
    WEAK_NAME,
    WEAK_NAME_FACTOR,
)
from itou.universal_search.text import normalize


@dataclass(frozen=True)
class Ranking:
    """The sections found for an understood input, and what the page will say."""

    state: object
    executed: tuple
    by_vertical: dict | None = None
    routing: dict | None = None
    sections: tuple = ()
    outcome: str | None = None


def name_evidence(strength, common):
    """An exact or close name is strong evidence, unless the name is a common word ('femmes', 'emploi')."""
    score = NAME_BASE + strength * NAME_WEIGHT
    return min(score, COMMON_NAME_CAP) if common else score


def section_score(plan):
    """Prior from the analysis, raised by strong evidence in the results (an exact name beats a guess)."""
    if plan.get("missing_place"):
        return plan["prior"]
    if not plan["results"]:
        return 0.0
    best = max((r.get("strength") or 0) for r in plan["results"])
    if plan["how"] in ("name", "job_seekers"):
        if best < WEAK_NAME:
            return plan["prior"] * WEAK_NAME_FACTOR
        bonus = USAGER_BONUS if plan["how"] == "job_seekers" else 0.0
        top = plan["results"][0]
        far = top.get("distance") is not None and top["distance"] > NEAR_KM
        # Why: around the user's own address, a structure far away is a weaker answer than one nearby
        common = plan.get("common") or plan.get("need_word")
        if plan.get("exact_wins") and not common and best >= EXACT_NAME:
            return EXACT_NAME_SCORE
        return max(
            plan["prior"] * NAME_PRIOR_FACTOR, name_evidence(best, common) + bonus - (FAR_PENALTY if far else 0)
        )
    if plan.get("everyday"):
        # Why: a word found in many services of many organisations names a need or a public, not one of them
        return max(plan["prior"], EVERYDAY_SERVICES)
    if plan["how"] == "services" and not plan.get("common"):
        named = max((r.get("structure_match") or 0) for r in plan["results"])
        if named >= STRUCTURE_MATCH:
            return max(plan["prior"], name_evidence(named, False) - AFTER_STRUCTURE)
    return plan["prior"]


def score_searches(ranking):
    """Each plan's score; per search, the best plan and the routing gauges of the workshop."""
    scored = [p | {"score": round(section_score(p), 3)} for p in ranking.executed]
    routing, by_vertical = {}, {}
    for plan in scored:
        best = routing.get(plan["vertical"])
        if not best or plan["score"] > best["score"]:
            routing[plan["vertical"]] = {"vertical": plan["vertical"], "score": plan["score"], "how": plan["how"],
                                         "prior": round(plan["prior"], 3), "count": len(plan["results"]),
                                         "missing_place": bool(plan.get("missing_place"))}  # fmt: skip
        current = by_vertical.get(plan["vertical"])
        if not current or plan["score"] > current["score"]:
            by_vertical[plan["vertical"]] = plan
    return replace(ranking, executed=tuple(scored), routing=routing, by_vertical=by_vertical)


def rank_sections(ranking):
    """Sections by score; one waiting for a place leads only when it clearly dominates and is surely asked for."""
    # Why: otherwise what can be shown comes first, and that section asks for a place where it stands
    sections = sorted(
        (p for p in ranking.by_vertical.values() if p["results"] or p.get("missing_place")),
        key=lambda p: -(p["score"] - (0 if p["results"] else WAITING_FOR_PLACE_PENALTY if p.get("sure") else 1)),
    )
    return replace(ranking, sections=tuple(sections))


def choose_outcome(ranking):
    """What the page says: the results, ask for a place, search around my organisation, or a selector."""
    state = ranking.state
    if state.outcome:
        return replace(ranking, outcome=state.outcome)
    place, home, sections = state.place, state.home, ranking.sections
    top = sections[0] if sections else None
    lead = ranking.by_vertical[top["vertical"]] if top else {}
    # Why: the services of a named network ("mdph", "cpam") are as local as its offices
    named = (
        not lead.get("common")
        and not lead.get("need_word")
        and not lead.get("everyday")
        and (
            lead.get("how") == "name"
            or lead.get("how") == "services"
            and max(r.get("structure_match") or 0 for r in lead["results"]) >= STRUCTURE_MATCH
        )
    )
    if named and not place and state.sources.is_network(state.analysis["keyword"] or normalize(state.query)):
        outcome = ("results" if not home.get("org") else "around_my_organization") if home else "ask_city"
    elif top and top.get("missing_place"):
        outcome = "ask_city"
    elif top and top.get("needs_place") and not place and home and home.get("org"):
        outcome = "around_my_organization"
    else:
        outcome = "results"
    return replace(ranking, outcome=outcome)


def leading_group(sections):
    """Sections close enough to the first to be shown mixed together, each result tagged with its search."""
    shown = [p for p in sections if p["results"]]
    if not shown or shown[0] is not sections[0]:
        return [sections[0]["vertical"]] if sections else []
    return [p["vertical"] for p in shown if shown[0]["score"] - p["score"] < MIX_MARGIN]


RULES = (score_searches, rank_sections, choose_outcome)


def decide(state, executed, rules=RULES):
    """The searches run through every rule, in order: each one returns a new ranking."""
    return pipe(Ranking(state, tuple(executed)), *rules)
