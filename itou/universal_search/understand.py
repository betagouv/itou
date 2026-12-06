"""Understanding an input step by step: where, what for, which reference data it names, which searches answer it."""

import math
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

from rapidfuzz import fuzz, process

from itou.universal_search import rules
from itou.universal_search.pipeline import pipe
from itou.universal_search.text import normalize
from itou.universal_search.vocabulary import NOTHING, reading


TRIGGERS = {t for triggers in rules.INTENT_WORDS.values() for t in triggers}


@dataclass
class Trace:
    steps: list = field(default_factory=list)

    @contextmanager
    def step(self, name):
        started = time.perf_counter()
        yield
        self.steps.append({"step": name, "ms": round((time.perf_counter() - started) * 1000, 1)})

    @property
    def ms(self):
        return round(sum(s["ms"] for s in self.steps), 1)


def ngrams(words, max_n=5):
    return [
        (start, start + n, " ".join(words[start : start + n]))
        for n in range(min(max_n, len(words)), 0, -1)
        for start in range(len(words) - n + 1)
    ]


def detect_place(sources, words, department_alone=False):
    """Longest place mention in the query, unless it is a frequent word naming a small commune."""
    grams = ngrams(words)
    by_form = {}
    for form, entity_id, name, popularity, kind, frequency in sources.place_forms([g for _, _, g in grams]):
        by_form.setdefault(form, []).append(
            {"id": entity_id, "name": name, "popularity": popularity, "kind": kind, "frequency": frequency}
        )
    for start, end, gram in grams:
        candidates = by_form.get(gram)
        if not candidates and re.fullmatch(r"\d{5}", gram):
            candidates = [
                {"id": r[0], "name": r[1], "popularity": r[2], "kind": "city", "frequency": 0}
                for r in sources.places_by_postcode(gram)
            ]
        alone = department_alone or len(words) == 1
        if not candidates and rules.DEPARTMENT.match(gram) and (alone or end == len(words)):
            candidates = [
                {"id": r[0], "name": r[1], "popularity": r[2], "kind": "department", "frequency": 0}
                for r in sources.place_by_id("dep:" + gram.upper())
            ]
        if not candidates:
            continue
        best = max(candidates, key=lambda c: c["popularity"])
        whole = start == 0 and end == len(words)
        before = words[start - 1] if start > 0 else None
        # Why: "pas cher" is not the Cher; "couture", "jardin", "job" are words before they are small communes
        if before in rules.ADVERBS:
            continue
        small = best["popularity"] < (rules.SMALL_COMMUNE_ALONE if whole else rules.SMALL_COMMUNE_IN_PHRASE)
        if (
            end - start == 1
            and before not in rules.PREPOSITIONS
            and small
            and best["frequency"] >= rules.WORD_BEFORE_SMALL_COMMUNE
        ):
            continue
        if end - start == 1 and gram in rules.FUNCTION_WORDS and not whole:
            continue
        if (
            end - start == 1
            and not whole
            and best["frequency"] >= rules.WORD_BEFORE_TOWN
            and best["popularity"] < rules.TOWN
        ):
            continue
        rest = words[:start] + words[end:]
        if start > 0 and words[start - 1] in rules.PREPOSITIONS:
            rest = words[: start - 1] + words[end:]
        if len(rest) == 1 and rules.DEPARTMENT.match(rest[0]) and start == 0:
            rest, whole = [], True
        return {
            "text": gram,
            "ids": [c["id"] for c in candidates],
            "name": best["name"],
            "popularity": best["popularity"],
            "whole": whole,
            "rest": " ".join(rest),
        }
    return None


def read_intent(query, protected=()):
    """Intent words and the query without them nor filler words; `protected` phrases are kept whole."""
    text = re.sub(r"\b(aller|allez|rendre|se rendre) (au|a mon|a son) travail\b", "mobilite", normalize(query))
    for phrase in protected:
        text = re.sub(rf"\b{re.escape(phrase)}\b", phrase.replace(" ", " "), text)
    words = text.split(" ")
    found = {intent for intent, triggers in rules.INTENT_WORDS.items() for w in words if w in triggers}
    if "pas cher" in normalize(query):
        found.add("services")
    triggers = {t for intent in found for t in rules.INTENT_WORDS[intent]}
    # Why: while typing, a single letter at the end is the start of a word ("maisons-l"), not an article.
    kept = [
        w
        for i, w in enumerate(words)
        if w not in triggers and (w not in rules.FILLERS or i == len(words) - 1 and len(w) == 1)
    ]
    return found, " ".join(kept).replace(" ", " ")


