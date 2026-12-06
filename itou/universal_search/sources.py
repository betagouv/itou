"""What the universal search asks of the data, answered from les-emplois' database: every SQL query lives here."""

# Why: every ordering cut by a LIMIT ends on a unique column, so that the same input always gives the same results

import itertools
import json
import re
from contextvars import ContextVar
from functools import cache

from django.db import connection, transaction
from django.utils.text import slugify

from itou.insertion.search import MULTI_WORD_PREFIX, THEMATIC_ALIASES
from itou.universal_search.index import STRUCTURE_TYPE_ALIASES, UNSAFE_CODES, structure_type_entities
from itou.universal_search.rules import NEAR_KM, NETWORK_DEPARTMENTS, RADIUS_KM
from itou.universal_search.text import normalize


# Why: the preview shows a rule's effect before it is saved; only the analysis, run in the caller's thread, reads it
draft = ContextVar("draft", default=None)
previews = itertools.count()
FACET_KEYS = ("services", "employers", "job_descriptions", "prescribers")
POINT = "ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326)::geography"
SET_THRESHOLD = "SELECT set_config(%s, %s, true)"
DEFAULT_THRESHOLDS = {"similarity_threshold": 0.3, "word_similarity_threshold": 0.6}

PLACE_FORMS = """
SELECT f.form, e.id, e.name, e.popularity, e.kind,
       coalesce((SELECT per_10k FROM universal_search_mentionfrequency
                 WHERE stem = (ts_lexize('french_stem', unaccent(f.form)))[1]), 0) AS frequency
FROM universal_search_entityform f JOIN universal_search_entity e ON e.id = f.entity_id
WHERE e.type = 'place' AND f.form = ANY(%(forms)s)
"""
PLACES_BY_POSTCODE = """
SELECT id, name, popularity FROM universal_search_entity WHERE type = 'place' AND extra->'postcodes' ? %(code)s
"""
PLACE_BY_ID = "SELECT id, name, popularity FROM universal_search_entity WHERE id = %(id)s"
EXACT = "SELECT entity_id FROM universal_search_entityform WHERE form = ANY(%(texts)s)"
FULLTEXT = """
SELECT id, rank FROM (
    SELECT id, ts_rank_cd(search, q, 1) AS rank,
           row_number() OVER (PARTITION BY type ORDER BY ts_rank_cd(search, q, 1) DESC, popularity DESC, id) AS n
    FROM universal_search_entity, to_tsquery('french_unaccent', %(q)s) q
    WHERE search @@ q AND type <> 'place'
) ranked WHERE n <= 15
"""
TRIGRAM = """
SELECT id, sim FROM (
    SELECT id, word_similarity(%(t)s, norm) AS sim,
           row_number() OVER (PARTITION BY type ORDER BY word_similarity(%(t)s, norm) DESC, popularity DESC, id) AS n
    FROM universal_search_entity WHERE %(t)s <%% norm AND type <> 'place'
) ranked WHERE n <= 15
"""
DESCRIBE = """
SELECT id, type, kind, name, popularity, extra, similarity(%(k)s, norm), word_similarity(%(k)s, norm)
FROM universal_search_entity WHERE id = ANY(%(ids)s)
"""
GENERICITY = """
SELECT
    (SELECT min(coalesce((SELECT per_10k FROM universal_search_mentionfrequency
                          WHERE stem = (ts_lexize('french_stem', unaccent(w)))[1]), 0))
     FROM unnest(%(words)s::text[]) w) AS mention_rate,
    (SELECT count(*) FROM (SELECT 1 FROM universal_search_entity WHERE type = 'job'
                           AND search @@ plainto_tsquery('french_unaccent', %(k)s) LIMIT 200) m) AS job_titles,
    (SELECT count(*) FROM (SELECT 1 FROM universal_search_entity WHERE type = 'organization'
                           AND search @@ plainto_tsquery('french_unaccent', %(k)s) LIMIT 2000) s) AS organizations
"""
# Why: a service is open to the people of a town, of its département or EPCI, or of the whole country
ELIGIBLE = """
CROSS JOIN (
    SELECT ARRAY[%(code)s::text,
                 CASE WHEN %(code)s LIKE '97%%' THEN left(%(code)s, 3) ELSE left(%(code)s, 2) END,
                 (SELECT siren_epci FROM cities_city WHERE code_insee = %(code)s), 'france'] AS codes
) AS eligible
"""
ELIGIBLE_THERE = (
    "(%(code)s::text IS NULL OR s.eligibility_zones::text[] && eligible.codes OR s.eligibility_zones = '{}')"
)
RECEIVED = """EXISTS (SELECT 1 FROM insertion_service_receptions link
                   JOIN insertion_genericreferenceitem r ON r.id = link.genericreferenceitem_id
                   WHERE link.service_id = s.id AND r.value = '{}')"""
