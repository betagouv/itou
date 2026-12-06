"""Rebuilding the universal search's reference tables from the database: what the input may name, and how."""

import csv
import gzip
import re
from collections import Counter
from pathlib import Path

from data_inclusion.schema import v1 as data_inclusion_v1
from django.contrib.postgres.search import SearchVector
from django.db import connection, transaction
from django.db.models import Count, F, Func, Value
from django.db.models.functions import Replace
from django.utils import timezone

from itou.cities.models import City
from itou.common_apps.address.departments import DEPARTMENTS, REGIONS
from itou.companies.enums import CompanyKind
from itou.companies.models import Company, JobDescription
from itou.insertion.models import Structure
from itou.insertion.search import THEMATIC_ALIASES
from itou.job_applications.models import JobApplication
from itou.jobs.models import Appellation, Rome
from itou.prescribers.enums import PrescriberAuthorizationStatus, PrescriberOrganizationKind
from itou.prescribers.models import PrescriberOrganization
from itou.universal_search.models import (
    DataVersion,
    Entity,
    EntityForm,
    MentionFrequency,
    Organization,
    Suggestion,
    SuggestionForm,
    VocabularyRule,
)
from itou.universal_search.text import normalize


POPULATIONS = Path(__file__).parent / "data" / "populations.csv.gz"
# How people write the types of structures, beyond their code and label.
STRUCTURE_TYPE_ALIASES = {
    "ML": ["mission locale", "missions locales"],
    "FT": ["france travail", "pole emploi", "pole-emploi"],
    "CAP_EMPLOI": ["cap emploi"],
    "E2C": ["ecole de la deuxieme chance", "ecole 2e chance"],
    "ACI": ["chantier d insertion", "chantier insertion", "atelier chantier d insertion"],
    "EI": ["entreprise d insertion", "entreprise insertion"],
    "ETTI": ["interim d insertion", "interim insertion", "entreprise de travail temporaire d insertion"],
    "AI": ["association intermediaire"],
}
# Why: these codes are also common words or ambiguous abbreviations ("ML", "FT", "pension"); only their label counts
UNSAFE_CODES = {"OTHER", "DEPT", "ML", "FT", "OPCS", "PENSION", "PREVENTION", "CAP_EMPLOI", "ODC", "OIL"}
# Why: people write "aix", "romans", "evry" for Aix-en-Provence, Romans-sur-Isère, Évry-Courcouronnes;
# the short name goes to the most populated town that starts with it, unless a commune bears it exactly
SHORT_TOWN_NAMES = """
INSERT INTO universal_search_entityform (entity_id, form)
SELECT DISTINCT ON (short) id, short FROM (
    SELECT id, popularity, split_part(norm, ' ', 1) AS short FROM universal_search_entity
    WHERE type = 'place' AND kind = 'city' AND popularity >= 20000 AND norm LIKE '%% %%'
) towns
WHERE length(short) >= 3
  AND short NOT IN ('saint', 'sainte', 'les', 'port', 'mont', 'pont', 'val', 'bourg', 'villa', 'baie', 'bois',
                    'champs', 'fort', 'grande', 'petit', 'six', 'maisons', 'deuil', 'joue', 'carrieres', 'ris',
                    'plaisance', 'mons')
  AND NOT EXISTS (SELECT 1 FROM universal_search_entity e
                  WHERE e.type = 'place' AND e.norm = short AND e.popularity >= 20000)
ORDER BY short, popularity DESC
"""
# Why: the routing rules (a need word, a word before a commune) were set on how often a word names or describes
# a service; publics, networks and organisation texts make every word look common, so they are left out here
MENTION_FREQUENCY = """
INSERT INTO universal_search_mentionfrequency (stem, service_count, per_10k)
SELECT word, ndoc, ndoc * 10000.0 / greatest((SELECT count(*) FROM insertion_service WHERE is_active), 1)
FROM ts_stat($$
    SELECT to_tsvector('french_unaccent', s.name || ' ' || coalesce(st.name, '') || ' '
           || left(coalesce(s.description, ''), 600) || ' ' || coalesce(string_agg(t.label, ' '), ''))
    FROM insertion_service s
    JOIN insertion_structure st ON st.id = s.structure_id
    LEFT JOIN insertion_service_thematics link ON link.service_id = s.id
    LEFT JOIN insertion_genericreferenceitem t ON t.id = link.genericreferenceitem_id
    WHERE s.is_active
    GROUP BY s.id, st.name
$$)
"""
SERVICE_PROVIDERS = """
SELECT min(st.name), count(*) FROM insertion_service s JOIN insertion_structure st ON st.id = s.structure_id
WHERE s.is_active AND st.is_active GROUP BY lower(unaccent(st.name)) HAVING count(*) >= 2
"""