def tsquery(text):
    words = re.findall(r"\w+", text)
    return " & ".join(words[:-1] + [words[-1] + ":*"]) if words else None


def retrieve(sources, texts, trace):
    """Candidate entities per method: {id: {method: score}}."""
    hits = {}

    def add(entity_id, method, score):
        hits.setdefault(entity_id, {})[method] = max(score, hits.get(entity_id, {}).get(method, 0))

    with trace.step("exact"):
        for entity_id in sources.exact_entities(texts):
            add(entity_id, "exact", 1.0)
    with trace.step("plein texte"):
        for text in texts:
            if query := tsquery(text):
                for entity_id, rank in sources.fulltext_entities(query):
                    add(entity_id, "fts", rank)
    with trace.step("trigrammes"):
        for text in texts:
            for entity_id, sim in sources.trigram_entities(text):
                add(entity_id, "trigram", sim)
    return hits


def closeness(candidate):
    methods = candidate["methods"]
    return max(
        1.0 if "exact" in methods else 0.0,
        candidate["similarity"],
        rules.WORD_MATCH_WEIGHT * candidate["word_similarity"] if {"fts", "trigram"} & methods.keys() else 0.0,
        rules.ALIAS_CLOSENESS if "alias" in methods else 0.0,
    )


def describe(sources, keyword, hits):
    candidates = []
    for entity_id, entity_type, kind, name, popularity, extra, sim, wsim in sources.describe(keyword, list(hits)):
        candidate = {
            "id": entity_id,
            "type": entity_type,
            "kind": kind,
            "name": name,
            "popularity": popularity,
            "extra": extra,
            "methods": hits[entity_id],
            "similarity": sim,
            "word_similarity": wsim,
        }
        candidate["closeness"] = round(closeness(candidate), 3)
        candidate["score"] = round(candidate["closeness"] + math.log10(1 + popularity) / 100, 4)
        candidates.append(candidate)
    return sorted(candidates, key=lambda c: -c["score"])


def genericity(sources, keyword):
    """How common the keyword is in service texts and job titles: a common word names a need, not an organisation."""
    words = [w for w in keyword.split() if len(w) > 2] or keyword.split()
    mentions, job_titles, organizations = sources.genericity(words, keyword)
    return {"mention_rate": mentions or 0, "job_titles": job_titles, "organizations": organizations}


def type_scores(candidates, mention, keyword, context, services, generic=None):
    scores = dict.fromkeys(rules.TYPES, 0.0)
    need_word = bool(generic) and generic["mention_rate"] >= rules.NEED_WORD_MENTIONS
    job_word = bool(generic) and generic["job_titles"] >= rules.JOB_WORD_TITLES and not need_word
    for c in candidates:
        value = c["closeness"]
        if c["type"] == "organization" and c.get("kind") != "structure_type" and (need_word or job_word):
            value = min(value, rules.STRUCTURE_CAP_FOR_COMMON_WORD)
        scores[c["type"]] = max(scores[c["type"]], value + rules.TYPE_PRIOR[c["type"]])
    if need_word:
        scores["need"] = max(scores["need"], rules.NEED_WORD_SCORE)
    if job_word:
        scores["job"] = max(scores["job"], rules.JOB_WORD_SCORE)
    if mention and mention["whole"]:
        scores["place"] = (
            rules.WHOLE_PLACE_SCORE + min(0.1, math.log10(1 + mention["popularity"]) / 60) + rules.TYPE_PRIOR["place"]
        )
    if services and services[0]["total"] >= rules.SERVICES_FOUND:
        scores["need"] = max(scores["need"], rules.SERVICES_FOUND_SCORE + rules.TYPE_PRIOR["need"])
    scores["other"] = rules.OTHER_SCORE_LONG if len(keyword.split()) >= rules.LONG_INPUT_WORDS else rules.OTHER_SCORE
    if context != "professional":
        scores["job_seeker"] = 0.0
    if context == "job_seeker":
        scores["job"] += rules.CANDIDATE_JOB_BONUS
    return {t: round(s, 3) for t, s in scores.items()}


