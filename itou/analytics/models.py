import uuid

from django.db import models
from django.forms import ValidationError
from django.utils import timezone

from itou.common_apps.address.departments import DEPARTMENTS
from itou.users import enums as users_enums


class DatumCode(models.TextChoices):
    # Employee record - Base
    EMPLOYEE_RECORD_COUNT = "ER-001", "FS totales"
    EMPLOYEE_RECORD_DELETED = "ER-002", "FS (probablement) supprimées"
    # Employee record - Lifecycle
    EMPLOYEE_RECORD_PROCESSED_AT_FIRST_EXCHANGE = "ER-101", "FS intégrées (0000) au premier retour"
    EMPLOYEE_RECORD_WITH_ERROR_AT_FIRST_EXCHANGE = "ER-102", "FS avec une erreur au premier retour"
    EMPLOYEE_RECORD_WITH_ERROR_3436_AT_FIRST_EXCHANGE = "ER-102-3436", "FS avec une erreur 3436 au premier retour"
    EMPLOYEE_RECORD_WITH_AT_LEAST_ONE_ERROR = "ER-103", "FS ayant eu au moins un retour en erreur"
    # Approval - Base
    APPROVAL_COUNT = "AP-001", "PASS IAE total"
    APPROVAL_CANCELLED = "AP-002", "PASS IAE annulés"
    # Approval - PE notification cycle
    APPROVAL_PE_NOTIFY_SUCCESS = "AP-101", "PASS IAE synchronisés avec succès avec pole emploi"
    APPROVAL_PE_NOTIFY_PENDING = "AP-102", "PASS IAE en attente de synchronisation avec pole emploi"
    APPROVAL_PE_NOTIFY_ERROR = "AP-103", "PASS IAE en erreur de synchronisation avec pole emploi"
    APPROVAL_PE_NOTIFY_READY = "AP-104", "PASS IAE prêts à être synchronisés avec pole emploi"
    # Users
    USER_COUNT = "US-101", "Nombre d'utilisateurs"
    USER_JOB_SEEKER_COUNT = "US-111", "Nombre de demandeurs d'emploi"
    USER_PRESCRIBER_COUNT = "US-112", "Nombre de prescripteurs"
    USER_EMPLOYER_COUNT = "US-113", "Nombre d'employeurs"
    USER_LABOR_INSPECTOR_COUNT = "US-114", "Nombre d'inspecteurs du travail"
    USER_ITOU_STAFF_COUNT = "US-115", "Nombre d'administrateurs"
    # Old Users stats
    OLD_USER_COUNT = "US-001", "Nombre d'utilisateurs (ancien calcul)"
    OLD_USER_JOB_SEEKER_COUNT = "US-011", "Nombre de demandeurs d'emploi (ancien calcul)"
    OLD_USER_PRESCRIBER_COUNT = "US-012", "Nombre de prescripteurs (ancien calcul)"
    OLD_USER_EMPLOYER_COUNT = "US-013", "Nombre d'employeurs (ancien calcul)"
    OLD_USER_LABOR_INSPECTOR_COUNT = "US-014", "Nombre d'inspecteurs du travail (ancien calcul)"
    OLD_USER_ITOU_STAFF_COUNT = "US-015", "Nombre d'administrateurs (ancien calcul)"
    # API usage
    API_TOTAL_CALLS = "API-001", "API : total d'appels reçus"
    API_TOTAL_UV = "API-002", "API : total de visiteurs uniques"
    API_TOTAL_CALLS_CANDIDATS = "API-003", "API candidats : total d'appels reçus"
    API_TOTAL_UV_CANDIDATS = "API-004", "API candidats : total de visiteurs uniques"
    API_TOTAL_CALLS_GEIQ = "API-005", "API GEIQ : total d'appels reçus"
    API_TOTAL_UT_GEIQ = "API-006", "API GEIQ : total de jetons uniques"
    API_TOTAL_CALLS_ER = "API-007", "API FS : total d'appels reçus"
    API_TOTAL_UV_ER = "API-008", "API FS : total de visiteurs uniques"
    API_TOTAL_CALLS_MARCHE = "API-009", "API Le marché : total d'appels reçus"
    API_TOTAL_CALLS_SIAES = "API-010", "API siaes : total d'appels reçus"
    API_TOTAL_UV_SIAES = "API-011", "API siaes : total de visiteurs uniques (par adresse IP)"
    API_TOTAL_CALLS_STRUCTURES = "API-012", "API structures : total d'appels reçus"
    API_TOTAL_CALLS_JOB_APP_SEARCH = "API-013", "API candidatures : total d'appels reçus"
    API_TOTAL_UT_JOB_APP_SEARCH = "API-014", "API candidatures : total de jetons uniques"
    # Tech metrics
    OLD_TECH_SENTRY_APDEX = "SENTRY-001", "Apdex"
    OLD_TECH_SENTRY_FAILURE_RATE = "SENTRY-002", "Taux de requêtes en échec"
    TECH_UPDOWN_UPTIME = "UPDOWN-001", "Taux de disponibilité"
    TECH_UPDOWN_APDEX = "UPDOWN-002", "Apdex"
    TECH_GH_TOTAL_BUGS = "GITHUB-001", "Total des PR de correctifs fusionnées aujourd'hui"
    # Archive
    ANONYMIZED_PROFESSIONALS_DELETED = "ARCH-001", "Archive : Nombre de professionnels anonymisés"
    ANONYMIZED_PROFESSIONALS_NOT_DELETED = "ARCH-002", "Archive : Nombre de professionnels anonymisés non supprimés"
    ANONYMIZED_JOB_SEEKERS = "ARCH-003", "Archive : Nombre de demandeurs d'emploi anonymisés"
    ANONYMIZED_APPLICATIONS = "ARCH-004", "Archive : Nombre de candidatures anonymisées"
    ANONYMIZED_APPROVALS = "ARCH-005", "Archive : Nombre de PASS IAE anonymisés"
    ANONYMIZED_CANCELLED_APPROVALS = "ARCH-006", "Archive : Nombre de PASS IAE annulés anonymisés"
    ANONYMIZED_IAE_ELIGIBILITY_DIAGNOSIS = "ARCH-007", "Archive : Nombre de diagnostics d'éligibilité IAE anonymisés"
    ANONYMIZED_GEIQ_ELIGIBILITY_DIAGNOSIS = "ARCH-008", "Archive : Nombre de diagnostics d'éligibilité GEIQ anonymisés"
    NOTIFIED_JOB_SEEKERS = "ARCH-009", "Archive : Nombre de demandeurs d'emploi notifiés"
    NOTIFIED_PROFESSIONALS = "ARCH-010", "Archive : Nombre de professionnels notifiés"
    NOTIFIABLE_JOB_SEEKERS = "ARCH-011", "Archive : Nombre de demandeurs d'emploi notifiables"
    NOTIFIABLE_PROFESSIONALS = "ARCH-012", "Archive : Nombre de professionnels notifiables"