def gendered_forms(name):
    """ROME writes 'Agent / Agente d'entretien': expand the word pair around each slash."""
    match = re.match(r"^(.*?)(\S+) / (\S+)(.*)$", name)
    if not match:
        return [name]
    prefix, masculine, feminine, rest = match.groups()
    return [form for word in (masculine, feminine) for form in gendered_forms(f"{prefix}{word}{rest}")]


def name_variants(entity_type, name, aliases=()):
    """Searchable forms of a name: without its parentheses, gendered, abbreviated saints, arrondissements."""
    name = re.sub(r"\([^)]*\)", " ", name)
    forms = {normalize(name)}
    if entity_type == "job" and "/" in name:
        forms |= {normalize(form) for form in gendered_forms(name)}
    if entity_type == "place":
        forms |= {f.replace("saint ", "st ").replace("sainte ", "ste ") for f in list(forms)}
        if match := re.match(r"^(\w[\w' -]*?) (\d+)(?:e|er) arrondissement$", name.strip(), re.IGNORECASE):
            city, number = normalize(match.group(1)), match.group(2)
            forms |= {f"{city} {number}", f"{city} {number}e", f"{city} {number}eme"}
    forms |= {normalize(alias) for alias in aliases}
    return {f for f in forms if f}


def entity(entity_id, entity_type, name, popularity, **extra):
    return {"id": entity_id, "type": entity_type, "name": name, "popularity": popularity, "extra": extra}


def populations():
    with gzip.open(POPULATIONS, "rt") as f:
        return {row["code_insee"]: int(row["population"]) for row in csv.DictReader(f)}


def place_entities():
    known = populations()
    for city in City.objects.all():
        yield entity(
            city.code_insee, "place", city.name, known.get(city.code_insee, 0), kind="city",
            departement=city.department, postcodes=city.post_codes or [],
            center=[city.longitude, city.latitude] if city.coords else None,
        )  # fmt: skip
    for code, name in DEPARTMENTS.items():
        yield entity(f"dep:{code}", "place", name.split(" - ", 1)[-1], 500_000, kind="department", departement=code)
    for name in REGIONS:
        yield entity(f"reg:{normalize(name).replace(' ', '-')}", "place", name, 2_000_000, kind="region")


def job_entities():
    open_jobs = Counter(JobDescription.objects.active().values_list("appellation__rome_id", flat=True).order_by())
    romes = dict(Rome.objects.values_list("code", "name"))
    for code, name in romes.items():
        yield entity(f"rome:{code}", "job", name, 1, kind="rome", rome=code)
    for code, name, rome in Appellation.objects.values_list("code", "name", "rome_id"):
        yield entity(
            f"ogr:{code}", "job", name, open_jobs[rome] / 10 + 1, kind="appellation", rome=rome, rome_name=romes[rome]
        )


def need_entities():
    for category in data_inclusion_v1.Categorie:
        yield entity(f"cat:{category.value}", "need", category.label, 10, kind="category", value=category.value)
    for theme in data_inclusion_v1.Thematique:
        yield entity(
            f"them:{theme.value}", "need", theme.label, 5, kind="theme", value=theme.value,
            categorie=theme.value.split("--")[0], aliases=list(THEMATIC_ALIASES.get(theme.value, ())),
        )  # fmt: skip


def structure_type_entities():
    kinds = [(kind, "employer") for kind in CompanyKind] + [
        (kind, "prescriber") for kind in PrescriberOrganizationKind
    ]
    for kind, family in kinds:
        aliases = STRUCTURE_TYPE_ALIASES.get(kind.value, []) + ([] if kind.value in UNSAFE_CODES else [kind.value])
        yield entity(
            f"type:{kind.value}", "organization", kind.label, 1000, kind="structure_type", code=kind.value,
            family=family, aliases=aliases,
        )  # fmt: skip


def organization_entity(org):
    return entity(org.id, "organization", org.name, org.popularity, kind=org.kind, ville=org.city)


def organization_entities():
    for org in Organization.objects.all():
        yield organization_entity(org)
    for uid, name, services in Structure.objects.annotate(services_count=Count("services")).values_list(
        "uid", "name", "services_count"
    ):
        yield entity(f"di:{uid}", "organization", name, services, kind="data-inclusion")


def searchable_companies():
    return Company.objects.active().filter(is_searchable=True)