def themes_of(candidates, services):
    values = [
        c["extra"]["value"]
        for c in candidates
        if c["type"] == "need" and c["extra"].get("value") and c["kind"] != "dora"
    ]
    counts = {}
    for service in services[:20]:
        for value in service["themes"] or []:
            counts[value] = counts.get(value, 0) + 1
    values += sorted(counts, key=lambda v: -counts[v])
    return list(dict.fromkeys(values))[:3]


def rome_of(candidates):
    codes = [c["extra"].get("rome") for c in candidates if c["type"] == "job" and c["extra"].get("rome")]
    return list(dict.fromkeys(codes))[:3]


def departments(mention):
    """Département codes of the place, to keep services nearby (La plateforme filters by distance)."""
    if not mention or any(i.startswith("reg:") for i in mention["ids"]):
        return None
    return sorted({i[4:] if i.startswith("dep:") else i[:3] if i.startswith("97") else i[:2] for i in mention["ids"]})


def find_services(state, keyword, mention=None, limit=30, any_word=False, center=None, dedupe=True, local_first=False,
                  reach_mode="any", radius=None, filters=()):  # fmt: skip
    """La plateforme's services search, kept for one version of the data: the frequent searches are the slow ones."""
    deps = tuple((None if center else departments(mention)) or ())
    args = (keyword, deps, limit, any_word, center, dedupe, local_first, reach_mode, radius, filters)
    return state.store.get_or_set(("services", state.versions, *args), lambda: state.sources.services(*args))


def analyse(state, query, context):
    """Interpretation of `query`: place, keyword, type scores, needs, ROME codes, and the current services search."""
    sources, trace, q = state.sources, Trace(), normalize(query)
    mention = None
    if q:
        with trace.step("lieu"):
            mention = detect_place(sources, q.split())
    keyword = mention["rest"] if mention and not mention["whole"] else q
    vocabulary = reading(sources, keyword) if keyword else NOTHING
    texts = [keyword, *(t for t in vocabulary["texts"] if t != keyword)]
    hits = retrieve(sources, texts, trace) if keyword else {}
    for entity_id in vocabulary["entities"]:
        hits.setdefault(entity_id, {})["alias"] = 1.0
    aliases = sources.thematic_aliases()
    if keyword in aliases:
        hits.setdefault(f"them:{aliases[keyword]}", {})["alias"] = 1.0
    with trace.step("candidats"):
        candidates = describe(sources, keyword, hits) if hits else []
    generic, services = None, []
    if keyword:
        with trace.step("généricité"):
            generic = genericity(sources, keyword)
        with trace.step("services (recherche actuelle)"):
            services = find_services(state, keyword, mention if mention and not mention["whole"] else None)
    if context != "professional":
        candidates = [c for c in candidates if c["type"] != "job_seeker"]
    scores = type_scores(candidates, mention, keyword, context, services, generic)
    primary = max(scores, key=scores.get)
    if mention and mention["whole"] and primary != "place":
        mention = None
    return {
        "query": query,
        "context": context,
        "place_mention": mention,
        "keyword": keyword,
        "primary": primary,
        "scores": scores,
        "themes": themes_of(candidates, services),
        "rome": rome_of(candidates),
        "services": services[:10],
        "generic": generic,
        "vocabulary": vocabulary,
        "structure_types": [
            {"code": c["extra"]["code"], "family": c["extra"]["family"], "name": c["name"]}
            for c in candidates
            if c.get("kind") == "structure_type" and c["closeness"] >= rules.STRUCTURE_TYPE_CLOSENESS
        ],
        "steps": trace.steps,
        "ms": trace.ms,
    }


def find_typed_place(state):
    """The place written as such in the input: a commune, a postcode, a département; never "pas cher"."""
    if not state.brick("intent_words"):
        return state
    spotted = detect_place(state.sources, normalize(state.query).split())
    if spotted and spotted["text"] in TRIGGERS | rules.FILLERS:
        spotted = None
    raw = state.query.strip()
    # Why: the input spells the place with its accents ('Mâcon', not 'maçon'): believe the place.
    if spotted and spotted["whole"] and raw != normalize(raw) and state.sources.accent_exact(spotted["ids"], raw):
        spotted["accent_exact"] = True
    return replace(state, spotted=spotted)