IN_PERSON, REMOTE = RECEIVED.format("en-presentiel"), RECEIVED.format("a-distance")
NEARBY = f"(s.city <> '' AND coalesce(ST_DWithin(s.coordinates, {POINT}, %(reach)s * 1000), false))"
# Why: around a town, the services met there in person, then those followed remotely by the people living there
# (the whole country's among them); without a town, the services met in person, followed remotely, or any
REACH = f"""
AND CASE %(reach_mode)s
    WHEN 'in_person' THEN {IN_PERSON} AND (%(lat)s::float IS NULL OR {ELIGIBLE_THERE} AND {NEARBY})
    WHEN 'remote' THEN {REMOTE} AND (%(lat)s::float IS NULL OR {ELIGIBLE_THERE} AND NOT ({IN_PERSON} AND {NEARBY}))
    ELSE true
END
"""
# The filters of the services: what they cost, whom they are for, what they ask, their type and their thematics.
SERVICE_FILTERS = """
AND (NOT %(free)s OR EXISTS (SELECT 1 FROM insertion_genericreferenceitem fee
                             WHERE fee.id = s.fee_id AND fee.value = 'gratuit'))
AND (NOT %(no_conditions)s OR s.access_conditions_di = '')
AND (%(publics)s::text[] IS NULL
     OR EXISTS (SELECT 1 FROM insertion_service_publics link
                JOIN insertion_genericreferenceitem p ON p.id = link.genericreferenceitem_id
                WHERE link.service_id = s.id AND (p.value = ANY(%(publics)s) OR p.value = 'tous-publics')))
AND (%(service_kinds)s::text[] IS NULL
     OR EXISTS (SELECT 1 FROM insertion_genericreferenceitem k
                WHERE k.id = s.kind_id AND k.value = ANY(%(service_kinds)s)))
AND (%(categories)s::text[] IS NULL
     OR EXISTS (SELECT 1 FROM insertion_service_thematics link
                JOIN insertion_genericreferenceitem t ON t.id = link.genericreferenceitem_id
                WHERE link.service_id = s.id AND split_part(t.value, '--', 1) = ANY(%(categories)s)))
"""
# Same ranking as ServiceQuerySet.search, with what the universal search needs besides: how many services match,
# how many come from an organisation named like the input, one service per organisation, the départements typed.
SERVICES = f"""
SELECT id, name, structure_name, themes, commune, rank, total, distance, by_named FROM (
    SELECT DISTINCT ON (same) * FROM (
        SELECT * FROM (
            SELECT *, count(*) OVER () AS total,
                   -- Why: "adie" finds the services of Adie, "autisme" the services of many organisations about autism
                   count(*) FILTER (WHERE unaccent(structure_name) ILIKE '%%' || %(name)s || '%%') OVER () AS by_named,
                   (%(local_first)s AND located) AS local,
                   CASE WHEN %(dedupe)s THEN lower(name) || '|' || lower(coalesce(structure_name, '')) ELSE id END
                       AS same,
                   CASE WHEN %(lat)s::float IS NULL THEN round(rank * 10) END AS relevance,
                   CASE WHEN %(lat)s::float IS NULL THEN score_qualite END AS quality,
                   -- Why: La plateforme's distance score; a remote service beyond reach counts as half-way
                   CASE WHEN %(lat)s::float IS NOT NULL
                        THEN 0.5 * (CASE WHEN distance <= %(reach)s THEN 1 - distance / %(reach)s ELSE 0.5 END)
                             + 0.5 * rank END AS blend
            FROM (
                SELECT s.uid AS id, s.name, st.name AS structure_name, s.city AS commune, s.score_qualite,
                       s.coordinates IS NOT NULL AS located,
                       ARRAY(SELECT t.value FROM insertion_service_thematics link
                             JOIN insertion_genericreferenceitem t ON t.id = link.genericreferenceitem_id
                             WHERE link.service_id = s.id ORDER BY t.value) AS themes,
                       round(greatest(ts_rank_cd(s.search_vector, q.query, 32),
                                      coalesce(ts_rank_cd(s.search_vector, whole.query, 32), 0))::numeric, 2)::float
                           AS rank,
                       CASE WHEN %(lat)s::float IS NOT NULL THEN ST_Distance(s.coordinates, {POINT}) / 1000 END
                           AS distance
                FROM insertion_service s
                JOIN insertion_structure st ON st.id = s.structure_id
                LEFT JOIN cities_city c ON c.id = s.insee_city_id
                CROSS JOIN (
                    SELECT to_tsquery('simple', (
                        SELECT string_agg('(' || concat_ws('|', quote_literal(lexeme), expansion.variants) || ')',
                                          %(joiner)s)
                        FROM unnest(tsvector_to_array(to_tsvector('french_unaccent', %(k)s))) AS lexeme
                        LEFT JOIN insertion_wordfrequency AS common_word
                            ON common_word.stem = lexeme AND common_word.service_count >= 100
                        CROSS JOIN LATERAL (
                            SELECT string_agg(quote_literal(closest.stem), '|') AS variants
                            FROM (
                                SELECT stem FROM insertion_wordfrequency
                                WHERE common_word.stem IS NULL AND length(lexeme) >= 4 AND stem %% lexeme
                                ORDER BY similarity(stem, lexeme) + 0.05 * ln(service_count + 1) DESC, stem
                                LIMIT 4
                            ) AS closest
                        ) AS expansion
                    )) AS query
                ) AS q
                -- Why: "aide alimentaire" also searched as one expression, through the multi-word aliases
                CROSS JOIN (
                    SELECT CASE WHEN %(multi)s::text IS NULL THEN NULL ELSE to_tsquery('simple', %(multi)s) END
                        AS query
                ) AS whole
                {ELIGIBLE}
                WHERE s.is_active AND q.query IS NOT NULL
                  AND (s.search_vector @@ q.query OR whole.query IS NOT NULL AND s.search_vector @@ whole.query)
                  AND (%(deps)s::text[] IS NULL OR c.code_insee IS NULL OR left(c.code_insee, 2) = ANY(%(deps)s)
                       OR left(c.code_insee, 3) = ANY(%(deps)s))
                  {REACH}
                  {SERVICE_FILTERS}
            ) AS matched
        ) AS ranked
        ORDER BY local DESC, relevance DESC NULLS LAST, quality DESC NULLS LAST, blend DESC NULLS LAST, id
        LIMIT 300
    ) AS best
    ORDER BY same, local DESC, relevance DESC NULLS LAST, quality DESC NULLS LAST, blend DESC NULLS LAST, id
) AS shown
ORDER BY local DESC, relevance DESC NULLS LAST, quality DESC NULLS LAST, blend DESC NULLS LAST, id
LIMIT %(limit)s
"""
SERVICES_BY_THEMES = f"""
SELECT id, name, structure_name, commune, distance, total, themes FROM (
    SELECT DISTINCT ON (lower(s.name), lower(st.name))
           s.uid AS id, s.name, st.name AS structure_name, s.city AS commune, s.score_qualite,
           ARRAY(SELECT t.value FROM insertion_service_thematics link
                 JOIN insertion_genericreferenceitem t ON t.id = link.genericreferenceitem_id
                 WHERE link.service_id = s.id ORDER BY t.value) AS themes,
           count(*) OVER () AS total,
           round(word_similarity(%(k)s, lower(unaccent(s.name)))::numeric, 1) AS named,
           s.coordinates IS NOT NULL AS located,
           CASE WHEN %(lat)s::float IS NULL THEN NULL ELSE ST_Distance(s.coordinates, {POINT}) / 1000 END AS distance
    FROM insertion_service s
    JOIN insertion_structure st ON st.id = s.structure_id
    LEFT JOIN cities_city c ON c.id = s.insee_city_id
    {ELIGIBLE}
    WHERE s.is_active
      AND (%(themes)s::text[] IS NULL
           OR EXISTS (SELECT 1 FROM insertion_service_thematics link
                      JOIN insertion_genericreferenceitem t ON t.id = link.genericreferenceitem_id
                      WHERE link.service_id = s.id AND (t.value = ANY(%(themes)s)
                                                        OR split_part(t.value, '--', 1) = ANY(%(themes)s))))
      AND (%(deps)s::text[] IS NULL OR left(c.code_insee, 2) = ANY(%(deps)s) OR left(c.code_insee, 3) = ANY(%(deps)s))
      {REACH}
      {SERVICE_FILTERS}
    ORDER BY lower(s.name), lower(st.name), s.uid
) deduplicated
-- Why: a service that says what was typed comes first, then the nearest
ORDER BY located DESC, named DESC, distance NULLS LAST, score_qualite DESC NULLS LAST, id
LIMIT 10
"""
PLACE = """
SELECT id, name, kind, (extra->'center'->>1)::float, (extra->'center'->>0)::float, extra->>'departement'
FROM universal_search_entity WHERE id = ANY(%(ids)s)
"""
NAMED_ORGANIZATIONS = f"""
SELECT id, kind, name, city,
       CASE WHEN %(common)s THEN similarity(norm, %(q)s)
            ELSE greatest(similarity(norm, %(q)s), 0.9 * word_similarity(%(q)s, norm)) END AS strength,
       CASE WHEN %(lat)s::float IS NULL THEN NULL ELSE ST_Distance(coords, {POINT}) / 1000 END AS distance
FROM universal_search_organization
WHERE family = %(family)s AND (search @@ plainto_tsquery('french_unaccent', %(q)s) OR %(q)s <%% norm)
  AND (%(kinds)s::text[] IS NULL OR kind = ANY(%(kinds)s))
  AND (NOT %(near_only)s OR ST_DWithin(coords, {POINT}, %(near)s * 1000))
-- Why: around a known point, the structures nearby come first, the best-named next
ORDER BY (%(lat)s::float IS NOT NULL AND ST_DWithin(coords, {POINT}, %(near)s * 1000)) DESC,
         strength DESC, distance NULLS LAST, popularity DESC, id
LIMIT 10
"""
# Why: "croix rouge", "cpam", "mission locale" name a network present everywhere: without a place, ask for one
NETWORK = """
SELECT count(DISTINCT department) >= %(departments)s FROM universal_search_organization
WHERE ' ' || norm || ' ' LIKE '%% ' || %(q)s || ' %%'
"""
NEARBY_ORGANIZATIONS = f"""
SELECT id, kind, name, city, 0.0::float AS strength, ST_Distance(coords, {POINT}) / 1000 AS distance
FROM universal_search_organization
WHERE family = %(family)s AND (%(kinds)s::text[] IS NULL OR kind = ANY(%(kinds)s))
  AND (%(authorized)s::boolean IS NULL OR authorized = %(authorized)s)
  AND (%(lat)s::float IS NULL OR ST_DWithin(coords, {POINT}, %(radius)s * 1000))
  AND (%(deps)s::text[] IS NULL OR department = ANY(%(deps)s))
ORDER BY distance NULLS LAST, popularity DESC, id
LIMIT 10
"""
# Open job descriptions as La plateforme shows them: active, from an active and searchable company (the employers
# of the organisations' index) that takes applications.
OPEN_JOBS = """
SELECT jd.id, a.rome_id AS rome, coalesce(loc.coords, co.coords) AS coords, o.id AS org_id, o.department
FROM companies_jobdescription jd
JOIN jobs_appellation a ON a.code = jd.appellation_id
JOIN companies_company co ON co.id = jd.company_id
JOIN universal_search_organization o ON o.id = 'siae:' || co.id
LEFT JOIN cities_city loc ON loc.id = jd.location_id
WHERE jd.is_active AND NOT co.block_job_applications
"""
EMPLOYERS_FOR_JOBS = f"""
SELECT o.id, o.kind, o.name, o.city, count(*)::float AS strength, min(ST_Distance(j.coords, {POINT}) / 1000)
FROM ({OPEN_JOBS}) AS j JOIN universal_search_organization o ON o.id = j.org_id
WHERE (%(romes)s::text[] IS NULL OR j.rome = ANY(%(romes)s))
  AND (%(kinds)s::text[] IS NULL OR o.kind = ANY(%(kinds)s))
  AND (%(domains)s::text[] IS NULL OR left(j.rome, 1) = ANY(%(domains)s))
  AND (%(lat)s::float IS NULL OR ST_DWithin(j.coords, {POINT}, %(radius)s * 1000))
  AND (%(deps)s::text[] IS NULL OR j.department = ANY(%(deps)s))
GROUP BY o.id ORDER BY 6 NULLS LAST, 5 DESC, 1
LIMIT 10
"""
JOB_DESCRIPTIONS = f"""
SELECT j.id::text, j.rome, r.name, o.name, o.city, ST_Distance(j.coords, {POINT}) / 1000 AS distance
FROM ({OPEN_JOBS}) AS j
JOIN universal_search_organization o ON o.id = j.org_id
JOIN jobs_rome r ON r.code = j.rome
WHERE (%(romes)s::text[] IS NULL OR j.rome = ANY(%(romes)s))
  AND (%(kinds)s::text[] IS NULL OR o.kind = ANY(%(kinds)s))
  AND (%(domains)s::text[] IS NULL OR left(j.rome, 1) = ANY(%(domains)s))
  AND (%(lat)s::float IS NULL OR ST_DWithin(j.coords, {POINT}, %(radius)s * 1000))
  AND (%(deps)s::text[] IS NULL OR j.department = ANY(%(deps)s))
ORDER BY distance NULLS LAST, j.id
LIMIT 10
"""
# A professional's own job seekers: those their organisation follows, as in the list of job seekers.
FOLLOWED = """
SELECT u.public_id::text AS id, u.first_name, u.last_name, p.birthdate,
       unaccent(lower(u.first_name || ' ' || u.last_name)) AS norm
FROM users_user u LEFT JOIN users_jobseekerprofile p ON p.user_id = u.id
WHERE u.kind = 'job_seeker' AND u.is_active AND EXISTS (
    SELECT 1 FROM users_jobseekerassignment a
    WHERE a.job_seeker_id = u.id AND a.ended_at IS NULL
      AND (a.prescriber_organization_id = %(prescriber)s OR a.company_id = %(company)s))
"""
PEOPLE = f"""
SELECT id, first_name || ' ' || last_name, greatest(similarity(norm, %(q)s), word_similarity(%(q)s, norm)) AS strength
FROM ({FOLLOWED}) AS followed WHERE norm %% %(q)s OR %(q)s <%% norm
ORDER BY strength DESC, id
LIMIT 10
"""
SUGGESTED_PEOPLE = f"""
SELECT id, first_name || ' ' || last_name, extract(year FROM birthdate)::int,
       CASE WHEN norm LIKE %(q)s || '%%' OR unaccent(lower(last_name)) LIKE %(q)s || '%%' THEN 1.0
            ELSE greatest(similarity(norm, %(q)s), word_similarity(%(q)s, norm)) END AS match
FROM ({FOLLOWED}) AS followed
WHERE norm LIKE %(q)s || '%%' OR norm LIKE '%% ' || %(q)s || '%%' OR %(q)s <%% norm
ORDER BY match DESC, last_name, id
LIMIT 3
"""
# Why: intent words are also parts of names ("france travail", "pole emploi"): a known name is left whole.
KNOWN_NAME = """
SELECT EXISTS (SELECT 1 FROM universal_search_entityform f JOIN universal_search_entity e ON e.id = f.entity_id
               WHERE f.form = %(q)s AND e.type IN ('organization', 'job', 'need'))
"""
KNOWN_PHRASES = """
SELECT DISTINCT f.form FROM universal_search_entityform f JOIN universal_search_entity e ON e.id = f.entity_id
WHERE f.form = ANY(%(grams)s) AND e.type IN ('organization', 'job', 'need')
"""
# Why: small words come and go ("agent entretien", "agent d'entretien"): compare job titles without them
JOB_TITLE = """
SELECT EXISTS (
    SELECT 1
    FROM (SELECT regexp_replace(' ' || %(k)s || ' ', ' (d|de|du|des|l|la|le|les|a|au|aux|en|et|pour)(?= )', '', 'g')
              AS k) AS typed,
         universal_search_entityform f JOIN universal_search_entity e ON e.id = f.entity_id
    WHERE e.type = 'job' AND f.form LIKE split_part(%(k)s, ' ', 1) || '%%'
      AND regexp_replace(' ' || f.form || ' ', ' (d|de|du|des|l|la|le|les|a|au|aux|en|et|pour)(?= )', '', 'g')
          LIKE typed.k || '%%'
)
"""
KNOWN_NEED = """
SELECT EXISTS (SELECT 1 FROM universal_search_entityform f JOIN universal_search_entity e ON e.id = f.entity_id
               WHERE f.form = ANY(%(words)s) AND e.type IN ('job', 'need'))
"""
ACCENT_EXACT = """
SELECT EXISTS (SELECT 1 FROM universal_search_entity WHERE id = ANY(%(ids)s)
               AND lower(replace(name, '-', ' ')) = lower(replace(%(raw)s, '-', ' ')))
"""
FUZZY_PLACE = """
SELECT id, name, popularity, similarity(norm, %(g)s) AS sim, norm LIKE %(g)s || '%%' AS prefix
FROM universal_search_entity
WHERE type = 'place' AND kind = 'city'
  AND (norm %% %(g)s OR norm LIKE %(g)s || ' %%' OR %(typing)s AND norm LIKE %(g)s || '%%')
ORDER BY (norm LIKE %(g)s || '%%') DESC, similarity(norm, %(g)s) + ln(popularity + 1) / 10 DESC, id
LIMIT 1
"""
# Why: "santé", "langue", "hébergement" are words of the domain, not misspellings of Santes, Langueux, L'Herbergement
DOMAIN_WORDS = """
SELECT w FROM unnest(%(words)s::text[]) w
WHERE EXISTS (SELECT 1 FROM universal_search_entity
              WHERE type IN ('job', 'need') AND search @@ plainto_tsquery('french_unaccent', w))
"""
CITY = "SELECT name, ST_Y(coords::geometry), ST_X(coords::geometry) FROM cities_city WHERE code_insee = %(code)s"
COMPANY = """
SELECT co.id, coalesce(nullif(co.brand, ''), co.name), co.city, ST_Y(co.coords::geometry), ST_X(co.coords::geometry),
       c.code_insee
FROM companies_company co LEFT JOIN cities_city c ON c.id = co.insee_city_id WHERE co.id = %(pk)s
"""
PRESCRIBER = """
SELECT o.id, o.name, o.city, ST_Y(o.coords::geometry), ST_X(o.coords::geometry), c.code_insee
FROM prescribers_prescriberorganization o LEFT JOIN cities_city c ON c.id = o.insee_city_id WHERE o.id = %(pk)s
"""
FACETS = f"""
SELECT
    (SELECT count(*) FROM insertion_service
     WHERE is_active AND ST_DWithin(coordinates, {POINT}, %(r_services)s * 1000)) AS services,
    (SELECT count(*) FROM universal_search_organization WHERE family = 'employer'
     AND ST_DWithin(coords, {POINT}, %(r_employers)s * 1000)) AS employers,
    (SELECT count(*) FROM ({OPEN_JOBS}) j WHERE ST_DWithin(j.coords, {POINT}, %(r_job_descriptions)s * 1000))
        AS job_descriptions,
    (SELECT count(*) FROM universal_search_organization WHERE family = 'prescriber' AND authorized
     AND ST_DWithin(coords, {POINT}, %(r_prescribers)s * 1000)) AS prescribers
"""
FACETS_BY_DEPARTMENT = f"""
SELECT
    (SELECT count(*) FROM insertion_service s JOIN cities_city c ON c.id = s.insee_city_id
     WHERE s.is_active AND left(c.code_insee, length(%(dep)s)) = %(dep)s) AS services,
    (SELECT count(*) FROM universal_search_organization WHERE family = 'employer' AND department = %(dep)s)
        AS employers,
    (SELECT count(*) FROM ({OPEN_JOBS}) j WHERE j.department = %(dep)s) AS job_descriptions,
    (SELECT count(*) FROM universal_search_organization WHERE family = 'prescriber' AND authorized
     AND department = %(dep)s) AS prescribers
"""
VERSIONS = """
SELECT (SELECT array_agg(source || '@' || loaded_at ORDER BY source) FROM universal_search_dataversion),
       (SELECT max(id) FROM universal_search_vocabularyhistory)
"""
CANDIDATES = """
SELECT s.id, s.kind, s.label, s.sublabel, s.vertical, s.target, s.popularity, s.history, f.form,
       CASE WHEN f.form = %(q)s THEN 1.0
            WHEN f.form LIKE %(q)s || '%%' THEN 0.9
            -- Why: "solicycle etudes et chantiers" names "SoliCycle Paris - ACI … - Etudes et Chantiers IDF"
            WHEN length(%(q)s) >= 3
                 AND (SELECT bool_and(' ' || f.form LIKE '%% ' || w || '%%') FROM unnest(%(words)s::text[]) w) THEN 0.7
            ELSE 0.8 * similarity(f.form, %(q)s) END AS match
FROM universal_search_suggestionform f JOIN universal_search_suggestion s ON s.id = f.suggestion_id
WHERE (f.form LIKE %(q)s || '%%' OR ({every_word}) OR (length(%(q)s) >= 4 AND f.form %% %(q)s))
  AND (%(kinds)s::text[] IS NULL OR s.kind = ANY(%(kinds)s))
ORDER BY match DESC, s.history DESC, s.popularity DESC, s.id, f.form
LIMIT 200
"""
# Why: "wimmov" or "weemoov" for Wimoov, "larbreapain" for L'Arbre à pain: names are misspelt, typed by ear
# or without their spaces; the sound alone is too loose, so it must also be a couple of letters away
NEAR_SPELLINGS = """
SELECT label, q FROM (
    SELECT DISTINCT ON (s.target->>'q') s.label, s.target->>'q' AS q, s.history,
           greatest(similarity(f.form, %(k)s), similarity(replace(f.form, ' ', ''), %(compact)s)) AS sim
    FROM universal_search_suggestionform f JOIN universal_search_suggestion s ON s.id = f.suggestion_id
    WHERE (f.form %% %(k)s OR replace(f.form, ' ', '') %% %(compact)s
           OR f.sound = dmetaphone(%(compact)s) AND levenshtein(left(replace(f.form, ' ', ''), 255), %(compact)s)
              <= greatest(2, length(%(compact)s) / 4))
      AND f.form <> %(k)s AND s.kind <> 'place'
    ORDER BY s.target->>'q', sim DESC, s.id
) near
ORDER BY sim DESC, history DESC, q
LIMIT 3
"""
NEIGHBOURS = """
SELECT sibling.name FROM universal_search_entity theme
JOIN universal_search_entity sibling
  ON sibling.extra->>'categorie' = theme.extra->>'categorie' AND sibling.id <> theme.id
WHERE theme.id = ANY(%(ids)s) AND sibling.kind = 'theme'
ORDER BY sibling.popularity DESC, sibling.id
LIMIT 3
"""
NAMED = """
SELECT EXISTS (SELECT 1 FROM universal_search_suggestionform f
               JOIN universal_search_suggestion s ON s.id = f.suggestion_id
               WHERE f.form = %(k)s AND s.kind <> 'place')
"""
NAMES_ORGANIZATION = "SELECT EXISTS (SELECT 1 FROM universal_search_organization WHERE norm = ANY(%(texts)s))"
RULES = "SELECT term, targets FROM universal_search_vocabularyrule WHERE term = ANY(%(grams)s)"
DEPARTMENT_OF = "SELECT extra->>'departement' FROM universal_search_entity WHERE id = %(id)s"