def searchable_prescribers():
    return PrescriberOrganization.objects.filter(
        authorization_status=PrescriberAuthorizationStatus.VALIDATED, is_searchable=True
    )


def organizations(companies, prescribers):
    """Employers and authorised prescribers that La plateforme shows today, with how often they receive or send."""
    received = Counter(
        JobApplication.objects.filter(to_company__in=companies).values_list("to_company_id", flat=True).order_by()
    )
    sent = Counter(
        JobApplication.objects.filter(sender_prescriber_organization__in=prescribers)
        .values_list("sender_prescriber_organization_id", flat=True)
        .order_by()
    )
    for company in companies.select_related("insee_city"):
        yield Organization(
            id=f"siae:{company.pk}", family="employer", kind=company.kind, name=company.display_name,
            norm=normalize(company.display_name), city=company.city or "",
            insee_code=company.insee_city.code_insee if company.insee_city else "",
            department=company.department or "", coords=company.coords, authorized=None,
            popularity=received[company.pk],
        )  # fmt: skip
    for org in prescribers.select_related("insee_city"):
        yield Organization(
            id=f"presc:{org.pk}", family="prescriber", kind=org.kind, name=org.name, norm=normalize(org.name),
            city=org.city or "", insee_code=org.insee_city.code_insee if org.insee_city else "",
            department=org.department or "", coords=org.coords, authorized=True, popularity=sent[org.pk],
        )  # fmt: skip


def bump(source):
    DataVersion.objects.update_or_create(source=source, defaults={"loaded_at": timezone.now()})


@transaction.atomic
def rebuild_organizations():
    Organization.objects.all().delete()
    Organization.objects.bulk_create(organizations(searchable_companies(), searchable_prescribers()), batch_size=2000)
    Organization.objects.update(search=SearchVector("name", config="french_unaccent"))
    bump("organizations")


def entity_model(row):
    return Entity(
        id=row["id"], type=row["type"], kind=row["extra"].get("kind"), name=row["name"], norm=normalize(row["name"]),
        popularity=row["popularity"], extra=row["extra"],
    )  # fmt: skip


def entity_forms(row):
    return [
        EntityForm(entity_id=row["id"], form=form)
        for form in name_variants(row["type"], row["name"], row["extra"].get("aliases", ()))
    ]


@transaction.atomic
def rebuild_reference():
    """Every entity the input may name, with all the ways to write it."""
    rows = [
        *place_entities(), *job_entities(), *need_entities(), *structure_type_entities(), *organization_entities()
    ]  # fmt: skip
    EntityForm.objects.all().delete()
    Entity.objects.all().delete()
    Entity.objects.bulk_create((entity_model(r) for r in rows), batch_size=5000)
    EntityForm.objects.bulk_create((form for r in rows for form in entity_forms(r)), batch_size=5000)
    with connection.cursor() as cursor:
        cursor.execute(SHORT_TOWN_NAMES)
    Entity.objects.update(search=SearchVector("name", config="french_unaccent"))
    bump("reference")


@transaction.atomic
def rebuild_mention_frequency():
    MentionFrequency.objects.all().delete()
    with connection.cursor() as cursor:
        cursor.execute(MENTION_FREQUENCY)
    bump("services")


def suggestion_rows():
    """(id, kind, label, sublabel, vertical, target, popularity, forms) for every suggestion."""
    labels = {category.value: category.label for category in data_inclusion_v1.Categorie}
    for e in Entity.objects.filter(type__in=["need", "job", "place", "organization"]).exclude(kind="rome"):
        x = e.extra
        if e.type == "need":
            forms = {normalize(e.name), *(normalize(a) for a in x.get("aliases", ()))}
            parent = labels.get(x.get("categorie"), "") if x.get("kind") == "theme" else ""
            yield (e.id, "need", e.name, parent or "Besoin", "services", {"q": e.name, "tab": "services"},
                   e.popularity, forms)  # fmt: skip
        elif e.type == "job":
            first = gendered_forms(e.name)[0] if "/" in e.name else e.name
            yield (e.id, "job", e.name, x.get("rome_name"), "job_descriptions",
                   {"q": first, "tab": "job_descriptions"}, e.popularity, name_variants("job", e.name))  # fmt: skip
        elif e.kind == "structure_type":
            vertical = "employers" if x["family"] == "employer" else "prescribers"
            forms = name_variants("organization", e.name, x.get("aliases", ()))
            yield (e.id, "type", e.name, "Type de structure", vertical, {"q": e.name}, 50, forms)
        elif e.type == "place" and e.kind in ("city", "department"):
            forms = name_variants("place", e.name) | set(x.get("postcodes", []))
            yield (e.id, "place", f"{e.name} ({x['departement']})", "Commune" if e.kind == "city" else "Département",
                   None, {"q": e.name}, e.popularity, forms)  # fmt: skip
    for org in Organization.objects.all():
        yield organization_suggestion(org)
    with connection.cursor() as cursor:
        cursor.execute(SERVICE_PROVIDERS)
        for name, services in cursor.fetchall():
            if len(key := normalize(name)) > 2:
                yield (f"di:{key}", "organization", name, f"{services} services", "services",
                       {"q": name, "tab": "services"}, services, {key})  # fmt: skip


