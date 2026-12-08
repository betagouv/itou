import random
from datetime import timedelta

import pytest
from django.utils import timezone

from itou.asp.models import AllocationDuration, Commune, Country, EducationLevel, EITIContributions, SiaeMeasure
from itou.companies.enums import CompanyKind
from itou.companies.models import Company
from itou.employee_record.enums import MovementType, Status
from itou.employee_record.models import EmployeeRecord, EmployeeRecordBatch
from itou.employee_record.serializers import (
    EmployeeRecordForUpdateBatchSerializer,
    EmployeeRecordForUpdateSerializer,
    EmployeeRecordSerializer,
    _AddressSerializer,
    _PersonSerializer,
    _SituationSerializer,
)
from tests.employee_record.factories import (
    EmployeeRecordFactory,
    EmployeeRecordWithProfileFactory,
)
from tests.users.factories import JobSeekerFactory


class TestEmployeeRecordPersonSerializer:
    def test_get_prenom(self):
        employee_record = EmployeeRecordWithProfileFactory(job_application__job_seeker__first_name="")
        job_seeker = employee_record.job_application.job_seeker
        serializer = _PersonSerializer(employee_record)

        assert serializer.get_prenom(employee_record) == ""

        job_seeker.first_name = "Jean"
        assert serializer.get_prenom(employee_record) == "JEAN"

        job_seeker.first_name = "Jean-Philippe"
        assert serializer.get_prenom(employee_record) == "JEAN-PHILIPPE"

        job_seeker.first_name = "Jean-Philippe René"
        assert serializer.get_prenom(employee_record) == "JEAN-PHILIPPE RENE"

        job_seeker.first_name = "Jean-Philippe René Hippolyte Gilbert Dufaël"
        assert serializer.get_prenom(employee_record) == "JEAN-PHILIPPE RENE HIPPOLYTE"

    def test_get_salarieNIR(self):
        employee_record = EmployeeRecordWithProfileFactory(job_application__job_seeker__jobseeker_profile__nir="")
        profile = employee_record.job_application.job_seeker.jobseeker_profile
        serializer = _PersonSerializer(employee_record)
        # No NIR and no NTT
        assert serializer.get_salarieNIR(employee_record) == ""

        # No NIR but NTT
        employee_record.ntt = "11234567890001"
        assert serializer.get_salarieNIR(employee_record) == "11234567890001"

        # NIR and NTT
        profile.nir = "22345678901234"
        assert serializer.get_salarieNIR(employee_record) == "22345678901234"

        # NIR and no NTT
        employee_record.ntt = ""
        assert serializer.get_salarieNIR(employee_record) == "22345678901234"

        # NIR starting with 7 or 8 and no NTT
        profile.nir = random.choice(["700123456789036", "800123456789083"])
        assert serializer.get_salarieNIR(employee_record) == ""

        # NIR starting with 7 or 8 and NTT
        employee_record.ntt = "11234567890001"
        assert serializer.get_salarieNIR(employee_record) == "11234567890001"

    def test_birth_place_serialization_france_metropolitaine(self):
        commune = Commune.objects.filter(code="86194").first()
        france = Country.objects.get(pk=Country.FRANCE_ID)
        employee_record = EmployeeRecordWithProfileFactory(
            job_application__job_seeker__jobseeker_profile__birth_place=commune,
            job_application__job_seeker__jobseeker_profile__birth_country_id=france.id,
        )
        serialized = _PersonSerializer(employee_record).data
        assert serialized["codeInseePays"] == france.code
        assert serialized["codeComInsee"] == {
            "codeDpt": "086",
            "codeComInsee": "86194",
        }

    def test_birth_place_serialization_nouvelle_caledonie(self):
        noumea_commune = Commune.objects.get(code="98818")
        noumea_country = Country.objects.get(name="NOUMEA")
        employee_record = EmployeeRecordWithProfileFactory(
            job_application__job_seeker__jobseeker_profile__birth_place=noumea_commune,
            job_application__job_seeker__jobseeker_profile__birth_country_id=Country.FRANCE_ID,
        )
        serialized = _PersonSerializer(employee_record).data
        assert serialized["codeInseePays"] == noumea_country.code
        assert serialized["codeComInsee"] == {
            "codeDpt": "099",
            "codeComInsee": None,
        }

    def test_birth_place_serialization_foreign_country(self):
        denmark = Country.objects.get(name="DANEMARK")
        employee_record = EmployeeRecordWithProfileFactory(
            job_application__job_seeker__jobseeker_profile__birth_place=None,
            job_application__job_seeker__jobseeker_profile__birth_country=denmark,
        )
        serialized = _PersonSerializer(employee_record).data
        assert serialized["codeInseePays"] == denmark.code
        assert serialized["codeComInsee"] == {
            "codeDpt": "099",
            "codeComInsee": None,
        }

    def test_serialization_missing_birth_country(self):
        employee_record = EmployeeRecordWithProfileFactory(
            job_application__job_seeker__jobseeker_profile__birth_place=None,
            job_application__job_seeker__jobseeker_profile__birth_country=None,
        )
        serialized = _PersonSerializer(employee_record).data
        assert serialized["codeInseePays"] is None
        assert serialized["codeGroupePays"] is None
        assert serialized["codeComInsee"] == {
            "codeDpt": "099",
            "codeComInsee": None,
        }