PERCENTAGE_DATUM = [
    DatumCode.OLD_TECH_SENTRY_APDEX,
    DatumCode.OLD_TECH_SENTRY_FAILURE_RATE,
    DatumCode.TECH_UPDOWN_UPTIME,
    DatumCode.TECH_UPDOWN_APDEX,
]


class StatsUserKind(models.TextChoices):
    """UserKind for dashboard display stats"""

    JOB_SEEKER = users_enums.KIND_JOB_SEEKER, "candidat"
    PRESCRIBER = users_enums.KIND_PRESCRIBER, "prescripteur"
    EMPLOYER = users_enums.KIND_EMPLOYER, "employeur"
    LABOR_INSPECTOR = users_enums.KIND_LABOR_INSPECTOR, "inspecteur du travail"
    ITOU_STAFF = users_enums.KIND_ITOU_STAFF, "administrateur"


class Datum(models.Model):
    """Store an aggregated `value` of the `code` data point for the specified `bucket`."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)

    code = models.TextField(choices=DatumCode.choices)
    bucket = models.TextField()
    value = models.IntegerField()  # Integer offers the best balance between range, storage size, and performance

    measured_at = models.DateTimeField(default=timezone.now)  # Not using auto_now_add=True to allow overrides

    class Meta:
        verbose_name_plural = "data"
        unique_together = ["code", "bucket"]
        indexes = [models.Index(fields=["measured_at", "code"])]

    def get_value_display(self):
        """
        `value` column being an integer, it's impossible to store percentage values without lowering its accuracy.
        So, store the original value multiplied by 10,000 and display it divided by 100.
        """
        if self.code in PERCENTAGE_DATUM:
            return self.value / 100
        return self.value

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)

    def clean(self):
        if not isinstance(self.value, int):
            raise ValidationError(f"{self.value} is not an integer.")


class StatsDashboardVisit(models.Model):
    dashboard_id = models.IntegerField(verbose_name="ID tableau de bord Metabase")
    dashboard_name = models.TextField(verbose_name="nom de la vue du tableau de bord")
    department = models.CharField(verbose_name="département", choices=DEPARTMENTS.items(), max_length=3, null=True)
    region = models.TextField(verbose_name="région", null=True)
    current_company_id = models.IntegerField(verbose_name="ID entreprise courante", null=True)
    current_prescriber_organization_id = models.IntegerField(
        verbose_name="ID organisation prescriptrice courante", null=True
    )
    current_institution_id = models.IntegerField(verbose_name="ID institution courante", null=True)
    user_kind = models.TextField(verbose_name="type d'utilisateur", choices=StatsUserKind.choices)
    user_id = models.IntegerField(verbose_name="ID utilisateur")

    measured_at = models.DateTimeField(default=timezone.now)  # Not using auto_now_add=True to allow overrides

    class Meta:
        verbose_name_plural = "visite de tableau de bord"
