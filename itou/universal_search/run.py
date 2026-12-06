"""Running the planned searches: each plan becomes a section with its results (the map of the chain)."""

import time
from concurrent.futures import ThreadPoolExecutor

from rapidfuzz import fuzz

from itou.universal_search.rules import (
    NAMED_FAR_STRENGTH,
    NAMED_MIN_STRENGTH,
    NEAR_KM,
    PERSON_MIN_STRENGTH,
    RADIUS_KM,
    WIDENED_RADIUS_KM,
)
from itou.universal_search.text import normalize
from itou.universal_search.understand import find_services


ORG_KEYS = ("id", "kind", "name", "city", "strength", "distance")
JOB_KEYS = ("id", "rome", "rome_name", "employer", "city", "distance")
PERSON_KEYS = ("id", "name", "strength")


def rows(found, keys):
    return [dict(zip(keys, row, strict=True)) for row in found]


def by_reach(search, located, reception):
    """Around a place, the services met there then those followed remotely, tagged `remote`; elsewhere, one list."""
    if not located:
        return [r | {"remote": False} for r in search(reception or "any")]
    near = [] if reception == "remote" else search("in_person")
    remote = [] if reception == "in_person" else search("remote")
    return [r | {"remote": False} for r in near] + [r | {"remote": True} for r in remote]


def run_services(state, plan, geo):
    p, place = plan["params"], plan.get("place") or {}
    center = (place["lat"], place["lon"], place.get("code")) if place.get("lat") else None
    filters = p.get("service_filters", ())
    loose = p["any_word"] and len(p["keyword"].split()) > 1

    def search(any_word):
        return lambda reach_mode: find_services(
            state, p["keyword"], plan.get("place_mention"), limit=10, any_word=any_word, center=center,
            dedupe=p.get("dedupe", True), local_first=p.get("local_first", False), reach_mode=reach_mode,
            radius=p.get("radius"), filters=filters,
        )  # fmt: skip

    # Why: every word, then one word is enough; nothing within reach of the town: the nearest further away,
    # with every word only (one word anywhere in France brings noise, an empty page offers better ways out),
    # unless the way they are met was chosen
    reception = dict(filters).get("reception")
    found, relaxed, widened = [r | {"remote": False} for r in plan.get("prefetched") or []], False, False
    for any_word in [] if found else [False, True] if loose else [False]:
        found = by_reach(search(any_word), center, reception)
        if found:
            relaxed = any_word
            break
    if not found and center and not reception:
        found, widened = [r | {"remote": False} for r in search(False)("any")], True
    q = normalize(p.get("q") or p["keyword"])
    results = [
        {"id": s["id"], "name": s["name"], "city": s["commune"], "structure": s["structure"],
         "themes": s["themes"], "strength": s["rank"], "total": s["total"],
         "distance": s["distance"], "by_named": s["by_named"], "remote": s["remote"],
         "structure_match": fuzz.token_set_ratio(q, normalize(s["structure"] or "")) / 100}
        for s in found
    ]  # fmt: skip
    return {**plan, "relaxed": relaxed, "widened": widened}, results


def run_named(state, plan, geo):
    p, sources = plan["params"], state.sources
    near_only = bool(plan.get("typed_place") and geo["lat"])

    def search(near):
        return rows(
            sources.named_organizations(
                p["q"], p["family"], plan["common"], **geo, near_only=near, kinds=p.get("kinds_filter")
            ),
            ORG_KEYS,
        )

    # Why: around the user's own address, a far structure stays only if the input really names it
    results = [
        r
        for r in search(near_only)
        if r["strength"] >= NAMED_MIN_STRENGTH
        and (r["distance"] is None or r["distance"] <= NEAR_KM or r["strength"] >= NAMED_FAR_STRENGTH)
    ]
    if near_only and not results:
        # Why: far away, only a structure the input really names is worth showing (not "logement service")
        results = [r for r in search(False) if r["strength"] >= NAMED_FAR_STRENGTH]
    return plan, results


def run_once(state, plan):
    """Execute one hypothesis against its search; returns its results and duration."""
    started, sources = time.perf_counter(), state.sources
    p, place = plan["params"], plan.get("place") or {}
    geo = {"lat": place.get("lat"), "lon": place.get("lon"), "deps": place.get("deps")}
    how = plan["how"]
    if how == "services":
        plan, results = run_services(state, plan, geo)
    elif how == "themes":
        filters = p.get("service_filters", ())
        results = [
            r | {"strength": 1.0}
            for r in by_reach(
                lambda reach_mode: sources.services_by_themes(
                    p["themes"],
                    p["q"],
                    **geo,
                    code=place.get("code"),
                    reach_mode=reach_mode,
                    radius=p.get("radius"),
                    filters=filters,
                ),  # fmt: skip
                place.get("lat"),
                dict(filters).get("reception"),
            )
        ]
    elif how == "name":
        plan, results = run_named(state, plan, geo)
    elif how == "kind":
        radius = p.get("radius", RADIUS_KM[plan["vertical"]])
        results = rows(sources.nearby_organizations(p["family"], p["kinds"], p.get("authorized"), radius, **geo),
                       ORG_KEYS)  # fmt: skip
    elif how == "jobs-employers":
        results = rows(sources.employers_for_jobs(
                p["romes"], p.get("radius", RADIUS_KM["employers"]), **geo, kinds=p.get("kinds_filter"),
                domains=p.get("domains"),
            ),
                       ORG_KEYS)  # fmt: skip
    elif how == "jobs":
        results = rows(
            sources.job_descriptions(
                p["romes"],
                p.get("radius", RADIUS_KM["job_descriptions"]),
                **geo,
                kinds=p.get("kinds_filter"),
                domains=p.get("domains"),
            ),
            JOB_KEYS,
        )
    else:
        results = [
            r for r in rows(sources.people(p["q"], p["org"]), PERSON_KEYS) if r["strength"] >= PERSON_MIN_STRENGTH
        ]
    return {**plan, "results": results, "ms": round((time.perf_counter() - started) * 1000, 1)}


def run_plan(state, plan):
    """One hypothesis; around a point, widen the radius when nothing is found (as the radius filter allows)."""
    if plan.get("missing_place"):
        return {**plan, "results": [], "ms": 0.0}
    result = run_once(state, plan)
    place = plan.get("place") or {}
    # Why: a distance chosen on the page is kept, even when nothing is found within it
    chosen = plan["params"].get("chosen_radius")
    if not result["results"] and place.get("lat") and plan["how"] in ("kind", "jobs", "jobs-employers") and not chosen:
        result = run_once(state, {**plan, "params": {**plan["params"], "radius": WIDENED_RADIUS_KM}}) | {
            "widened": True
        }
    return result


def run_plans(state, parallel=True):
    """Every planned search, in parallel threads in the workshop; les-emplois runs them one after another."""
    if not parallel:
        return [run_plan(state, plan) for plan in state.plans]
    with ThreadPoolExecutor(len(state.plans) or 1) as executor:
        return list(executor.map(lambda plan: run_plan(state, plan), state.plans))
