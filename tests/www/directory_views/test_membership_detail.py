import pytest
from django.urls import reverse
from itoutils.django.testing import assertSnapshotQueries
from pytest_django.asserts import assertContains, assertNotContains

from itou.cities.models import DirectoryActiveCity
from itou.common_apps.organizations.models import OrganizationKind
from itou.directory.models import DirectoryProfile
from itou.www.directory_views.views import ContactInfoMode
from tests.cities.factories import create_city_geispolsheim, create_city_vannes
from tests.companies.factories import CompanyFactory, CompanyMembershipFactory
from tests.prescribers.factories import PrescriberMembershipFactory
from tests.utils.htmx.testing import update_page_with_htmx
from tests.utils.testing import parse_response_to_soup, pretty_indented


ADDRESS_ICON = '<i class="ri-map-pin-2-line fw-normal me-2" aria-hidden="true"></i>'
WEBSITE_ICON = '<i class="ri-global-line fw-normal me-2" aria-hidden="true"></i>'
NOT_PROVIDED = '<i class="text-disabled">Non renseigné</i>'
BUTTON_DISPLAY_EMAIL_LABEL = "Afficher l’adresse e-mail"
BUTTON_DISPLAY_PHONE_LABEL = "Afficher le numéro de téléphone"


@pytest.fixture
def directory_active_city():
    city = create_city_vannes()
    DirectoryActiveCity.objects.create(city=city)
    return city


@pytest.fixture
def directory_user(directory_active_city):
    return CompanyMembershipFactory(
        company__coords=directory_active_city.coords, company__insee_city=directory_active_city
    ).user


def detail_url(membership):
    return reverse(
        "directory:membership_detail",
        kwargs={"organization_kind": membership.get_organization().ORGANIZATION_KIND, "membership_id": membership.id},
    )


def display_contact_info_url(membership, mode=ContactInfoMode.USER_EMAIL):
    return reverse(
        "directory:display_contact_info",
        kwargs={
            "organization_kind": membership.get_organization().ORGANIZATION_KIND,
            "membership_id": membership.id,
            "mode": mode,
        },
    )


@pytest.mark.parametrize(
    "membership_factory",
    [
        pytest.param(
            lambda coords: CompanyMembershipFactory(
                company__for_snapshot=True,
                company__coords=coords,
                company__website="https://example.com",
                user__for_snapshot=True,
            ),
            id="company_membership",
        ),
        pytest.param(
            lambda coords: PrescriberMembershipFactory(
                organization__for_snapshot=True,
                organization__coords=coords,
                organization__website="https://example.com",
                user__for_snapshot=True,
            ),
            id="prescriber_membership",
        ),
    ],
)
def test_membership_detail_hide_and_display_contact_info(
    client, directory_active_city, directory_user, membership_factory, snapshot
):
    membership = membership_factory(directory_active_city.coords)
    organization = membership.get_organization()

    client.force_login(directory_user)
    with assertSnapshotQueries(snapshot(name="SQL queries")):
        response = client.get(detail_url(membership))

    assertContains(response, WEBSITE_ICON)
    assertContains(response, "https://example.com")
    assertContains(response, ADDRESS_ICON)
    assertNotContains(response, NOT_PROVIDED)

    assertNotContains(response, membership.user.email)
    assertNotContains(response, membership.user.phone)
    assertNotContains(response, organization.email)
    assertNotContains(response, organization.phone)
    assertContains(response, BUTTON_DISPLAY_EMAIL_LABEL, count=2)
    assertContains(response, BUTTON_DISPLAY_PHONE_LABEL, count=2)

    simulated_page = parse_response_to_soup(
        response,
        selector="#main .s-section",
        replace_in_attr=[("href", f"/company/{organization.pk}/", "/company/[PK of Company]/")],
    )

    for mode, hidden_info in [
        (ContactInfoMode.USER_EMAIL, membership.user.email),
        (ContactInfoMode.USER_PHONE, membership.user.phone),
        (ContactInfoMode.ORG_EMAIL, organization.email),
        (ContactInfoMode.ORG_PHONE, organization.phone),
    ]:
        url = display_contact_info_url(membership, mode)
        fragment_response = client.get(url)
        assertContains(fragment_response, hidden_info)
        update_page_with_htmx(simulated_page, f'[hx-get="{url}"]', fragment_response)

    assert pretty_indented(simulated_page) == snapshot(name="contact info")


def test_missing_contact_info(client, directory_active_city, directory_user):
    membership = CompanyMembershipFactory(
        company__coords=directory_active_city.coords,
        user__phone="",
        company__email="",
        company__phone="",
    )

    client.force_login(directory_user)
    response = client.get(detail_url(membership))

    assertContains(response, NOT_PROVIDED, count=3)
    assertNotContains(response, BUTTON_DISPLAY_PHONE_LABEL)
    assertContains(response, BUTTON_DISPLAY_EMAIL_LABEL, count=1)  # user email

    for mode in [ContactInfoMode.USER_PHONE, ContactInfoMode.ORG_EMAIL, ContactInfoMode.ORG_PHONE]:
        assertNotContains(response, display_contact_info_url(membership, mode))

        fragment_response = client.get(display_contact_info_url(membership, mode))

        assertContains(fragment_response, NOT_PROVIDED, count=1)


