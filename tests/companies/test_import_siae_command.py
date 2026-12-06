import collections
import datetime
import shutil
import types
import uuid
from pathlib import Path

import pandas as pd
import pytest
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from itoutils.django.testing import assertSnapshotQueries
from pytest_django.asserts import assertQuerySetEqual

from itou.companies.enums import CompanyKind, CompanySource
from itou.companies.management.commands._import_siae import convention as convention_module
from itou.companies.management.commands._import_siae.convention import (
    get_creatable_conventions,
    update_existing_conventions,
)
from itou.companies.management.commands._import_siae.financial_annex import get_creatable_and_deletable_afs
from itou.companies.management.commands._import_siae.siae import (
    build_siae,
    check_whether_signup_is_possible_for_all_siaes,
    cleanup_siaes_after_grace_period,
    create_new_siaes,
)
from itou.companies.management.commands._import_siae.utils import anonymize_fluxiae_df, could_siae_be_deleted
from itou.companies.management.commands._import_siae.vue_af import (
    Convention,
    get_conventions_by_siae_key,
    get_vue_af_df,
)
from itou.companies.management.commands._import_siae.vue_structure import (
    get_siret_to_siae_row,
    get_vue_structure_df,
)
from itou.companies.models import Company, SiaeConvention, SiaeFinancialAnnex
from tests.approvals.factories import ApprovalFactory, ProlongationRequestFactory
from tests.companies.factories import CompanyFactory, CompanyWith2MembershipsFactory, SiaeConventionFactory
from tests.eligibility.factories import IAEEligibilityDiagnosisFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.utils.testing import normalize_fields_history


