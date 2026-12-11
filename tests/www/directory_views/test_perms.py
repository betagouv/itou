import random

import pytest
from django.core.cache import caches
from django.urls import get_resolver, reverse
from itoutils.urls import add_url_params
from pytest_django.asserts import assertRedirects, assertTemplateUsed

from itou.cities.cache import CACHE_DIRECTORY_ACTIVE_CITY_IDS_KEY
from itou.cities.models import DirectoryActiveCity
from itou.www.directory_views.views import ContactInfoMode
from tests.cities.factories import create_city_vannes
from tests.companies.factories import CompanyMembershipFactory
from tests.institutions.factories import InstitutionMembershipFactory
from tests.prescribers.factories import PrescriberMembershipFactory
from tests.users.factories import JobSeekerFactory
from tests.www.directory_views.utils import coords_within_directory_radius


class Directory:
    urlname = "directory:people_results"

    @staticmethod
    def request(client, _directory_membership):
        return client.get(reverse(Directory.urlname))

    @staticmethod
    def assertion(response):
        assert response.status_code == 200
        assertTemplateUsed(response, "directory/people_results.html")


class MembershipDetail:
    urlname = "directory:membership_detail"

    @staticmethod
    def request(client, directory_membership):
        return client.get(
            reverse(
                MembershipDetail.urlname,
                kwargs={
                    "organization_kind": directory_membership.get_organization().ORGANIZATION_KIND,
                    "membership_id": directory_membership.id,
                },
            )
        )

    @staticmethod
    def assertion(response):
        assert response.status_code == 200
        assertTemplateUsed(response, "directory/membership_detail.html")


class DisplayContactInfo:
    urlname = "directory:display_contact_info"

    @staticmethod
    def request(client, directory_membership):
        return client.get(
            reverse(
                DisplayContactInfo.urlname,
                kwargs={
                    "organization_kind": directory_membership.get_organization().ORGANIZATION_KIND,
                    "membership_id": directory_membership.id,
                    "mode": ContactInfoMode.USER_EMAIL,
                },
            )
        )

    @staticmethod
    def assertion(response):
        assert response.status_code == 200
        assertTemplateUsed(response, "directory/includes/display_contact_info.html")


DIRECTORY_VIEWS = [Directory, MembershipDetail, DisplayContactInfo]


def directory_authorized_prescriber():
    membership = PrescriberMembershipFactory(organization__authorized=True)
    return membership, membership.user, membership.organization


def directory_employer():
    membership = CompanyMembershipFactory()
    return membership, membership.user, membership.company


@pytest.mark.parametrize("view", DIRECTORY_VIEWS)
class TestAccess:
    @pytest.mark.parametrize(
        "populate_directory",
        [directory_employer, directory_authorized_prescriber],
    )
    def test_access(self, client, populate_directory, view):
        vannes = create_city_vannes()
        membership, user, org = populate_directory()

        def set_coords_within_20kms():
            org.coords = coords_within_directory_radius(vannes.coords)
            org.save()

        def set_insee_city_id():
            org.insee_city = vannes
            org.save()

        def set_directory_active_city():
            DirectoryActiveCity.objects.create(city=vannes)

        def clean_cache():
            caches["failsafe"].delete(CACHE_DIRECTORY_ACTIVE_CITY_IDS_KEY)

        conditions = [set_coords_within_20kms, set_insee_city_id, set_directory_active_city]
        random.shuffle(conditions)
        *insufficient_cond, last_cond = conditions
        client.force_login(user)
        for condition in insufficient_cond:
            condition()
            clean_cache()
            response = view.request(client, membership)
            assert response.status_code == 403
        last_cond()
        clean_cache()

        response = view.request(client, membership)

        view.assertion(response)

    @pytest.mark.parametrize(
        "user_factory",
        [
            pytest.param(lambda _city: JobSeekerFactory(), id="job-seeker"),
            pytest.param(
                lambda city: (
                    InstitutionMembershipFactory(
                        institution__coords=city.coords,
                        institution__insee_city=city,
                    ).user
                ),
                id="labor-inspector",
            ),
            pytest.param(
                lambda city: (
                    PrescriberMembershipFactory(
                        organization__coords=city.coords,
                        organization__insee_city=city,
                    ).user
                ),
                id="prescriber",
            ),
        ],
    )
    def test_user_not_allowed(self, client, user_factory, view):
        city = create_city_vannes()
        DirectoryActiveCity.objects.create(city=city)
        directory_membership = CompanyMembershipFactory(
            company__coords=city.coords,
            company__insee_city=city,
        )

        client.force_login(user_factory(city))
        response = view.request(client, directory_membership)

        assert response.status_code == 403

    def test_anonymous_not_allowed(self, client, view):
        city = create_city_vannes()
        DirectoryActiveCity.objects.create(city=city)
        directory_membership = CompanyMembershipFactory(
            company__coords=city.coords,
            company__insee_city=city,
        )

        response = view.request(client, directory_membership)

        assertRedirects(response, add_url_params(reverse("account_login"), {"next": response.request["PATH_INFO"]}))


def test_all_views_checked():
    """
    Write a class with request and assertion methods for the new view.
    """
    root_resolver = get_resolver()
    namespace = "directory"
    _path, directory_resolver = root_resolver.namespace_dict[namespace]
    known_names = {View.urlname for View in DIRECTORY_VIEWS}
    for pattern in directory_resolver.url_patterns:
        known_names.remove(f"{namespace}:{pattern.name}")
    assert known_names == set()
