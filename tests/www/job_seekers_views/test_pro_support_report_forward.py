import pytest
from django.contrib import messages
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from pytest_django.asserts import assertContains, assertMessages, assertNotContains, assertQuerySetEqual

from itou.companies.enums import ProSupportReportRecipientSource
from itou.prescribers.enums import PrescriberOrganizationKind
from tests.companies.factories import CompanyMembershipFactory, ProSupportReportFactory
from tests.prescribers.factories import PrescriberMembershipFactory, PrescriberOrganizationFactory
from tests.users.factories import JobSeekerAssignmentFactory, PrescriberFactory
from tests.www.job_seekers_views.test_pro_support_report import advisor_organization, report_url


def forward_url(report):
    return reverse("job_seekers_views:forward_pro_support_report", kwargs={"public_id": report.public_id})


class TestForwardProSupportReport:
    @pytest.fixture
    def agency(self):
        return PrescriberOrganizationFactory(france_travail=True, email="agence@francetravail.fr")

    @freeze_time("2026-01-15 10:00")
    def test_forward(self, client, mailoutbox):
        # France Travail agencies also offer their mailbox.
        organization = PrescriberOrganizationFactory(
            authorized=True, kind=PrescriberOrganizationKind.ML, email="contact@mission-locale.fr"
        )
        prescriber = PrescriberMembershipFactory(organization=organization).user
        coworker = PrescriberMembershipFactory(organization=organization).user
        report = ProSupportReportFactory(
            notified_prescriber=prescriber,
            notified_prescriber_organization=organization,
            notified_prescriber_source=ProSupportReportRecipientSource.SUGGESTED,
        )
        client.force_login(prescriber)

        response = client.get(report_url(report))
        assertContains(response, "Destinataire du bilan")
        assertContains(response, "c’est vous")
        assertContains(response, "Transmettre ce bilan à un collègue")
        assertNotContains(response, "La boîte e-mail de l’agence")
        assertQuerySetEqual(response.context["forward_form"].fields["coworker"].queryset, [coworker])

        response = client.post(forward_url(report), {"coworker": coworker.pk}, headers={"HX-Request": "true"})
        assert response.headers["HX-Refresh"] == "true"
        report.refresh_from_db()
        assert report.notified_prescriber == coworker
        assert report.notified_prescriber_organization == organization
        assert report.notified_prescriber_source == ProSupportReportRecipientSource.SUGGESTED
        assert report.forwarded_at == timezone.now()
        [email] = mailoutbox
        assert email.to == [coworker.email]
        assert email.reply_to == [prescriber.email]
        assert email.subject == f"[TEST] {prescriber.get_full_name()} vous transmet un bilan de fin d’accompagnement"
        assert report_url(report) in email.body

        response = client.get(report_url(report))
        assertMessages(
            response,
            [
                messages.Message(
                    messages.SUCCESS,
                    f"Bilan transmis à {coworker.get_full_name()}||"
                    f"{coworker.get_full_name()} a reçu un e-mail avec un lien vers ce bilan.",
                    extra_tags="toast",
                )
            ],
        )
        assertNotContains(response, "c’est vous")
        assertContains(response, f"Transmis à {coworker.get_full_name()} le 15/01/2026")

    def test_forward_from_another_organization(self, client, mailoutbox):
        notified_organization = PrescriberOrganizationFactory(with_membership=True, authorized=True)
        report = ProSupportReportFactory(
            notified_prescriber=notified_organization.members.get(),
            notified_prescriber_organization=notified_organization,
        )
        organization = advisor_organization(report, kind=PrescriberOrganizationKind.ML)
        coworker = PrescriberMembershipFactory(organization=organization).user
        client.force_login(organization.members.exclude(pk=coworker.pk).get())

        client.post(forward_url(report), {"coworker": coworker.pk}, headers={"HX-Request": "true"})
        report.refresh_from_db()
        assert report.notified_prescriber == coworker
        assert report.notified_prescriber_organization == organization

    def test_without_recipient(self, client):
        report = ProSupportReportFactory()
        organization = advisor_organization(report)
        PrescriberMembershipFactory(organization=organization)
        client.force_login(organization.members.order_by("pk").first())

        response = client.get(report_url(report))
        assertContains(response, "Destinataire du bilan")
        assertContains(response, "Transmettre ce bilan à un collègue")

    def test_alone_in_the_organization(self, client):
        report = ProSupportReportFactory()
        client.force_login(advisor_organization(report).members.get())

        response = client.get(report_url(report))
        assertNotContains(response, "Destinataire du bilan")
        assertNotContains(response, "Transmettre ce bilan à un collègue")

    @pytest.mark.parametrize(
        "coworker_factory,error",
        [
            (lambda organization: None, "Choisissez la personne qui accompagne"),
            (
                lambda organization: PrescriberMembershipFactory(organization__authorized=True).user,
                "Sélectionnez un choix valide",
            ),
            (
                lambda organization: PrescriberMembershipFactory(organization=organization, is_active=False).user,
                "Sélectionnez un choix valide",
            ),
        ],
        ids=["no_coworker", "member_of_another_organization", "former_member"],
    )
    def test_invalid_coworker(self, client, mailoutbox, coworker_factory, error):
        report = ProSupportReportFactory()
        organization = advisor_organization(report, kind=PrescriberOrganizationKind.ML)
        PrescriberMembershipFactory(organization=organization)
        prescriber = organization.members.order_by("pk").first()
        coworker = coworker_factory(organization)
        client.force_login(prescriber)

        response = client.post(
            forward_url(report), {"coworker": coworker.pk if coworker else ""}, headers={"HX-Request": "true"}
        )
        assertContains(response, error)
        assert mailoutbox == []
        report.refresh_from_db()
        assert report.forwarded_at is None

    @pytest.mark.parametrize(
        "user_factory,status_code",
        [
            (lambda report: CompanyMembershipFactory(company=report.company, is_admin=False).user, 403),
            (lambda report: advisor_organization(report, authorized=False).members.get(), 403),
            (lambda report: PrescriberOrganizationFactory(with_membership=True, authorized=True).members.get(), 404),
        ],
        ids=["employer_of_the_report", "prescriber_advisor_not_authorized", "authorized_prescriber_not_advisor"],
    )
    def test_access(self, client, mailoutbox, user_factory, status_code):
        report = ProSupportReportFactory()
        user = user_factory(report)
        client.force_login(user)

        response = client.post(forward_url(report), {"coworker": user.pk})
        assert response.status_code == status_code
        assert mailoutbox == []
        report.refresh_from_db()
        assert report.forwarded_at is None

    def test_not_displayed_to_the_employer(self, client):
        report = ProSupportReportFactory(notified_prescriber=PrescriberFactory())
        client.force_login(CompanyMembershipFactory(company=report.company, is_admin=False).user)

        response = client.get(report_url(report))
        assertNotContains(response, "Destinataire du bilan")
        assertNotContains(response, report.notified_prescriber.get_full_name())

    def test_coworkers_who_follow_the_job_seeker_come_first(self, client):
        report = ProSupportReportFactory()
        organization = advisor_organization(report)
        prescriber = organization.members.get()
        advisor = PrescriberMembershipFactory(organization=organization, user__last_name="Zola").user
        JobSeekerAssignmentFactory(
            job_seeker=report.job_seeker, professional=advisor, prescriber_organization=organization
        )
        former_advisor = PrescriberMembershipFactory(organization=organization, user__last_name="Bovary").user
        JobSeekerAssignmentFactory(
            job_seeker=report.job_seeker, professional=former_advisor, prescriber_organization=organization, ended=True
        )
        client.force_login(prescriber)

        response = client.get(report_url(report))
        assert response.context["forward_form"].fields["coworker"].choices == [
            ("", ""),
            (f"Accompagne déjà {report.job_seeker.get_full_name()}", [(advisor.pk, advisor.get_full_name())]),
            (f"Autres membres de {organization.display_name}", [(former_advisor.pk, former_advisor.get_full_name())]),
        ]

    @freeze_time("2026-01-15 10:00")
    def test_forward_to_the_agency_mailbox(self, client, mailoutbox, agency):
        prescriber = PrescriberMembershipFactory(organization=agency).user
        PrescriberMembershipFactory(organization=agency)
        report = ProSupportReportFactory(notified_prescriber=prescriber, notified_prescriber_organization=agency)
        client.force_login(prescriber)

        response = client.get(report_url(report))
        assertContains(response, f"La boîte e-mail de l’agence {agency.display_name}, agence@francetravail.fr")

        response = client.post(forward_url(report), {"to_organization": "on"}, headers={"HX-Request": "true"})
        assert response.headers["HX-Refresh"] == "true"
        report.refresh_from_db()
        assert report.notified_prescriber is None
        assert report.notified_prescriber_organization == agency
        assert report.forwarded_to_organization_email is True
        [email] = mailoutbox
        assert email.to == ["agence@francetravail.fr"]
        assert email.reply_to == [prescriber.email]
        assert email.subject == (
            f"[TEST] {prescriber.get_full_name()} vous transmet un bilan de fin d’accompagnement à attribuer"
        )
        assert report_url(report) in email.body

        response = client.get(report_url(report))
        assertMessages(
            response,
            [
                messages.Message(
                    messages.SUCCESS,
                    f"Bilan transmis à l’agence {agency.display_name}||La boîte e-mail de l’agence, "
                    "agence@francetravail.fr, a reçu un e-mail avec un lien vers ce bilan.",
                    extra_tags="toast",
                )
            ],
        )
        assertContains(response, "Boîte e-mail de l’agence")
        assertContains(response, f"Transmis à la boîte e-mail de l’agence {agency.display_name} le 15/01/2026")
        # Any member of the agency may forward it to the right person.
        assertContains(response, "Transmettre ce bilan à un collègue")

    @freeze_time("2026-01-15 10:00")
    def test_forward_to_a_coworker_with_the_agency_in_copy(self, client, mailoutbox, agency):
        prescriber = PrescriberMembershipFactory(organization=agency).user
        coworker = PrescriberMembershipFactory(organization=agency).user
        report = ProSupportReportFactory(notified_prescriber=prescriber, notified_prescriber_organization=agency)
        client.force_login(prescriber)

        client.post(
            forward_url(report),
            {"to_organization": "on", "to_coworker": "on", "coworker": coworker.pk},
            headers={"HX-Request": "true"},
        )
        report.refresh_from_db()
        assert report.notified_prescriber == coworker
        assert report.forwarded_to_organization_email is True
        [email] = mailoutbox
        assert email.to == [coworker.email]
        assert email.cc == ["agence@francetravail.fr"]

        response = client.get(report_url(report))
        assertMessages(
            response,
            [
                messages.Message(
                    messages.SUCCESS,
                    f"Bilan transmis à {coworker.get_full_name()}||{coworker.get_full_name()} a reçu un e-mail "
                    f"avec un lien vers ce bilan, avec la boîte e-mail de l’agence {agency.display_name} en copie.",
                    extra_tags="toast",
                )
            ],
        )
        assertContains(
            response,
            f"Transmis à {coworker.get_full_name()} le 15/01/2026, avec l’agence {agency.display_name} en copie",
        )

    def test_forward_to_a_coworker_after_the_agency_mailbox(self, client, mailoutbox, agency):
        prescriber = PrescriberMembershipFactory(organization=agency).user
        coworker = PrescriberMembershipFactory(organization=agency).user
        report = ProSupportReportFactory(
            notified_prescriber_organization=agency, forwarded_at=timezone.now(), forwarded_to_organization_email=True
        )
        client.force_login(prescriber)

        client.post(
            forward_url(report), {"to_coworker": "on", "coworker": coworker.pk}, headers={"HX-Request": "true"}
        )
        report.refresh_from_db()
        assert report.notified_prescriber == coworker
        assert report.forwarded_to_organization_email is False
        [email] = mailoutbox
        assert email.cc == []

    @pytest.mark.parametrize(
        "data,error",
        [
            ({}, "Choisissez à qui transmettre le bilan."),
            ({"to_coworker": "on"}, "Choisissez la personne qui accompagne"),
        ],
        ids=["nothing_checked", "no_coworker"],
    )
    def test_agency_errors(self, client, mailoutbox, agency, data, error):
        prescriber = PrescriberMembershipFactory(organization=agency).user
        PrescriberMembershipFactory(organization=agency)
        report = ProSupportReportFactory(notified_prescriber=prescriber, notified_prescriber_organization=agency)
        client.force_login(prescriber)

        response = client.post(forward_url(report), data, headers={"HX-Request": "true"})
        assertContains(response, error)
        assert mailoutbox == []
        report.refresh_from_db()
        assert report.forwarded_at is None

    def test_unchecked_coworker_is_ignored(self, client, mailoutbox, agency):
        prescriber = PrescriberMembershipFactory(organization=agency).user
        coworker = PrescriberMembershipFactory(organization=agency).user
        report = ProSupportReportFactory(notified_prescriber=prescriber, notified_prescriber_organization=agency)
        client.force_login(prescriber)

        client.post(
            forward_url(report), {"to_organization": "on", "coworker": coworker.pk}, headers={"HX-Request": "true"}
        )
        report.refresh_from_db()
        assert report.notified_prescriber is None
        [email] = mailoutbox
        assert email.to == ["agence@francetravail.fr"]

    def test_unknown_agency_mailbox(self, client):
        agency = PrescriberOrganizationFactory(france_travail=True, email="")
        prescriber = PrescriberMembershipFactory(organization=agency).user
        PrescriberMembershipFactory(organization=agency)
        report = ProSupportReportFactory(notified_prescriber=prescriber, notified_prescriber_organization=agency)
        client.force_login(prescriber)

        response = client.get(report_url(report))
        assertContains(response, "Transmettre ce bilan à un collègue")
        assertNotContains(response, "La boîte e-mail de l’agence")