def protect_known_names(state):
    """Names to keep whole while the intent words are taken out ("france travail" keeps its "travail")."""
    if not state.brick("intent_words"):
        return state
    sources, spotted = state.sources, state.spotted
    # Why: filler words belong to place names ("st valery en caux"): clean around the place, not through it.
    rest = spotted["rest"] if spotted and not spotted["whole"] else normalize(state.query)
    words = rest.split()
    grams = [" ".join(words[i:j]) for i in range(len(words)) for j in range(i + 2, min(i + 4, len(words)) + 1)]
    # Why: "france travail" keeps its "travail" even inside a longer input with a misspelt town
    protected = sources.known_phrases(grams)
    others = [w for w in words if not any(w in phrase.split() for phrase in protected)]
    # Why: in "mobilité france travail" the need leads, and the name is only its context
    if others and sources.known_need(others):
        protected = []
    return replace(state, known_name=sources.known_name(rest), protected=tuple(protected))


def extract_intent(state):
    """What the person means to do ("boulot", "qui peut m'accompagner"): these words steer the searches and leave."""
    if not state.brick("intent_words"):
        return replace(state, cleaned=state.query)
    spotted = state.spotted
    if spotted and spotted["whole"]:
        return replace(state, cleaned=state.query, spotted_whole=spotted)
    if state.known_name:
        return replace(state, cleaned=state.query)
    intents, cleaned = read_intent(spotted["rest"] if spotted else state.query, state.protected)
    if spotted:
        cleaned = f"{cleaned} {spotted['text']}".strip()
    return replace(state, intents=frozenset(intents), cleaned=cleaned)


def recognize_terms(state):
    """What the keyword names in the reference data (need, job, organisation, type) and how strongly."""
    profile = state.profile
    analysis = analyse(
        state, state.cleaned or state.query, "professional" if profile.organization_id else profile.kind
    )
    if state.spotted_whole and state.spotted_whole.get("accent_exact") and not analysis["place_mention"]:
        analysis = analysis | {"place_mention": state.spotted_whole}
    return replace(state, analysis=analysis | {"job_title": state.sources.job_title(analysis["keyword"])})


def guess_misspelt_place(state):
    """A misspelt or truncated commune at the end of the input ('eiti amien', 'plie boulogne')."""
    analysis = state.analysis
    if analysis["place_mention"] or not state.brick("fuzzy_place") or state.known_name:
        return state
    words = analysis["keyword"].split()
    strong = max(v for t, v in analysis["scores"].items() if t not in ("place", "other")) >= rules.STRONG_READING
    domain = state.sources.domain_words(words)
    guesses = []
    for n in (3, 2, 1):
        if len(words) < n or len(words) == n and strong:
            continue
        gram = " ".join(words[-n:])
        if len(gram) < rules.GUESSED_PLACE_CHARS or set(gram.split()) <= domain:
            continue
        searched = re.sub(r"\bste\b", "sainte", re.sub(r"\bst\b", "saint", gram))
        # Why: a short last word is being typed ("maisons-l"); a full word ("rouge") is not the start of "Rougé".
        row = state.sources.fuzzy_place(searched, len(words[-1]) <= rules.TYPING_WORD_CHARS)
        if row and row[2] >= rules.GUESSED_PLACE_POPULARITY:
            guesses.append((row[4], row[3], -n, gram, row))
    if not guesses:
        return state
    # Why: "france travail versaille" is Versailles from "versaille" alone; the longest guess is not the best one
    *_, gram, row = max(guesses, key=lambda g: g[:3])
    rest = " ".join(words[: len(words) - len(gram.split())])
    mention = {"text": gram, "ids": [row[0]], "name": row[1], "popularity": row[2], "whole": not rest,
             "rest": rest, "guessed": True}  # fmt: skip
    # Why: the place leaves the keyword, so whether what remains is a job title is read again
    job_title = state.sources.job_title(rest)
    return replace(state, analysis=analysis | {"place_mention": mention, "keyword": rest, "job_title": job_title})


def recognize_service_category(state):
    """The keyword names a need or a public served by many organisations ("seniors", "autisme"), not one of them."""
    # Why: many services have the word, few of them from an organisation that bears it in its name
    analysis = state.analysis
    keyword, mention, generic = analysis["keyword"], analysis["place_mention"], analysis.get("generic") or {}
    # Why: `mention_rate` counts services whose text has the word itself, not the spelling variants searched
    if not keyword or generic.get("mention_rate", 0) < rules.CATEGORY_MENTIONS:
        return state
    found = find_services(state, keyword, mention if mention and not mention["whole"] else None)
    total = found[0]["total"] if found else 0
    if total < rules.CATEGORY_SERVICES or found[0]["by_named"] >= rules.CATEGORY_NAMED_SHARE * total:
        return state
    # Why: an organisation registered under exactly this name ("Inserim", "France Horizon") is what was typed
    if state.sources.names_organization([normalize(state.query), keyword]):
        return state
    return replace(state, service_category=True)