class TestImportSiaeManagementCommands:
    @pytest.fixture(autouse=True)
    def setup(self, tmp_path, settings):
        settings.ASP_FLUX_IAE_DIR = tmp_path

        # Beware : fluxIAE_Structure_22022022_112211.csv.gz ends with .gz but is compressed with pkzip.
        # Since it happened once, and the code now allows it, we also want to test it.
        files = [
            x for x in Path(settings.APPS_DIR).joinpath("./companies/fixtures").glob("fluxIAE_*.csv.gz") if x.is_file()
        ]
        for file in files:
            shutil.copy(file, tmp_path)

    @freeze_time("2024-07-09")
    def test_get_conventions_by_siae_key(self):
        data = [
            (1, "ACI", False, datetime.date(2024, 12, 31)),
            (1, "ACI", True, datetime.date(2024, 9, 30)),
            (2, "AI", False, datetime.date(2024, 8, 31)),
            (2, "AI", False, datetime.date(2024, 7, 31)),
            (3, "AI", False, datetime.date(2024, 7, 31)),
        ]
        # This is missing a bunch of columns, but only those are relevant for get_conventions_by_siae_key
        vue_af_df_simplified = pd.DataFrame(data, columns=["asp_id", "kind", "has_active_state", "end_at"])
        assert get_conventions_by_siae_key(vue_af_df_simplified) == {
            (1, "ACI"): Convention(True, datetime.date(2024, 9, 30)),
            (2, "AI"): Convention(False, datetime.date(2024, 8, 31)),
            (3, "AI"): Convention(False, datetime.date(2024, 7, 31)),
        }

    def test_uncreatable_conventions_for_active_siae_with_active_convention(self):
        siret_to_siae_row = get_siret_to_siae_row(get_vue_structure_df())
        conventions_by_siae_key = get_conventions_by_siae_key(get_vue_af_df())

        company = CompanyFactory(source=CompanySource.ASP, subject_to_iae_rules=True)
        assert company.is_active
        assert not get_creatable_conventions(siret_to_siae_row, conventions_by_siae_key)

    def test_uncreatable_conventions_when_convention_exists_for_asp_id_and_kind(self):
        # siae without convention, but a convention already exists for this
        # asp_id and this kind. ACHTUNG: asp_id is collected from vue_structure_df :D
        SIRET = "26290411300061"
        ASP_ID = 190

        siret_to_siae_row = get_siret_to_siae_row(get_vue_structure_df())
        conventions_by_siae_key = get_conventions_by_siae_key(get_vue_af_df())

        company = CompanyFactory(source=CompanySource.ASP, siret=SIRET, convention=None)
        SiaeConventionFactory(kind=company.kind, asp_id=ASP_ID)

        with pytest.raises(AssertionError):
            get_creatable_conventions(siret_to_siae_row, conventions_by_siae_key)

    def test_creatable_conventions_for_active_siae_where_siret_equals_siret_signature(self):
        SIRET = SIRET_SIGNATURE = "21540323900019"
        ASP_ID = 112
        CompanyFactory(source=CompanySource.ASP, siret=SIRET, kind=CompanyKind.ACI, convention=None)

        with freeze_time("2022-10-10"):
            results = get_creatable_conventions(
                get_siret_to_siae_row(get_vue_structure_df()),
                get_conventions_by_siae_key(get_vue_af_df()),
            )
        assert len(results) == 1

        convention, company = results[0]
        assert (
            convention.asp_id,
            convention.kind,
            convention.siret_signature,
            convention.is_active,
            convention.deactivated_at,
        ) == (ASP_ID, company.kind, SIRET_SIGNATURE, True, None)
        assert (company.source, company.siret, company.kind) == (CompanySource.ASP, SIRET, CompanyKind.ACI)

    def test_creatable_conventions_for_active_siae_where_siret_not_equals_siret_signature(self):
        SIRET = "34950857200055"
        SIRET_SIGNATURE = "34950857200048"
        ASP_ID = 768
        CompanyFactory(source=CompanySource.ASP, siret=SIRET, kind=CompanyKind.AI, convention=None)

        with freeze_time("2022-10-10"):
            results = get_creatable_conventions(
                get_siret_to_siae_row(get_vue_structure_df()),
                get_conventions_by_siae_key(get_vue_af_df()),
            )
        assert len(results) == 1

        convention, company = results[0]
        assert (
            convention.asp_id,
            convention.kind,
            convention.siret_signature,
            convention.is_active,
            convention.deactivated_at,
        ) == (ASP_ID, company.kind, SIRET_SIGNATURE, True, None)
        assert (company.source, company.siret, company.kind) == (CompanySource.ASP, SIRET, CompanyKind.AI)

    def test_creatable_conventions_inactive_siae(self):
        SIRET = SIRET_SIGNATURE = "41294123900011"
        ASP_ID = 1780
        CompanyFactory(source=CompanySource.ASP, siret=SIRET, kind=CompanyKind.ACI, convention=None)

        conventions = get_creatable_conventions(
            get_siret_to_siae_row(get_vue_structure_df()),
            get_conventions_by_siae_key(get_vue_af_df()),
        )
        assert len(conventions) == 1

        convention, company = conventions[0]
        assert (
            convention.asp_id,
            convention.kind,
            convention.siret_signature,
            convention.is_active,
            convention.deactivated_at,
        ) == (ASP_ID, company.kind, SIRET_SIGNATURE, False, datetime.datetime(2020, 12, 31, tzinfo=datetime.UTC))
        assert (company.source, company.siret, company.kind) == (CompanySource.ASP, SIRET, CompanyKind.ACI)

    def test_get_creatable_and_deletable_afs(self):
        af_number_to_row = {row.number: row for _, row in get_vue_af_df().iterrows()}

        existing_convention = SiaeConventionFactory(kind=CompanyKind.ACI, asp_id=2855)
        # Get AF created by SiaeConventionFactory
        deletable_af = existing_convention.financial_annexes.first()
        # and create an existing AF that should not be modified
        existing_af = existing_convention.financial_annexes.create(
            number="ACI972180023A0M0",
            state=SiaeFinancialAnnex.STATE_ARCHIVED,
            start_at=datetime.date(2018, 7, 1),
            end_at=datetime.date(2018, 12, 31),
        )
        af_updated_at = existing_af.updated_at
        to_create, to_delete = get_creatable_and_deletable_afs(af_number_to_row)
        existing_af.refresh_from_db()
        assert existing_af.updated_at == af_updated_at  # No update should have happened
        assert to_delete == [deletable_af]
        # This list comes from the fixture file
        assert sorted((af.number, af.start_at.isoformat(), af.end_at.isoformat()) for af in to_create) == [
            ("ACI972180023A0M1", "2018-07-01", "2018-12-31"),
            ("ACI972180024A0M0", "2018-07-01", "2018-12-31"),
            ("ACI972180024A0M1", "2018-07-01", "2018-12-31"),
            ("ACI972190114A0M0", "2019-01-01", "2019-12-31"),
            ("ACI972190114A0M1", "2019-01-01", "2019-12-31"),
            ("ACI972190114A1M0", "2020-01-01", "2020-12-31"),
            ("ACI972190114A1M1", "2020-01-01", "2020-12-31"),
            ("ACI972190115A0M0", "2019-05-01", "2019-12-31"),
            ("ACI972190115A0M1", "2019-05-01", "2019-12-31"),
            ("ACI972190115A1M0", "2020-01-01", "2020-12-31"),
            ("ACI972190115A1M1", "2020-01-01", "2020-12-31"),
            ("ACI972190115A2M0", "2022-01-01", "2022-12-31"),
            ("ACI972190115A2M1", "2022-01-01", "2022-12-31"),
            ("ACI972190115A2M2", "2021-01-01", "2021-12-31"),
            ("ACI972190115A2M3", "2021-01-01", "2021-12-31"),
            ("ACI972200037A0M0", "2020-01-01", "2020-12-31"),
            ("ACI972200038A0M0", "2020-01-01", "2020-12-31"),
        ]

    def test_check_signup_possible_for_a_siae_without_members_but_with_auth_email(self, snapshot):
        CompanyFactory(auth_email="tadaaa")
        with assertSnapshotQueries(snapshot):
            assert check_whether_signup_is_possible_for_all_siaes() == 0

    def test_check_signup_possible_for_a_siae_without_members_nor_auth_email(self, snapshot):
        CompanyFactory(auth_email="")
        with assertSnapshotQueries(snapshot):
            assert check_whether_signup_is_possible_for_all_siaes() == 1

    def test_check_signup_possible_for_a_siae_with_members_but_no_auth_email_case_one(self, snapshot):
        CompanyWith2MembershipsFactory(
            auth_email="",
            membership1__is_active=False,
            membership1__user__is_active=False,
        )
        with assertSnapshotQueries(snapshot):
            assert check_whether_signup_is_possible_for_all_siaes() == 0

    def test_check_signup_possible_for_a_siae_with_members_but_no_auth_email_case_two(self, snapshot):
        CompanyWith2MembershipsFactory(
            auth_email="",
            membership1__is_active=False,
            membership1__user__is_active=False,
            membership2__is_active=False,
            membership2__user__is_active=False,
        )
        with assertSnapshotQueries(snapshot):
            assert check_whether_signup_is_possible_for_all_siaes() == 1

    def test_check_signup_possible_for_a_siae_with_members_but_no_auth_email_case_three(self, snapshot):
        CompanyWith2MembershipsFactory(auth_email="")
        with assertSnapshotQueries(snapshot):
            assert check_whether_signup_is_possible_for_all_siaes() == 0

    def test_activate_your_account_email_for_a_siae_without_members_but_with_auth_email(
        self, django_capture_on_commit_callbacks, mailoutbox
    ):
        with freeze_time("2022-10-10"), django_capture_on_commit_callbacks(execute=True) as commit_callbacks:
            create_new_siaes(
                get_siret_to_siae_row(get_vue_structure_df()),
                get_conventions_by_siae_key(get_vue_af_df()),
            )
        # 6 activation emails, and the universal search index kept in step with the 6 imported companies
        assert len(commit_callbacks) == 12
        assert len(mailoutbox) == 6
        assert reverse("signup:company_select") in mailoutbox[0].body
        assert collections.Counter(mail.subject for mail in mailoutbox) == collections.Counter(
            f"[TEST] Activez le compte de votre {kind} {name} sur La plateforme de l’inclusion"
            for (kind, name) in Company.objects.values_list("kind", "name")
        )

    def test_create_siae_raise_if_siret_mismatch(self, django_capture_on_commit_callbacks):
        siret_to_siae = get_siret_to_siae_row(get_vue_structure_df())

        with freeze_time("2022-10-10"), django_capture_on_commit_callbacks(execute=True):
            call_command("import_siae", wet_run=True)
        assert Company.objects.count() == len(siret_to_siae)

        # Now let's change a company SIRET on the ASP side.
        company = Company.objects.first()
        new_siret = f"{company.siren}11111"
        siret_to_siae[new_siret] = siret_to_siae[company.siret]
        siret_to_siae[new_siret]["siret"] = new_siret
        siret_to_siae[new_siret]["siret_signature"] = new_siret
        del siret_to_siae[company.siret]

        # It should raise an error message and break.
        with freeze_time("2022-10-10"), django_capture_on_commit_callbacks(execute=True):
            error_message = (
                f"SIRET mismatch on siae {company.id}: existing_siae.siret='{company.siret}', row.siret='{new_siret}'"
            )
            with pytest.raises(AssertionError, match=error_message):
                create_new_siaes(siret_to_siae, conventions_by_siae_key=get_conventions_by_siae_key(get_vue_af_df()))
        assert not Company.objects.filter(siret=new_siret).exists()

    def test_build_siae_with_empty_post_code(self):
        row = next(iter(get_siret_to_siae_row(get_vue_structure_df()).values()))
        # Empty fields read through read_csv() converters are NaN since pandas 3.1, hence None
        row["post_code"] = None

        siae = build_siae(row, CompanyKind.ACI, is_active=False)
        assert siae.post_code == ""
        assert siae.department == ""
        siae.save()

    def test_update_siret_and_auth_email_of_existing_siaes_when_siret_changes(self, monkeypatch):
        clever_user_id = f"user_{uuid.uuid4()}"
        company = CompanyFactory(
            source=CompanySource.ASP,
            siret="21540323900000",
            kind=CompanyKind.ACI,
            convention=SiaeConventionFactory(kind=CompanyKind.ACI, asp_id=112, siret_signature="21540323900000"),
        )

        monkeypatch.setenv("CC_USER_ID", clever_user_id)
        with freeze_time("2022-10-10"):
            call_command("import_siae", wet_run=True)
        company.refresh_from_db()
        assert company.siret == "21540323900019"
        assert normalize_fields_history(company.fields_history) == [
            {
                "_context": {"user": clever_user_id, "run_uid": "[RUN UID]"},
                "_timestamp": "[TIMESTAMP]",
                "before": {"siret": "21540323900000"},
                "after": {"siret": "21540323900019"},
            }
        ]