def organization_suggestion(org):
    vertical = "employers" if org.family == "employer" else "prescribers"
    return (org.id, "organization", org.name, " · ".join(filter(None, [org.kind, org.city])), vertical,
            {"q": org.name, "tab": vertical}, org.popularity, {org.norm})  # fmt: skip


def vocabulary_suggestion(rule):
    """A term the teams wrote is suggested as soon as it is saved."""
    vertical = "services" if any(t["id"].startswith(("them:", "cat:")) for t in rule.targets) else None
    sublabel = " · ".join(t["label"] for t in rule.targets)[:120]
    return (f"voc:{rule.term}", "vocabulary", rule.label, sublabel, vertical, {"q": rule.label}, 10, {rule.term})


def sound(form):
    """How a name sounds, without its spaces: "wimmov" and "weemoov" sound like Wimoov."""
    return Func(Replace(form, Value(" "), Value("")), function="dmetaphone")


@transaction.atomic
def rebuild_suggestions():
    rows = [*suggestion_rows(), *(vocabulary_suggestion(rule) for rule in VocabularyRule.objects.all())]
    SuggestionForm.objects.all().delete()
    Suggestion.objects.all().delete()
    seen = {}
    for row in rows:
        seen.setdefault(row[0], row)
    Suggestion.objects.bulk_create(
        (
            Suggestion(id=r[0], kind=r[1], label=r[2], sublabel=r[3], vertical=r[4], target=r[5], popularity=r[6])
            for r in seen.values()
        ),
        batch_size=5000,
    )
    SuggestionForm.objects.bulk_create(
        (SuggestionForm(suggestion_id=r[0], form=form) for r in seen.values() for form in r[7] if form),
        batch_size=5000,
    )
    SuggestionForm.objects.update(sound=sound(F("form")))
    bump("suggestions")


@transaction.atomic
def refresh_organization(organization):
    """One employer or prescriber kept in step as soon as it is saved; the nightly rebuild catches bulk changes."""
    if isinstance(organization, Company):
        org_id = f"siae:{organization.pk}"
        rows = organizations(searchable_companies().filter(pk=organization.pk), PrescriberOrganization.objects.none())
    elif isinstance(organization, PrescriberOrganization):
        org_id = f"presc:{organization.pk}"
        rows = organizations(Company.objects.none(), searchable_prescribers().filter(pk=organization.pk))
    else:
        return
    SuggestionForm.objects.filter(suggestion_id=org_id).delete()
    Suggestion.objects.filter(id=org_id).delete()
    EntityForm.objects.filter(entity_id=org_id).delete()
    Entity.objects.filter(id=org_id).delete()
    Organization.objects.filter(id=org_id).delete()
    for org in rows:
        org.save()
        Organization.objects.filter(id=org.id).update(search=SearchVector("name", config="french_unaccent"))
        row = organization_entity(org)
        entity_model(row).save()
        EntityForm.objects.bulk_create(entity_forms(row))
        Entity.objects.filter(id=org.id).update(search=SearchVector("name", config="french_unaccent"))
        suggestion_id, kind, label, sublabel, vertical, target, popularity, forms = organization_suggestion(org)
        Suggestion.objects.create(id=suggestion_id, kind=kind, label=label, sublabel=sublabel, vertical=vertical,
                                  target=target, popularity=popularity)  # fmt: skip
        SuggestionForm.objects.bulk_create(SuggestionForm(suggestion_id=suggestion_id, form=form) for form in forms)
        SuggestionForm.objects.filter(suggestion_id=suggestion_id).update(sound=sound(F("form")))


def rebuild():
    """Organisations first: the reference entities and the suggestions are partly made of them."""
    rebuild_organizations()
    rebuild_reference()
    rebuild_mention_frequency()
    rebuild_suggestions()
