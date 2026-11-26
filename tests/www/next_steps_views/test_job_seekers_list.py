"""The list of the job seekers followed by a prescriber, within the "Prochaines étapes" experiment."""

import datetime

import pytest
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from pytest_django.asserts import assertContains, assertNotContains

from itou.approvals.enums import ProlongationRequestStatus
from itou.companies.enums import CompanyKind
from itou.job_applications.enums import JobApplicationState
from itou.prescribers.enums import PrescriberOrganizationKind
from itou.users.enums import ActionKind
from itou.www.job_seekers_views.enums import ActionForJobSeeker
from tests.approvals.factories import ApprovalFactory, ProlongationRequestFactory, SuspensionFactory
from tests.companies.factories import ContractFactory
from tests.eligibility.factories import IAEEligibilityDiagnosisFactory
from tests.job_applications.factories import JobApplicationFactory
from tests.prescribers.factories import PrescriberMembershipFactory
from tests.users.factories import JobSeekerAssignmentFactory, JobSeekerFactory


LIST_URL = reverse("job_seekers_views:list")
ORGANIZATION_LIST_URL = reverse("job_seekers_views:list_organization")
TABS = "s-tabs-01__nav"
SWITCH = 'id="job-seekers-structure-switch"'
# The « Situation » badge, not the filter's label.
BADGE = '">Prolongation demandée le '
NBSP = " "


@pytest.fixture(autouse=True)
def experiment_off(settings):
    settings.NEXT_STEPS_FOR_EVERYONE = False
    settings.NEXT_STEPS_USER_PKS = []
    settings.NEXT_STEPS_COMPANY_PKS = []
    settings.NEXT_STEPS_PRESCRIBER_ORGANIZATION_PKS = []


@pytest.fixture
def membership():
    return PrescriberMembershipFactory(organization__authorized=True)


@pytest.fixture
def coworker(membership):
    return PrescriberMembershipFactory(organization=membership.organization).user


def experiment_on(settings, membership):
    settings.NEXT_STEPS_PRESCRIBER_ORGANIZATION_PKS = [membership.organization.pk]


def listed(response):
    return set(response.context["page_obj"].object_list)


def test_tabs_give_way_to_a_switch(client, settings, membership, coworker):
    client.force_login(membership.user)

    # Without the experiment: the tabs, no switch.
    response = client.get(LIST_URL)
    assertContains(response, TABS)
    assertNotContains(response, SWITCH)

    experiment_on(settings, membership)
    response = client.get(LIST_URL)
    assertNotContains(response, TABS)
    assertContains(response, SWITCH)
    # Off on the user's list, it leads to the structure's; on there, back.
    assertContains(response, f'action="{ORGANIZATION_LIST_URL}"')
    assertNotContains(response, "checked />")
    response = client.get(ORGANIZATION_LIST_URL)
    assertNotContains(response, TABS)
    assertContains(response, f'action="{LIST_URL}"')
    assertContains(response, "checked />")


def test_no_switch_alone_in_the_structure(client, settings, membership):
    experiment_on(settings, membership)
    client.force_login(membership.user)
    response = client.get(LIST_URL)
    assertNotContains(response, TABS)
    assertNotContains(response, SWITCH)


def test_job_seekers_with_a_pending_prolongation_request(client, settings, membership, coworker):
    organization = membership.organization
    followed = JobSeekerFactory()
    JobSeekerAssignmentFactory(job_seeker=followed, professional=membership.user, prescriber_organization=organization)
    # Pending, to the user: listed, though not followed.
    mine = ProlongationRequestFactory(prescriber_organization=organization, assigned_to=membership.user)
    # Pending, to a coworker: on the structure's list only.
    coworkers = ProlongationRequestFactory(prescriber_organization=organization, assigned_to=coworker)
    # Already decided, or to another organization: never.
    ProlongationRequestFactory(
        prescriber_organization=organization,
        assigned_to=membership.user,
        status=ProlongationRequestStatus.GRANTED,
        processed=True,
    )
    ProlongationRequestFactory()
    client.force_login(membership.user)

    # Without the experiment, the followed job seeker only.
    response = client.get(LIST_URL)
    assert listed(response) == {followed}
    assertNotContains(response, BADGE)

    experiment_on(settings, membership)
    response = client.get(LIST_URL)
    assert listed(response) == {followed, mine.approval.user}
    assertContains(response, BADGE, count=1)
    assertContains(response, reverse("approvals:prolongation_request_show", args=(mine.pk,)))
    # Never followed, so not archived.
    [row] = [job_seeker for job_seeker in listed(response) if job_seeker == mine.approval.user]
    assert row.archived is False

    response = client.get(ORGANIZATION_LIST_URL)
    assert listed(response) == {followed, mine.approval.user, coworkers.approval.user}
    assertContains(response, BADGE, count=2)

    # The archived job seekers are those once followed, no longer.
    response = client.get(LIST_URL, {"assignments": "archived"})
    assert listed(response) == set()

    # Through htmx, as when filtering.
    response = client.get(LIST_URL, headers={"HX-Request": "true"})
    assertContains(response, BADGE, count=1)