@cache
def structure_type_names():
    """Every way to write a structure type (code, label, aliases), normalized, with its code and family."""
    names = {}
    for entity in structure_type_entities():
        code, family = entity["extra"]["code"], entity["extra"]["family"]
        label = re.sub(r"\s*\(.*?\)|\s+-\s.*$", "", entity["name"])
        aliases = STRUCTURE_TYPE_ALIASES.get(code, []) + ([] if code in UNSAFE_CODES else [code])
        for form in {label, *aliases}:
            names[normalize(form)] = (code, family)
    return names


@cache
def thematic_aliases():
    """La plateforme's aliases of its needs ("cv", "fle"), normalized, with the need they lead to."""
    return {normalize(alias): value for value, aliases in THEMATIC_ALIASES.items() for alias in aliases}


def reach_params(lat, lon, code, reach_mode, radius, filters):
    """Where the services are searched (around a point, met in person or remotely) and the filters chosen."""
    chosen = dict(filters)
    return {
        "lat": lat,
        "lon": lon,
        "code": code,
        "reach_mode": reach_mode,
        "reach": radius or RADIUS_KM["services"],
        "free": "free" in (chosen.get("criteria") or ()),
        "no_conditions": "no_conditions" in (chosen.get("criteria") or ()),
        **{
            name: list(chosen[name]) if chosen.get(name) else None
            for name in ("publics", "service_kinds", "categories")
        },
    }