@override_settings(PILOTAGE_DATA_HASH_SALT="foobar2000")
def test_hashed_approval_number():
    df = pd.DataFrame(data={"salarie_agrement": ["999992012369", None, ""]})
    anonymize_fluxiae_df(df)
    assert df.hash_numéro_pass_iae[0] == "314b2d285803a46c89e09ba9ad4e23a52f2e823ad28343cdff15be0cb03fee4a"
    assert df.hash_numéro_pass_iae[1] == "8e728c4578281ea0b6a7817e50a0f6d50c995c27f02dd359d67427ac3d86e019"
    assert df.hash_numéro_pass_iae[2] == "6cc868860cee823f0ffe0b3498bb4ebda51baa1b7858e2022f6590b0bd86c31c"
    assert "salarie_agrement" not in df


class TestCouldSiaeBeDeleted:
    def test_with_eligibility_diagnosis(self):
        # Check that eligibility diagnoses made by SIAE are blocking its deletion

        # No eligibility diagnosis linked
        company = CompanyWith2MembershipsFactory(subject_to_iae_rules=True)
        assert could_siae_be_deleted(company) is True

        # An eligibility diagnosis without related approval
        IAEEligibilityDiagnosisFactory(from_employer=True, author_siae=company, author=company.members.first())
        assert could_siae_be_deleted(company) is True

        # Approval with eligibility diagnosis authored by SIAE
        ApprovalFactory(with_diagnosis_from_employer=True, eligibility_diagnosis__author_siae=company)
        assert could_siae_be_deleted(company) is False

    def test_with_job_app(self):
        company = JobApplicationFactory(sent_by_prescriber_alone=True).to_company
        assert could_siae_be_deleted(company) is False

    def test_transferred_job_apps(self):
        company = CompanyFactory()
        JobApplicationFactory(sent_by_prescriber_alone=True, transferred_from=company)
        assert could_siae_be_deleted(company) is False

    def test_sent_job_apps(self):
        job_app = JobApplicationFactory(sent_by_another_employer=True)
        assert could_siae_be_deleted(job_app.sender_company) is False

    def test_prolongation_request(self):
        prolongation_request = ProlongationRequestFactory()
        assert could_siae_be_deleted(prolongation_request.declared_by_siae) is False


