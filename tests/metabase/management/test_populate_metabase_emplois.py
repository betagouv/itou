import datetime
import decimal
import itertools
import uuid

import pytest
from django.contrib.gis.geos import Point
from django.core import management
from django.db import connection, transaction
from django.utils import timezone
from freezegun import freeze_time
from itoutils.django.testing import assertSnapshotQueries

from itou.approvals.enums import Origin
from itou.cities.models import City
from itou.common_apps.address.departments import DEPARTMENTS
from itou.companies.enums import (
    CompanyKind,
    ContractType,
    ProSupportReportAutonomy,
    ProSupportReportBarrier,
    ProSupportReportOrientation,
    ProSupportReportRecipientSource,
    ProSupportReportSolution,
)
from itou.companies.models import JobDescription, SiaeACIConvergencePHC
from itou.eligibility.enums import AdministrativeCriteriaKind, AuthorKind
from itou.eligibility.models import AdministrativeCriteria, SelectedAdministrativeCriteria
from itou.geiq_assessments.enums import AllowanceJustificationReason, AllowanceRefusalReason, AssessmentState
from itou.geiq_assessments.models import AssessmentInstitutionLink
from itou.geo.utils import coords_to_geometry
from itou.insertion.enums import MobilizationEventKind, OrientationStatus
from itou.institutions.enums import InstitutionKind
from itou.job_applications.enums import JobApplicationState, SenderKind
from itou.job_applications.models import JobApplicationTransitionLog, JobApplicationWorkflow
from itou.jobs.models import Rome
from itou.metabase.tables import (
    geiq_assessments,
    job_applications,
    job_seeker_assignments,
    mobilization_emails,
    mobilization_events,
    orientations,
    pro_support_reports,
    services,
)
from itou.metabase.tables.utils import hash_content
from itou.prescribers.enums import PrescriberOrganizationKind
from itou.users.enums import KIND_EMPLOYER, KIND_PRESCRIBER, ActionKind, AssignmentEndReason, IdentityProvider
from itou.utils.db import dictfetchall
from itou.utils.types import InclusiveDateRange
from tests.analytics.factories import DatumFactory, StatsDashboardVisitFactory
from tests.approvals.factories import (
    ApprovalFactory,
    ProlongationFactory,
    ProlongationRequestDenyInformationFactory,
    SuspensionFactory,
)
from tests.cities.factories import create_city_geispolsheim, create_city_vannes
from tests.companies.factories import (
    CompanyFactory,
    CompanyMembershipFactory,
    JobDescriptionFactory,
    ProSupportReportFactory,
)
from tests.eligibility.factories import IAEEligibilityDiagnosisFactory
from tests.geiq_assessments.factories import (
    AssessmentCampaignFactory,
    AssessmentFactory,
    EmployeeContractFactory,
    EmployeeFactory,
)
from tests.geo.factories import create_qpv
from tests.insertion.factories import (
    MobilizationEmailFactory,
    MobilizationEventFactory,
    OrientationFactory,
    ServiceFactory,
)
from tests.institutions.factories import InstitutionFactory, InstitutionMembershipFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.jobs.factories import create_test_romes_and_appellations
from tests.prescribers.factories import (
    PrescriberMembershipFactory,
    PrescriberOrganizationFactory,
    PrescriberOrganizationWith2MembershipFactory,
)
from tests.siae_evaluations.factories import (
    EvaluatedAdministrativeCriteriaFactory,
    EvaluatedJobApplicationFactory,
    EvaluatedSiaeFactory,
    EvaluationCampaignFactory,
)
from tests.users.factories import JobSeekerAssignmentFactory, JobSeekerFactory, PrescriberFactory, ProfessionalFactory


@freeze_time("2023-03-10")
@pytest.mark.django_db(transaction=True)
def test_populate_all():
    """Check the command runs correctly"""
    management.call_command("populate_metabase_emplois", mode="all")


@freeze_time("2023-03-10")
@pytest.mark.django_db(transaction=True)
def test_populate_references(snapshot):
    date_maj = timezone.localdate()
    rome = Rome.objects.create(code="M1805", name="")
    city = City.objects.create(
        name="Geispolsheim",
        slug="geispolsheim-67",
        department="67",
        coords=Point(7.644817, 48.515883),
        post_codes=["67118"],
        code_insee="67152",
    )
    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="references")

    with connection.cursor() as cursor:
        rome = Rome.objects.get()
        cursor.execute("SELECT * FROM codes_rome")
        rows = cursor.fetchall()
        assert rows == [
            (
                "M1805",
                rome.name,
                date_maj,
            ),
        ]

        cursor.execute("SELECT * FROM communes")
        rows = cursor.fetchall()
        assert rows == [
            (
                city.name,
                city.code_insee,
                city.latitude,
                city.longitude,
                "Statut ZRR inconnu",
                date_maj,
            ),
        ]


@freeze_time("2023-03-10")
@pytest.mark.django_db(transaction=True)
def test_populate_analytics(snapshot):
    date_maj = timezone.localdate()
    data0 = DatumFactory(code="ER-101", bucket="2021-12-31")
    data1 = DatumFactory(code="ER-102", bucket="2020-10-17")
    data2 = DatumFactory(code="ER-102-3436", bucket="2022-08-16")

    stats1 = StatsDashboardVisitFactory()
    stats2 = StatsDashboardVisitFactory()

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="analytics")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM c1_analytics_v0 ORDER BY date")
        rows = cursor.fetchall()
        assert rows == [
            (
                str(data1.pk),
                "ER-102",
                "2020-10-17",
                data1.value,
                "FS avec une erreur au premier retour",
                date_maj,
            ),
            (
                str(data0.pk),
                "ER-101",
                "2021-12-31",
                data0.value,
                "FS intégrées (0000) au premier retour",
                date_maj,
            ),
            (
                str(data2.pk),
                "ER-102-3436",
                "2022-08-16",
                data2.value,
                "FS avec une erreur 3436 au premier retour",
                date_maj,
            ),
        ]

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM c1_private_dashboard_visits_v0 ORDER BY measured_at, id")
        rows = cursor.fetchall()
        assert rows == [
            (
                stats1.pk,
                datetime.datetime(2023, 3, 10, tzinfo=datetime.UTC),
                str(stats1.dashboard_id),
                stats1.department,
                stats1.region,
                stats1.current_company_id,
                stats1.current_prescriber_organization_id,
                stats1.current_institution_id,
                stats1.user_kind,
                stats1.user_id,
                date_maj,
            ),
            (
                stats2.pk,
                datetime.datetime(2023, 3, 10, tzinfo=datetime.UTC),
                str(stats2.dashboard_id),
                stats2.department,
                stats2.region,
                stats2.current_company_id,
                stats2.current_prescriber_organization_id,
                stats2.current_institution_id,
                stats2.user_kind,
                stats2.user_id,
                date_maj,
            ),
        ]