def test_not_for_unauthorized_prescribers(client, settings):
    membership = PrescriberMembershipFactory(organization__authorized=False)
    experiment_on(settings, membership)
    client.force_login(membership.user)
    response = client.get(LIST_URL)
    assert response.status_code == 200
    assertNotContains(response, BADGE)


def test_titled_as_its_menu_entry_without_banner(client, settings, membership):
    client.force_login(membership.user)

    # Without the experiment: « Accompagnements », a section title, the end of contracts banner.
    response = client.get(LIST_URL)
    assertContains(response, "<h1>Accompagnements</h1>", html=True)
    assertContains(response, '<h2 class="mb-3 mb-md-4">Usagers accompagnés</h2>', html=True)
    assert response.context["show_end_of_contracts_banner"] is True

    experiment_on(settings, membership)
    response = client.get(LIST_URL)
    assertContains(response, "<title>Usagers accompagnés - La plateforme de l’inclusion</title>", html=True)
    assertContains(response, "<h1>Usagers accompagnés</h1>", html=True)
    assertNotContains(response, "<h2")
    assert response.context["show_end_of_contracts_banner"] is False


def test_the_most_relevant_action_first(client, settings, membership):
    """As gip-inclusion/les-emplois#9357: one action per job seeker, the most urgent first whatever the order."""
    organization = membership.organization

    def followed(job_seeker):
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker, professional=membership.user, prescriber_organization=organization
        )
        return job_seeker

    to_apply = followed(ApprovalFactory().user)
    to_evaluate = followed(JobSeekerFactory())
    end_date = timezone.localdate() + datetime.timedelta(days=10)
    contract = ContractFactory(start_date=end_date - datetime.timedelta(days=200), end_date=end_date)
    ApprovalFactory(user=contract.job_seeker, start_at=contract.start_date)
    to_ask_for_a_report = followed(contract.job_seeker)
    to_prolong = followed(ProlongationRequestFactory(prescriber_organization=organization).approval.user)
    client.force_login(membership.user)

    # Without the experiment: no main action, the job seekers in the order chosen.
    response = client.get(LIST_URL, {"order": "full_name"})
    assertNotContains(response, "Traiter la demande")
    assertNotContains(response, "<span>Postuler</span>", html=True)

    experiment_on(settings, membership)
    for order in ["full_name", "-full_name"]:
        response = client.get(LIST_URL, {"order": order})
        assert list(response.context["page_obj"].object_list) == [
            to_prolong,
            to_ask_for_a_report,
            to_evaluate,
            to_apply,
        ]
    assertContains(response, BADGE, count=1)
    assertContains(response, "<span>Traiter la demande</span>", html=True, count=1)
    assertContains(response, "<span>Demander un bilan</span>", html=True, count=1)
    assertContains(response, "<span>Valider l’éligibilité IAE</span>", html=True, count=1)
    assertContains(response, "<span>Postuler</span>", html=True, count=1)
    # « Postuler » stays in the menu of the others.
    assert response.content.decode().count(">Postuler</a>") == 3


def test_without_the_counts_nor_the_last_advisor(client, settings, membership):
    JobSeekerAssignmentFactory(professional=membership.user, prescriber_organization=membership.organization)
    client.force_login(membership.user)
    columns = ["Nbr de candidatures", "Nbr d’accompagnateurs", "Dernier accompagnateur connu"]

    response = client.get(LIST_URL)
    for column in columns:
        assertContains(response, column)

    experiment_on(settings, membership)
    response = client.get(LIST_URL)
    for column in columns:
        assertNotContains(response, column)


