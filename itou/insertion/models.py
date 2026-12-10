import datetime
import hashlib
import logging
import math
import secrets
import uuid
from email.headerregistry import Address

from data_inclusion.schema import v1 as data_inclusion_v1
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.contrib.gis.db import models as gis_models
from django.contrib.gis.db.models.functions import Distance
from django.contrib.gis.measure import D
from django.contrib.postgres import search as postgres_search
from django.contrib.postgres.expressions import ArraySubquery
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex
from django.db import connection, models, transaction
from django.db.models.expressions import RawSQL
from django.db.models.functions import Concat, Greatest, Round
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django_xworkflows import models as xwf_models
from itoutils.django.decoupage_administratif.models import EPCI, Department, Region
from xworkflows import after_transition, before_transition

import itou.insertion.notifications as orientation_notifications
from itou.api.inbound_parsing.enums import InboundParsingKind
from itou.cities.models import City
from itou.companies.models import Company
from itou.emails.utils import get_email_message
from itou.files.models import File
from itou.insertion import search as insertion_search
from itou.insertion.enums import (
    BeneficiaryContactPreference,
    GenericReferenceItemKind,
    GenericReferenceItemSource,
    MobilizationEventKind,
    OrientationRefusalReason,
    OrientationStatus,
    OrientationTransition,
)
from itou.job_applications.enums import SenderKind
from itou.prescribers.models import PrescriberOrganization
from itou.users.models import User
from itou.utils.apis.inbound_parsing import generate_inbound_parsing_address, generate_key
from itou.utils.brand import product_name
from itou.utils.storage.s3 import generate_dora_storage_url
from itou.utils.urls import get_absolute_url
from itou.utils.validators import validate_post_code


logger = logging.getLogger(__name__)


SOURCE_DORA_VALUE = "dora"

SERVICE_SEARCH_RADIUS_KM = 50
REMOTE_SERVICES_SCORE_DISTANCE = 0.5


class GeolocatedAddressMixin(models.Model):
    """Address fields for objects imported from data·inclusion.

    Deliberately kept separate from `common_apps.address.AddressMixin`: imported objects
    are already geocoded upstream and never go through our BAN geocoding pipeline.
    Reusing `AddressMixin` would pull in unused fields and behaviour (geocoding score,
    department validation, QPV/ZRR lookups…) and couple this import to unrelated business
    logic. A dedicated mixin keeps the `insertion` app independent and free of side
    effects.
    """

    address_line_1 = models.CharField(verbose_name="adresse", blank=True)
    address_line_2 = models.CharField(
        verbose_name="complément d'adresse",
        blank=True,
        help_text="Appartement, suite, bloc, bâtiment, boite postale, etc.",
    )
    post_code = models.CharField(
        verbose_name="code postal",
        validators=[validate_post_code],
        max_length=5,
        blank=True,
    )
    city = models.CharField(verbose_name="ville", blank=True)
    insee_city = models.ForeignKey("cities.City", on_delete=models.SET_NULL, null=True, related_name="+")

    coordinates = gis_models.PointField(geography=True, null=True, blank=True)

    @property
    def address_on_one_line(self):
        if not all([self.address_line_1, self.post_code, self.city]):
            return None
        fields = [
            self.address_line_1,
            self.address_line_2,
            f"{self.post_code} {self.city}",
        ]
        return ", ".join(field for field in fields if field)

    class Meta:
        abstract = True


class GenericReferenceItem(models.Model):
    source = models.CharField(choices=GenericReferenceItemSource.choices)
    kind = models.CharField(verbose_name="type", choices=GenericReferenceItemKind.choices)
    value = models.CharField(verbose_name="valeur")
    label = models.CharField(verbose_name="libellé")
    description = models.TextField(null=True, blank=True)

    created_at = models.DateTimeField(verbose_name="date de création", default=timezone.now)
    updated_at = models.DateTimeField(verbose_name="date de modification", auto_now=True)

    class Meta:
        verbose_name = "référentiel data·inclusion & DORA"
        verbose_name_plural = "référentiels data·inclusion & DORA"
        constraints = [
            models.UniqueConstraint(fields=["source", "kind", "value"], name="unique_value_for_kind_and_source"),
        ]

    def __str__(self):
        return self.label

    @classmethod
    def in_person_reception_ids(cls):
        return list(
            cls.objects.filter(value=data_inclusion_v1.ModeAccueil.EN_PRESENTIEL.value).values_list("id", flat=True)
        )

    @classmethod
    def remote_reception_ids(cls):
        return list(
            cls.objects.filter(value=data_inclusion_v1.ModeAccueil.A_DISTANCE.value).values_list("id", flat=True)
        )


class StructureManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(is_active=True)


class Structure(GeolocatedAddressMixin, models.Model):
    uid = models.CharField(unique=True)

    source = models.ForeignKey(
        to=GenericReferenceItem,
        on_delete=models.RESTRICT,
        limit_choices_to={
            "source": GenericReferenceItemSource.DATA_INCLUSION,
            "kind": GenericReferenceItemKind.SOURCE,
        },
        related_name="+",
    )
    source_link = models.URLField(verbose_name="lien de la source", blank=True, max_length=512)

    siret = models.CharField(blank=True)

    name = models.CharField(verbose_name="nom")
    description = models.TextField(blank=True)
    website = models.URLField(verbose_name="site web", max_length=2000, blank=True)

    email = models.EmailField(verbose_name="e-mail", blank=True)
    phone = models.CharField(verbose_name="téléphone", max_length=20, blank=True)

    opening_hours = models.CharField(verbose_name="horaires d'accueil", blank=True)
    accessibilite_lieu = models.URLField(
        verbose_name="accessibilité du lieu",
        blank=True,
        max_length=2000,
    )

    reseaux_porteurs = models.ManyToManyField(
        verbose_name="réseaux porteurs",
        to=GenericReferenceItem,
        limit_choices_to={
            "source": GenericReferenceItemSource.DATA_INCLUSION,
            "kind": GenericReferenceItemKind.NETWORK,
        },
        related_name="+",
        blank=True,
    )

    updated_on = models.DateField(verbose_name="date de modification data·inclusion")

    is_active = models.BooleanField(verbose_name="actif", default=True)

    created_at = models.DateTimeField(verbose_name="date de création", default=timezone.now)
    updated_at = models.DateTimeField(verbose_name="date de modification", auto_now=True)

    objects = StructureManager()
    include_inactive = models.Manager()

    class Meta:
        verbose_name = "structure d'insertion"
        verbose_name_plural = "structures d'insertion"
        base_manager_name = "include_inactive"

    def __str__(self):
        return self.uid