def organization_keys(organization_id):
    """The prescriber or company primary key behind "presc:12" or "siae:34"."""
    family, _, pk = (organization_id or "").partition(":")
    return {"prescriber": int(pk) if family == "presc" else None, "company": int(pk) if family == "siae" else None}


class DatabaseSources:
    """What the search asks of the data, answered from the database."""

    def __init__(self, job_seekers=True):
        # Why: only those who may see job seekers' personal information may find them by their name
        self.job_seekers = job_seekers

    def run(self, sql, params=None, thresholds=()):
        """Rows of one query; `thresholds` are pg_trgm settings, set for this query only."""
        # Why: read-only views only accept statements that start with SELECT
        sql = sql.strip()
        with connection.cursor() as cursor:
            if not thresholds:
                cursor.execute(sql, params)
                return cursor.fetchall()
            # Why: a request runs in one transaction, so a threshold set for this query would last until its end
            with transaction.atomic():
                for name, value in thresholds:
                    cursor.execute(SET_THRESHOLD, [f"pg_trgm.{name}", str(value)])
                cursor.execute(sql, params)
                rows = cursor.fetchall()
                for name, _ in thresholds:
                    cursor.execute(SET_THRESHOLD, [f"pg_trgm.{name}", str(DEFAULT_THRESHOLDS[name])])
                return rows

    def versions(self):
        """The version of every source the understanding reads; a rule being previewed is a version of its own."""
        sources, rules = self.run(VERSIONS)[0]
        return (tuple(sources or ()), rules, next(previews) if draft.get() else None)

    def place_forms(self, forms):
        return self.run(PLACE_FORMS, {"forms": forms})

    def places_by_postcode(self, code):
        return self.run(PLACES_BY_POSTCODE, {"code": code})

    def place_by_id(self, entity_id):
        return self.run(PLACE_BY_ID, {"id": entity_id})

    def exact_entities(self, texts):
        return [entity_id for (entity_id,) in self.run(EXACT, {"texts": texts})]

    def fulltext_entities(self, tsquery):
        return self.run(FULLTEXT, {"q": tsquery})

    def trigram_entities(self, text):
        return self.run(TRIGRAM, {"t": text}, thresholds=[("word_similarity_threshold", 0.5)])

    def describe(self, keyword, ids):
        return [(*row[:5], json.loads(row[5]), *row[6:]) for row in self.run(DESCRIBE, {"k": keyword, "ids": ids})]

    def genericity(self, words, keyword):
        return self.run(GENERICITY, {"words": words, "k": keyword})[0]

    def services(self, keyword, deps, limit, any_word, center, dedupe, local_first, reach_mode, radius, filters):
        """Services for a keyword, ranked as La plateforme does it; `center` is (lat, lon, commune code)."""
        keys = ("id", "name", "structure", "themes", "commune", "rank", "total", "distance", "by_named")
        lat, lon, code = center if center else (None, None, None)
        multi = MULTI_WORD_PREFIX + slugify(keyword).replace("-", "") if len(normalize(keyword).split()) > 1 else None
        params = {
            "k": keyword,
            "name": normalize(keyword),
            "limit": limit,
            "dedupe": dedupe,
            "local_first": local_first,
            "multi": multi,
            "deps": list(deps) or None,
            "joiner": " | " if any_word else " & ",
        } | reach_params(lat, lon, code, reach_mode, radius, filters)
        return [dict(zip(keys, row, strict=True)) for row in self.run(SERVICES, params)]

    def vocabulary_rules(self, grams):
        """{term: targets} for the expressions the vocabulary knows, the rule being previewed included."""
        found = {term: json.loads(targets) for term, targets in self.run(RULES, {"grams": grams})}
        for term, targets in (draft.get() or {}).items():
            if term in grams:
                found[term] = targets
        return {term: targets for term, targets in found.items() if targets is not None}

    def known_name(self, text):
        return self.run(KNOWN_NAME, {"q": text})[0][0]

    def known_phrases(self, grams):
        return [form for (form,) in self.run(KNOWN_PHRASES, {"grams": grams})] if grams else []

    def known_need(self, words):
        return self.run(KNOWN_NEED, {"words": words})[0][0]

    def accent_exact(self, ids, raw):
        return self.run(ACCENT_EXACT, {"ids": ids, "raw": raw})[0][0]

    def job_title(self, keyword):
        return self.run(JOB_TITLE, {"k": keyword})[0][0]

    def domain_words(self, words):
        return {w for (w,) in self.run(DOMAIN_WORDS, {"words": words})}

    def fuzzy_place(self, text, typing):
        rows = self.run(FUZZY_PLACE, {"g": text, "typing": typing}, thresholds=[("similarity_threshold", 0.55)])
        return rows[0] if rows else None

    def places(self, ids):
        return self.run(PLACE, {"ids": ids})

    def home_commune(self, commune_id):
        rows = self.run(CITY, {"code": commune_id})
        return rows[0] if rows else None

    def organization(self, organization_id):
        """Where a professional's organisation stands: (id, name, city, latitude, longitude, commune code)."""
        keys = organization_keys(organization_id)
        sql, pk = (PRESCRIBER, keys["prescriber"]) if keys["prescriber"] else (COMPANY, keys["company"])
        rows = self.run(sql, {"pk": pk}) if pk else []
        return (organization_id, *rows[0][1:]) if rows else None

    def facets(self, place):
        """What there is around a place, in the radius each search uses."""
        if place and not place.get("lat") and place.get("deps"):
            row = self.run(FACETS_BY_DEPARTMENT, {"dep": place["deps"][0]})[0]
            return dict(zip(FACET_KEYS, row, strict=True))
        if not place or not place.get("lat"):
            return None
        radii = {f"r_{k}": v for k, v in RADIUS_KM.items()}
        row = self.run(FACETS, {"lat": place["lat"], "lon": place["lon"], **radii})[0]
        return dict(zip(FACET_KEYS, row, strict=True))

    def structure_type_names(self):
        return structure_type_names()

    def thematic_aliases(self):
        return thematic_aliases()

    def services_by_themes(self, themes, keyword, lat, lon, deps, code, reach_mode, radius, filters):
        keys = ("id", "name", "structure", "city", "distance", "total", "themes")
        params = {"themes": themes, "k": keyword, "deps": deps} | reach_params(
            lat, lon, code, reach_mode, radius, filters
        )
        return [dict(zip(keys, row, strict=True)) for row in self.run(SERVICES_BY_THEMES, params)]

    def named_organizations(self, text, family, common, lat, lon, deps, near_only, kinds=None):
        params = {"q": text, "family": family, "common": common, "lat": lat, "lon": lon, "deps": deps,
                  "near_only": near_only, "near": NEAR_KM, "kinds": kinds}  # fmt: skip
        return self.run(NAMED_ORGANIZATIONS, params, thresholds=[("word_similarity_threshold", 0.6)])

    def nearby_organizations(self, family, kinds, authorized, radius, lat, lon, deps):
        params = {"family": family, "kinds": kinds, "authorized": authorized, "radius": radius, "lat": lat,
                  "lon": lon, "deps": deps}  # fmt: skip
        return self.run(NEARBY_ORGANIZATIONS, params)

    def employers_for_jobs(self, romes, radius, lat, lon, deps, kinds=None, domains=None):
        params = {"romes": romes, "radius": radius, "lat": lat, "lon": lon, "deps": deps, "kinds": kinds,
                  "domains": domains}  # fmt: skip
        return self.run(EMPLOYERS_FOR_JOBS, params)

    def job_descriptions(self, romes, radius, lat, lon, deps, kinds=None, domains=None):
        params = {"romes": romes, "radius": radius, "lat": lat, "lon": lon, "deps": deps, "kinds": kinds,
                  "domains": domains}  # fmt: skip
        return self.run(JOB_DESCRIPTIONS, params)

    def people(self, text, organization_id):
        if not self.job_seekers:
            return []
        params = {"q": text, **organization_keys(organization_id)}
        return self.run(PEOPLE, params, thresholds=[("word_similarity_threshold", 0.6)])

    def names_organization(self, texts):
        """Some organisation is registered under exactly one of these texts."""
        return self.run(NAMES_ORGANIZATION, {"texts": texts})[0][0]

    def is_network(self, text):
        return self.run(NETWORK, {"q": normalize(text), "departments": NETWORK_DEPARTMENTS})[0][0]

    def suggestion_candidates(self, text, kinds=None):
        words = text.split()
        # Why: only words of 3 letters or more use the trigram index; the match then checks every word
        long_words = [w for w in words if len(w) >= 3] if len(text) >= 3 else []
        every_word = " AND ".join(f"f.form LIKE %(w{i})s" for i in range(len(long_words))) or "FALSE"
        params = {"q": text, "kinds": kinds, "words": words} | {f"w{i}": f"%{w}%" for i, w in enumerate(long_words)}
        thresholds = [("similarity_threshold", 0.45), ("word_similarity_threshold", 0.6)]
        rows = self.run(CANDIDATES.format(every_word=every_word), params, thresholds=thresholds)
        return [(*row[:5], json.loads(row[5]), *row[6:]) for row in rows]

    def suggested_people(self, text, organization_id):
        if not self.job_seekers:
            return []
        thresholds = [("similarity_threshold", 0.45), ("word_similarity_threshold", 0.6)]
        return self.run(SUGGESTED_PEOPLE, {"q": text, **organization_keys(organization_id)}, thresholds=thresholds)

    def near_spellings(self, keyword):
        params = {"k": keyword, "compact": keyword.replace(" ", "")}
        return self.run(NEAR_SPELLINGS, params, thresholds=[("similarity_threshold", 0.4)])

    def named(self, text):
        return self.run(NAMED, {"k": text})[0][0]

    def department_of(self, commune_id):
        rows = self.run(DEPARTMENT_OF, {"id": commune_id})
        return rows[0][0] if rows else None

    def neighbour_needs(self, theme_ids):
        return [name for (name,) in self.run(NEIGHBOURS, {"ids": theme_ids})]