def resolve_place(sources, mention):
    """Center (commune) or départements (département) of the detected place."""
    if not mention:
        return None
    rows = sources.places(mention["ids"])
    best = next((r for r in rows if r[0] == mention["ids"][0]), rows[0]) if rows else None
    if not best:
        return None
    entity_id, name, kind, lat, lon, dep = best
    if kind == "department":
        return {"name": name, "lat": None, "lon": None, "deps": [entity_id[4:]], "code": None}
    if kind == "region":
        return {"name": name, "lat": None, "lon": None, "deps": None, "code": None}
    return {"name": name, "lat": lat, "lon": lon, "deps": None, "code": entity_id}


def home_place(sources, profile):
    """Where a signed-in user stands: their organisation's address, or a candidate's own commune."""
    if profile.organization_id:
        row = sources.organization(profile.organization_id)
        return row and {"name": row[2] or row[1], "lat": row[3], "lon": row[4], "deps": None, "org": row[1],
                        "code": row[5]}  # fmt: skip
    if profile.home_commune:
        row = sources.home_commune(profile.home_commune)
        return row and {"name": row[0], "lat": row[1], "lon": row[2], "deps": None, "org": None,
                        "code": profile.home_commune}  # fmt: skip
    return None


def choose_search_area(state):
    """Where to search: the place picked in its own field or typed, else the address of the user's organisation or
    home."""
    mention = {"ids": [state.chosen_place]} if state.chosen_place else state.analysis["place_mention"]
    place, home = resolve_place(state.sources, mention), home_place(state.sources, state.profile)
    return replace(state, place=place, home=home)


def fuzzy_types(sources, text):
    """Structure types named in the text despite typos ('mission local', 'eiti')."""
    found = []
    words = normalize(text).split()
    names = sources.structure_type_names()
    for n in (3, 2, 1):
        for i in range(len(words) - n + 1):
            gram = " ".join(words[i : i + n])
            if len(gram) < 3:
                continue
            match = process.extractOne(
                gram, names.keys(), scorer=fuzz.ratio, score_cutoff=rules.STRUCTURE_TYPE_SPELLING * 100
            )
            if match and (len(gram) > 4 or match[1] == 100):
                found.append(names[match[0]])
    return list(dict.fromkeys(found))