def test_the_last_action_of_the_last_known_advisor(client, settings, membership, coworker):
    organization = membership.organization

    def assign(job_seeker, professional, kind, day, organization=organization):
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker,
            professional=professional,
            prescriber_organization=organization,
            last_action_kind=kind,
            last_action_at=timezone.make_aware(datetime.datetime(2026, 11, day)),
        )

    # The user acted first, a coworker last.
    by_coworker = JobSeekerFactory()
    assign(by_coworker, membership.user, ActionKind.CREATE, 1)
    assign(by_coworker, coworker, ActionKind.APPLY, 3)
    # The user acted last.
    by_the_user = JobSeekerFactory()
    assign(by_the_user, membership.user, ActionKind.ORIENT, 5)
    # The user acted first, then an advisor of another organization: the list sorts by the latter's date.
    elsewhere = JobSeekerFactory()
    assign(elsewhere, membership.user, ActionKind.CREATE, 2)
    other = PrescriberMembershipFactory()
    assign(elsewhere, other.user, ActionKind.IAE_ELIGIBILITY, 9, organization=other.organization)
    client.force_login(membership.user)

    response = client.get(LIST_URL)
    assertNotContains(response, "Envoi de candidature")

    experiment_on(settings, membership)
    response = client.get(LIST_URL, {"order": "-last_action_at"})
    assert list(response.context["page_obj"].object_list) == [elsewhere, by_the_user, by_coworker]
    assertContains(response, '<span class="d-block">Envoi de candidature</span>', html=True)
    assertContains(
        response,
        f'<span class="d-block fs-sm text-muted">Par {coworker.get_full_name()}, le 03/11/2026</span>',
        html=True,
    )
    assertContains(response, '<span class="d-block">Orientation vers un service</span>', html=True)
    assertContains(response, '<span class="d-block fs-sm text-muted">Par vous, le 05/11/2026</span>', html=True)
    assertContains(
        response,
        f'<span class="d-block fs-sm text-muted">Par {other.user.get_full_name()}, le 09/11/2026</span>',
        html=True,
    )


def test_the_main_actions_in_primary(client, settings, membership):
    JobSeekerAssignmentFactory(professional=membership.user, prescriber_organization=membership.organization)
    experiment_on(settings, membership)
    client.force_login(membership.user)
    response = client.get(LIST_URL)
    # A job seeker without eligibility nor PASS IAE: validate their eligibility.
    assertContains(response, "<span>Valider l’éligibilité IAE</span>", html=True)
    assertContains(response, "btn btn-sm btn-primary btn-ico text-nowrap")
    assertNotContains(response, "btn-warning")


def situations(response):
    return {
        job_seeker: (job_seeker.situation.label, job_seeker.situation.detail, job_seeker.situation.tone)
        for job_seeker in response.context["page_obj"].object_list
    }