class TestEmployeeRecordAddressSerializer:
    def test_hexa_additional_address(self):
        # If additional address contains special characters
        # or is more than 32 charactrs long
        # then resulting additional address becomes `None`
        employee_record = EmployeeRecordWithProfileFactory(status=Status.PROCESSED)
        job_seeker = employee_record.job_application.job_seeker
        profile = job_seeker.jobseeker_profile
        profile.hexa_additional_address = "Bad additional address with %$£"

        serializer = _AddressSerializer(job_seeker)
        data = serializer.data

        assert data is not None
        assert data["adrCpltDistribution"] is None

        profile.hexa_additional_address = "Bad additional address because it is really over 32 characters"
        serializer = _AddressSerializer(job_seeker)
        data = serializer.data

        assert data is not None
        assert data["adrCpltDistribution"] is None

        good_address = "Good additional address"
        profile.hexa_additional_address = good_address

        serializer = _AddressSerializer(job_seeker)
        data = serializer.data

        assert data is not None
        assert good_address == data["adrCpltDistribution"]

    def test_hexa_lane_name(self):
        # If lane name contains parens,
        # then remove them from resulting lane name
        # (better geolocation)
        employee_record = EmployeeRecordWithProfileFactory(status=Status.PROCESSED)
        job_seeker = employee_record.job_application.job_seeker
        profile = job_seeker.jobseeker_profile
        profile.hexa_lane_name = "Lane name (with parens)"

        serializer = _AddressSerializer(job_seeker)
        data = serializer.data

        assert data is not None
        assert "Lane name with parens" == data["adrLibelleVoie"]

        good_lane_name = "Lane name without parens"
        profile.hexa_lane_name = good_lane_name
        serializer = _AddressSerializer(job_seeker)
        data = serializer.data

        assert data is not None
        assert good_lane_name == data["adrLibelleVoie"]

    @pytest.mark.parametrize("with_commune", [True, False])
    def test_with_empty_fields(self, with_commune):
        commune = Commune.objects.order_by("?").first() if with_commune else None
        serializer = _AddressSerializer(JobSeekerFactory(jobseeker_profile__hexa_commune=commune))

        assert serializer.data == {
            "adrTelephone": None,
            "adrMail": None,
            "adrNumeroVoie": None,
            "codeextensionvoie": None,
            "codetypevoie": "",
            "adrLibelleVoie": "",
            "adrCpltDistribution": None,
            "codeinseecom": commune.code if with_commune else None,
            "codepostalcedex": "",
        }


class TestEmployeeRecordForUpdateSerializer:
    def test_employee_for_update_serializer(self):
        # High-level : just check basic information
        start_at = timezone.localdate()
        end_at = timezone.localdate() + timedelta(weeks=52)
        employee_record = EmployeeRecordWithProfileFactory(status=Status.MODIFICATION_PENDING)
        approval = employee_record.job_application.approval
        approval.start_at = start_at
        approval.end_at = end_at
        employee_record.save()

        serializer = EmployeeRecordForUpdateSerializer(employee_record)
        data = serializer.data

        assert data is not None
        assert data.get("siret") == employee_record.siret
        assert data.get("mesure") == employee_record.asp_measure
        assert data.get("typeMouvement") == MovementType.MODIFICATION

        personal_data = data.get("personnePhysique")

        assert personal_data is not None
        assert personal_data.get("passIae") == employee_record.approval_number
        assert personal_data.get("passDateDeb") == start_at.strftime("%d/%m/%Y")
        assert personal_data.get("passDateFin") == end_at.strftime("%d/%m/%Y")

    def test_different_siret_between_er_and_asp(self):
        # Do not trust denormalized SIRET: it can be out of date.
        employee_record = EmployeeRecordWithProfileFactory(status=Status.MODIFICATION_PENDING, siret="OLD_SIRET")
        serializer = EmployeeRecordForUpdateSerializer(employee_record)
        data = serializer.data

        assert data["siret"] != "OLD_SIRET"
        assert data["siret"] == employee_record.job_application.to_company.siret_from_asp_source()

    def test_batch_serializer(self, subtests):
        start_at = timezone.localdate()
        end_at = timezone.localdate() + timedelta(weeks=52)

        # Add some EmployeeRecordUpdateNotification objects
        for idx in range(10):
            employee_record = EmployeeRecordWithProfileFactory(
                status=Status.MODIFICATION_PENDING,
                asp_batch_line_number=idx,
            )
            approval = employee_record.job_application.approval
            approval.start_at = start_at
            approval.end_at = end_at

        records_to_update = EmployeeRecord.objects.filter(status=Status.MODIFICATION_PENDING)

        batch = EmployeeRecordBatch(records_to_update)
        data = EmployeeRecordForUpdateBatchSerializer(batch).data

        assert data is not None

        elements = data.get("lignesTelechargement")

        assert len(records_to_update) == len(elements)
        for idx, element in enumerate(elements, 1):
            with subtests.test(idx):
                assert element.get("numLigne") == idx
                assert element.get("siret") is not None
                assert element.get("typeMouvement") == MovementType.MODIFICATION