# We can use fakegun because datetime.date return FakeDate objects, but the database
# return datetime.date objects that are not equal...
@pytest.mark.django_db(transaction=True)
def test_populate_job_seekers(snapshot):
    create_qpv("QP075019")
    vannes = create_city_vannes()

    # First user
    #  - no job application
    #  - created by prescriber
    #  - no coords for QPV
    #  - uses FT_CONNECT
    #  - has no PE number
    #  - logged_in recently
    #  - in QPV
    user_1 = JobSeekerFactory(
        created_by=ProfessionalFactory(),
        identity_provider=IdentityProvider.FT_CONNECT,
        jobseeker_profile__pole_emploi_id="",
        last_login=timezone.now(),
        first_login=timezone.now(),
        jobseeker_profile__nir="179038704133768",
        post_code="33360",
        geocoding_score=1,
        coords=coords_to_geometry("48.85592", "2.41299"),
    )
    # Second user
    #  - job_application / approval from ai stock
    #  - created by an employer
    #  - outside QPV
    #  - expired eligibility diagnosis
    user_2 = JobSeekerFactory(
        created_by=ProfessionalFactory(),
        jobseeker_profile__nir="271049232724647",
        geocoding_score=1,
        coords=Point(0, 0),  # QPV utils is mocked
        jobseeker_profile__with_pole_emploi_id=True,
        insee_city=vannes,
        post_code="56000",
    )
    job_application_2 = JobApplicationFactory(
        sent_by_prescriber_alone=True,
        with_approval=True,
        with_iae_eligibility_diagnosis=True,
        eligibility_diagnosis__expired=True,
        eligibility_diagnosis__author_prescriber_organization__kind=PrescriberOrganizationKind.FT,
        approval__eligibility_diagnosis=None,
        job_seeker=user_2,
        approval__origin=Origin.AI_STOCK,
        to_company__kind=CompanyKind.AI,
    )

    job_application_2.eligibility_diagnosis.administrative_criteria.add(*list(AdministrativeCriteria.objects.all()))

    # Third user
    #  - multiple eligibility diagnosis
    #  - last eligibility diagnosis with a certified criteria from an employer
    #  - not an AI
    #  - outside QPV but missing geocoding score
    user_3 = JobSeekerFactory(
        jobseeker_profile__nir="297016314515713",
        jobseeker_profile__with_pole_emploi_id=True,
        geocoding_score=None,
        coords=Point(0, 0),  # QPV utils is mocked
    )
    job_application_3 = JobApplicationFactory(
        sent_by_prescriber_alone=True,
        job_seeker=user_3,
        created_at=datetime.datetime(2023, 1, 1, tzinfo=datetime.UTC),
        with_approval=True,
        with_iae_eligibility_diagnosis=True,
        eligibility_diagnosis__author_kind=AuthorKind.EMPLOYER,
        eligibility_diagnosis__author_prescriber_organization=None,
        eligibility_diagnosis__author_siae=CompanyFactory(kind=CompanyKind.EI),
        eligibility_diagnosis__certifiable=True,
        eligibility_diagnosis__criteria_kinds=[AdministrativeCriteriaKind.RSA],
        to_company__kind="ETTI",
    )
    user_3_selected_criteria = SelectedAdministrativeCriteria.objects.get(
        eligibility_diagnosis=job_application_3.eligibility_diagnosis
    )
    user_3_selected_criteria.certified_at = timezone.now()
    user_3_selected_criteria.certification_period = InclusiveDateRange(datetime.date(2025, 3, 13))
    user_3_selected_criteria.save()
    # Older accepted job_application with no eligibility diagnosis
    # Allow to check assigned_company
    JobApplicationFactory(
        sent_by_prescriber_alone=True,
        job_seeker=user_3,
        with_approval=True,
        approval=job_application_3.approval,
        eligibility_diagnosis=None,
        created_at=datetime.datetime(2022, 1, 1, tzinfo=datetime.UTC),
        to_company__kind=CompanyKind.EI,
    )

    IAEEligibilityDiagnosisFactory(
        from_prescriber=True,
        job_seeker=user_3,
        created_at=datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC),
        author_siae__kind=CompanyKind.EI,
    )

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="job_seekers")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM candidats_v0 ORDER BY id")
        rows = dictfetchall(cursor)

    assert rows == [
        {
            "id": user_1.pk,
            "uid": user_1.public_id,
            "hash_nir": "28e41a0abf44151d54b9006aa6308d71d15284f7cc83a200b8fc6a9ffdf58352",
            "sexe_selon_nir": "Homme",
            "annee_naissance_selon_nir": 79,
            "mois_naissance_selon_nir": 3,
            "age": user_1.jobseeker_profile.age,
            "date_inscription": timezone.localdate(),
            "type_inscription": "par professionnel",
            "pe_connect": 1,
            "pe_inscrit": 0,
            "date_dernière_connexion": timezone.localdate(),
            "date_premiere_connexion": timezone.localdate(),
            "actif": 1,
            "code_postal": "33360",
            "département": "33",
            "nom_département": "33 - Gironde",
            "région": "Nouvelle-Aquitaine",
            "code_insee": None,
            "adresse_en_qpv": "Adresse en QPV",
            "total_candidatures": 0,
            "total_embauches": 0,
            "total_diagnostics": 0,
            "date_diagnostic": None,
            "date_expiration_diagnostic": None,
            "diagnostic_valide": None,
            "id_auteur_diagnostic_prescripteur": None,
            "id_auteur_diagnostic_employeur": None,
            "type_auteur_diagnostic": None,
            "sous_type_auteur_diagnostic": None,
            "nom_auteur_diagnostic": None,
            "type_structure_dernière_embauche": None,
            "total_critères_niveau_1": None,
            "total_critères_niveau_2": None,
            "critère_n1_bénéficiaire_du_rsa": None,
            "critère_n1_bénéficiaire_du_rsa_date_certification": None,
            "critère_n1_bénéficiaire_du_rsa_période_certification": None,
            "critère_n1_allocataire_ass": None,
            "critère_n1_allocataire_aah": None,
            "critère_n1_allocataire_aah_date_certification": None,
            "critère_n1_allocataire_aah_période_certification": None,
            "critère_n1_detld_plus_de_24_mois": None,
            "critère_n2_niveau_d_étude_3_cap_bep_ou_infra": None,
            "critère_n2_senior_plus_de_50_ans": None,
            "critère_n2_jeune_moins_de_26_ans": None,
            "critère_n2_sortant_de_l_ase": None,
            "critère_n2_deld_12_à_24_mois": None,
            "critère_n2_travailleur_handicapé": None,
            "critère_n2_travailleur_handicapé_date_certification": None,
            "critère_n2_travailleur_handicapé_période_certification": None,
            "critère_n2_parent_isolé": None,
            "critère_n2_parent_isolé_date_certification": None,
            "critère_n2_parent_isolé_période_certification": None,
            "critère_n2_personne_sans_hébergement_ou_hébergée_ou_ayant_u": None,
            "critère_n2_réfugié_statutaire_bénéficiaire_d_une_protectio": None,
            "critère_n2_résident_zrr": None,
            "critère_n2_résident_qpv": None,
            "critère_n2_sortant_de_détention_ou_personne_placée_sous_main": None,
            "critère_n2_maîtrise_de_la_langue_française_inférieure_au_ni": None,
            "critère_n2_problème_de_mobilité": None,
            "injection_ai": 0,
            "date_mise_à_jour_metabase": timezone.localdate(),
        },
        {
            "id": user_2.pk,
            "uid": user_2.public_id,
            "hash_nir": "d4d74522c83e8371e4ccafa994a70bb802b59d8e143177cf048e71c9b9d2e34a",
            "sexe_selon_nir": "Femme",
            "annee_naissance_selon_nir": 71,
            "mois_naissance_selon_nir": 4,
            "age": user_2.jobseeker_profile.age,
            "date_inscription": timezone.localdate(),
            "type_inscription": "par professionnel",
            "pe_connect": 0,
            "pe_inscrit": 1,
            "date_dernière_connexion": None,
            "date_premiere_connexion": None,
            "actif": 0,
            "code_postal": "56000",
            "département": "56",
            "nom_département": "56 - Morbihan",
            "région": "Bretagne",
            "code_insee": "56260",
            "adresse_en_qpv": "Adresse hors QPV",
            "total_candidatures": 1,
            "total_embauches": 1,
            "total_diagnostics": 1,
            "date_diagnostic": timezone.localdate(job_application_2.eligibility_diagnosis.created_at),
            "date_expiration_diagnostic": job_application_2.eligibility_diagnosis.expires_at,
            "diagnostic_valide": 0,
            "id_auteur_diagnostic_prescripteur": job_application_2.eligibility_diagnosis.author_prescriber_organization.id,  # noqa: E501
            "id_auteur_diagnostic_employeur": None,
            "type_auteur_diagnostic": "Prescripteur",
            "sous_type_auteur_diagnostic": "Prescripteur FT",
            "nom_auteur_diagnostic": job_application_2.eligibility_diagnosis.author_prescriber_organization.display_name,  # noqa: E501
            "type_structure_dernière_embauche": job_application_2.to_company.kind,
            "total_critères_niveau_1": 4,
            "total_critères_niveau_2": 14,
            "critère_n1_bénéficiaire_du_rsa": 1,
            "critère_n1_bénéficiaire_du_rsa_date_certification": None,
            "critère_n1_bénéficiaire_du_rsa_période_certification": None,
            "critère_n1_allocataire_ass": 1,
            "critère_n1_allocataire_aah": 1,
            "critère_n1_allocataire_aah_date_certification": None,
            "critère_n1_allocataire_aah_période_certification": None,
            "critère_n1_detld_plus_de_24_mois": 1,
            "critère_n2_niveau_d_étude_3_cap_bep_ou_infra": 1,
            "critère_n2_senior_plus_de_50_ans": 1,
            "critère_n2_jeune_moins_de_26_ans": 1,
            "critère_n2_sortant_de_l_ase": 1,
            "critère_n2_deld_12_à_24_mois": 1,
            "critère_n2_travailleur_handicapé": 1,
            "critère_n2_travailleur_handicapé_date_certification": None,
            "critère_n2_travailleur_handicapé_période_certification": None,
            "critère_n2_parent_isolé": 1,
            "critère_n2_parent_isolé_date_certification": None,
            "critère_n2_parent_isolé_période_certification": None,
            "critère_n2_personne_sans_hébergement_ou_hébergée_ou_ayant_u": 1,
            "critère_n2_réfugié_statutaire_bénéficiaire_d_une_protectio": 1,
            "critère_n2_résident_zrr": 1,
            "critère_n2_résident_qpv": 1,
            "critère_n2_sortant_de_détention_ou_personne_placée_sous_main": 1,
            "critère_n2_maîtrise_de_la_langue_française_inférieure_au_ni": 1,
            "critère_n2_problème_de_mobilité": 1,
            "injection_ai": 1,
            "date_mise_à_jour_metabase": timezone.localdate(),
        },
        {
            "id": user_3.pk,
            "uid": user_3.public_id,
            "hash_nir": "2eb53772722d3026b539173c62ba7adc1756e5ab1f03b95ce4026c27d177bd34",
            "sexe_selon_nir": "Femme",
            "annee_naissance_selon_nir": 97,
            "mois_naissance_selon_nir": 1,
            "age": user_3.jobseeker_profile.age,
            "date_inscription": timezone.localdate(),
            "type_inscription": "autonome",
            "pe_connect": 0,
            "pe_inscrit": 1,
            "date_dernière_connexion": None,
            "date_premiere_connexion": None,
            "actif": 0,
            "code_postal": "",
            "département": "",
            "nom_département": None,
            "région": None,
            "code_insee": None,
            "adresse_en_qpv": "Adresse hors QPV",
            "total_candidatures": 2,
            "total_embauches": 2,
            "total_diagnostics": 2,
            "date_diagnostic": timezone.localdate(job_application_3.eligibility_diagnosis.created_at),
            "date_expiration_diagnostic": job_application_3.eligibility_diagnosis.expires_at,
            "diagnostic_valide": 1,
            "id_auteur_diagnostic_prescripteur": None,
            "id_auteur_diagnostic_employeur": job_application_3.eligibility_diagnosis.author_siae.id,
            "type_auteur_diagnostic": "Employeur",
            "sous_type_auteur_diagnostic": "Employeur EI",
            "nom_auteur_diagnostic": job_application_3.eligibility_diagnosis.author_siae.display_name,
            "type_structure_dernière_embauche": "ETTI",
            "total_critères_niveau_1": 1,
            "total_critères_niveau_2": 0,
            "critère_n1_bénéficiaire_du_rsa": 1,
            "critère_n1_bénéficiaire_du_rsa_date_certification": user_3_selected_criteria.certified_at,
            "critère_n1_bénéficiaire_du_rsa_période_certification": InclusiveDateRange(datetime.date(2025, 3, 13)),
            "critère_n1_allocataire_ass": 0,
            "critère_n1_allocataire_aah": 0,
            "critère_n1_allocataire_aah_date_certification": None,
            "critère_n1_allocataire_aah_période_certification": None,
            "critère_n1_detld_plus_de_24_mois": 0,
            "critère_n2_niveau_d_étude_3_cap_bep_ou_infra": 0,
            "critère_n2_senior_plus_de_50_ans": 0,
            "critère_n2_jeune_moins_de_26_ans": 0,
            "critère_n2_sortant_de_l_ase": 0,
            "critère_n2_deld_12_à_24_mois": 0,
            "critère_n2_travailleur_handicapé": 0,
            "critère_n2_travailleur_handicapé_date_certification": None,
            "critère_n2_travailleur_handicapé_période_certification": None,
            "critère_n2_parent_isolé": 0,
            "critère_n2_parent_isolé_date_certification": None,
            "critère_n2_parent_isolé_période_certification": None,
            "critère_n2_personne_sans_hébergement_ou_hébergée_ou_ayant_u": 0,
            "critère_n2_réfugié_statutaire_bénéficiaire_d_une_protectio": 0,
            "critère_n2_résident_zrr": 0,
            "critère_n2_résident_qpv": 0,
            "critère_n2_sortant_de_détention_ou_personne_placée_sous_main": 0,
            "critère_n2_maîtrise_de_la_langue_française_inférieure_au_ni": 0,
            "critère_n2_problème_de_mobilité": 0,
            "injection_ai": 0,
            "date_mise_à_jour_metabase": timezone.localdate(),
        },
    ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_criteria(snapshot):
    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="criteria")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM critères_iae ORDER BY id")
        rows = cursor.fetchall()
        assert len(rows) == 18
        assert rows[0] == (1, "Bénéficiaire du RSA", "1", "Revenu de solidarité active", datetime.date(2023, 2, 2))


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_job_applications(snapshot):
    create_test_romes_and_appellations(["M1805"], appellations_per_rome=1)
    company = CompanyFactory(
        for_snapshot=True,
        siret="12989128580059",
        # also means that the SIAE will be active, thus the job description also will be.
        # this would also be a source of flakyness if not enforced.
        kind="GEIQ",
    )
    job = JobDescriptionFactory(is_active=True, company=company)
    ja = JobApplicationFactory(
        sent_by_prescriber_alone=True,
        with_geiq_eligibility_diagnosis_from_employer=True,
        contract_type=ContractType.APPRENTICESHIP,
        state=JobApplicationState.ACCEPTED,
    )
    ja.selected_jobs.add(job)

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="job_applications")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM candidatures ORDER BY id")
        rows = cursor.fetchall()
        assert rows == [
            (
                ja.pk,
                False,  # archived_at
                False,  # auto rerused
                timezone.localdate(ja.created_at),
                ja.hiring_start_at,
                timezone.localdate(ja.processed_at),
                "Candidature acceptée",
                "Employeur",
                "Employeur GEIQ",
                ja.sender_company.pk,
                "default",
                None,  # délai_prise_en_compte
                None,  # délai_de_réponse
                None,  # délai_candidature_à_l_étude
                None,  # délai_candidature_en_attente
                None,  # délai_action_préalable_à_l_embauche
                None,  # délai_candidature_acceptée
                None,  # délai_candidature_déclinée
                None,  # délai_embauche_annulée
                None,  # délai_embauché_ailleurs
                None,  # délai_vivier_de_candidatures
                None,  # motif_de_refus
                ja.job_seeker_id,
                ja.to_company_id,
                ja.to_company.kind,
                ja.to_company.display_name,
                f"{ja.to_company.kind} - ID {ja.to_company_id} - {ja.to_company.display_name}",
                ja.to_company.department,
                DEPARTMENTS.get(ja.to_company.department),
                ja.to_company.region,
                None,
                None,
                None,
                None,
                ja.sender_id,  # id_utilisateur_origine_candidature
                None,
                False,
                "",
                ja.contract_type,
                True,
                len(ja.message),
                datetime.date(2023, 2, 2),
            ),
        ]

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="selected_jobs")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM fiches_de_poste_par_candidature ORDER BY id_candidature")
        rows = cursor.fetchall()
        assert rows == [
            (
                job.pk,
                ja.pk,
                datetime.date(2023, 2, 2),
            ),
        ]


