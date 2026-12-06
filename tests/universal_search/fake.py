"""A source of reference and live data held in memory, for testing the core without a database."""

from types import SimpleNamespace


NOTHING = {
    "versions": lambda: ("test",),
    "place_forms": lambda forms: [],
    "places_by_postcode": lambda code: [],
    "place_by_id": lambda entity_id: [],
    "exact_entities": lambda texts: [],
    "fulltext_entities": lambda query: [],
    "trigram_entities": lambda text: [],
    "describe": lambda keyword, ids: [],
    "genericity": lambda words, keyword: (0, 0, 0),
    "services": lambda keyword, deps, limit, any_word, center, dedupe, local_first, reach_mode, radius, filters: [],
    "vocabulary_rules": lambda grams: {},
    "known_name": lambda text: False,
    "known_phrases": lambda grams: [],
    "known_need": lambda words: False,
    "accent_exact": lambda ids, raw: False,
    "job_title": lambda keyword: False,
    "domain_words": lambda words: set(),
    "fuzzy_place": lambda text, typing: None,
    "places": lambda ids: [],
    "home_commune": lambda commune_id: None,
    "organization": lambda organization_id: None,
    "facets": lambda place: None,
    "structure_type_names": lambda: {},
    "thematic_aliases": lambda: {},
    "services_by_themes": lambda themes, keyword, lat, lon, deps, code, reach_mode, radius, filters: [],
    "named_organizations": lambda text, family, common, lat, lon, deps, near_only, kinds=None: [],
    "nearby_organizations": lambda family, kinds, authorized, radius, lat, lon, deps: [],
    "employers_for_jobs": lambda romes, radius, lat, lon, deps, kinds=None, domains=None: [],
    "job_descriptions": lambda romes, radius, lat, lon, deps, kinds=None, domains=None: [],
    "people": lambda text, organization_id: [],
    "names_organization": lambda texts: False,
    "is_network": lambda text: False,
    "suggestion_candidates": lambda text, kinds=None: [],
    "suggested_people": lambda text, organization_id: [],
    "near_spellings": lambda keyword: [],
    "named": lambda text: False,
    "department_of": lambda commune_id: None,
    "neighbour_needs": lambda theme_ids: [],
}


def fake_sources(**overrides):
    """Sources that know nothing, except what the test gives them."""
    unknown = set(overrides) - set(NOTHING)
    assert not unknown, f"not a source method: {unknown}"
    return SimpleNamespace(**(NOTHING | overrides))


LYON = ("lyon", "69123", "Lyon", 520_000, "city", 0.0)
PLACES = {
    "lyon": (LYON, ("69123", "Lyon", "city", 45.76, 4.83, "69")),
    "paris": (("paris", "75056", "Paris", 2_100_000, "city", 0.0), ("75056", "Paris", "city", 48.86, 2.35, "75")),
}


def with_places(**overrides):
    """Sources that know Lyon and Paris, and whatever the test adds."""
    return fake_sources(
        place_forms=lambda forms: [PLACES[f][0] for f in forms if f in PLACES],
        places=lambda ids: [row for _, row in PLACES.values() if row[0] in ids],
        **overrides,
    )