class ServiceQuerySet(models.QuerySet):
    def _get_annotations(self, loc, reception):
        annotations = {}

        if isinstance(loc, City):
            annotations["distance"] = Distance("coordinates", loc.coords) / 1000
            annotations["distance_score"] = models.ExpressionWrapper(
                1 - models.F("distance") / SERVICE_SEARCH_RADIUS_KM, output_field=models.FloatField()
            )

        if reception == data_inclusion_v1.ModeAccueil.EN_PRESENTIEL.value:
            annotations["is_in_person"] = models.Value(True, output_field=models.BooleanField())
            annotations["is_remote"] = models.Value(False, output_field=models.BooleanField())
        elif reception == data_inclusion_v1.ModeAccueil.A_DISTANCE.value:
            annotations["is_in_person"] = models.Value(False, output_field=models.BooleanField())
            annotations["is_remote"] = models.Value(True, output_field=models.BooleanField())
        else:
            annotations["is_in_person"] = models.Exists(
                self.model.receptions.through.objects.filter(
                    service=models.OuterRef("pk"),
                    genericreferenceitem_id__in=GenericReferenceItem.in_person_reception_ids(),
                )
            )
            annotations["is_remote"] = models.Exists(
                self.model.receptions.through.objects.filter(
                    service=models.OuterRef("pk"),
                    genericreferenceitem_id__in=GenericReferenceItem.remote_reception_ids(),
                )
            )
            if isinstance(loc, City):
                # Out-of-range yet eligible remote services may be relevant, so we give them a distance_score of .5
                # (as data·inclusion)
                annotations["distance_score"] = models.Case(
                    models.When(
                        distance__lte=SERVICE_SEARCH_RADIUS_KM,
                        then=1 - models.F("distance") / SERVICE_SEARCH_RADIUS_KM,
                    ),
                    models.When(distance__gt=SERVICE_SEARCH_RADIUS_KM, then=REMOTE_SERVICES_SCORE_DISTANCE),
                )

        is_local = models.Q(is_in_person=True)
        if isinstance(loc, City):
            is_local &= models.Q(insee_city=loc) | models.Q(distance__lte=SERVICE_SEARCH_RADIUS_KM)
        annotations["is_local"] = models.ExpressionWrapper(is_local, output_field=models.BooleanField())

        return annotations

    def _get_filters(self, loc, reception):
        filters = []
        match loc:
            case Region():
                filters.append(
                    models.Q(insee_city__department__in=Department.objects.filter(region=loc.code).values("code"))
                )
            case Department():
                filters.append(models.Q(insee_city__department=loc.code))
            case EPCI():
                filters.append(models.Q(insee_city__siren_epci=loc.code))
        if isinstance(loc, City):
            null_coordinates_filter = models.Q(coordinates__isnull=False)
            filters.append(null_coordinates_filter)

            eligibility_codes = [code for code in [loc.code_insee, loc.department, loc.siren_epci, "france"] if code]
            # An empty eligibility zone means national availability (aligned on data·inclusion).
            eligibility_filter = models.Q(eligibility_zones__overlap=eligibility_codes) | models.Q(
                eligibility_zones=[]
            )
            filters.append(eligibility_filter)

            within_city = models.Q(insee_city=loc) | models.Q(
                coordinates__dwithin=(loc.coords, D(km=SERVICE_SEARCH_RADIUS_KM))
            )

        if reception == data_inclusion_v1.ModeAccueil.EN_PRESENTIEL.value:
            in_person_filter = models.Q(receptions__id__in=GenericReferenceItem.in_person_reception_ids())
            filters.append(in_person_filter)
            if isinstance(loc, City):
                filters.append(within_city)
        elif reception == data_inclusion_v1.ModeAccueil.A_DISTANCE.value:
            remote_filter = models.Q(receptions__id__in=GenericReferenceItem.remote_reception_ids())
            filters.append(remote_filter)
        else:
            if isinstance(loc, City):
                all_receptions_filter = models.Q(is_in_person=True) & within_city | models.Q(is_remote=True)
                filters.append(all_receptions_filter)

        return filters

    def _get_excludes(self, loc):
        return {"city": ""} if isinstance(loc, City) else {}

    def filter_search(self, *, loc, thematics, reception, service_types):
        # NOTE(vperron): always search with ids directly instead of letting Django create JOINs with .through
        # as it might become horrribly slow on those tables
        thematic_ids = list(GenericReferenceItem.objects.filter(value__in=thematics).values_list("id", flat=True))
        queryset = (
            self.annotate(
                has_thematic=models.Exists(
                    self.model.thematics.through.objects.filter(
                        service=models.OuterRef("pk"),
                        genericreferenceitem_id__in=thematic_ids,
                    )
                ),
                **self._get_annotations(loc, reception),
            )
            .filter(
                has_thematic=True,
                *self._get_filters(loc, reception),
                **({"kind__value__in": service_types} if service_types else {}),
            )
            .exclude(**self._get_excludes(loc))
        )

        return queryset

    def keyword_search(self, q):
        """Ranked like data·inclusion's search."""
        # Why: typo tolerance as recommended by https://www.postgresql.org/docs/current/pgtrgm.html#PGTRGM-TEXT-SEARCH
        # Each rare lexeme of `q` is OR-ed with its closest lexicon words, leaning towards frequent ones.
        # Thresholds come from data·inclusion's data analysis.
        query = postgres_search.SearchQuery(
            RawSQL(
                """
                (
                    SELECT string_agg('(' || concat_ws('|', quote_literal(lexeme), expansion.variants) || ')', ' & ')
                    FROM unnest(tsvector_to_array(to_tsvector('french_unaccent', %s))) AS lexeme
                    LEFT JOIN insertion_wordfrequency AS common_word
                        ON common_word.stem = lexeme AND common_word.service_count >= 100
                    CROSS JOIN LATERAL (
                        SELECT string_agg(quote_literal(closest.stem), '|') AS variants
                        FROM (
                            SELECT stem
                            FROM insertion_wordfrequency
                            WHERE common_word.stem IS NULL AND length(lexeme) >= 4 AND stem %% lexeme
                            ORDER BY similarity(stem, lexeme) + 0.05 * ln(service_count + 1) DESC
                            LIMIT 4
                        ) AS closest
                    ) AS expansion
                )
                """,
                [q],
            ),
            config="simple",
            search_type="raw",
        )
        rank = postgres_search.SearchRank(models.F("search_vector"), query, normalization=32, cover_density=True)
        if " " in q.strip():
            multi_word_query = postgres_search.SearchQuery(
                insertion_search.MULTI_WORD_PREFIX + slugify(q).replace("-", ""), config="simple"
            )
            rank = Greatest(
                rank,
                postgres_search.SearchRank(
                    models.F("search_vector"), multi_word_query, normalization=32, cover_density=True
                ),
            )
            query |= multi_word_query
        return self.filter(search_vector=query).annotate(search_score=Round(rank, 2))

    def search(self, *, loc, thematics, reception, service_types, keyword):
        """
        Combines filter_search and keyword_search. The orders are computed as in data·inclusion:
        - filter_search with city only: distance
        - filter_search with city and keyword_search: 0.5×distance + 0.5×keyword_search_score
        - filter_search without city and keyword_search: keyword_search_score, then the service’s score_qualite
        - filter_search with a region, department or EPCI only: the service’s score_qualite
        """
        queryset = self.filter_search(loc=loc, thematics=thematics, reception=reception, service_types=service_types)

        if isinstance(loc, City):
            queryset = queryset.order_by("-distance_score", "pk")

            if reception not in [
                data_inclusion_v1.ModeAccueil.EN_PRESENTIEL,
                data_inclusion_v1.ModeAccueil.A_DISTANCE,
            ]:
                queryset = queryset.order_by("-is_in_person", "-distance_score", "pk")
        elif loc:
            queryset = queryset.order_by("-score_qualite", "pk")

        if keyword:
            queryset = queryset.keyword_search(keyword)

            if isinstance(loc, City):
                queryset = queryset.annotate(
                    total_score=models.F("distance_score") * 0.5 + models.F("search_score") * 0.5
                ).order_by("-total_score", "pk")
            else:
                queryset = queryset.order_by(
                    Round(models.F("search_score") * 10).desc(), models.F("score_qualite").desc(), "pk"
                )

        return queryset

    @transaction.atomic
    def update_search_index(self):
        """Weighted like data·inclusion's `build_search_index`."""
        thematics = self.model.thematics.through.objects.filter(service=models.OuterRef("pk"))
        structure = Structure.include_inactive.filter(pk=models.OuterRef("structure"))
        self.update(
            search_vector=postgres_search.SearchVector(
                _joined(
                    thematics.values(
                        text=Concat(
                            "genericreferenceitem__label",
                            models.Value(" "),
                            _aliases(insertion_search.SINGLE_WORD_ALIASES),
                            output_field=models.TextField(),
                        )
                    )
                ),
                "name",
                config="french_unaccent",
                weight="A",
            )
            + postgres_search.SearchVector(
                _joined(thematics.values(text=_aliases(insertion_search.MULTI_WORD_ALIASES))),
                config="simple",
                weight="A",
            )
            + postgres_search.SearchVector(
                _joined(
                    Structure.reseaux_porteurs.through.objects.filter(structure=models.OuterRef("structure")).values(
                        "genericreferenceitem__label"
                    )
                ),
                models.Subquery(structure.values("name")),
                "description",
                models.Subquery(structure.values("description")),
                config="french_unaccent",
                weight="B",
            )
            + postgres_search.SearchVector(
                _joined(
                    self.model.publics.through.objects.filter(service=models.OuterRef("pk")).values(
                        "genericreferenceitem__label"
                    )
                ),
                "publics_details",
                config="french_unaccent",
                weight="C",
            )
        )
        WordFrequency.objects.all().delete()
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO insertion_wordfrequency (stem, service_count)
                SELECT word, ndoc FROM ts_stat('SELECT search_vector FROM insertion_service WHERE is_active')
                WHERE word NOT LIKE %(prefix)s
                """,
                {"prefix": f"{insertion_search.MULTI_WORD_PREFIX}%"},
            )


def _joined(queryset):
    return models.Func(
        ArraySubquery(queryset), models.Value(" "), function="array_to_string", output_field=models.TextField()
    )


def _aliases(aliases_by_thematic):
    return models.Func(
        models.Value(aliases_by_thematic, output_field=models.JSONField()),
        "genericreferenceitem__value",
        function="jsonb_extract_path_text",
        output_field=models.TextField(),
    )


class ServiceManager(models.Manager.from_queryset(ServiceQuerySet)):
    def get_queryset(self):
        return super().get_queryset().filter(is_active=True)


class Service(GeolocatedAddressMixin, models.Model):
    uid = models.CharField(unique=True)

    source = models.ForeignKey(
        to=GenericReferenceItem,
        on_delete=models.RESTRICT,
        limit_choices_to={
            "source": GenericReferenceItemSource.DATA_INCLUSION,
            "kind": GenericReferenceItemKind.SOURCE,
        },
        related_name="+",
    )
    source_link = models.URLField(verbose_name="lien vers la source", blank=True, max_length=512)

    structure = models.ForeignKey(Structure, on_delete=models.CASCADE, related_name="services")

    name = models.CharField(verbose_name="nom")
    description = models.TextField(verbose_name="description complète")

    kind = models.ForeignKey(
        verbose_name="type de service",
        to=GenericReferenceItem,
        on_delete=models.RESTRICT,
        limit_choices_to={
            "source": GenericReferenceItemSource.DATA_INCLUSION,
            "kind": GenericReferenceItemKind.SERVICE_KIND,
        },
        null=True,
        related_name="+",
    )

    thematics = models.ManyToManyField(
        verbose_name="thématiques",
        to=GenericReferenceItem,
        limit_choices_to={
            "source": GenericReferenceItemSource.DATA_INCLUSION,
            "kind": GenericReferenceItemKind.THEMATIC,
        },
        related_name="+",
    )

    fee = models.ForeignKey(
        verbose_name="frais",
        to=GenericReferenceItem,
        on_delete=models.RESTRICT,
        limit_choices_to={"source": GenericReferenceItemSource.DATA_INCLUSION, "kind": GenericReferenceItemKind.FEE},
        null=True,
        related_name="+",
    )
    fee_details = models.TextField(verbose_name="frais - précisions", blank=True)

    publics = models.ManyToManyField(
        verbose_name="publics visés",
        to=GenericReferenceItem,
        limit_choices_to={
            "source": GenericReferenceItemSource.DATA_INCLUSION,
            "kind": GenericReferenceItemKind.PUBLIC,
        },
        related_name="+",
    )
    publics_details = models.TextField(verbose_name="publics visés - précisions", blank=True)

    access_conditions_di = models.TextField(verbose_name="critères d’admission (data·inclusion)", blank=True)

    eligibility_zones = ArrayField(
        verbose_name="zones d’éligibilité",
        base_field=models.CharField(),
        default=list,
        blank=True,
    )

    receptions = models.ManyToManyField(
        verbose_name="modes d'accueil",
        to=GenericReferenceItem,
        limit_choices_to={
            "source": GenericReferenceItemSource.DATA_INCLUSION,
            "kind": GenericReferenceItemKind.RECEPTION,
        },
        related_name="+",
    )

    # data·inclusion's mobilization fields
    mobilizations = models.ManyToManyField(
        verbose_name="modes de mobilisation",
        to=GenericReferenceItem,
        limit_choices_to={
            "source": GenericReferenceItemSource.DATA_INCLUSION,
            "kind": GenericReferenceItemKind.MOBILIZATION,
        },
        related_name="+",
    )
    mobilizations_details = models.TextField(verbose_name="modes de mobilisation - précisions", blank=True)
    lien_mobilisation = models.URLField(verbose_name="lien de mobilisation", blank=True, max_length=2000)
    mobilization_publics = models.ManyToManyField(
        verbose_name="personne mobilisatrices",
        to=GenericReferenceItem,
        limit_choices_to={
            "source": GenericReferenceItemSource.DATA_INCLUSION,
            "kind": GenericReferenceItemKind.MOBILIZATION_PUBLIC,
        },
        related_name="+",
    )

    opening_hours = models.CharField(verbose_name="horaires d'accueil", blank=True)
    volume_horaire_hebdomadaire = models.FloatField(verbose_name="volume horaire hebdomadaire", null=True, blank=True)
    nombre_semaines = models.PositiveIntegerField(verbose_name="nombre de semaines", null=True, blank=True)

    contact_full_name = models.CharField(verbose_name="contact", blank=True)
    contact_email = models.EmailField(verbose_name="e-mail du contact", blank=True)
    contact_phone = models.CharField(verbose_name="téléphone du contact", max_length=20, blank=True)

    average_orientation_response_delay_days = models.PositiveIntegerField(
        verbose_name="temps moyen de réponse aux orientations (jour)", null=True
    )

    updated_on = models.DateField(verbose_name="date de modification data·inclusion")
    score_qualite = models.FloatField(verbose_name="score de qualité data·inclusion")

    is_active = models.BooleanField(verbose_name="actif", default=True)

    created_at = models.DateTimeField(verbose_name="date de création", default=timezone.now)
    updated_at = models.DateTimeField(verbose_name="date de modification", auto_now=True)

    search_vector = postgres_search.SearchVectorField(null=True)

    # Opaque data·inclusion payload (`GET /services?extra=true`), outside the v1 schema.
    # DORA currently sends funding_labels, online_form, and forms: [{name, url}]
    # where url is a DORA S3 object key (e.g. production/<uuid>/file.pdf), not an HTTP URL.
    extra = models.JSONField(verbose_name="données complémentaires (data·inclusion)", null=True)

    @property
    def is_dora(self):
        return self.source.value == "dora"

    @property
    def is_update_needed(self):
        return self.updated_on < timezone.localdate() - relativedelta(months=6)

    @property
    def has_prerequisites(self) -> bool:
        return bool(self.access_conditions_di.strip())

    @property
    def from_non_orientable_di_source(self) -> bool:
        return self.source.value in settings.NON_ORIENTABLE_DI_SOURCES

    @property
    def should_mobilize_via_external_link(self) -> bool:
        return bool(self.lien_mobilisation)

    @property
    def is_orientable_via_internal_form(self) -> bool:
        return (
            bool(self.contact_email)
            and not self.should_mobilize_via_external_link
            and not self.from_non_orientable_di_source
        )

    @property
    def display_mobilization_modes(self) -> list[str]:
        EXTERNAL_LINK = "Site web de la structure"
        INTERNAL_FORM = "Formulaire"
        TELEPHONE = "Téléphone"
        EMAIL = "Email"

        modes = []
        if self.should_mobilize_via_external_link:
            modes.append(EXTERNAL_LINK)
        elif self.is_orientable_via_internal_form:
            modes.append(INTERNAL_FORM)
        if self.contact_phone:
            modes.append(TELEPHONE)
        if self.contact_email:
            modes.append(EMAIL)
        return modes

    def generate_extra_credential_documents_info(self) -> list[tuple[str, str]]:
        if not self.extra:
            return []
        return [(form["name"], generate_dora_storage_url(form["url"])) for form in self.extra.get("forms") or []]

    objects = ServiceManager()
    include_inactive = ServiceQuerySet.as_manager()

    class Meta:
        verbose_name = "service d'insertion"
        verbose_name_plural = "services d'insertion"
        base_manager_name = "include_inactive"
        indexes = [GinIndex(fields=["search_vector"])]

    def __str__(self):
        return self.uid

    @property
    def reception_location_label(self):
        reception_values = {reception.value for reception in self.receptions.all()}
        if (
            data_inclusion_v1.ModeAccueil.A_DISTANCE.value in reception_values
            and data_inclusion_v1.ModeAccueil.EN_PRESENTIEL.value not in reception_values
        ):
            return "à distance"
        if self.city:
            return self.city
        return None


class WordFrequency(models.Model):
    """Used to correct typos in keyword searches."""

    stem = models.CharField(verbose_name="radical", primary_key=True)
    service_count = models.PositiveIntegerField(verbose_name="nombre de services contenant le mot")

    class Meta:
        verbose_name = "fréquence d'apparition d'un mot dans les services et structures"
        indexes = [GinIndex(fields=["stem"], name="%(class)s_stem_gin", opclasses=["gin_trgm_ops"])]

    def __str__(self):
        return self.stem


class ServiceSearch(models.Model):
    visit_id = models.UUIDField(verbose_name="identifiant de visite")
    user = models.ForeignKey(User, verbose_name="utilisateur", on_delete=models.CASCADE, null=True, related_name="+")
    prescriber_organization = models.ForeignKey(
        PrescriberOrganization,
        verbose_name="organisation prescriptrice",
        on_delete=models.CASCADE,
        null=True,
        related_name="+",
    )
    company = models.ForeignKey(
        Company,
        verbose_name="entreprise",
        on_delete=models.CASCADE,
        null=True,
        related_name="+",
    )
    job_seeker = models.ForeignKey(
        User, verbose_name="candidat", on_delete=models.SET_NULL, null=True, related_name="+"
    )
    loc_kind = models.CharField(verbose_name="type de lieu", blank=True)
    loc_code = models.CharField(verbose_name="code du lieu", blank=True)
    keyword = models.CharField(verbose_name="mot-clé", blank=True)
    categories = ArrayField(models.CharField(), verbose_name="thématiques")
    reception = models.CharField(verbose_name="mode d'accueil", blank=True)
    services = ArrayField(models.CharField(), verbose_name="types de service")
    funding_labels = ArrayField(models.CharField(), verbose_name="financeurs")
    page = models.PositiveIntegerField(verbose_name="page")
    num_results = models.PositiveIntegerField(verbose_name="nombre de résultats")
    result_uids = ArrayField(models.CharField(), verbose_name="services affichés")
    created_at = models.DateTimeField(verbose_name="date de création", auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "recherche de services"
        verbose_name_plural = "recherches de services"


class MobilizationEventManager(models.Manager):
    def create_mobilization_event(
        self, *, session_key, kind, user, organization, structure, service=None, service_external_link=""
    ):
        # The provided organization can be a prescriber organization, a company,
        # or None if the user is not authenticated
        prescriber_organization = organization if isinstance(organization, PrescriberOrganization) else None
        company = organization if isinstance(organization, Company) else None

        if user.is_authenticated and not user.is_job_seeker and not prescriber_organization and not company:
            # Ignore labor inspectors and itou_staff
            return

        MobilizationEvent(
            hashed_session_key=hashlib.sha256(session_key.encode()).hexdigest(),
            kind=kind,
            user=user if user.is_authenticated else None,
            prescriber_organization=prescriber_organization,
            company=company,
            structure=structure,
            service=service,
            service_external_link=service_external_link,
        ).save()


class MobilizationEvent(models.Model):
    hashed_session_key = models.CharField(verbose_name="hash de la clé de session", max_length=64)
    kind = models.CharField(verbose_name="type", choices=MobilizationEventKind)
    user = models.ForeignKey(User, verbose_name="utilisateur", on_delete=models.CASCADE, null=True, related_name="+")
    prescriber_organization = models.ForeignKey(
        PrescriberOrganization,
        verbose_name="organisation prescriptrice",
        on_delete=models.CASCADE,
        null=True,
        related_name="+",
    )
    company = models.ForeignKey(
        Company,
        verbose_name="entreprise",
        on_delete=models.CASCADE,
        null=True,
        related_name="+",
    )
    service = models.ForeignKey(Service, on_delete=models.CASCADE, null=True, related_name="+")
    structure = models.ForeignKey(Structure, on_delete=models.CASCADE, related_name="+")
    service_external_link = models.CharField(verbose_name="lien externe", blank=True)
    orientation = models.ForeignKey(
        "Orientation",
        verbose_name="orientation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mobilization_events",
    )
    created_at = models.DateTimeField(verbose_name="date de création", auto_now_add=True)

    objects = MobilizationEventManager()

    class Meta:
        verbose_name = "intention de mise en relation (iMER)"
        verbose_name_plural = "intentions de mise en relation (iMER)"

        constraints = [
            models.CheckConstraint(
                name="service_and_structure_kind_coherence",
                condition=models.Q(
                    kind__in=[
                        MobilizationEventKind.SERVICE_ORIENTATION,
                        MobilizationEventKind.SERVICE_CONTACT,
                        MobilizationEventKind.SERVICE_EXT_LINK,
                    ],
                    service__isnull=False,
                )
                | models.Q(kind=MobilizationEventKind.STRUCTURE_CONTACT, service__isnull=True),
            ),
            models.CheckConstraint(
                name="service_external_link_coherence",
                condition=models.Q(kind=MobilizationEventKind.SERVICE_EXT_LINK) & ~models.Q(service_external_link="")
                | (~models.Q(kind=MobilizationEventKind.SERVICE_EXT_LINK) & models.Q(service_external_link="")),
            ),
        ]


class MobilizationEmail(models.Model):
    inbound_parsing_key = models.CharField(verbose_name="clé d’inbound parsing", unique=True, default=generate_key)
    service = models.ForeignKey(Service, on_delete=models.CASCADE, related_name="+")
    mobilization_event = models.ForeignKey(MobilizationEvent, on_delete=models.SET_NULL, null=True, related_name="+")
    sender = models.ForeignKey(User, verbose_name="expéditeur", on_delete=models.CASCADE, related_name="+")
    sender_prescriber_organization = models.ForeignKey(
        "prescribers.PrescriberOrganization",
        verbose_name="organisation prescriptrice émettrice",
        null=True,
        blank=True,
        on_delete=models.RESTRICT,
        related_name="+",
    )
    sender_company = models.ForeignKey(
        "companies.Company",
        verbose_name="entreprise émettrice",
        null=True,
        blank=True,
        on_delete=models.RESTRICT,
        related_name="+",
    )
    sent_at = models.DateTimeField(verbose_name="date d’envoi du mail", auto_now_add=True)
    answered_at = models.DateTimeField(verbose_name="date de réception de la réponse", null=True, blank=True)

    class Meta:
        verbose_name = "mise en relation par mail"
        verbose_name_plural = "mises en relation par mail"
        constraints = [
            models.CheckConstraint(
                name="sender_organization_coherence",
                condition=models.Q(sender_prescriber_organization__isnull=True, sender_company__isnull=False)
                | models.Q(sender_prescriber_organization__isnull=False, sender_company__isnull=True),
            )
        ]

    def free_form_email_to_service(self, body_message):
        inbound_parsing_email = generate_inbound_parsing_address(
            kind=InboundParsingKind.SERVICE_ANSWER, key=self.inbound_parsing_key
        )
        sender_organization = self.sender_prescriber_organization or self.sender_company

        from_email = Address(
            display_name=f"{self.sender.get_full_name()} {product_name('via')}", addr_spec=settings.DEFAULT_FROM_EMAIL
        )
        to = [self.service.contact_email]
        reply_to = [
            Address(
                display_name=f"{self.sender.get_full_name()} {product_name('via')}", addr_spec=inbound_parsing_email
            )
        ]
        context = {
            "sender": self.sender,
            "sender_organization": sender_organization,
            "body_message": body_message,
            "sender_name": self.sender.get_full_name(),
            "display_attachments_warning": True,
        }

        subject = "insertion/email/free_form_email_to_service_subject.txt"
        body = "insertion/email/free_form_email_body.md"
        return get_email_message(to, context, subject, body, from_email=from_email, reply_to=reply_to)

    def free_form_email_to_sender(self, body_message, from_email, from_name, reply_to):
        sender_organization = self.sender_prescriber_organization or self.sender_company

        to = [self.sender.email]
        reply_to = [reply_to]
        context = {
            "sender": self.sender,
            "sender_organization": sender_organization,
            "body_message": body_message,
            "sender_name": from_name,
            "display_attachments_warning": False,
        }

        subject = "insertion/email/free_form_email_to_sender_subject.txt"
        body = "insertion/email/free_form_email_body.md"
        return get_email_message(to, context, subject, body, from_email=from_email, reply_to=reply_to)


class OrientationWorkflow(xwf_models.Workflow):
    """
    The Orientation workflow.
    https://django-xworkflows.readthedocs.io/
    """

    states = OrientationStatus.choices
    initial_state = OrientationStatus.PENDING

    transitions = (
        (OrientationTransition.ACCEPT, OrientationStatus.PENDING, OrientationStatus.ACCEPTED),
        (OrientationTransition.REFUSE, OrientationStatus.PENDING, OrientationStatus.REFUSED),
        (OrientationTransition.EXPIRE, OrientationStatus.PENDING, OrientationStatus.EXPIRED),
    )

    log_model = "insertion.OrientationTransitionLog"


class Orientation(xwf_models.WorkflowEnabled, models.Model):
    PENDING_EXPIRATION_PERIOD_DAYS = 30  # as in DORA
    REMINDER_EMAIL_DELAY_DAYS = 10  # as in DORA
    DOCUMENTS_EXPIRATION_MONTHS = 6  # as in DORA

    id = models.UUIDField(primary_key=True, editable=False, default=uuid.uuid4)

    beneficiary = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="usager",
        on_delete=models.RESTRICT,
        related_name="orientations",
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="émetteur",
        on_delete=models.RESTRICT,
        related_name="orientations_sent",
    )
    sender_kind = models.CharField(
        verbose_name="type de l'émetteur",
        choices=SenderKind.choices,
    )
    sender_prescriber_organization = models.ForeignKey(
        "prescribers.PrescriberOrganization",
        verbose_name="organisation prescriptrice émettrice",
        null=True,
        blank=True,
        on_delete=models.RESTRICT,
        related_name="orientations_sent",
    )
    sender_company = models.ForeignKey(
        "companies.Company",
        verbose_name="entreprise émettrice",
        null=True,
        blank=True,
        on_delete=models.RESTRICT,
        related_name="orientations_sent",
    )
    service = models.ForeignKey(
        Service,
        verbose_name="service d'insertion",
        # FIXME: import_structures_and_services may delete services and would fail.
        # Define what we want to do (archive? drop orientations?) and update the script if necessary.
        on_delete=models.RESTRICT,
        related_name="orientations",
    )

    # Not collected by the current orientation wizard; required for the detail page.
    # Populated later via wizard extensions.
    beneficiary_contact_preferences = ArrayField(
        models.CharField(max_length=10, choices=BeneficiaryContactPreference.choices),
        verbose_name="préférences de contact de l’usager",
        default=list,
        blank=True,
    )
    beneficiary_other_contact_method = models.CharField(
        verbose_name="autre méthode de contact de l’usager",
        max_length=280,
        blank=True,
    )
    beneficiary_availability = models.DateField(
        verbose_name="disponibilité de l’usager",
        null=True,
        blank=True,
    )
    requirements = ArrayField(
        models.CharField(max_length=480),
        verbose_name="critères",
        default=list,
        blank=True,
    )
    situation = ArrayField(
        models.CharField(max_length=480),
        verbose_name="situation",
        default=list,
        blank=True,
    )
    situation_other = models.CharField(
        verbose_name="situation - autre",
        max_length=480,
        blank=True,
    )

    referent_last_name = models.CharField(verbose_name="nom du référent", max_length=140)
    referent_first_name = models.CharField(verbose_name="prénom du référent", max_length=140)
    referent_phone = models.CharField(verbose_name="téléphone du référent", max_length=10, blank=True)
    referent_email = models.EmailField(verbose_name="e-mail du référent")
    orientation_reasons = models.TextField(verbose_name="motif de l'orientation", blank=True)

    refusal_reasons = ArrayField(
        models.CharField(max_length=30, choices=OrientationRefusalReason.choices),
        verbose_name="motifs de refus",
        default=list,
    )
    refusal_details = models.TextField(verbose_name="détails du refus", blank=True)

    status = xwf_models.StateField(OrientationWorkflow, verbose_name="statut")

    processing_date = models.DateTimeField(verbose_name="date de traitement", null=True, blank=True)
    duration_weekly_hours = models.PositiveIntegerField(
        verbose_name="nombre d'heures par semaine",
        null=True,
        blank=True,
    )
    duration_weeks = models.PositiveIntegerField(
        verbose_name="nombre de semaines",
        null=True,
        blank=True,
    )

    data_protection_commitment = models.BooleanField(
        verbose_name="engagement RGPD accompagnateur",
        default=False,
    )

    documents = models.ManyToManyField(File, verbose_name="documents joints", related_name="orientations")

    last_reminder_email_sent_at = models.DateTimeField(
        verbose_name="date d’envoi du dernier rappel par email", blank=True, null=True
    )
    created_at = models.DateTimeField(verbose_name="date de création", default=timezone.now)
    updated_at = models.DateTimeField(verbose_name="date de modification", auto_now=True)

    class Meta:
        verbose_name = "orientation"
        verbose_name_plural = "orientations"
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        sender_kind=SenderKind.PRESCRIBER,
                        sender_prescriber_organization__isnull=False,
                        sender_company__isnull=True,
                    )
                    | models.Q(
                        sender_kind=SenderKind.EMPLOYER,
                        sender_company__isnull=False,
                        sender_prescriber_organization__isnull=True,
                    )
                ),
                name="orientation_sender_organization_consistent",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status=OrientationStatus.REFUSED)
                    & ~models.Q(refusal_reasons=[])
                    & ~models.Q(refusal_details="")
                )
                | (~models.Q(status=OrientationStatus.REFUSED) & models.Q(refusal_reasons=[], refusal_details="")),
                name="orientation_refusal_status_and_reasons_consistent",
            ),
        ]

    def __str__(self):
        return str(self.id)

    def delete_documents(self):
        # Delete the relation, delete_unused_files management command handles the actual deletion from S3
        self.documents.clear()

    @property
    def sender_organization(self):
        return self.sender_prescriber_organization or self.sender_company

    @property
    def documents_details(self):
        return [
            (
                document.key.split("/")[-1],
                reverse("insertion_views:document_download", kwargs={"document_id": document.pk}),
            )
            for document in self.documents.all()
        ]

    @property
    def beneficiary_contact_preferences_display(self):
        return ", ".join(
            f"{BeneficiaryContactPreference.OTHER.label} ({self.beneficiary_other_contact_method})"
            if preference == BeneficiaryContactPreference.OTHER and self.beneficiary_other_contact_method
            else BeneficiaryContactPreference(preference).label
            for preference in self.beneficiary_contact_preferences
        )

    @property
    def duration_total(self) -> int | None:
        if not self.duration_weeks or not self.duration_weekly_hours:
            return None
        return self.duration_weekly_hours * self.duration_weeks

    @property
    def sender_is_referent(self):
        return self.referent_email.casefold() == self.sender.email.casefold()

    @property
    def sender_can_view_personal_information(self):
        if self.sender_company:
            return True
        return self.sender_prescriber_organization.is_authorized

    @property
    def new_service_search_url(self):
        query = {"job_seeker_public_id": self.beneficiary.public_id}
        if (city_slug := self.beneficiary.city_slug) and self.sender_can_view_personal_information:
            query["loc"] = city_slug
        return get_absolute_url(reverse("search:services_results", query=query))

    @before_transition(OrientationTransition.ACCEPT, OrientationTransition.REFUSE)
    def set_processing_date(self, *args, **kwargs):
        self.processing_date = timezone.now()

    @after_transition(OrientationTransition.ACCEPT, OrientationTransition.REFUSE)
    def update_service_average_orientation_response_delay(self, *args, **kwargs):
        service = self.service
        orientations = service.orientations.filter(
            status__in=[OrientationStatus.ACCEPTED, OrientationStatus.REFUSED],
            processing_date__isnull=False,
        )
        avg_response_delay = orientations.aggregate(
            avg=models.Avg(models.F("processing_date") - models.F("created_at"))
        )["avg"]
        if avg_response_delay is None:
            average_days = None
        else:
            # Ceil: 1.49 days (~36h) must not display as "dans les 24h".
            average_days = math.ceil(avg_response_delay.total_seconds() / (60 * 60 * 24))

        Service.include_inactive.filter(pk=service.pk).update(average_orientation_response_delay_days=average_days)

    # Transitions
    @xwf_models.transition()
    def accept(self):
        process_link = OrientationProcessLink.objects.create(orientation=self)
        process_link.email_accepted_orientation_for_structure.send()
        if not self.sender_is_referent:
            self.email_accepted_orientation_for_referent.send()
        self.notification_accepted_for_beneficiary.send()
        self.notification_accepted_for_sender.send()

    @xwf_models.transition()
    def refuse(self):
        self.delete_documents()

        process_link = OrientationProcessLink.objects.create(orientation=self)
        process_link.email_refused_orientation_for_structure.send()
        if not self.sender_is_referent:
            self.email_refused_orientation_for_referent.send()
        self.notification_refused_for_beneficiary.send()
        self.notification_refused_for_sender.send()

    @xwf_models.transition()
    def expire(self):
        self.delete_documents()

        process_link = OrientationProcessLink.objects.create(orientation=self)
        process_link.email_expired_orientation_for_structure.send()
        if not self.sender_is_referent:
            self.email_expired_orientation_for_referent.send()
        self.notification_expired_for_beneficiary.send()
        self.notification_expired_for_sender.send()

    def send_reminder_email(self):
        process_link = OrientationProcessLink.objects.create(orientation=self)
        process_link.email_reminder_for_structure.send()

    # Notifications
    @property
    def notification_new_for_beneficiary(self):
        return orientation_notifications.NewOrientationForBeneficiary(self.beneficiary, orientation=self)

    @property
    def notification_new_for_sender(self):
        return orientation_notifications.NewOrientationForSender(self.sender, orientation=self)

    @property
    def notification_accepted_for_beneficiary(self):
        return orientation_notifications.AcceptedOrientationForBeneficiary(self.beneficiary, orientation=self)

    @property
    def notification_accepted_for_sender(self):
        return orientation_notifications.AcceptedOrientationForSender(self.sender, orientation=self)

    @property
    def notification_refused_for_beneficiary(self):
        return orientation_notifications.RefusedOrientationForBeneficiary(self.beneficiary, orientation=self)

    @property
    def notification_refused_for_sender(self):
        return orientation_notifications.RefusedOrientationForSender(self.sender, orientation=self)

    @property
    def notification_expired_for_beneficiary(self):
        return orientation_notifications.ExpiredOrientationForBeneficiary(self.beneficiary, orientation=self)

    @property
    def notification_expired_for_sender(self):
        return orientation_notifications.ExpiredOrientationForSender(self.sender, orientation=self)

    # Emails (to users that do not have an account)
    @property
    def email_new_orientation_for_referent(self):
        to = [self.referent_email]
        context = {
            "orientation": self,
            "reminder_one_delay_days": self.REMINDER_EMAIL_DELAY_DAYS,
            "reminder_two_delay_days": self.REMINDER_EMAIL_DELAY_DAYS * 2,
        }
        subject = "insertion/email/new_for_referent_subject.txt"
        body = "insertion/email/new_for_referent_body.md"
        return get_email_message(to, context, subject, body)

    @property
    def email_accepted_orientation_for_referent(self):
        to = [self.referent_email]
        context = {
            "orientation": self,
        }
        subject = "insertion/email/accepted_for_referent_subject.txt"
        body = "insertion/email/accepted_for_referent_body.md"
        return get_email_message(to, context, subject, body)

    @property
    def email_refused_orientation_for_referent(self):
        to = [self.referent_email]
        context = {
            "orientation": self,
            "reasons": [OrientationRefusalReason(reason).label for reason in self.refusal_reasons],
        }
        subject = "insertion/email/refused_for_referent_subject.txt"
        body = "insertion/email/refused_for_referent_body.md"
        return get_email_message(to, context, subject, body)

    @property
    def email_expired_orientation_for_referent(self):
        to = [self.referent_email]
        context = {
            "orientation": self,
        }
        subject = "insertion/email/expired_for_referent_subject.txt"
        body = "insertion/email/expired_for_referent_body.md"
        return get_email_message(to, context, subject, body)


class OrientationTransitionLog(xwf_models.BaseTransitionLog):
    MODIFIED_OBJECT_FIELD = "orientation"

    orientation = models.ForeignKey(Orientation, related_name="logs", on_delete=models.CASCADE)

    class Meta:
        verbose_name = "log des transitions de l’orientation"
        verbose_name_plural = "logs des transitions de l’orientation"
        ordering = ["-timestamp"]

    def __str__(self):
        return str(self.id)


def _generate_key():
    return secrets.token_urlsafe(32)


class OrientationProcessLink(models.Model):
    MAX_VALIDITY_SECONDS = 7 * 24 * 3600  # 7 days

    id = models.CharField(primary_key=True, default=_generate_key)
    orientation = models.ForeignKey(Orientation, on_delete=models.CASCADE, related_name="process_links")
    created_at = models.DateTimeField(verbose_name="date de création", default=timezone.now, db_index=True)
    first_opened_at = models.DateTimeField(verbose_name="date du premier clic", null=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "lien magique de traitement"
        verbose_name_plural = "liens magiques de traitement"

    @property
    def process_link(self):
        """
        Link present in the email sent to the service provider.
        """
        return get_absolute_url(
            reverse("insertion_views:orientation_details_for_service_provider", query={"token": self.pk})
        )

    @property
    def is_valid(self):
        return timezone.now() <= self.created_at + datetime.timedelta(seconds=self.MAX_VALIDITY_SECONDS)

    # Emails
    @property
    def email_new_orientation_for_structure(self):
        to = [self.orientation.service.contact_email]
        context = {
            "process_link": self.process_link,
            "orientation": self.orientation,
        }
        subject = "insertion/email/new_for_structure_subject.txt"
        body = "insertion/email/new_for_structure_body.md"
        return get_email_message(to, context, subject, body)

    @property
    def email_accepted_orientation_for_structure(self):
        to = [self.orientation.service.contact_email]
        context = {
            "process_link": self.process_link,
            "orientation": self.orientation,
        }
        subject = "insertion/email/accepted_for_structure_subject.txt"
        body = "insertion/email/accepted_for_structure_body.md"
        return get_email_message(to, context, subject, body)

    @property
    def email_refused_orientation_for_structure(self):
        to = [self.orientation.service.contact_email]
        context = {
            "process_link": self.process_link,
            "orientation": self.orientation,
            "reasons": [OrientationRefusalReason(reason).label for reason in self.orientation.refusal_reasons],
        }
        subject = "insertion/email/refused_for_structure_subject.txt"
        body = "insertion/email/refused_for_structure_body.md"
        return get_email_message(to, context, subject, body)

    @property
    def email_expired_orientation_for_structure(self):
        to = [self.orientation.service.contact_email]
        context = {
            "process_link": self.process_link,
            "orientation": self.orientation,
        }
        subject = "insertion/email/expired_for_structure_subject.txt"
        body = "insertion/email/expired_for_structure_body.md"
        return get_email_message(to, context, subject, body)

    @property
    def email_new_link_for_structure(self):
        to = [self.orientation.service.contact_email]
        context = {
            "process_link": self.process_link,
            "orientation": self.orientation,
        }
        subject = "insertion/email/new_link_for_structure_subject.txt"
        body = "insertion/email/new_link_for_structure_body.md"
        return get_email_message(to, context, subject, body)

    @property
    def email_reminder_for_structure(self):
        to = [self.orientation.service.contact_email]
        context = {
            "process_link": self.process_link,
            "orientation": self.orientation,
            "days_count": (timezone.now() - self.orientation.created_at).days,
        }
        subject = "insertion/email/reminder_for_structure_subject.txt"
        body = "insertion/email/reminder_for_structure_body.md"
        return get_email_message(to, context, subject, body)