def build_plans(state):
    """Hypotheses (search, parameters) from the analysis of the input."""
    analysis, place, home, intents = state.analysis, state.place, state.home, state.intents
    profile, q = state.profile, normalize(state.query)
    keyword, scores = analysis["keyword"], analysis["scores"]
    where = place or home
    types = analysis["structure_types"]
    if state.brick("fuzzy_types"):
        known = {t["code"] for t in types}
        types = types + [{"code": code, "family": family} for code, family in fuzzy_types(state.sources, keyword)
                         if code not in known]  # fmt: skip
    generic = analysis.get("generic") or {}
    common_word = (
        generic.get("mention_rate", 0) >= rules.NEED_WORD_MENTIONS
        or generic.get("job_titles", 0) >= rules.JOB_WORD_TITLES
    )
    # Why: a type read inside a longer name ("SoliCycle … ACI …") must not hide that very structure; "mission locale"
    # or "aci" alone ask for every structure of the type, even if one organisation bears exactly that name
    names_more_than_a_type = keyword not in state.sources.structure_type_names()
    plans = []
    for family, vertical in (("employer", "employers"), ("prescriber", "prescribers")):
        kinds = [t["code"] for t in types if t["family"] == family]
        exact_wins = bool(kinds) and names_more_than_a_type
        plans.append({"vertical": vertical, "how": "name", "prior": scores["organization"], "common": common_word,
                      "exact_wins": exact_wins,
                      "params": {"q": q, "family": family}, "place": where, "typed_place": bool(place)})  # fmt: skip
        if keyword != q:
            plans.append({"vertical": vertical, "how": "name", "prior": scores["organization"], "common": common_word,
                          "exact_wins": exact_wins,
                          "params": {"q": keyword, "family": family}, "place": where,
                          "typed_place": bool(place)})  # fmt: skip
        if kinds:
            plans.append(
                {
                    "vertical": vertical,
                    "how": "kind",
                    "prior": max(scores["organization"], rules.STRUCTURE_TYPE_PRIOR) + rules.SURE_TYPE_BONUS,
                    "needs_place": True,
                    "sure": True,
                    "params": {"family": family, "kinds": kinds},
                    "place": where,
                }
            )
    if analysis["rome"] and scores["job"] > 0:
        # Why: "vendeuse" is a job title, "nettoyage" a trade, "yoga" only a word in a title: no place asked on a guess
        sure = (
            "employment" in intents
            or analysis.get("job_title", False)
            or generic.get("job_titles", 0) >= rules.SURE_JOB_TITLES
        )
        for how, vertical, bonus in (
            ("jobs", "job_descriptions", 0.0),
            ("jobs-employers", "employers", rules.JOBS_EMPLOYERS_OFFSET),
        ):
            plans.append({"vertical": vertical, "how": how, "prior": scores["job"] + bonus, "needs_place": True,
                          "sure": sure, "params": {"romes": analysis["rome"]}, "place": where})  # fmt: skip
    if keyword:
        plans.append(
            {
                "vertical": "services",
                "how": "services",
                "prior": max(scores["need"], rules.SERVICES_PRIOR),
                "common": common_word,
                "exact_job": scores["job"] >= rules.EXACT_JOB,
                "params": {"keyword": keyword, "any_word": state.brick("any_word"), "q": q},
                "place_mention": analysis["place_mention"] if place else None,
                "place": where,
            }
        )
    vocabulary = analysis.get("vocabulary") or {}
    # Why: a rule written by the teams ("permis b" leads to Mobilité) beats any guess when it covers the whole input
    if vocabulary.get("themes"):
        whole = keyword in vocabulary["terms"]
        plans.append(
            {
                "vertical": "services",
                "how": "themes",
                "prior": rules.WHOLE_RULE_PRIOR if whole else rules.PARTIAL_RULE_PRIOR,
                "params": {"themes": vocabulary["themes"], "q": keyword},
                "place": where,
            }
        )
    for text in vocabulary.get("texts", []):
        plans.append(
            {
                "vertical": "services",
                "how": "services",
                "prior": max(scores["need"], rules.SERVICES_PRIOR),
                "common": common_word,
                "exact_job": scores["job"] >= rules.EXACT_JOB,
                "params": {"keyword": text, "any_word": False, "q": text},
                "place_mention": analysis["place_mention"] if place else None,
                "place": where,
            }
        )
        for family, vertical in (("employer", "employers"), ("prescriber", "prescribers")):
            plans.append({"vertical": vertical, "how": "name", "prior": scores["organization"], "common": True,
                          "params": {"q": text, "family": family}, "place": where,
                          "typed_place": bool(place)})  # fmt: skip
    # Why: "SIAE" or "structure d'insertion" names the whole family of inclusive employers, not one of them
    if {"siae", "siaes"} & set(q.split()) or "structure d insertion" in q or "structures d insertion" in q:
        plans.append(
            {
                "vertical": "employers",
                "how": "kind",
                "prior": rules.SIAE_PRIOR,
                "needs_place": True,
                "sure": True,
                "params": {"family": "employer", "kinds": None},
                "place": where,
            }
        )
    if "employment" in intents and not (analysis["rome"] and scores["job"] > 0):
        plans.append(
            {
                "vertical": "employers",
                "how": "kind",
                "prior": rules.EMPLOYMENT_INTENT_PRIOR,
                "needs_place": True,
                "sure": True,
                "params": {"family": "employer", "kinds": None},
                "place": where,
            }
        )
    if "support" in intents:
        plans.append(
            {
                "vertical": "prescribers",
                "how": "kind",
                "prior": rules.SUPPORT_INTENT_PRIOR,
                "needs_place": True,
                "sure": True,
                "params": {
                    "family": "prescriber",
                    "kinds": None,
                    "authorized": True,
                    "radius": rules.AUTHORISED_PRESCRIBERS_RADIUS_KM,
                },
                "place": where,
            }
        )
    dedupe, local_first = state.brick("dedupe"), state.brick("located_first")
    # Why: a need word caps the score of the organisations that bear it, without changing how they are searched
    if state.service_category:
        plans = [p | {"need_word": True} if p["how"] == "name"
                 else p | {"everyday": True} if p["how"] == "services" and not p.get("exact_job") else p
                 for p in plans]  # fmt: skip
    for plan in plans:
        plan["prior"] += sum(rules.INTENT_BOOST[i].get(plan["vertical"], 0) for i in intents)
        if plan["how"] == "services":
            plan["params"] |= {"dedupe": dedupe, "local_first": local_first}
    # Why: without a place and with the default ranking, the analysis already ran this very search
    same = not where and not analysis["place_mention"] and dedupe and not local_first
    for plan in plans:
        if same and plan["how"] == "services" and plan["params"]["keyword"] == keyword and analysis.get("services"):
            plan["prefetched"] = analysis["services"]
    if profile.kind == "professional" and profile.organization_id:
        plans.append({"vertical": "job_seekers", "how": "job_seekers", "prior": scores["job_seeker"],
                      "params": {"q": q, "org": profile.organization_id}})  # fmt: skip
    return plans