@pytest.mark.parametrize(
    "field,value,key",
    [
        ("birth_country", None, "personnePhysique"),
        ("hexa_lane_type", "", "adresse"),
        ("hexa_lane_name", "", "adresse"),
        ("hexa_post_code", "", "adresse"),
        ("hexa_commune", None, "adresse"),
        ("education_level", "", "situationSalarie"),
        ("nir", "", "personnePhysique"),
    ],
)
def test_employee_record_for_update_use_static_serializers_on_missing_fields(snapshot, field, value, key):
    employee_record = EmployeeRecordWithProfileFactory(
        job_application__for_snapshot=True,
        job_application__job_seeker__born_outside_france=True,
        job_application__job_seeker__jobseeker_profile__birth_place=None,
        **{f"job_application__job_seeker__jobseeker_profile__{field}": value},
    )

    data = EmployeeRecordForUpdateSerializer(employee_record).data
    assert data[key] == snapshot()


def test_employee_record_for_update_use_static_serializers_on_missing_ntt_field(snapshot):
    notification = EmployeeRecordFactory(
        job_application__for_snapshot=True,
        # such NIR starting with an 8 requires a NTT
        job_application__job_seeker__jobseeker_profile__nir="890012345678901",
        ntt=None,
    )

    data = EmployeeRecordForUpdateSerializer(notification).data
    assert data["personnePhysique"] == snapshot()


def test_employee_record_for_update_use_static_serializers_on_missing_pole_emploi_since_fields(snapshot):
    employee_record = EmployeeRecordWithProfileFactory(
        job_application__for_snapshot=True,
        job_application__job_seeker__jobseeker_profile__pole_emploi_id="1234567U",
        job_application__job_seeker__jobseeker_profile__pole_emploi_since="",
    )

    data = EmployeeRecordForUpdateSerializer(employee_record).data
    assert data["situationSalarie"] == snapshot()


def test_employee_record_for_update_use_static_serializers_on_missing_pole_emploi_id_fields(snapshot):
    employee_record = EmployeeRecordWithProfileFactory(
        job_application__for_snapshot=True,
        job_application__job_seeker__jobseeker_profile__pole_emploi_id="",
        job_application__job_seeker__jobseeker_profile__pole_emploi_since=AllocationDuration.FROM_6_TO_11_MONTHS,
    )

    data = EmployeeRecordForUpdateSerializer(employee_record).data
    assert data["situationSalarie"] == snapshot()


@pytest.mark.parametrize(
    "field,value",
    [
        ("mean_monthly_income_before_process", None),
        ("mean_monthly_income_before_process", 0.0),
        ("actor_met_for_business_creation", ""),
    ],
)
def test_employee_for_update_use_static_serializers_on_missing_eiti_fields(snapshot, field, value):
    factory_profile_path = "job_application__job_seeker__jobseeker_profile"
    employee_record = EmployeeRecordWithProfileFactory(
        job_application__for_snapshot=True,
        job_application__to_company__kind=CompanyKind.EITI,
        **{
            f"{factory_profile_path}__actor_met_for_business_creation": "Actor Étude",
            f"{factory_profile_path}__mean_monthly_income_before_process": 12345.67,
            f"{factory_profile_path}__{field}": value,
        },
    )

    data = EmployeeRecordForUpdateSerializer(employee_record).data
    assert data["situationSalarie"] == snapshot()


@pytest.mark.parametrize("kind", Company.ASP_EMPLOYEE_RECORD_KINDS)
def test_situation_salarie_serializer_with_empty_fields(snapshot, kind):
    employee_record = EmployeeRecordWithProfileFactory(
        status=Status.PROCESSED,
        job_application__to_company__kind=kind,
        job_application__job_seeker__jobseeker_profile__education_level="",
    )

    data = EmployeeRecordSerializer(employee_record).data
    assert data["typeMouvement"] == MovementType.CREATION
    assert data["mesure"] == SiaeMeasure.from_siae_kind(kind)
    assert data["situationSalarie"] == snapshot(name="employee record")

    data = EmployeeRecordForUpdateSerializer(employee_record).data
    assert data["typeMouvement"] == MovementType.MODIFICATION
    assert data["mesure"] == SiaeMeasure.from_siae_kind(kind)
    assert data["situationSalarie"] == snapshot(name="employee record for update")