@freeze_time("2026-11-24")
def test_the_situation_says_why_and_by_when(client, settings, membership):
    organization = membership.organization

    def followed(job_seeker):
        JobSeekerAssignmentFactory(
            job_seeker=job_seeker, professional=membership.user, prescriber_organization=organization
        )
        return job_seeker

    today = timezone.localdate()
    # A PASS IAE extension asked 12 days ago: late, as the platform's reminder after 10 days.
    to_prolong = followed(
        ProlongationRequestFactory(
            prescriber_organization=organization,
            created_at=timezone.now() - datetime.timedelta(days=12),
            approval__end_at=today + datetime.timedelta(days=60),
        ).approval.user
    )
    # A contract ending in 10 days: the report is due 30 days after, nothing urgent yet.
    end_date = today + datetime.timedelta(days=10)
    contract = ContractFactory(start_date=end_date - datetime.timedelta(days=200), end_date=end_date)
    ApprovalFactory(user=contract.job_seeker, start_at=contract.start_date)
    to_ask = followed(contract.job_seeker)
    # An eligibility awaited by an SIAE for a job application sent 3 days ago: due this week.
    to_evaluate = followed(JobSeekerFactory())
    job_application = JobApplicationFactory(
        job_seeker=to_evaluate,
        to_company__kind=CompanyKind.EI,
        sent_by_job_seeker=True,
        state=JobApplicationState.NEW,
        created_at=timezone.now() - datetime.timedelta(days=3),
    )
    # Nothing expected: where the person stands, in the platform's usual colours.
    with_approval = followed(ApprovalFactory(end_at=today + datetime.timedelta(days=100)).user)
    client.force_login(membership.user)

    experiment_on(settings, membership)
    response = client.get(LIST_URL)
    assert situations(response) == {
        to_prolong: ("Prolongation demandée le 12/11/2026", "Décision à rendre, en retard de 2 jours", "danger"),
        to_ask: (
            f"Fin de contrat le {end_date:%d/%m/%Y}",
            f"Bilan à demander à la SIAE d’ici le {end_date + datetime.timedelta(days=30):%d/%m/%Y}",
            # Not due before long, but expected: the button asks for it.
            "warning",
        ),
        to_evaluate: (
            f"Candidature en attente chez {job_application.to_company.display_name}",
            f"Éligibilité à valider d’ici le {today + datetime.timedelta(days=4):%d/%m/%Y}",
            "warning",
        ),
        with_approval: ("PASS IAE valide", f"Jusqu’au {today + datetime.timedelta(days=100):%d/%m/%Y}", "success"),
    }
    assertContains(response, '<th scope="col">Situation</th>', html=True)
    assertContains(response, "bg-danger-lighter text-danger")

    # The « Action attendue » filter, in place of « Situation IAE ».
    response = client.get(LIST_URL, {"expected_action": [ActionForJobSeeker.ASK_FOR_REPORT.value]})
    assert list(response.context["page_obj"].object_list) == [to_ask]
    response = client.get(
        LIST_URL,
        {"expected_action": [ActionForJobSeeker.PROLONG_IAE_PASS.value, ActionForJobSeeker.APPLY.value]},
    )
    assert list(response.context["page_obj"].object_list) == [to_prolong, with_approval]
    assert response.context["filters_counter"] == 1


def test_no_expected_action_filter_without_the_experiment(client, membership):
    JobSeekerAssignmentFactory(professional=membership.user, prescriber_organization=membership.organization)
    client.force_login(membership.user)
    response = client.get(LIST_URL)
    assertContains(response, '<th scope="col">Situation IAE</th>', html=True)
    assertNotContains(response, "Action attendue")


# End of a contract or of a PASS IAE
# ------------------------------------------------------------------------------


def end_of_journey_situation(client, settings, kind, job_seeker):
    membership = PrescriberMembershipFactory(organization__authorized=True, organization__kind=kind)
    JobSeekerAssignmentFactory(
        job_seeker=job_seeker, professional=membership.user, prescriber_organization=membership.organization
    )
    experiment_on(settings, membership)
    client.force_login(membership.user)
    [situation] = situations(client.get(LIST_URL)).values()
    return situation


def contract_for(job_seeker, start_date, end_date, details=None):
    return ContractFactory(
        job_seeker=job_seeker,
        start_date=start_date,
        end_date=end_date,
        **({"details": details} if details is not None else {}),
    )


TODAY = datetime.date(2026, 11, 24)


@freeze_time("2026-11-24")
@pytest.mark.parametrize("with_company_email", [True, False])
def test_a_pass_iae_running_without_contract_is_never_green(client, settings, with_company_email):
    job_seeker = JobSeekerFactory()
    contract = contract_for(job_seeker, TODAY - datetime.timedelta(days=200), TODAY - datetime.timedelta(days=10))
    if not with_company_email:
        contract.company.email = ""
        contract.company.save()
    ApprovalFactory(user=job_seeker, start_at=contract.start_date, end_at=TODAY + datetime.timedelta(days=300))
    # Ended 10 days ago, not suspended: the suspension to ask the SIAE for, without due date (it may be retroactive),
    # whether the report can be asked for or not.
    assert end_of_journey_situation(client, settings, PrescriberOrganizationKind.CAP_EMPLOI, job_seeker) == (
        "Sans contrat depuis le 14/11/2026",
        f"Suspension du PASS{NBSP}IAE à demander à la SIAE",
        "warning",
    )