# Everything of one kind around the place, when the page opens on that kind's tab and nothing else lists it.
AROUND = {
    "employers": {"how": "kind", "params": {"family": "employer", "kinds": None}},
    "prescribers": {"how": "kind", "params": {"family": "prescriber", "kinds": None, "authorized": True}},
    "job_descriptions": {"how": "jobs", "params": {"romes": None}},
    "services": {"how": "themes", "params": {"themes": None, "q": ""}},
}


def around(state):
    where = state.place or state.home
    return [{"vertical": state.focus, "prior": rules.SELECTOR_PRIOR, "needs_place": True, "place": where}
            | AROUND[state.focus]]  # fmt: skip


# The filters of the services, passed on as they are chosen.
SERVICE_FILTERS = ("reception", "criteria", "publics", "service_kinds", "categories")


def apply_filters(plan, state):
    """The filters chosen on the page narrow the searches they concern: radius, kinds of structures, job domains,
    and for the services how they are met, what they cost, whom they are for."""
    params = dict(plan["params"])
    if (radius := state.filter("distance")) and plan["how"] in ("kind", "jobs", "jobs-employers"):
        params |= {"radius": radius, "chosen_radius": True}
    if plan["vertical"] == "services":
        chosen = tuple((name, value) for name, value in state.filters if name in SERVICE_FILTERS)
        params |= {"service_filters": chosen} | ({"radius": radius} if radius else {})
        if chosen or radius:
            # Why: the analysis ran the search without the filters
            plan = {key: value for key, value in plan.items() if key != "prefetched"}
    if (kinds := state.filter("kinds")) and plan["vertical"] in ("employers", "job_descriptions"):
        params[("kinds" if plan["how"] == "kind" else "kinds_filter")] = list(kinds)
    if (domains := state.filter("domains")) and plan["how"] in ("jobs", "jobs-employers"):
        params["domains"] = list(domains)
    return plan | {"params": params}


def plan_searches(state):
    """The searches to run: around a place typed alone, a selector; otherwise every hypothesis of the analysis.
    A page opened on one kind's tab (employers, say) needs no selector, and lists that kind around when no
    hypothesis is of that kind."""
    analysis, intents = state.analysis, state.intents
    if analysis["place_mention"] and analysis["place_mention"]["whole"] and not intents:
        plans = [
            {"vertical": v, "how": "kind", "prior": rules.SELECTOR_PRIOR, "params": {"family": f, "kinds": None,
             "authorized": True if f == "prescriber" else None}, "place": state.place}
            for v, f in (("employers", "employer"), ("prescribers", "prescriber"))
        ]  # fmt: skip
        outcome, facets = (None, None) if state.focus else ("selector", state.sources.facets(state.place))
    else:
        plans, outcome, facets = build_plans(state), None, None
    if state.focus and not any(p["vertical"] == state.focus for p in plans):
        plans = [*plans, *around(state)]
    plans = [apply_filters(p, state) for p in plans]
    plans = [p for p in plans if not p.get("needs_place") or p.get("place")] + [
        {**p, "missing_place": True} for p in plans if p.get("needs_place") and not p.get("place")
    ]
    return replace(state, plans=tuple(plans), outcome=outcome, facets=facets)


STEPS = (
    find_typed_place,
    protect_known_names,
    extract_intent,
    recognize_terms,
    guess_misspelt_place,
    recognize_service_category,
    choose_search_area,
    plan_searches,
)


def understand(state, steps=STEPS):
    """The input through every step, in order: each one returns what it adds to the state."""
    return pipe(state, *steps)