def test_organization_without_address_nor_website(client, directory_active_city, directory_user):
    membership = CompanyMembershipFactory(
        company__coords=directory_active_city.coords, company__address_line_1="", company__website=""
    )

    client.force_login(directory_user)
    response = client.get(detail_url(membership))

    assertNotContains(response, ADDRESS_ICON)
    assertNotContains(response, WEBSITE_ICON)


def test_back_url_is_preserved(client, directory_active_city, directory_user):
    membership = CompanyMembershipFactory(company__coords=directory_active_city.coords)
    back_url = f"{reverse('directory:people_results')}?page=2"

    client.force_login(directory_user)
    response = client.get(detail_url(membership), {"back_url": back_url})

    assertContains(
        response,
        f"""
        <a href={back_url} class="btn btn-ico btn-link ps-0" aria-label="Retour à la page précédente">
            <i class="ri-arrow-drop-left-line ri-xl fw-medium" aria-hidden="true"></i>
            <span>Retour</span>
        </a>
        """,
        html=True,
        count=1,
    )


def test_display_function(client, directory_active_city, directory_user):
    membership = CompanyMembershipFactory(
        company__coords=directory_active_city.coords, function="Chargée de recrutement"
    )

    client.force_login(directory_user)
    response = client.get(detail_url(membership))

    assertContains(
        response,
        f"<p>Chargée de recrutement - {membership.company.display_name}</p>",
        html=True,
    )


@pytest.mark.parametrize(
    "membership_factory,expected",
    [
        pytest.param(lambda coords: CompanyMembershipFactory(company__coords=coords), "Employeur", id="company"),
        pytest.param(
            lambda coords: PrescriberMembershipFactory(organization__coords=coords, organization__authorized=True),
            "Prescripteur habilité",
            id="authorized_prescriber",
        ),
        pytest.param(
            lambda coords: PrescriberMembershipFactory(organization__coords=coords), "Orienteur", id="prescriber"
        ),
    ],
)
def test_function_fallback_on_member_kind(client, directory_active_city, directory_user, membership_factory, expected):
    membership = membership_factory(directory_active_city.coords)

    client.force_login(directory_user)
    response = client.get(detail_url(membership))

    assertContains(
        response,
        f"<p>{expected} - {membership.get_organization().display_name}</p>",
        html=True,
    )


def test_display_contact_info_invalid_mode(client, directory_active_city, directory_user):
    membership = CompanyMembershipFactory(company__coords=directory_active_city.coords)

    client.force_login(directory_user)
    response = client.get(display_contact_info_url(membership, "address"))

    assert response.status_code == 404


@pytest.mark.parametrize("organization_kind", [OrganizationKind.PRESCRIBER_ORGANIZATION, OrganizationKind.INSTITUTION])
def test_invalid_organization_kind(client, directory_active_city, directory_user, organization_kind):
    membership = CompanyMembershipFactory(company__coords=directory_active_city.coords)

    client.force_login(directory_user)
    response = client.get(
        reverse(
            "directory:membership_detail",
            kwargs={"organization_kind": organization_kind, "membership_id": membership.id},
        )
    )

    assert response.status_code == 404

    response = client.get(
        reverse(
            "directory:display_contact_info",
            kwargs={
                "organization_kind": organization_kind,
                "membership_id": membership.id,
                "mode": ContactInfoMode.USER_EMAIL,
            },
        )
    )

    assert response.status_code == 404


@pytest.mark.parametrize("url", [detail_url, display_contact_info_url])
def test_organization_out_of_radius(client, directory_user, url):
    geispolsheim = create_city_geispolsheim()
    membership = CompanyMembershipFactory(company__coords=geispolsheim.coords)

    client.force_login(directory_user)
    response = client.get(url(membership))

    assert response.status_code == 404


@pytest.mark.parametrize("url", [detail_url, display_contact_info_url])
def test_opted_out_user(client, directory_active_city, directory_user, url):
    membership = CompanyMembershipFactory(company__coords=directory_active_city.coords)
    DirectoryProfile.objects.create(user=membership.user, is_opted_out=True)

    client.force_login(directory_user)
    response = client.get(url(membership))

    assert response.status_code == 404


@pytest.mark.parametrize("url", [detail_url, display_contact_info_url])
def test_inactive_company(client, directory_active_city, directory_user, url):
    inactive_company = CompanyFactory(
        subject_to_iae_rules=True,
        convention__is_active=False,
        coords=directory_active_city.coords,
    )
    membership = CompanyMembershipFactory(company=inactive_company)

    client.force_login(directory_user)
    response = client.get(url(membership))

    assert response.status_code == 404


@pytest.mark.parametrize("url", [detail_url, display_contact_info_url])
def test_inactive_membership(client, directory_active_city, directory_user, url):
    membership = CompanyMembershipFactory(company__coords=directory_active_city.coords, is_active=False)

    client.force_login(directory_user)
    response = client.get(url(membership))

    assert response.status_code == 404


@pytest.mark.parametrize("url", [detail_url, display_contact_info_url])
def test_inactive_user(client, directory_active_city, directory_user, url):
    membership = CompanyMembershipFactory(company__coords=directory_active_city.coords, user__is_active=False)

    client.force_login(directory_user)
    response = client.get(url(membership))

    assert response.status_code == 404
