"""Suggestions while typing: results to open (people, organisations, places) and searches to run."""

import math
import time
from collections import defaultdict

from itou.universal_search import rules
from itou.universal_search.rules import GROUP_LIMITS, GROUP_ORDER, KIND_PRIOR, KINDS
from itou.universal_search.shortcuts import match_shortcuts
from itou.universal_search.state import Profile
from itou.universal_search.text import cap, normalize
from itou.universal_search.understand import read_intent


def score(match, history, popularity, kind, context):
    return (
        match
        + math.log1p(history) / rules.HISTORY_DAMPING
        + math.log1p(popularity) / rules.POPULARITY_DAMPING
        + KIND_PRIOR[context].get(kind, 0)
    )


def candidates(sources, q, query, context):
    """Every suggestion the input (or the input without its intent words) may be the start of, best score each."""
    rows = sources.suggestion_candidates(q)
    # Why: "boulot soudeur", "j'ai besoin de changer de logement": complete what is searched, not the intent words
    _, cleaned = read_intent(query)
    if cleaned and cleaned != q and len(cleaned) >= rules.SUGGESTION_MIN_CHARS:
        rows = rows + sources.suggestion_candidates(cleaned)
    best = {}
    for sid, kind, label, sublabel, vertical, target, popularity, history, form, match in rows:
        value = score(match, history, popularity, kind, context)
        if sid not in best or value > best[sid]["score"]:
            best[sid] = {"id": sid, "kind": kind, "label": label, "sublabel": sublabel, "vertical": vertical,
                         "target": target, "score": round(value, 3), "match": match, "form": form}  # fmt: skip
    return list(best.values())


def searches_in_a_place(sources, q, items):
    """'cariste ly': the end of the input is often a place being typed, the start is what is searched."""
    words = q.split()
    whole_named = any(i["match"] >= rules.NAMED_MATCH and i["kind"] in ("place", "type", "need", "job") for i in items)
    # Why: not when the whole input already names something ("mission lo" is "mission locale" being typed)
    if len(words) < 2 or whole_named:
        return []
    for n in (2, 1):
        if len(words) <= n:
            continue
        head, tail = " ".join(words[:-n]), " ".join(words[-n:])
        head_named = sources.suggestion_candidates(head, ["need", "job", "type", "organization"])[:5]
        if not any(row[9] >= rules.NAMED_MATCH for row in head_named):
            continue
        places = [
            p
            for p in sources.suggestion_candidates(tail, ["place"])[:10]
            if p[9] >= rules.NAMED_MATCH and ("rrondissement" not in p[2] or any(ch.isdigit() for ch in tail))
        ]
        if places:
            # Why: "mars" may be Mars or Marseille being typed: offer the two most populated places
            return [
                {"id": f"combo:{place[0]}", "kind": "place_search", "label": f"{head} à {place[2].split(' (')[0]}",
                 "sublabel": place[2], "vertical": None, "target": {"q": f"{head} {place[2].split(' (')[0]}"},
                 "score": rules.PLACE_SEARCH_SCORE + math.log1p(place[6]) / rules.POPULARITY_DAMPING, "match": 1.0}
                for place in sorted({p[0]: p for p in places}.values(), key=lambda p: -p[6])[:2]
            ]  # fmt: skip
    return []


def people(sources, q, profile):
    """A professional's own job seekers whose name starts like the input."""
    if profile.kind != "professional" or not profile.organization_id:
        return []
    return [
        {"id": uid, "kind": "job_seeker", "label": name, "sublabel": f"né·e en {year}", "vertical": "job_seekers",
         "target": {"q": name, "tab": "job_seekers"},
         "score": round(match + KIND_PRIOR["professional"]["job_seeker"] + rules.PERSON_BONUS, 3),
         "match": match}
        for uid, name, year, match in sources.suggested_people(q, profile.organization_id)
    ]  # fmt: skip


def grouped(items, limit):
    """Suggestions by group, the best group first, `limit` in all."""
    groups, labels = defaultdict(list), set()
    for item in sorted(items, key=lambda i: -i["score"]):
        # Why: the same organisation is often registered several times under the same name in the same town
        same = (normalize(item["label"]), item.get("sublabel"))
        if same in labels:
            continue
        labels.add(same)
        group = {"job_seeker": "job_seekers", "place_search": "searches"}.get(item["kind"]) or KINDS[item["kind"]][
            "group"
        ]
        if len(groups[group]) < GROUP_LIMITS[group] and item["match"] >= rules.SUGGESTION_MIN_MATCH:
            groups[group].append(item)
    ordered = sorted((g for g in GROUP_ORDER if groups[g]), key=lambda g: -groups[g][0]["score"])
    shown, total = [], 0
    for group in ordered:
        take = groups[group][: max(1, limit - total)]
        total += len(take)
        shown.append({"group": group, "items": take})
        if total >= limit:
            break
    return shown


def suggest_places(query, sources, limit=8):
    """Towns, départements and regions whose name starts like the input, for the field of the place."""
    q = normalize(cap(query))
    if len(q) < rules.SUGGESTION_MIN_CHARS:
        return []
    best = {}
    for sid, _, label, sublabel, _, target, popularity, history, _, match in sources.suggestion_candidates(
        q, ["place"]
    ):
        value = score(match, history, popularity, "place", "anonymous")
        if match >= rules.SUGGESTION_MIN_MATCH and (sid not in best or value > best[sid]["score"]):
            best[sid] = {"id": sid, "label": label, "sublabel": sublabel, "name": target["q"], "score": value}
    return sorted(best.values(), key=lambda p: -p["score"])[:limit]


def suggest(query, profile=None, sources=None, limit=8):
    """Grouped suggestions for a partial input: results to open (people, organisations, places) and searches to run."""
    started, profile = time.perf_counter(), profile or Profile()
    query = cap(query)
    q = normalize(query)
    if len(q) < rules.SUGGESTION_MIN_CHARS:
        return {"query": query, "groups": [], "ms": 0.0}
    items = candidates(sources, q, query, profile.kind)
    items += searches_in_a_place(sources, q, items) + people(sources, q, profile)
    return {"query": query, "groups": grouped(items, limit), "actions": match_shortcuts(query, profile.kind)[:2],
            "ms": round((time.perf_counter() - started) * 1000, 1)}  # fmt: skip
