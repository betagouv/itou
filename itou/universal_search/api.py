"""The search: understand the input (cached), run the planned searches (map), decide the page (reduce)."""

import time

from itou.universal_search.decide import decide, leading_group
from itou.universal_search.pipeline import MemoryStore
from itou.universal_search.rules import DEFAULT_BRICKS, LABELS, VERTICALS
from itou.universal_search.run import run_plans
from itou.universal_search.shortcuts import match_shortcuts
from itou.universal_search.state import Profile, State
from itou.universal_search.text import cap
from itou.universal_search.understand import understand


STORE = MemoryStore()


def search(
    query, profile=None, sources=None, bricks=None, store=STORE, parallel=True, focus=None, filters=None, place=None
):
    """Sections in order, the outcome for the interface, and the trace; `place` is a place picked in its own field."""
    started = time.perf_counter()
    query, profile = cap(query), profile or Profile()
    bricks = DEFAULT_BRICKS if bricks is None else bricks
    versions = sources.versions()
    state = State(
        query, profile, tuple(sorted(bricks.items())), sources=sources, store=store, versions=versions, focus=focus,
        chosen_place=place,
        filters=tuple(sorted((name, tuple(value) if isinstance(value, list) else value)
                             for name, value in (filters or {}).items() if value)),
    )  # fmt: skip
    # Why: understanding reads reference data that only changes when a source is loaded or a rule saved;
    # the searches that follow read live data and always run
    key = ("understanding", versions, query, profile, state.bricks, focus, state.filters, place)
    understood = store.get_or_set(key, lambda: understand(state))
    ranking = decide(understood, run_plans(understood, parallel))
    return result(understood, ranking, started)


def result(state, ranking, started):
    """What the interface and the benches read, with the trace of each step."""
    analysis, place, home, profile, sections = state.analysis, state.place, state.home, state.profile, ranking.sections
    kind = "professional" if profile.organization_id else profile.kind
    return {
        "query": state.query,
        "analysis": {
            k: analysis[k]
            for k in (
                "primary",
                "scores",
                "keyword",
                "place_mention",
                "rome",
                "themes",
                "steps",
                "structure_types",
                "vocabulary",
            )
        },  # fmt: skip
        "place": place,
        "home": home,
        # Why: where results are taken from, for the interface: the typed place, else the user's own address
        "scope": "place" if place else ("organization" if home and home.get("org") else "home" if home else None),
        "intents": sorted(state.intents),
        "shortcuts": match_shortcuts(state.query, kind) if state.brick("shortcuts") else [],
        "margin": round(sections[0]["score"] - sections[1]["score"], 3) if len(sections) > 1 else None,
        "group": leading_group(sections),
        "routing": [
            ranking.routing.get(
                v, {"vertical": v, "score": 0.0, "how": None, "prior": 0.0, "count": 0, "missing_place": False}
            )
            for v in VERTICALS
        ],  # fmt: skip
        "bricks": dict(state.bricks),
        "outcome": ranking.outcome,
        "facets": state.facets,
        "sections": [
            {
                "vertical": p["vertical"],
                "label": LABELS[p["vertical"]],
                "how": p["how"],
                "score": p["score"],
                "params": p["params"],
                "missing_place": bool(p.get("missing_place")),
                "widened": bool(p.get("widened")),
                "results": p["results"],
                "ms": p["ms"],
            }
            for p in sections
        ],  # fmt: skip
        "ms": round((time.perf_counter() - started) * 1000, 1),
        "analysis_ms": analysis["ms"],
    }