@freeze_time("2026-11-24")
def test_a_suspended_pass_iae_without_contract(client, settings):
    job_seeker = JobSeekerFactory()
    contract = contract_for(job_seeker, TODAY - datetime.timedelta(days=200), TODAY - datetime.timedelta(days=10))
    approval = ApprovalFactory(
        user=job_seeker, start_at=contract.start_date, end_at=TODAY + datetime.timedelta(days=300)
    )
    SuspensionFactory(approval=approval, start_at=contract.end_date, end_at=TODAY + datetime.timedelta(days=60))
    # The SIAE's report is due 30 days after the end.
    assert end_of_journey_situation(client, settings, PrescriberOrganizationKind.CAP_EMPLOI, job_seeker) == (
        "Sans contrat depuis le 14/11/2026",
        "Bilan à demander à la SIAE d’ici le 14/12/2026",
        "warning",
    )


@freeze_time("2026-11-24")
def test_an_early_exit(client, settings):
    job_seeker = JobSeekerFactory()
    exit_date = TODAY - datetime.timedelta(days=2)
    details = [
        {
            "Contrat Date Embauche": "2026-06-01",
            "Contrat Date Fin Contrat": "2027-05-31",
            "Contrat Date Sortie Definitive": exit_date.isoformat(),
        }
    ]
    contract_for(job_seeker, datetime.date(2026, 6, 1), exit_date, details=details)
    ApprovalFactory(user=job_seeker, start_at=datetime.date(2026, 6, 1), end_at=TODAY + datetime.timedelta(days=300))
    assert end_of_journey_situation(client, settings, PrescriberOrganizationKind.CAP_EMPLOI, job_seeker) == (
        "Sortie anticipée le 22/11/2026",
        f"Motif de sortie à demander à la SIAE · Suspension du PASS{NBSP}IAE à demander à la SIAE",
        "warning",
    )


@freeze_time("2026-11-24")
def test_a_pass_iae_ending_before_the_contract(client, settings):
    job_seeker = JobSeekerFactory()
    contract = contract_for(job_seeker, TODAY - datetime.timedelta(days=100), datetime.date(2027, 6, 30))
    ApprovalFactory(user=job_seeker, start_at=contract.start_date, end_at=datetime.date(2027, 2, 28))
    assert end_of_journey_situation(client, settings, PrescriberOrganizationKind.CAP_EMPLOI, job_seeker) == (
        f"PASS{NBSP}IAE jusqu’au 28/02/2027",
        "Prolongation à demander par la SIAE avant le 28/02/2027"
        f" (contrat chez {contract.company.display_name} jusqu’au 30/06/2027)",
        "warning",
    )


@freeze_time("2026-11-24")
def test_a_contract_without_pass_iae(client, settings):
    job_seeker = JobSeekerFactory()
    contract = contract_for(job_seeker, TODAY - datetime.timedelta(days=100), datetime.date(2027, 6, 30))
    assert end_of_journey_situation(client, settings, PrescriberOrganizationKind.CAP_EMPLOI, job_seeker) == (
        f"En contrat sans PASS{NBSP}IAE",
        f"Éligibilité à valider (contrat chez {contract.company.display_name} jusqu’au 30/06/2027)",
        "danger",
    )


@freeze_time("2026-11-24")
def test_a_contract_without_pass_iae_but_eligible(client, settings):
    job_seeker = JobSeekerFactory()
    IAEEligibilityDiagnosisFactory(job_seeker=job_seeker, from_prescriber=True)
    contract = contract_for(job_seeker, TODAY - datetime.timedelta(days=100), datetime.date(2027, 6, 30))
    assert end_of_journey_situation(client, settings, PrescriberOrganizationKind.CAP_EMPLOI, job_seeker) == (
        f"En contrat sans PASS{NBSP}IAE",
        f"PASS{NBSP}IAE délivré à l’embauche déclarée par la SIAE"
        f" (contrat chez {contract.company.display_name} jusqu’au 30/06/2027)",
        "danger",
    )


@freeze_time("2026-11-24")
@pytest.mark.parametrize(
    "end_at,next_step",
    [
        # Within 6 months of its end: the SIAE may still declare an extension.
        (
            datetime.date(2026, 10, 31),
            "Prolongation possible par la SIAE jusqu’au 30/04/2027,"
            " ou éligibilité à revalider, carence jusqu’au 31/10/2028",
        ),
        # Beyond: the waiting period, which only an authorized prescriber's eligibility lifts.
        (datetime.date(2026, 3, 31), "Éligibilité à revalider, carence jusqu’au 31/03/2028"),
    ],
    ids=["extension_still_possible", "waiting_period"],
)
def test_a_pass_iae_expired_during_the_contract(client, settings, end_at, next_step):
    job_seeker = JobSeekerFactory()
    contract = contract_for(job_seeker, datetime.date(2025, 6, 1), datetime.date(2027, 6, 30))
    # Without a diagnosis still valid, which would lift the waiting period.
    ApprovalFactory(
        user=job_seeker, start_at=end_at - datetime.timedelta(days=700), end_at=end_at, origin_pe_approval=True
    )
    assert end_of_journey_situation(client, settings, PrescriberOrganizationKind.CAP_EMPLOI, job_seeker) == (
        f"PASS{NBSP}IAE expiré le {end_at:%d/%m/%Y}",
        f"{next_step} (contrat chez {contract.company.display_name} jusqu’au 30/06/2027)",
        "danger",
    )