@pytest.mark.parametrize("kind", Company.ASP_EMPLOYEE_RECORD_KINDS)
def test_situation_salarie_serializer_with_eiti_fields_filled(snapshot, kind):
    employee_record = EmployeeRecordWithProfileFactory(
        status=Status.PROCESSED,
        job_application__to_company__kind=kind,
        # EITI fields
        job_application__job_seeker__jobseeker_profile__oeth_employee=True,
        job_application__job_seeker__jobseeker_profile__are_allocation_since=AllocationDuration.LESS_THAN_6_MONTHS,
        job_application__job_seeker__jobseeker_profile__activity_bonus_since=AllocationDuration.FROM_6_TO_11_MONTHS,
        job_application__job_seeker__jobseeker_profile__cape_freelance=True,
        job_application__job_seeker__jobseeker_profile__cesa_freelance=True,
        job_application__job_seeker__jobseeker_profile__actor_met_for_business_creation="Actor Étude",
        job_application__job_seeker__jobseeker_profile__mean_monthly_income_before_process=12345.67,
        job_application__job_seeker__jobseeker_profile__eiti_contributions=EITIContributions.OTHER_SERVICES,
        # Force some fields for snapshots
        job_application__job_seeker__jobseeker_profile__education_level=EducationLevel.NO_SCHOOLING,
    )

    data = EmployeeRecordSerializer(employee_record).data
    assert data["typeMouvement"] == MovementType.CREATION
    assert data["mesure"] == SiaeMeasure.from_siae_kind(kind)
    assert data["situationSalarie"] == snapshot(name="employee record")

    data = EmployeeRecordForUpdateSerializer(employee_record).data
    assert data["typeMouvement"] == MovementType.MODIFICATION
    assert data["mesure"] == SiaeMeasure.from_siae_kind(kind)
    assert data["situationSalarie"] == snapshot(name="employee record for update")


@pytest.mark.parametrize("kind", Company.ASP_EMPLOYEE_RECORD_KINDS)
def test_situation_salarie_serializer_with_most_fields_filled(snapshot, kind):
    employee_record = EmployeeRecordWithProfileFactory(
        status=Status.PROCESSED,
        job_application__to_company__kind=kind,
        job_application__job_seeker__jobseeker_profile__education_level=EducationLevel.BEP_OR_CAP_DIPLOMA,
        job_application__job_seeker__jobseeker_profile__resourceless=True,
        job_application__job_seeker__jobseeker_profile__oeth_employee=True,
        job_application__job_seeker__jobseeker_profile__rqth_employee=True,
        job_application__job_seeker__jobseeker_profile__ase_exit=True,
        job_application__job_seeker__jobseeker_profile__isolated_parent=True,
        job_application__job_seeker__jobseeker_profile__housing_issue=True,
        job_application__job_seeker__jobseeker_profile__refugee=True,
        job_application__job_seeker__jobseeker_profile__detention_exit_or_ppsmj=True,
        job_application__job_seeker__jobseeker_profile__low_level_in_french=True,
        job_application__job_seeker__jobseeker_profile__mobility_issue=True,
    )

    data = EmployeeRecordSerializer(employee_record).data
    assert data["typeMouvement"] == MovementType.CREATION
    assert data["mesure"] == SiaeMeasure.from_siae_kind(kind)
    assert data["situationSalarie"] == snapshot(name="employee record")

    data = EmployeeRecordForUpdateSerializer(employee_record).data
    assert data["typeMouvement"] == MovementType.MODIFICATION
    assert data["mesure"] == SiaeMeasure.from_siae_kind(kind)
    assert data["situationSalarie"] == snapshot(name="employee record for update")


@pytest.mark.parametrize("pole_emploi_id", ["1234567A", "12345678912", ""])
def test_situation_salarie_serializer_pole_emploi_id(snapshot, pole_emploi_id):
    pole_emploi_since = AllocationDuration.FROM_6_TO_11_MONTHS if pole_emploi_id else ""
    employee_record = EmployeeRecordWithProfileFactory(
        status=Status.PROCESSED,
        job_application__to_company__kind=CompanyKind.EI,
        job_application__job_seeker__for_snapshot=True,
        job_application__job_seeker__jobseeker_profile__pole_emploi_id=pole_emploi_id,
        job_application__job_seeker__jobseeker_profile__pole_emploi_since=pole_emploi_since,
    )

    data = _SituationSerializer(employee_record).data
    assert data == snapshot