def test_cleanup_siaes_after_grace_period(capsys):
    old_enough = timezone.now() - timezone.timedelta(days=SiaeConvention.DEACTIVATION_GRACE_PERIOD_IN_DAYS + 1)

    company_with_active_convention = CompanyFactory(subject_to_iae_rules=True)
    CompanyFactory(
        subject_to_iae_rules=True, convention__is_active=False, convention__deactivated_at=old_enough
    )  # Deletable company
    undeletable_company = JobApplicationFactory(
        sent_by_prescriber_alone=True,
        to_company__kind=CompanyKind.EI,
        to_company__convention__is_active=False,
        to_company__convention__deactivated_at=old_enough,
        to_company__is_searchable=True,
    ).to_company
    not_searchable_undeletable_company = JobApplicationFactory(
        sent_by_prescriber_alone=True,
        to_company__subject_to_iae_rules=True,
        to_company__convention__is_active=False,
        to_company__convention__deactivated_at=old_enough,
        to_company__is_searchable=False,
    ).to_company

    cleanup_siaes_after_grace_period()
    assertQuerySetEqual(
        Company.objects.all(),
        [company_with_active_convention, undeletable_company, not_searchable_undeletable_company],
        ordered=False,
    )
    undeletable_company.refresh_from_db()
    assert undeletable_company.is_searchable is False
    stdout, stderr = capsys.readouterr()
    assert stderr == ""
    assert stdout.splitlines() == [
        "1 siaes past their grace period have been deleted",
        "1 siaes past their grace period cannot be deleted but have been removed from the search results",
    ]