@freeze_time("2023-03-02")
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "state", [state for state in JobApplicationState if state != JobApplicationState.NEW], ids=str
)
def test_populate_job_applications_first_transition_delays(state):
    created_at = datetime.datetime(2023, 1, 2, tzinfo=datetime.UTC)
    job_application = JobApplicationFactory(sent_by_prescriber_alone=True, created_at=created_at, state=state)
    for days in [10, 20]:  # Only the first transition to a given state should count
        JobApplicationTransitionLog.objects.create(
            job_application=job_application,
            to_state=state,
            timestamp=created_at + datetime.timedelta(days=days),
        )

    management.call_command("populate_metabase_emplois", mode="job_applications")

    columns = [
        job_applications.first_transition_delay_column(s)["name"]
        for s in [state for state in JobApplicationState if state != JobApplicationState.NEW]
    ]
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {', '.join(f'"{column}"' for column in columns)} FROM candidatures")
        [row] = cursor.fetchall()

    expected_column = job_applications.first_transition_delay_column(state)["name"]
    assert dict(zip(columns, row, strict=True)) == {
        column: datetime.timedelta(days=10) if column == expected_column else None for column in columns
    }


@freeze_time("2026-03-02")
@pytest.mark.django_db(transaction=True)
def test_populate_job_applications_legacy_delays():
    """`délai_prise_en_compte` filters on the `process` transition, not on the PROCESSING state.

    The two are not perfectly interchangeable: `cancel_prior_to_hire` also lands on PROCESSING, so an application
    going NEW -> PRIOR_TO_HIRE -> PROCESSING reaches that state without the employer ever invoking `process`.
    The legacy column stays empty there while `délai_candidature_à_l_étude` is filled, which is why the
    `process_transition` key is kept in FIRST_TRANSITION_FILTERS.
    """
    created_at = datetime.datetime(2023, 1, 2, tzinfo=datetime.UTC)
    job_application = JobApplicationFactory(
        sent_by_prescriber_alone=True, created_at=created_at, state=JobApplicationState.ACCEPTED
    )
    for days, transition, from_state, to_state in [
        (
            5,
            JobApplicationWorkflow.TRANSITION_MOVE_TO_PRIOR_TO_HIRE,
            JobApplicationState.NEW,
            JobApplicationState.PRIOR_TO_HIRE,
        ),
        (
            10,
            JobApplicationWorkflow.TRANSITION_CANCEL_PRIOR_TO_HIRE,
            JobApplicationState.PRIOR_TO_HIRE,
            JobApplicationState.PROCESSING,
        ),
        (
            40,
            JobApplicationWorkflow.TRANSITION_ACCEPT,
            JobApplicationState.PROCESSING,
            JobApplicationState.ACCEPTED,
        ),
    ]:
        JobApplicationTransitionLog.objects.create(
            job_application=job_application,
            transition=transition,
            from_state=from_state,
            to_state=to_state,
            timestamp=created_at + datetime.timedelta(days=days),
        )

    management.call_command("populate_metabase_emplois", mode="job_applications")

    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT "date_embauche", "délai_prise_en_compte", "délai_de_réponse",'
            ' "délai_candidature_à_l_étude", "délai_candidature_acceptée" FROM candidatures'
        )
        [row] = cursor.fetchall()

    assert row == (
        datetime.date(2023, 2, 11),  # date_embauche
        None,  # délai_prise_en_compte: `process` was never invoked
        datetime.timedelta(days=40),  # délai_de_réponse
        datetime.timedelta(days=10),  # délai_candidature_à_l_étude
        datetime.timedelta(days=40),  # délai_candidature_acceptée
    )


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_approvals(snapshot):
    approval = ApprovalFactory()

    # create an older accepted job application at a SIAE
    siae = CompanyFactory(kind=CompanyKind.EI, department="01")
    JobApplicationFactory(
        sent_by_job_seeker=True,
        job_seeker=approval.user,
        to_company=siae,
        created_at=datetime.datetime(2023, 2, 5, tzinfo=datetime.UTC),
        state=JobApplicationState.ACCEPTED,
        approval=approval,
    )

    # create a more recent accepted job application at a GEIQ, which should be ignored
    non_siae = CompanyFactory(kind=CompanyKind.GEIQ, department="02")
    JobApplicationFactory(
        sent_by_job_seeker=True,
        job_seeker=approval.user,
        to_company=non_siae,
        created_at=datetime.datetime(2023, 2, 8, tzinfo=datetime.UTC),
        state=JobApplicationState.ACCEPTED,
        approval=approval,
    )

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="approvals")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM pass_agréments ORDER BY date_début")
        rows = cursor.fetchall()
        assert rows == [
            (
                approval.pk,
                "PASS IAE (XXXXX)",
                datetime.date(2023, 2, 2),
                datetime.date(2025, 1, 31),
                datetime.timedelta(days=729),
                approval.user.id,
                siae.id,
                siae.kind,
                siae.siret,
                siae.display_name,
                "01",
                "01 - Ain",
                "Auvergne-Rhône-Alpes",
                0,
                hash_content(approval.number),
                datetime.date(2023, 2, 2),
            ),
        ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_prolongations(snapshot):
    prolongation = ProlongationFactory(with_request=True)
    prolongation_request = prolongation.request

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="prolongations")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM prolongations ORDER BY id")
        rows = dictfetchall(cursor)

    assert rows == [
        {
            "id": prolongation.id,
            "id_pass_agrément": prolongation.approval_id,
            "date_début": prolongation.start_at,
            "date_fin": prolongation.end_at,
            "motif": prolongation.get_reason_display(),
            "id_utilisateur_déclarant": prolongation.declared_by_id,
            "id_structure_déclarante": prolongation.declared_by_siae_id,
            "id_utilisateur_prescripteur": prolongation.validated_by_id,
            "id_organisation_prescripteur": prolongation.prescriber_organization_id,
            "date_de_création": timezone.localdate(prolongation.created_at),
            "id_demande_de_prolongation": prolongation_request.pk,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
    ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_prolongation_requests(snapshot):
    prolongation = ProlongationFactory(with_request=True)
    prolongation_request = prolongation.request

    deny_information = ProlongationRequestDenyInformationFactory.build(request=None)
    with transaction.atomic():
        prolongation_request.deny(prolongation_request.assigned_to, deny_information)

    ProlongationFactory(with_request=True)  # add another one to ensure we don't fail without a deny_information

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="prolongation_requests")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM demandes_de_prolongation ORDER BY id")
        rows = dictfetchall(cursor)

    assert len(rows) == 2
    assert rows[0] == {
        "id": prolongation_request.id,
        "id_pass_agrément": prolongation_request.approval_id,
        "date_début": prolongation_request.start_at,
        "date_fin": prolongation_request.end_at,
        "motif": prolongation_request.get_reason_display(),
        "id_utilisateur_déclarant": prolongation_request.declared_by_id,
        "id_structure_déclarante": prolongation_request.declared_by_siae_id,
        "id_utilisateur_prescripteur": prolongation_request.assigned_to_id,
        "id_organisation_prescripteur": prolongation_request.prescriber_organization_id,
        "id_prolongation": prolongation.pk,
        "état": prolongation_request.get_status_display(),
        "motif_de_refus": str(deny_information.reason),
        "date_de_demande": timezone.localdate(prolongation_request.created_at),
        "date_traitement": prolongation_request.processed_at,
        "id_utilisateur_traitant": prolongation_request.processed_by_id,
        "date_envoi_rappel": prolongation_request.reminder_sent_at,
        "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
    }


@pytest.mark.django_db(transaction=True)
def test_populate_suspensions(snapshot):
    suspension = SuspensionFactory()

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="suspensions")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM suspensions_v0 ORDER BY id")
        rows = dictfetchall(cursor)

    assert rows == [
        {
            "id": suspension.id,
            "id_pass_agrément": suspension.approval_id,
            "date_début": suspension.start_at,
            "date_fin": suspension.end_at,
            "motif": suspension.reason.value,
            "en_cours": int(suspension.is_in_progress),
            "date_de_création": suspension.created_at,
            "date_mise_à_jour_metabase": timezone.localdate(),
        }
    ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_institutions(snapshot):
    institution = InstitutionFactory(department="14")

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="institutions")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM institutions ORDER BY id")
        rows = cursor.fetchall()
        assert rows == [
            (
                institution.id,
                institution.kind,
                "14",
                "14 - Calvados",
                "Normandie",
                institution.name,
                datetime.date(2023, 2, 2),
            ),
        ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_evaluation_campaigns(snapshot):
    evaluation_campaign = EvaluationCampaignFactory()

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="evaluation_campaigns")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM cap_campagnes ORDER BY id")
        rows = cursor.fetchall()
        assert rows == [
            (
                evaluation_campaign.id,
                evaluation_campaign.name,
                evaluation_campaign.institution_id,
                evaluation_campaign.evaluated_period_start_at,
                evaluation_campaign.evaluated_period_end_at,
                evaluation_campaign.chosen_percent,
                datetime.date(2023, 2, 2),
            ),
        ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_evaluated_siaes(snapshot):
    evaluated_siae = EvaluatedSiaeFactory()

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="evaluated_siaes")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM cap_structures ORDER BY id")
        rows = cursor.fetchall()
        assert rows == [
            (
                evaluated_siae.id,
                evaluated_siae.evaluation_campaign_id,
                evaluated_siae.siae_id,
                evaluated_siae.state,
                evaluated_siae.reviewed_at,
                evaluated_siae.final_reviewed_at,
                datetime.date(2023, 2, 2),
            ),
        ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_evaluated_job_applications(snapshot):
    evaluated_job_application = EvaluatedJobApplicationFactory()

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="evaluated_job_applications")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM cap_candidatures ORDER BY id")
        rows = cursor.fetchall()
        assert rows == [
            (
                evaluated_job_application.id,
                evaluated_job_application.job_application_id,
                evaluated_job_application.evaluated_siae_id,
                evaluated_job_application.compute_state(),
                datetime.date(2023, 2, 2),
            ),
        ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_evaluated_criteria(snapshot):
    evaluated_job_application = EvaluatedJobApplicationFactory()
    evaluated_criteria = EvaluatedAdministrativeCriteriaFactory(evaluated_job_application=evaluated_job_application)

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="evaluated_criteria")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM cap_critères_iae ORDER BY id")
        rows = cursor.fetchall()
        assert rows == [
            (
                evaluated_criteria.id,
                evaluated_criteria.administrative_criteria_id,
                evaluated_criteria.evaluated_job_application_id,
                evaluated_criteria.uploaded_at,
                evaluated_criteria.submitted_at,
                evaluated_criteria.review_state,
                datetime.date(2023, 2, 2),
            ),
        ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_users_exclude_job_seekers():
    """
    Job seeker personal data (email...) should never ever ever ever ever ever end up in Metabase.
    Only pro users end up there.
    """
    JobSeekerFactory()
    management.call_command("populate_metabase_emplois", mode="users")
    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM utilisateurs_v0 ORDER BY id")
        rows = cursor.fetchall()
        assert len(rows) == 0


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_users(snapshot):
    pro_user_with_phone = ProfessionalFactory()
    pro_user_without_phone = ProfessionalFactory(phone="")

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="users")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM utilisateurs_v0 ORDER BY id")
        rows = cursor.fetchall()
        assert rows == [
            (
                pro_user_with_phone.id,
                pro_user_with_phone.public_id,
                pro_user_with_phone.email,
                "professional",
                pro_user_with_phone.first_name,
                pro_user_with_phone.last_name,
                pro_user_with_phone.last_login,
                datetime.date(2023, 2, 2),
                1,
                datetime.date(2023, 2, 2),
            ),
            (
                pro_user_without_phone.id,
                pro_user_without_phone.public_id,
                pro_user_without_phone.email,
                "professional",
                pro_user_without_phone.first_name,
                pro_user_without_phone.last_name,
                pro_user_without_phone.last_login,
                datetime.date(2023, 2, 2),
                0,
                datetime.date(2023, 2, 2),
            ),
        ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_memberships(snapshot):
    company_membership = CompanyMembershipFactory(function="Directeur")
    CompanyMembershipFactory(is_active=False)  # Inactive siae memberships are ignored.
    CompanyMembershipFactory(user__is_active=False)  # memberships of inactive users are also ignored
    prescriber_membership = PrescriberMembershipFactory()
    PrescriberMembershipFactory(is_active=False)
    PrescriberMembershipFactory(user__is_active=False)
    institution_membership = InstitutionMembershipFactory()
    InstitutionMembershipFactory(is_active=False, institution=institution_membership.institution)
    InstitutionMembershipFactory(user__is_active=False, institution=institution_membership.institution)

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="memberships")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM collaborations ORDER BY id_utilisateur")
        rows = cursor.fetchall()
        assert rows == [
            (
                company_membership.user_id,
                True,
                company_membership.company_id,
                None,
                None,
                "Directeur",
                datetime.date(2023, 2, 2),
            ),
            (
                prescriber_membership.user_id,
                True,
                None,
                prescriber_membership.organization_id,
                None,
                "",
                datetime.date(2023, 2, 2),
            ),
            (
                institution_membership.user_id,
                True,
                None,
                None,
                institution_membership.institution_id,
                "",
                datetime.date(2023, 2, 2),
            ),
        ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_job_seeker_assignments(snapshot):
    reason = "Some text that should not be exported"  # may contain personal data
    advisor_assignment = JobSeekerAssignmentFactory(
        company=CompanyFactory(),
        last_action_kind=ActionKind.ACCEPT,
        last_action_at=datetime.datetime(2023, 1, 10, tzinfo=datetime.UTC),
        reason=reason,
    )
    unknown_advisor_assignment = JobSeekerAssignmentFactory(
        company=CompanyFactory(),
        assigned_to_unknown_advisor=True,
        last_action_kind=ActionKind.HIRE,
        last_action_at=datetime.datetime(2023, 1, 20, tzinfo=datetime.UTC),
    )
    ended_assignment = JobSeekerAssignmentFactory(
        prescriber_organization=PrescriberOrganizationFactory(),
        last_action_kind=ActionKind.SELF_ASSIGN,
        last_action_at=datetime.datetime(2023, 1, 30, tzinfo=datetime.UTC),
        ended_at=datetime.datetime(2023, 2, 1, tzinfo=datetime.UTC),
        end_reason=AssignmentEndReason.MANUAL,
    )

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="job_seeker_assignments")

    with connection.cursor() as cursor:
        cursor.execute(f"SELECT * FROM {job_seeker_assignments.TABLE.name} ORDER BY id")
        rows = dictfetchall(cursor)

    assert rows == [
        {
            "id": advisor_assignment.pk,
            "id_candidat": advisor_assignment.job_seeker_id,
            "id_accompagnateur": advisor_assignment.professional_id,
            "id_structure": advisor_assignment.company_id,
            "id_organisation": None,
            "accompagnateur_non_référencé": False,
            "dernière_action": ActionKind.ACCEPT.value,
            "date_dernière_action": datetime.datetime(2023, 1, 10, tzinfo=datetime.UTC),
            "date_de_création": advisor_assignment.created_at,
            "date_de_fin": None,
            "motif_de_fin": None,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
        {
            "id": unknown_advisor_assignment.pk,
            "id_candidat": unknown_advisor_assignment.job_seeker_id,
            "id_accompagnateur": unknown_advisor_assignment.professional_id,
            "id_structure": unknown_advisor_assignment.company_id,
            "id_organisation": None,
            "accompagnateur_non_référencé": True,
            "dernière_action": ActionKind.HIRE.value,
            "date_dernière_action": datetime.datetime(2023, 1, 20, tzinfo=datetime.UTC),
            "date_de_création": unknown_advisor_assignment.created_at,
            "date_de_fin": None,
            "motif_de_fin": None,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
        {
            "id": ended_assignment.pk,
            "id_candidat": ended_assignment.job_seeker_id,
            "id_accompagnateur": ended_assignment.professional_id,
            "id_structure": None,
            "id_organisation": ended_assignment.prescriber_organization_id,
            "accompagnateur_non_référencé": False,
            "dernière_action": ActionKind.SELF_ASSIGN.value,
            "date_dernière_action": datetime.datetime(2023, 1, 30, tzinfo=datetime.UTC),
            "date_de_création": ended_assignment.created_at,
            "date_de_fin": datetime.datetime(2023, 2, 1, tzinfo=datetime.UTC),
            "motif_de_fin": AssignmentEndReason.MANUAL.value,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
    ]
    assert reason not in itertools.chain.from_iterable(row.values() for row in rows)


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_pro_support_reports(snapshot):
    other_barrier = "Some text that should not be exported"  # may contain sensitive personal data
    report_with_solution = ProSupportReportFactory(
        contract__pk=2**31,  # ASP contract IDs are big integers
        notified_prescriber=PrescriberFactory(),
        notified_prescriber_organization=PrescriberOrganizationFactory(),
        notified_prescriber_source=ProSupportReportRecipientSource.CHOSEN,
        first_read_at=timezone.now(),
        introduction_email_sent_at=timezone.now(),
        read_email_sent_at=timezone.now(),
        forwarded_at=timezone.now(),
        forwarded_to_organization_email=True,
        barriers=[ProSupportReportBarrier.HEALTH, ProSupportReportBarrier.LEGAL],
        other_barrier=other_barrier,
        autonomy=ProSupportReportAutonomy.AUTONOMOUS,
        solution=ProSupportReportSolution.LASTING_JOB,
        orientation="",
    )
    report_with_orientation = ProSupportReportFactory(
        barriers=[ProSupportReportBarrier.MOBILITY],
        autonomy=ProSupportReportAutonomy.STEP_BY_STEP,
        orientation=ProSupportReportOrientation.SOCIAL,
    )

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="pro_support_reports")

    with connection.cursor() as cursor:
        cursor.execute(f"SELECT * FROM {pro_support_reports.TABLE.name} ORDER BY id")
        rows = dictfetchall(cursor)

    assert rows == [
        {
            "id": report_with_solution.pk,
            "uid": report_with_solution.public_id,
            "date_de_création": report_with_solution.created_at,
            "id_candidat": report_with_solution.job_seeker_id,
            "id_structure": report_with_solution.company_id,
            "id_auteur": report_with_solution.author_id,
            "id_prescripteur_prévenu": report_with_solution.notified_prescriber_id,
            "id_organisation_prévenue": report_with_solution.notified_prescriber_organization_id,
            "origine_destinataire": ProSupportReportRecipientSource.CHOSEN.label,
            "date_première_lecture": report_with_solution.first_read_at,
            "date_mise_en_relation": report_with_solution.introduction_email_sent_at,
            "date_mail_bilan_consulté": report_with_solution.read_email_sent_at,
            "date_transmission": report_with_solution.forwarded_at,
            "transmis_boîte_agence": True,
            "id_contrat_asp": report_with_solution.contract_id,
            "date_fin_contrat": report_with_solution.contract_end_date,
            "frein_santé": True,
            "frein_mobilité": False,
            "frein_situation_familiale": False,
            "frein_situation_financière": False,
            "frein_numérique": False,
            "frein_administratif_ou_juridique": True,
            "frein_français_ou_calcul": False,
            "autre_frein_renseigné": True,
            "autonomie": ProSupportReportAutonomy.AUTONOMOUS.value,
            "solution_envisagée": ProSupportReportSolution.LASTING_JOB.label,
            "orientation_recommandée": None,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
        {
            "id": report_with_orientation.pk,
            "uid": report_with_orientation.public_id,
            "date_de_création": report_with_orientation.created_at,
            "id_candidat": report_with_orientation.job_seeker_id,
            "id_structure": report_with_orientation.company_id,
            "id_auteur": report_with_orientation.author_id,
            "id_prescripteur_prévenu": None,
            "id_organisation_prévenue": None,
            "origine_destinataire": None,
            "date_première_lecture": None,
            "date_mise_en_relation": None,
            "date_mail_bilan_consulté": None,
            "date_transmission": None,
            "transmis_boîte_agence": False,
            "id_contrat_asp": report_with_orientation.contract_id,
            "date_fin_contrat": report_with_orientation.contract_end_date,
            "frein_santé": False,
            "frein_mobilité": True,
            "frein_situation_familiale": False,
            "frein_situation_financière": False,
            "frein_numérique": False,
            "frein_administratif_ou_juridique": False,
            "frein_français_ou_calcul": False,
            "autre_frein_renseigné": False,
            "autonomie": ProSupportReportAutonomy.STEP_BY_STEP.value,
            "solution_envisagée": None,
            "orientation_recommandée": ProSupportReportOrientation.SOCIAL.label,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
    ]
    assert other_barrier not in itertools.chain.from_iterable(row.values() for row in rows)


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_enums(snapshot):
    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="enums")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM c1_ref_origine_candidature ORDER BY code")
        rows = cursor.fetchall()
        assert rows == [
            ("admin", "Créée depuis l'admin"),
            ("ai_stock", "Créée lors de l'import du stock AI"),
            ("default", "Créée normalement via les emplois"),
            ("pe_approval", "Créée lors d'un import d'Agrément Pole Emploi"),
        ]

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM c1_ref_type_contrat ORDER BY code")
        rows = cursor.fetchall()
        assert rows[0] == ("APPRENTICESHIP", "Contrat d'apprentissage")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM c1_ref_type_prescripteur ORDER BY code")
        rows = cursor.fetchall()
        assert rows[0] == ("AFPA", "AFPA - Agence nationale pour la formation professionnelle des adultes")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM c1_ref_motif_de_refus ORDER BY code")
        rows = cursor.fetchall()
        assert rows[0] == ("approval_expiration_too_close", "La date de fin du PASS IAE / agrément est trop proche")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM c1_ref_motif_suspension ORDER BY code")
        rows = cursor.fetchall()
        assert rows[0] == (
            "APPROVAL_BETWEEN_CTA_MEMBERS",
            "Situation faisant l'objet d'un accord entre les acteurs membres du CTA (Comité technique d'animation)",
        )


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_job_descriptions(snapshot):
    create_test_romes_and_appellations(["M1805"], appellations_per_rome=1)
    vannes = create_city_vannes()
    geispolsheim = create_city_geispolsheim()
    company = CompanyFactory(
        for_snapshot=True,
        siret="12989128580059",
        # also means that the SIAE will be active, thus the job description also will be.
        # this would also be a source of flakyness if not enforced.
        kind="GEIQ",
        insee_city=vannes,
        city="Vannes",
        post_code="56000",
        department="56",
    )
    job = JobDescriptionFactory(is_active=False, company=company, location=None)
    job_with_location = JobDescriptionFactory(is_active=True, company=company, location=geispolsheim)

    # trigger the first .from_db() call and populate _old_is_active.
    # please note that .refresh_from_db() would call .from_db() but _old_is_active
    # would not be populated since the instances in memory would be different.
    job = JobDescription.objects.get(pk=job.pk)
    assert job._old_is_active is False
    assert job.field_history == []

    # modify the field
    job.is_active = True
    job.save(update_fields=["is_active", "updated_at"])
    job = JobDescription.objects.get(pk=job.pk)
    assert job.field_history == [
        {
            "field": "is_active",
            "from": False,
            "to": True,
            "at": "2023-02-02T00:00:00Z",
        }
    ]

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="job_descriptions")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM fiches_de_poste ORDER BY id")
        rows = cursor.fetchall()
        assert rows == [
            (
                job.pk,
                "M1805",
                "Études et développement informatique",
                1,
                job.contract_type,
                company.pk,
                "GEIQ",
                "12989128580059",
                "ACME Inc.",
                '[{"at": "2023-02-02T00:00:00Z", "to": true, "from": false, "field": "is_active"}]',
                "56",
                "56 - Morbihan",
                "Bretagne",
                None,
                "56260",
                0,
                datetime.date(2023, 2, 2),
                datetime.date(2023, 2, 2),
                datetime.date(2023, 2, 2),
            ),
            (
                job_with_location.pk,
                "M1805",
                "Études et développement informatique",
                1,
                job_with_location.contract_type,
                company.pk,
                "GEIQ",
                "12989128580059",
                "ACME Inc.",
                "[]",
                "56",
                "56 - Morbihan",
                "Bretagne",
                "67152",
                "56260",
                0,
                datetime.date(2023, 2, 2),
                datetime.date(2023, 2, 2),
                datetime.date(2023, 2, 2),
            ),
        ]

    # ensure the JSON is readable and is not just a plain string
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT id, mises_a_jour_champs->0->'to' from fiches_de_poste WHERE id = {job.pk}")
        rows = cursor.fetchall()
        assert rows == [(job.pk, "true")]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_companies(snapshot):
    company = CompanyFactory(
        for_snapshot=True,
        siret="17643069438162",
        naf="1071A",
        email="contact@garaje_el_martinet.es",
        auth_email="secret.ceo@garaje_el_martinet.es",
        with_membership=True,
        with_jobs=True,
        coords="POINT (5.43567 12.123876)",
    )
    # Add an inactive membership, and a active membership on an inactive user
    # both should be ignored in total_members aggregation
    CompanyMembershipFactory(company=company, is_active=False)
    CompanyMembershipFactory(company=company, user__is_active=False)
    # Companies that are not active are also exported
    inactive_convention_company = CompanyFactory(kind=CompanyKind.EI, convention__is_active=False)
    geiq = CompanyFactory(kind=CompanyKind.GEIQ)
    unsearchable_opcs = CompanyFactory(kind=CompanyKind.OPCS, is_searchable=False)

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="companies")

    with connection.cursor() as cursor:
        cursor.execute("SELECT id, type, convention_asp_active FROM structures_v0 ORDER BY id")
        assert cursor.fetchall() == [
            (company.pk, "EI", True),
            (inactive_convention_company.pk, "EI", False),
            (geiq.pk, "GEIQ", None),
            (unsearchable_opcs.pk, "OPCS", None),
        ]
        cursor.execute("SELECT * FROM structures_v0 WHERE id = %s", [company.pk])
        rows = cursor.fetchall()
        assert rows == [
            (
                company.pk,
                company.uid,
                company.convention.asp_id,
                True,
                "ACME Inc.",
                f"EI - ID {company.pk} - ACME Inc.",
                "",
                "EI",
                "17643069438162",
                "Export ASP",
                "1071A",
                "contact@garaje_el_martinet.es",
                "secret.ceo@garaje_el_martinet.es",
                False,
                # Address columns " de la structure mère"
                "112 rue de la Croix-Nivert",
                "",
                "75015",
                None,
                "Paris",
                5.43567,
                12.123876,
                "75",
                "75 - Paris",
                "Île-de-France",
                # Address columns " de la structure C1"
                "112 rue de la Croix-Nivert",
                "",
                "75015",
                None,
                "Paris",
                5.43567,
                12.123876,
                "75",
                "75 - Paris",
                "Île-de-France",
                datetime.date(2023, 2, 2),
                1,
                0,
                0,
                0,
                0,
                0.0,
                0,
                0,
                0,
                0,
                0,
                None,
                0,
                None,
                4,
                0,
                datetime.date(2023, 2, 2),
            ),
        ]


@pytest.mark.django_db(transaction=True)
def test_populate_companies_convergence(settings):
    convergence_company = CompanyFactory(kind=CompanyKind.ACI)
    SiaeACIConvergencePHC.objects.create(siret=convergence_company.siret)
    aci_non_convergence_company = CompanyFactory(kind=CompanyKind.ACI)
    non_convergence_company = CompanyFactory()

    management.call_command("populate_metabase_emplois", mode="companies")
    with connection.cursor() as cursor:
        cursor.execute("SELECT siret, convergence_france FROM structures_v0 ORDER BY id")
        assert cursor.fetchall() == [
            (convergence_company.siret, True),
            (aci_non_convergence_company.siret, False),
            (non_convergence_company.siret, False),
        ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_organizations(snapshot):
    first_organisation = PrescriberOrganizationWith2MembershipFactory(
        authorized=True,
        post_code="59473",
    )
    second_organisation = PrescriberOrganizationFactory(
        authorized=True,
        post_code="63020",
    )
    # Add an inactive membership, and a active membership on an inactive user
    # both should be ignored in total_members aggregation
    PrescriberMembershipFactory(organization=first_organisation, is_active=False)
    PrescriberMembershipFactory(organization=first_organisation, user__is_active=False)

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="organizations")

    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM organisations_v0 ORDER BY id")
        rows = dictfetchall(cursor)

    assert rows == [
        {
            "id": first_organisation.pk,
            "uid": first_organisation.uid,
            "siret": first_organisation.siret,
            "nom": first_organisation.name,
            "type": first_organisation.kind,
            "type_complet": first_organisation.get_kind_display(),
            "habilitée": 1,
            "adresse_ligne_1": "",
            "adresse_ligne_2": "",
            "code_postal": "59473",
            "code_commune": None,
            "ville": "",
            "longitude": None,
            "latitude": None,
            "département": "59",
            "nom_département": "59 - Nord",
            "région": "Hauts-de-France",
            "date_inscription": datetime.date(2023, 2, 2),
            "code_safir": None,
            "total_membres": 2,
            "total_candidatures": 0,
            "total_embauches": 0,
            "date_dernière_candidature": None,
            "date_dernière_connexion": None,
            "active": 0,
            "brsa": first_organisation.is_brsa,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
        {
            "id": second_organisation.pk,
            "uid": second_organisation.uid,
            "siret": second_organisation.siret,
            "nom": second_organisation.name,
            "type": second_organisation.kind,
            "type_complet": second_organisation.get_kind_display(),
            "habilitée": 1,
            "adresse_ligne_1": "",
            "adresse_ligne_2": "",
            "code_postal": "63020",
            "code_commune": None,
            "ville": "",
            "longitude": None,
            "latitude": None,
            "département": "63",
            "nom_département": "63 - Puy-de-Dôme",
            "région": "Auvergne-Rhône-Alpes",
            "date_inscription": None,
            "code_safir": None,
            "total_membres": 0,
            "total_candidatures": 0,
            "total_embauches": 0,
            "date_dernière_candidature": None,
            "date_dernière_connexion": None,
            "active": 0,
            "brsa": second_organisation.is_brsa,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
    ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_services(snapshot):
    vannes = create_city_vannes()
    service = ServiceFactory(volume_horaire_hebdomadaire=15, nombre_semaines=2, insee_city=vannes)
    inactive_service = ServiceFactory(is_active=False, source_link="https://link.tld")

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="services")

    with connection.cursor() as cursor:
        cursor.execute(f"SELECT * FROM {services.TABLE.name} ORDER BY id")
        rows = dictfetchall(cursor)

    assert rows == [
        {
            "id": service.id,
            "uid": service.uid,
            "structure_uid": service.structure.uid,
            "source": service.source.value,
            "source_link": None,
            "name": service.name,
            "description": service.description,
            "is_active": True,
            "duration_weekly_hours": 15,
            "duration_weeks": 2,
            "code_insee": "56260",
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
        {
            "id": inactive_service.id,
            "uid": inactive_service.uid,
            "structure_uid": inactive_service.structure.uid,
            "source": inactive_service.source.value,
            "source_link": inactive_service.source_link,
            "name": inactive_service.name,
            "description": inactive_service.description,
            "duration_weekly_hours": None,
            "duration_weeks": None,
            "is_active": False,
            "code_insee": None,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
    ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_mobilization_emails(snapshot):
    company_membership = CompanyMembershipFactory()
    prescriber_membership = PrescriberMembershipFactory()
    creation_date = datetime.datetime(2023, 1, 1, 12, 30, tzinfo=datetime.UTC)

    with freeze_time(creation_date):
        unanswered_mobilization_email = MobilizationEmailFactory(
            sender=company_membership.user,
            sender_prescriber_organization=None,
            sender_company=company_membership.company,
        )
        answered_mobilization_email = MobilizationEmailFactory(
            sender=prescriber_membership.user,
            sender_prescriber_organization=prescriber_membership.organization,
            sender_company=None,
            mobilization_event=MobilizationEventFactory(),
        )
    answered_mobilization_email.answered_at = datetime.datetime(2026, 2, 1, 12, tzinfo=datetime.UTC)
    answered_mobilization_email.save(update_fields=["answered_at"])

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="mobilization_emails")

    with connection.cursor() as cursor:
        cursor.execute(f"SELECT * FROM {mobilization_emails.TABLE.name} ORDER BY id")
        rows = dictfetchall(cursor)

    assert rows == [
        {
            "id": unanswered_mobilization_email.pk,
            "sent_at": creation_date,
            "answered_at": None,
            "user_kind": "emplois_employer",
            "user_id": unanswered_mobilization_email.sender.pk,
            "user_prescriber_organization_id": None,
            "user_company_id": unanswered_mobilization_email.sender_company_id,
            "imer_id": None,
            "service_id": unanswered_mobilization_email.service.uid,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
        {
            "id": answered_mobilization_email.pk,
            "sent_at": creation_date,
            "answered_at": datetime.datetime(2026, 2, 1, 12, tzinfo=datetime.UTC),
            "user_kind": "emplois_prescriber",
            "user_id": answered_mobilization_email.sender.pk,
            "user_prescriber_organization_id": answered_mobilization_email.sender_prescriber_organization_id,
            "user_company_id": None,
            "imer_id": answered_mobilization_email.mobilization_event_id,
            "service_id": answered_mobilization_email.service.uid,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
    ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_mobilization_events(snapshot):
    company_membership = CompanyMembershipFactory()
    prescriber_membership = PrescriberMembershipFactory()
    job_seeker = JobSeekerFactory()

    structure_mobilization_event = MobilizationEventFactory(user=None, kind=MobilizationEventKind.STRUCTURE_CONTACT)
    structure_mobilization_event_by_job_seeker = MobilizationEventFactory(
        user=job_seeker, kind=MobilizationEventKind.STRUCTURE_CONTACT
    )
    service_mobilization_event = MobilizationEventFactory(
        user=prescriber_membership.user,
        prescriber_organization=prescriber_membership.organization,
        service=ServiceFactory(),
        kind=MobilizationEventKind.SERVICE_CONTACT,
    )
    ext_orientation_mobilization_event = MobilizationEventFactory(
        user=company_membership.user,
        company=company_membership.company,
        service=ServiceFactory(),
        kind=MobilizationEventKind.SERVICE_EXT_LINK,
        service_external_link="https://orientation.fake",
    )
    orientation = OrientationFactory()
    orientation_mobilization_event = MobilizationEventFactory(
        user=prescriber_membership.user,
        prescriber_organization=prescriber_membership.organization,
        service=orientation.service,
        kind=MobilizationEventKind.SERVICE_ORIENTATION,
        orientation=orientation,
    )

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="mobilization_events")

    with connection.cursor() as cursor:
        cursor.execute(f"SELECT * FROM {mobilization_events.TABLE.name} ORDER BY id")
        rows = dictfetchall(cursor)

    assert rows == [
        {
            "id": structure_mobilization_event.pk,
            "date": structure_mobilization_event.created_at,
            "user_session": structure_mobilization_event.hashed_session_key,
            "user_kind": "emplois_anonymous",
            "user_id": None,
            "user_prescriber_organization_id": None,
            "user_company_id": None,
            "kind": MobilizationEventKind.STRUCTURE_CONTACT.value,
            "structure_id": structure_mobilization_event.structure.uid,
            "service_id": None,
            "source": structure_mobilization_event.structure.source.value,
            "external_link": "",
            "orientation_id": None,
            "beneficiary_id": None,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
        {
            "id": structure_mobilization_event_by_job_seeker.pk,
            "date": structure_mobilization_event_by_job_seeker.created_at,
            "user_session": structure_mobilization_event_by_job_seeker.hashed_session_key,
            "user_kind": "emplois_job_seeker",
            "user_id": job_seeker.pk,
            "user_prescriber_organization_id": None,
            "user_company_id": None,
            "kind": MobilizationEventKind.STRUCTURE_CONTACT.value,
            "structure_id": structure_mobilization_event_by_job_seeker.structure.uid,
            "service_id": None,
            "source": structure_mobilization_event_by_job_seeker.structure.source.value,
            "external_link": "",
            "orientation_id": None,
            "beneficiary_id": None,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
        {
            "id": service_mobilization_event.pk,
            "date": service_mobilization_event.created_at,
            "user_session": service_mobilization_event.hashed_session_key,
            "user_kind": "emplois_" + KIND_PRESCRIBER,
            "user_id": service_mobilization_event.user_id,
            "user_prescriber_organization_id": service_mobilization_event.prescriber_organization_id,
            "user_company_id": None,
            "kind": MobilizationEventKind.SERVICE_CONTACT.value,
            "structure_id": service_mobilization_event.structure.uid,
            "service_id": service_mobilization_event.service.uid,
            "source": service_mobilization_event.structure.source.value,
            "external_link": "",
            "orientation_id": None,
            "beneficiary_id": None,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
        {
            "id": ext_orientation_mobilization_event.pk,
            "date": ext_orientation_mobilization_event.created_at,
            "user_session": ext_orientation_mobilization_event.hashed_session_key,
            "user_kind": "emplois_" + KIND_EMPLOYER,
            "user_id": ext_orientation_mobilization_event.user_id,
            "user_prescriber_organization_id": None,
            "user_company_id": ext_orientation_mobilization_event.company_id,
            "kind": MobilizationEventKind.SERVICE_EXT_LINK.value,
            "structure_id": ext_orientation_mobilization_event.structure.uid,
            "service_id": ext_orientation_mobilization_event.service.uid,
            "source": ext_orientation_mobilization_event.structure.source.value,
            "external_link": "https://orientation.fake",
            "orientation_id": None,
            "beneficiary_id": None,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
        {
            "id": orientation_mobilization_event.pk,
            "date": orientation_mobilization_event.created_at,
            "user_session": orientation_mobilization_event.hashed_session_key,
            "user_kind": "emplois_" + KIND_PRESCRIBER,
            "user_id": orientation_mobilization_event.user_id,
            "user_prescriber_organization_id": orientation_mobilization_event.prescriber_organization_id,
            "user_company_id": None,
            "kind": MobilizationEventKind.SERVICE_ORIENTATION.value,
            "structure_id": orientation_mobilization_event.structure.uid,
            "service_id": orientation_mobilization_event.service.uid,
            "source": orientation_mobilization_event.structure.source.value,
            "external_link": "",
            "orientation_id": str(orientation.id),
            "beneficiary_id": orientation.beneficiary_id,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
    ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_orientations(snapshot):
    company_membership = CompanyMembershipFactory()
    prescriber_membership = PrescriberMembershipFactory()

    accepted_orientation = OrientationFactory(
        id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        status=OrientationStatus.ACCEPTED,
        processing_date=datetime.datetime(2023, 2, 15, 12, tzinfo=datetime.UTC),
        data_protection_commitment=True,
        sender=prescriber_membership.user,
        sender_prescriber_organization=prescriber_membership.organization,
    )
    pending_orientation = OrientationFactory(
        id=uuid.UUID("22222222-2222-2222-2222-222222222222"),
        status=OrientationStatus.PENDING,
        processing_date=None,
        sender=company_membership.user,
        sender_company=company_membership.company,
        sender_prescriber_organization=None,
        sender_kind=SenderKind.EMPLOYER,
        data_protection_commitment=False,
        last_reminder_email_sent_at=datetime.datetime(2023, 2, 16, 12, tzinfo=datetime.UTC),
    )

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="orientations")

    with connection.cursor() as cursor:
        cursor.execute(f"SELECT * FROM {orientations.TABLE.name} ORDER BY id")
        rows = dictfetchall(cursor)

    assert rows == [
        {
            "id": accepted_orientation.pk,
            "creation_date": accepted_orientation.created_at,
            "processing_date": accepted_orientation.processing_date,
            "status": OrientationStatus.ACCEPTED.value,
            "service_uid": accepted_orientation.service.uid,
            "structure_uid": accepted_orientation.service.structure.uid,
            "beneficiary_id": accepted_orientation.beneficiary_id,
            "beneficiary_public_id": accepted_orientation.beneficiary.public_id,
            "sender_id": accepted_orientation.sender_id,
            "sender_public_id": accepted_orientation.sender.public_id,
            "sender_kind": "emplois_" + SenderKind.PRESCRIBER.value,
            "sender_prescriber_organization_id": accepted_orientation.sender_prescriber_organization_id,
            "sender_prescriber_organization_uid": accepted_orientation.sender_prescriber_organization.uid,
            "sender_company_id": None,
            "sender_company_uid": None,
            "data_protection_commitment": True,
            "last_reminder_email_sent_at": None,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
        {
            "id": pending_orientation.pk,
            "creation_date": pending_orientation.created_at,
            "processing_date": pending_orientation.processing_date,
            "status": OrientationStatus.PENDING.value,
            "service_uid": pending_orientation.service.uid,
            "structure_uid": pending_orientation.service.structure.uid,
            "beneficiary_id": pending_orientation.beneficiary_id,
            "beneficiary_public_id": pending_orientation.beneficiary.public_id,
            "sender_id": pending_orientation.sender_id,
            "sender_public_id": pending_orientation.sender.public_id,
            "sender_kind": "emplois_" + SenderKind.EMPLOYER.value,
            "sender_prescriber_organization_id": None,
            "sender_prescriber_organization_uid": None,
            "sender_company_id": pending_orientation.sender_company_id,
            "sender_company_uid": pending_orientation.sender_company.uid,
            "data_protection_commitment": False,
            "last_reminder_email_sent_at": pending_orientation.last_reminder_email_sent_at,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
    ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_geiq_assessments(snapshot):
    campaign = AssessmentCampaignFactory(year=2022)
    ddets_membership = InstitutionMembershipFactory(
        institution__kind=InstitutionKind.DDETS_GEIQ, institution__department="33"
    )
    ddets = ddets_membership.institution
    dreets_membership = InstitutionMembershipFactory(
        institution__kind=InstitutionKind.DREETS_GEIQ, institution__department="33"
    )
    dreets = dreets_membership.institution
    # Linked to the assessment but without a convention: must be ignored.
    other_ddets = InstitutionFactory(kind=InstitutionKind.DDETS_GEIQ, department="64")
    other_conventionned_ddets = InstitutionFactory(kind=InstitutionKind.DDETS_GEIQ, department="24")
    assessment = AssessmentFactory(
        campaign=campaign,
        label_geiq_name="Un GEIQ",
        label_geiq_post_code="33000",
        with_main_geiq=True,
        label_antennas=[{"id": 1, "name": "Antenne", "post_code": "64000"}],
        employee_nb=12,
        with_submission_requirements=True,
        convention_amount=decimal.Decimal("50000.00"),
        granted_amount=decimal.Decimal("42000.00"),
        advance_amount=decimal.Decimal("20000.00"),
        submitted_at=datetime.datetime(2023, 2, 3, tzinfo=datetime.UTC),
        submitted_by=ProfessionalFactory(),
        grants_selection_validated_at=datetime.datetime(2023, 2, 4, tzinfo=datetime.UTC),
        decision_validated_at=datetime.datetime(2023, 2, 5, tzinfo=datetime.UTC),
        reviewed_at=datetime.datetime(2023, 2, 6, tzinfo=datetime.UTC),
        reviewed_by=ddets_membership.user,
        reviewed_by_institution=ddets,
        review_comment="Bravo !",
        final_reviewed_at=datetime.datetime(2023, 2, 7, tzinfo=datetime.UTC),
        final_reviewed_by=dreets_membership.user,
        final_reviewed_by_institution=dreets,
    )
    AssessmentInstitutionLink.objects.create(assessment=assessment, institution=ddets, with_convention=True)
    AssessmentInstitutionLink.objects.create(assessment=assessment, institution=dreets, with_convention=True)
    AssessmentInstitutionLink.objects.create(assessment=assessment, institution=other_ddets, with_convention=False)
    AssessmentInstitutionLink.objects.create(
        assessment=assessment, institution=other_conventionned_ddets, with_convention=True
    )

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="geiq_assessments")

    with connection.cursor() as cursor:
        cursor.execute(f"SELECT * FROM {geiq_assessments.AssessmentsTable.name}")
        rows = dictfetchall(cursor)

    assert rows == [
        {
            "id": assessment.pk,
            "campaign_year": 2022,
            "state": AssessmentState.FINAL_REVIEWED.label,
            "label_geiq_id": assessment.label_geiq_id,
            "label_geiq_name": "Un GEIQ",
            "label_geiq_post_code": "33000",
            "department": "33",
            "department_name": "33 - Gironde",
            "region": "Nouvelle-Aquitaine",
            "conventionned_institutions_departments": ["24", "33"],  # Sorted and deduplicated.
            "with_main_geiq": 1,
            "antenna_nb": 1,
            "employee_nb": 12,
            "convention_amount": decimal.Decimal("50000.00"),
            "granted_amount": decimal.Decimal("42000.00"),
            "advance_amount": decimal.Decimal("20000.00"),
            "created_at": assessment.created_at,
            "contracts_selection_validated_at": assessment.contracts_selection_validated_at,
            "submitted_at": datetime.datetime(2023, 2, 3, tzinfo=datetime.UTC),
            "grants_selection_validated_at": datetime.datetime(2023, 2, 4, tzinfo=datetime.UTC),
            "decision_validated_at": datetime.datetime(2023, 2, 5, tzinfo=datetime.UTC),
            "reviewed_at": datetime.datetime(2023, 2, 6, tzinfo=datetime.UTC),
            "final_reviewed_at": datetime.datetime(2023, 2, 7, tzinfo=datetime.UTC),
            "reviewed_by_institution_id": ddets.pk,
            "final_reviewed_by_institution_id": dreets.pk,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
    ]


@freeze_time("2023-02-02")
@pytest.mark.django_db(transaction=True)
def test_populate_geiq_contracts(snapshot):
    campaign = AssessmentCampaignFactory(year=2022)
    assessment = AssessmentFactory(campaign=campaign, label_geiq_post_code="33000")
    employee = EmployeeFactory(assessment=assessment, allowance_amount=1400, allowance_granted_previous_year=True)
    # A contract presented by the GEIQ and granted by the DDETS/DREETS.
    granted_contract = EmployeeContractFactory(
        employee=employee,
        start_at=datetime.date(2022, 1, 1),
        planned_end_at=datetime.date(2022, 12, 31),
        end_at=datetime.date(2022, 12, 31),
        nb_days_in_campaign_year=365,
        allowance_requested=True,
        allowance_granted=True,
    )
    # A refused contract of less than 90 days in the campaign year.
    refused_contract = EmployeeContractFactory(
        employee=EmployeeFactory(assessment=assessment, allowance_amount=814),
        start_at=datetime.date(2022, 12, 1),
        planned_end_at=datetime.date(2023, 6, 30),
        end_at=None,
        nb_days_in_campaign_year=31,
        allowance_requested=True,
        allowance_granted=False,
        allowance_request_justification_reason=AllowanceJustificationReason.SUPPORT_CONSIDERATION,
        allowance_request_justification_details="Accompagnement hors contrat",
        allowance_refusal_reason=AllowanceRefusalReason.UNCONFIRMED_ELIGIBILITY,
        allowance_refusal_details="Justificatifs manquants",
    )
    # A contract not presented by the GEIQ.
    unrequested_contract = EmployeeContractFactory(
        employee=EmployeeFactory(assessment=assessment, allowance_amount=0),
        start_at=datetime.date(2022, 3, 1),
        planned_end_at=datetime.date(2022, 4, 1),
        end_at=datetime.date(2022, 4, 1),
        nb_days_in_campaign_year=32,
        allowance_requested=False,
        allowance_granted=False,
    )

    with assertSnapshotQueries(snapshot):
        management.call_command("populate_metabase_emplois", mode="geiq_contracts")

    with connection.cursor() as cursor:
        cursor.execute(f"SELECT * FROM {geiq_assessments.ContractsTable.name} ORDER BY start_at")
        rows = dictfetchall(cursor)

    assert rows == [
        {
            "id": granted_contract.pk,
            "assessment_id": assessment.pk,
            "employee_id": employee.pk,
            "campaign_year": 2022,
            "department": "33",
            "department_name": "33 - Gironde",
            "region": "Nouvelle-Aquitaine",
            "start_at": datetime.date(2022, 1, 1),
            "planned_end_at": datetime.date(2022, 12, 31),
            "end_at": datetime.date(2022, 12, 31),
            "nb_days_in_campaign_year": 365,
            "allowance_requested": 1,
            "allowance_granted": 1,
            "allowance_amount": 1400,
            "allowance_request_justification_reason": None,
            "allowance_refusal_reason": None,
            "allowance_granted_previous_year": 1,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
        {
            "id": unrequested_contract.pk,
            "assessment_id": assessment.pk,
            "employee_id": unrequested_contract.employee_id,
            "campaign_year": 2022,
            "department": "33",
            "department_name": "33 - Gironde",
            "region": "Nouvelle-Aquitaine",
            "start_at": datetime.date(2022, 3, 1),
            "planned_end_at": datetime.date(2022, 4, 1),
            "end_at": datetime.date(2022, 4, 1),
            "nb_days_in_campaign_year": 32,
            "allowance_requested": 0,
            "allowance_granted": 0,
            "allowance_amount": 0,
            "allowance_request_justification_reason": None,
            "allowance_refusal_reason": None,
            "allowance_granted_previous_year": 0,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
        {
            "id": refused_contract.pk,
            "assessment_id": assessment.pk,
            "employee_id": refused_contract.employee_id,
            "campaign_year": 2022,
            "department": "33",
            "department_name": "33 - Gironde",
            "region": "Nouvelle-Aquitaine",
            "start_at": datetime.date(2022, 12, 1),
            "planned_end_at": datetime.date(2023, 6, 30),
            "end_at": None,
            "nb_days_in_campaign_year": 31,
            "allowance_requested": 1,
            "allowance_granted": 0,
            "allowance_amount": 814,
            "allowance_request_justification_reason": AllowanceJustificationReason.SUPPORT_CONSIDERATION.label,
            "allowance_refusal_reason": AllowanceRefusalReason.UNCONFIRMED_ELIGIBILITY.label,
            "allowance_granted_previous_year": 0,
            "date_mise_à_jour_metabase": datetime.date(2023, 2, 2),
        },
    ]