@freeze_time("2026-11-24")
@pytest.mark.parametrize(
    "kind,pole_emploi_id,expected",
    [
        # Registered with France Travail, as its identifier hints: to warn before the end.
        (
            PrescriberOrganizationKind.CAP_EMPLOI,
            "12345678",
            (
                f"PASS{NBSP}IAE jusqu’à la même date, prolongation possible si la SIAE renouvelle"
                " · France Travail à prévenir d’ici le 04/12/2026"
            ),
        ),
        # France Travail itself, or no identifier: the SIAE's report, 30 days after the end.
        (
            PrescriberOrganizationKind.FT,
            "12345678",
            (
                f"PASS{NBSP}IAE jusqu’à la même date, prolongation possible si la SIAE renouvelle"
                " · Bilan à demander à la SIAE d’ici le 03/01/2027"
            ),
        ),
        (
            PrescriberOrganizationKind.CAP_EMPLOI,
            "",
            (
                f"PASS{NBSP}IAE jusqu’à la même date, prolongation possible si la SIAE renouvelle"
                " · Bilan à demander à la SIAE d’ici le 03/01/2027"
            ),
        ),
    ],
    ids=["france_travail_to_warn", "user_from_france_travail", "without_identifier"],
)
def test_a_contract_ending_with_its_pass_iae(client, settings, kind, pole_emploi_id, expected):
    job_seeker = JobSeekerFactory(jobseeker_profile__pole_emploi_id=pole_emploi_id)
    end = TODAY + datetime.timedelta(days=10)
    contract = contract_for(job_seeker, TODAY - datetime.timedelta(days=200), end)
    ApprovalFactory(user=job_seeker, start_at=contract.start_date, end_at=end)
    assert end_of_journey_situation(client, settings, kind, job_seeker) == (
        "Fin de contrat le 04/12/2026",
        expected,
        "warning",
    )


@freeze_time("2026-11-24")
def test_a_new_contract_elsewhere(client, settings):
    job_seeker = JobSeekerFactory()
    contract_for(job_seeker, datetime.date(2026, 1, 1), datetime.date(2026, 10, 31))
    new = contract_for(job_seeker, datetime.date(2026, 11, 2), datetime.date(2027, 5, 31))
    ApprovalFactory(user=job_seeker, start_at=datetime.date(2026, 1, 1), end_at=datetime.date(2027, 12, 31))
    assert end_of_journey_situation(client, settings, PrescriberOrganizationKind.CAP_EMPLOI, job_seeker) == (
        "En contrat",
        f"Chez {new.company.display_name}, jusqu’au 31/05/2027",
        "success",
    )


@freeze_time("2026-11-24")
def test_a_pass_iae_expired_during_the_contract_but_eligible_again(client, settings):
    """An authorized prescriber's valid eligibility lifts the waiting period: only the hiring is missing."""
    job_seeker = JobSeekerFactory()
    IAEEligibilityDiagnosisFactory(job_seeker=job_seeker, from_prescriber=True)
    contract = contract_for(job_seeker, datetime.date(2025, 6, 1), datetime.date(2027, 6, 30))
    ApprovalFactory(user=job_seeker, start_at=datetime.date(2024, 4, 1), end_at=datetime.date(2026, 3, 31))
    assert end_of_journey_situation(client, settings, PrescriberOrganizationKind.CAP_EMPLOI, job_seeker) == (
        f"PASS{NBSP}IAE expiré le 31/03/2026",
        f"Nouveau PASS{NBSP}IAE à l’embauche déclarée par la SIAE"
        f" (contrat chez {contract.company.display_name} jusqu’au 30/06/2027)",
        "danger",
    )