class TestUpdateExistingConventionsReactivation:
    @staticmethod
    def run_update(*companies):
        """Run `update_existing_conventions()` with ASP data saying the given companies have an active convention."""
        update_existing_conventions(
            {
                company.siret: types.SimpleNamespace(
                    asp_id=company.convention.asp_id, siret_signature=company.convention.siret_signature
                )
                for company in companies
            },
            {
                (company.convention.asp_id, company.kind): Convention(
                    has_active_state=True, end_at=timezone.localdate() + datetime.timedelta(days=30)
                )
                for company in companies
            },
        )

    @staticmethod
    def hidden_company(**kwargs):
        kwargs.setdefault("convention__after_grace_period", True)
        return CompanyFactory(
            source=CompanySource.ASP,
            kind=CompanyKind.ACI,
            convention__kind=CompanyKind.ACI,
            siret="12345678900001",
            convention__siret_signature="12345678900001",
            is_searchable=False,
            **kwargs,
        )

    def test_hidden_after_grace_period(self, capsys):
        company = self.hidden_company()
        antenna = CompanyFactory(
            source=CompanySource.USER_CREATED,
            kind=company.kind,
            siret="12345678900002",
            convention=company.convention,
            is_searchable=False,
        )
        before = company.updated_at

        self.run_update(company)

        company.convention.refresh_from_db()
        assert company.convention.is_active is True
        for hidden in [company, antenna]:
            hidden.refresh_from_db()
            assert hidden.is_searchable is True
        assert company.updated_at > before
        assert capsys.readouterr().out.splitlines() == [
            "1 conventions have been reactivated",
            "2 siaes have been made searchable again",
            "0 conventions have been deactivated",
        ]

    def test_company_source_of_data_transfer_stays_hidden(self, capsys):
        company = self.hidden_company(block_job_applications=True)

        self.run_update(company)

        company.convention.refresh_from_db()
        assert company.convention.is_active is True
        company.refresh_from_db()
        assert company.is_searchable is False
        assert "0 siaes have been made searchable again" in capsys.readouterr().out.splitlines()

    def test_reactivated_during_grace_period_stays_hidden(self):
        company = self.hidden_company(convention__after_grace_period=False, convention__pending_grace_period=True)

        self.run_update(company)

        company.convention.refresh_from_db()
        assert company.convention.is_active is True
        company.refresh_from_db()
        assert company.is_searchable is False

    def test_convention_already_active_keeps_company_hidden(self):
        company = self.hidden_company(convention__after_grace_period=False)

        self.run_update(company)

        company.refresh_from_db()
        assert company.is_searchable is False

    @freeze_time("2026-02-01")
    def test_deactivation_threshold_reached(self, capsys, monkeypatch):
        monkeypatch.setattr(convention_module, "CONVENTION_DEACTIVATION_THRESHOLD", 1)
        company = self.hidden_company()
        other_company = CompanyFactory(
            source=CompanySource.ASP,
            kind=CompanyKind.ACI,
            convention__kind=CompanyKind.ACI,
            siret="98765432100002",
            convention__siret_signature="98765432100002",
        )

        self.run_update(company)

        company.refresh_from_db()
        assert company.is_searchable is True
        other_company.convention.refresh_from_db()
        assert other_company.convention.is_active is True
        assert capsys.readouterr().out.splitlines() == [
            "1 conventions have been reactivated",
            "1 siaes have been made searchable again",
            "ERROR: too many conventions would be deactivated (1 is above threshold 1) thus none will actually be!",
        ]
