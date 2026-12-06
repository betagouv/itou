"""The universal search's own tables: reference data rebuilt from the database, and the teams' vocabulary."""

from django.contrib.gis.db import models as gis_models
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.contrib.postgres.search import SearchVectorField
from django.db import models
from django.db.models.functions import Replace
from django.utils import timezone


class Entity(models.Model):
    """Something an input may name: a place, a job, a need, an organisation or a type of organisation."""

    id = models.CharField(primary_key=True)
    type = models.CharField(max_length=20)
    kind = models.CharField(max_length=50, null=True)
    name = models.TextField()
    norm = models.TextField()
    popularity = models.FloatField(default=0)
    extra = models.JSONField(default=dict)
    search = SearchVectorField(null=True)

    class Meta:
        indexes = [
            models.Index(fields=["type", "kind"]),
            GinIndex(fields=["search"]),
            GinIndex(OpClass("norm", name="gin_trgm_ops"), name="universal_entity_norm_trgm"),
        ]


class EntityForm(models.Model):
    """One way to write an entity, normalized: its name, an abbreviation, an alias, a gendered form."""

    entity = models.ForeignKey(Entity, on_delete=models.CASCADE, related_name="forms", db_constraint=False)
    form = models.TextField()

    class Meta:
        indexes = [
            models.Index(OpClass("form", name="text_pattern_ops"), name="universal_entityform_prefix"),
            GinIndex(OpClass("form", name="gin_trgm_ops"), name="universal_entityform_trgm"),
        ]


class Organization(models.Model):
    """An employer or an authorised prescriber, as its name is searched; rebuilt from the live tables."""

    id = models.CharField(primary_key=True, max_length=30)
    family = models.CharField(max_length=20)
    kind = models.CharField(max_length=20)
    name = models.TextField()
    norm = models.TextField()
    city = models.TextField(blank=True)
    insee_code = models.CharField(max_length=5, blank=True)
    department = models.CharField(max_length=3, blank=True)
    coords = gis_models.PointField(geography=True, null=True)
    authorized = models.BooleanField(null=True)
    popularity = models.FloatField(default=0)
    search = SearchVectorField(null=True)

    class Meta:
        indexes = [
            models.Index(fields=["family", "kind"]),
            GinIndex(fields=["search"]),
            GinIndex(OpClass("norm", name="gin_trgm_ops"), name="universal_org_norm_trgm"),
        ]


class Suggestion(models.Model):
    """What may be offered while typing: a place, a need, a job, an organisation, a type, a vocabulary term."""

    id = models.CharField(primary_key=True)
    kind = models.CharField(max_length=20)
    label = models.TextField()
    sublabel = models.TextField(null=True)
    vertical = models.CharField(max_length=20, null=True)
    target = models.JSONField()
    popularity = models.FloatField(default=0)
    history = models.FloatField(default=0)


class SuggestionForm(models.Model):
    """One way to write a suggestion, normalized, with its sound for names typed by ear."""

    suggestion = models.ForeignKey(Suggestion, on_delete=models.CASCADE, related_name="forms", db_constraint=False)
    form = models.TextField()
    sound = models.TextField(blank=True)

    class Meta:
        indexes = [
            models.Index(OpClass("form", name="text_pattern_ops"), name="universal_suggestform_prefix"),
            GinIndex(OpClass("form", name="gin_trgm_ops"), name="universal_suggestform_trgm"),
            GinIndex(
                OpClass(Replace("form", models.Value(" "), models.Value("")), name="gin_trgm_ops"),
                name="universal_suggestform_compact",
            ),
            models.Index(fields=["sound"], name="universal_suggestform_sound"),
        ]


class MentionFrequency(models.Model):
    """How many services mention a word in their name or description, per 10,000 services."""

    stem = models.TextField(primary_key=True)
    service_count = models.IntegerField()
    per_10k = models.FloatField()


class VocabularyRule(models.Model):
    """A term the teams taught the search: what it should be read as (needs, jobs, types, texts)."""

    term = models.TextField(primary_key=True)
    label = models.TextField()
    targets = models.JSONField()
    note = models.TextField(blank=True)
    # Why: the name at the time of writing, so that the history stays readable once an account is gone
    author = models.CharField(max_length=255, blank=True)
    updated_at = models.DateTimeField(default=timezone.now)


class VocabularyHistory(models.Model):
    """Every version of every rule, its removal included (no targets), so that any change can be undone."""

    term = models.TextField()
    label = models.TextField()
    targets = models.JSONField(null=True)
    note = models.TextField(blank=True)
    # Why: the name at the time of writing, so that the history stays readable once an account is gone
    author = models.CharField(max_length=255, blank=True)
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-at", "-pk"]


class DataVersion(models.Model):
    """When each source was last rebuilt: what the search computed from a source is reused for that version only."""

    source = models.CharField(primary_key=True, max_length=30)
    loaded_at = models.DateTimeField()
