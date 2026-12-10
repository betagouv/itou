import base64
import datetime
import functools
import hashlib
import time
import urllib.parse

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.utils import int_to_bytes
from django.conf import settings
from django.contrib import auth, messages
from django.core.exceptions import ValidationError
from django.http import QueryDict
from django.test import override_settings
from django.urls import reverse
from django.utils import crypto, timezone
from freezegun import freeze_time
from pytest_django.asserts import assertContains, assertMessages, assertRedirects

from itou.audit_trail.models import AuditTrail, AuditTrailEventType
from itou.external_data.apis import ft_connect
from itou.openid_connect.constants import OIDC_STATE_CLEANUP
from itou.openid_connect.ft_connect import constants
from itou.openid_connect.ft_connect.models import FranceTravailConnectState, FranceTravailConnectUserData
from itou.openid_connect.models import EmailInUseException, InvalidKindException, MultipleSubSameEmailException
from itou.users.enums import IdentityProvider, Title, UserKind
from itou.users.models import User
from itou.users.utils import deactivate_users
from itou.utils import constants as global_constants, triggers
from tests.eligibility.factories import IAESelectedAdministrativeCriteriaFactory
from tests.users.factories import JobSeekerFactory, UserFactory
from tests.utils.testing import answer_email_tracking_consent, email_tracking_consent_url, reload_module


FT_CONNECT_USERINFO = {
    "given_name": "Angela Claire Louise",
    "family_name": "DUBOIS",
    "gender": "female",
    "email": "wossewodda-3728@yopmail.com",
    "sub": "b6048e95bb134ec5b1d1e1fa69f287172e91722b9354d637a1bcf2ebb0fd2ef5v1",
}


@functools.cache
def france_travail_connect_private_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


# Make sure this decorator is before test definition, not here.
# @respx.mock
def mock_oauth_dance(
    client,
    expected_route="dashboard:index",
    user_info=None,
    userinfo_timeout=False,
    matching_nonces=True,
    expected_url=None,
):
    id_token_nonce = crypto.get_random_string(length=12)
    private_key = france_travail_connect_private_key()
    public_key_numbers = private_key.public_key().public_numbers()
    jwk_json = {
        "keys": [
            {
                "kty": "RSA",
                "kid": "a_random_string",
                "use": "sig",
                "e": base64.urlsafe_b64encode(int_to_bytes(public_key_numbers.e)).decode().rstrip("="),
                "n": base64.urlsafe_b64encode(int_to_bytes(public_key_numbers.n)).decode().rstrip("="),
            }
        ]
    }
    respx.get(constants.FRANCETRAVAIL_CONNECT_ENDPOINT_JWKS).mock(return_value=httpx.Response(200, json=jwk_json))

    now = int(time.time())
    access_token = "aw9EMEBXYME57xmj-ZZYPPC9yxSRfK-A3MPCL56zysd"
    access_token_hash = hashlib.sha256(access_token.encode()).digest()

    common_jwt_content = {
        "sub": FT_CONNECT_USERINFO["sub"],
        "aud": settings.API_ESD["KEY"],
        "exp": now + 60,
        "iat": now,
        "iss": "https://fcp-low.sbx.dev-franceconnect.fr/api/v2",
    }

    id_token_content = {
        "auth_time": now,
        "acr": "eidas1",
        "nonce": id_token_nonce,
        "at_hash": base64.urlsafe_b64encode(access_token_hash[:16]).decode().rstrip("="),
        **common_jwt_content,
    }
    id_token = jwt.encode(id_token_content, private_key, algorithm="RS256", headers={"kid": "a_random_string"})

    token_json = {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": 60,
        "id_token": id_token,
        "nonce": id_token_nonce,
    }
    respx.post(constants.FRANCETRAVAIL_CONNECT_ENDPOINT_TOKEN).mock(return_value=httpx.Response(200, json=token_json))

    if userinfo_timeout:
        respx.get(constants.FRANCETRAVAIL_CONNECT_ENDPOINT_USERINFO).mock(side_effect=httpx.ConnectTimeout("Timeout"))
    else:
        user_info = user_info or FT_CONNECT_USERINFO
        respx.get(constants.FRANCETRAVAIL_CONNECT_ENDPOINT_USERINFO).mock(
            return_value=httpx.Response(200, json=user_info)
        )

    fake_api_data = {
        "dateDeNaissance": "2000-01-01T00:00:00Z",
        "codeStatutIndividu": "1",
        "codePostal": "75001",
        "beneficiairePrestationSolidarite": True,
    }
    for api in [
        ft_connect.ESD_COORDS_API,
        ft_connect.ESD_BIRTHDATE_API,
    ]:
        respx.get(f"{settings.API_ESD['BASE_URL']}/{api}").mock(return_value=httpx.Response(200, json=fake_api_data))

    state = FranceTravailConnectState.save_state(
        nonce=id_token_nonce if matching_nonces else crypto.get_random_string(length=12)
    )
    url = reverse("ft_connect:callback")
    response = client.get(url, data={"code": "123", "state": state}, follow=True)
    assertRedirects(response, expected_url or reverse(expected_route))
    return response


TEST_SETTINGS = {
    "FRANCETRAVAIL_CONNECT_AUTH_BASE_URL": "https://ft_connect.auth.fake.url",
    "API_ESD": {
        "BASE_URL": "https://some.auth.domain",
        "AUTH_BASE_URL_PARTENAIRE": "https://some-authentication-domain.fr",
        "KEY": "somekey",
        "SECRET": "somesecret",
    },
}


class TestPoleEmploiConnect:
    @pytest.fixture(autouse=True)
    def setup(self):
        with override_settings(**TEST_SETTINGS):
            with reload_module(constants):
                yield

    def test_state_delete(self):
        state = FranceTravailConnectState.objects.create(state="foo")

        FranceTravailConnectState.objects.cleanup()

        state.refresh_from_db()
        assert state is not None

        # Set creation time for the state so that the state is expired
        state.created_at = timezone.now() - OIDC_STATE_CLEANUP * 2
        state.save()

        FranceTravailConnectState.objects.cleanup()

        with pytest.raises(FranceTravailConnectState.DoesNotExist):
            state.refresh_from_db()

    def test_state_verification(self):
        state = FranceTravailConnectState.save_state()
        assert FranceTravailConnectState.get_from_state(state).is_valid()

    def test_state_is_valid(self):
        with freeze_time("2022-09-13 12:00:01"):
            state = FranceTravailConnectState.save_state()
            assert isinstance(state, str)
            assert FranceTravailConnectState.get_from_state(state).is_valid()

            state = FranceTravailConnectState.save_state()
        with freeze_time("2022-10-13 12:00:01"):
            assert not FranceTravailConnectState.get_from_state(state).is_valid()

    def test_authorize(self, client):
        url = reverse("ft_connect:authorize")
        response = client.get(url, follow=False)
        assert response.url.startswith(constants.FRANCETRAVAIL_CONNECT_ENDPOINT_AUTHORIZE)
        pec_state = FranceTravailConnectState.objects.last()
        assert f"state={pec_state.state}" in response.url
        assert pec_state.nonce is not None
        assert f"nonce={pec_state.nonce}" in response.url
        urlparts = urllib.parse.urlsplit(response.url)
        query = QueryDict(urlparts.query)
        assert query["redirect_uri"] == "http://testserver/ft_connect/callback"

    def test_create_user(self):
        """
        Nominal scenario: there is no user with the France Travail Connect id or France Travail Connect email
        that is sent, so we create one
        """
        ft_connect_user_data = FranceTravailConnectUserData.from_user_info(FT_CONNECT_USERINFO)
        assert not User.objects.filter(username=ft_connect_user_data.username).exists()
        assert not User.objects.filter(email=ft_connect_user_data.email).exists()
        user, created = ft_connect_user_data.create_or_update_user()
        assert created
        assert user.last_name == FT_CONNECT_USERINFO["family_name"]
        assert user.first_name == FT_CONNECT_USERINFO["given_name"]
        assert user.external_data_source_history[0]["source"] == "FTC"
        assert user.identity_provider == IdentityProvider.FT_CONNECT
        assert user.kind == UserKind.JOB_SEEKER
        assert user.title == Title.MME

        # Update user
        ft_connect_user_data.last_name = "DUPUIS"
        with triggers.fake_context():
            user, created = ft_connect_user_data.create_or_update_user()
        assert not created
        assert user.last_name == "DUPUIS"
        assert user.identity_provider == IdentityProvider.FT_CONNECT

    def test_create_user_with_already_existing_ft_connect_id(self):
        """
        If there already is an existing user with this France Travail Connect id, we do not create it again,
        we use it and we update it
        """
        ft_connect_user_data = FranceTravailConnectUserData.from_user_info(FT_CONNECT_USERINFO)
        JobSeekerFactory(
            username=ft_connect_user_data.username,
            last_name="will_be_forgotten",
            identity_provider=IdentityProvider.FT_CONNECT,
            title=Title.M,
        )
        with triggers.fake_context():
            user, created = ft_connect_user_data.create_or_update_user()
        assert not created
        assert user.last_name == FT_CONNECT_USERINFO["family_name"]
        assert user.first_name == FT_CONNECT_USERINFO["given_name"]
        assert user.external_data_source_history[0]["source"] == "FTC"
        assert user.identity_provider == IdentityProvider.FT_CONNECT
        assert user.title == Title.MME

    def test_create_user_with_already_existing_ft_connect_id_but_from_other_sso(self):
        """
        If there already is an existing user with this France Travail Connect id, but it comes from another SSO.
        The email is also different, so it will crash while trying to create a new user.
        """
        ft_connect_user_data = FranceTravailConnectUserData.from_user_info(FT_CONNECT_USERINFO)
        JobSeekerFactory(
            username=ft_connect_user_data.username,
            last_name="will_be_forgotten",
            identity_provider=IdentityProvider.FRANCE_CONNECT,
            email="random@email.com",
        )
        with pytest.raises(ValidationError):
            ft_connect_user_data.create_or_update_user()

    def test_create_or_update_user_raise_invalid_kind_exception(self):
        ft_connect_user_data = FranceTravailConnectUserData.from_user_info(FT_CONNECT_USERINFO)

        user = UserFactory(
            username=ft_connect_user_data.username, email=ft_connect_user_data.email, kind=UserKind.PROFESSIONAL
        )

        with pytest.raises(InvalidKindException):
            ft_connect_user_data.create_or_update_user()

        user.delete()

    def test_update_readonly_with_identity_certified_by_api_particulier(self, caplog):
        job_seeker = JobSeekerFactory(
            username=FT_CONNECT_USERINFO["sub"],
            identity_provider=IdentityProvider.FT_CONNECT,
            born_in_france=True,
            title=Title.M,
        )
        IAESelectedAdministrativeCriteriaFactory(
            eligibility_diagnosis__job_seeker=job_seeker,
            criteria_certified=True,
            certifiable_by_api_particulier=True,
        )
        ft_connect_user_data = FranceTravailConnectUserData.from_user_info(FT_CONNECT_USERINFO)
        with triggers.fake_context():
            user, created = ft_connect_user_data.create_or_update_user()
        assert created is False
        assert user.last_name == job_seeker.last_name
        assert user.first_name == job_seeker.first_name
        assert user.jobseeker_profile.birthdate == job_seeker.jobseeker_profile.birthdate
        assert user.external_data_source_history[0]["source"] == "FTC"
        assert user.identity_provider == IdentityProvider.FT_CONNECT
        assert user.kind == UserKind.JOB_SEEKER
        assert user.title == Title.M
        assert (
            f"Not updating fields first_name, last_name, title on job seeker pk={job_seeker.pk} "
            "because their identity has been certified." in caplog.messages
        )

    def test_callback_no_code(self, client):
        url = reverse("ft_connect:callback")
        response = client.get(url)
        assert response.status_code == 302

    def test_callback_no_state(self, client):
        url = reverse("ft_connect:callback")
        response = client.get(url, data={"code": "123"})
        assert response.status_code == 302

    def test_callback_invalid_state(self, client):
        url = reverse("ft_connect:callback")
        response = client.get(url, data={"code": "123", "state": "000"})
        assert response.status_code == 302

    @respx.mock
    def test_callback(self, client):
        # A new user answers the email tracking consent question first
        response = mock_oauth_dance(client, expected_url=email_tracking_consent_url())
        # New created job seeker has no title and is redirected to complete its infos
        response = answer_email_tracking_consent(client, response)
        assertRedirects(response, reverse("dashboard:edit_user_info"))
        user = User.objects.get()
        assert user.email == FT_CONNECT_USERINFO["email"]
        assert user.first_name == FT_CONNECT_USERINFO["given_name"]
        assert user.last_name == FT_CONNECT_USERINFO["family_name"]
        assert user.username == FT_CONNECT_USERINFO["sub"]
        assert user.has_sso_provider
        assert user.identity_provider == IdentityProvider.FT_CONNECT
        assert user.jobseeker_profile.nir == ""
        assert user.jobseeker_profile.birthdate == datetime.date(2000, 1, 1)

        user.jobseeker_profile.birthdate = datetime.date(2001, 1, 1)
        with triggers.fake_context():
            user.jobseeker_profile.save()

        # Don't call import_user_ft_data on second login (and don't update user data)
        mock_oauth_dance(client, expected_route="dashboard:edit_user_info")
        user.jobseeker_profile.refresh_from_db()
        assert user.jobseeker_profile.birthdate == datetime.date(2001, 1, 1)

    @respx.mock
    def test_callback_mismatched_nonce(self, client):
        response = mock_oauth_dance(client, expected_route="account_login", matching_nonces=False)
        assert User.objects.count() == 0
        assertMessages(
            response,
            [
                messages.Message(
                    messages.ERROR,
                    "Le jeton d’authentification de France Travail Connect est invalide.",
                )
            ],
        )

    @respx.mock
    def test_callback_no_email(self, client):
        user_info = FT_CONNECT_USERINFO.copy()
        del user_info["email"]
        mock_oauth_dance(client, user_info=user_info, expected_route="ft_connect:no_email")
        assert not User.objects.exists()

    @respx.mock
    def test_callback_other_missing_data(self, client):
        user_info = FT_CONNECT_USERINFO.copy()
        del user_info["given_name"]
        mock_oauth_dance(client, user_info=user_info, expected_route="search:home")
        assert not User.objects.exists()

    @respx.mock
    def test_callback_with_nir(self, client):
        # Complete signup with NIR is tested in JobSeekerSignupTest.test_job_seeker_nir
        nir = "141068078200557"
        job_seeker_data = JobSeekerFactory.build(born_in_france=True)
        post_data = {
            "nir": nir,
            "title": job_seeker_data.title,
            "first_name": job_seeker_data.first_name,
            "last_name": job_seeker_data.last_name,
            "email": job_seeker_data.email,
            "birthdate": job_seeker_data.jobseeker_profile.birthdate,
            "birth_place": job_seeker_data.jobseeker_profile.birth_place_id,
            "birth_country": job_seeker_data.jobseeker_profile.birth_country_id,
        }
        response = client.post(reverse("signup:job_seeker"), data=post_data)
        assertRedirects(response, reverse("signup:job_seeker_credentials"))

        assert client.session.get(global_constants.ITOU_SESSION_JOB_SEEKER_SIGNUP_KEY)

        url = reverse("signup:job_seeker_credentials")
        response = client.get(url)
        auth_url = reverse("ft_connect:authorize")
        assertContains(response, auth_url)

        # A new user answers the email tracking consent question first
        mock_oauth_dance(client, expected_url=email_tracking_consent_url())
        user = User.objects.get()
        assert user.email == FT_CONNECT_USERINFO["email"]
        assert user.jobseeker_profile.nir == nir

        # The session key has been removed
        assert client.session.get(global_constants.ITOU_SESSION_JOB_SEEKER_SIGNUP_KEY) is None

    @respx.mock
    def test_callback_redirect_on_inactive_user_exception(self, client):
        ft_connect_user_data = FranceTravailConnectUserData.from_user_info(FT_CONNECT_USERINFO)

        user = UserFactory(
            username=ft_connect_user_data.username,
            email=ft_connect_user_data.email,
            kind=UserKind.JOB_SEEKER,
            is_active=False,
            identity_provider=IdentityProvider.FT_CONNECT,
        )
        response = mock_oauth_dance(client, expected_route="account_login")
        assertMessages(
            response,
            [
                messages.Message(
                    messages.ERROR,
                    (
                        "La connexion via France Travail Connect a fonctionné mais le compte lié sur La plateforme "
                        "de l’inclusion est désactivé. Veuillez vous rapprocher du support pour débloquer la "
                        "situation "
                        'en suivant <a href="https://aide.emplois.inclusion.beta.gouv.fr/hc/fr">ce lien</a> et en leur'
                        f" fournissant l’identifiant public de ce compte : {user.public_id}."
                    ),
                )
            ],
        )

    @respx.mock
    def test_callback_redirect_on_invalid_kind_exception(self, client):
        ft_connect_user_data = FranceTravailConnectUserData.from_user_info(FT_CONNECT_USERINFO)

        user = UserFactory(
            username=ft_connect_user_data.username, email=ft_connect_user_data.email, kind=UserKind.PROFESSIONAL
        )
        mock_oauth_dance(client, expected_route="account_login")
        user.delete()

    @respx.mock
    def test_callback_redirect_on_email_in_use_exception(self, client, snapshot):
        # EmailInUseException raised by the email conflict
        ft_connect_user_data = FranceTravailConnectUserData.from_user_info(FT_CONNECT_USERINFO)
        JobSeekerFactory(
            email=ft_connect_user_data.email, identity_provider=IdentityProvider.FRANCE_CONNECT, for_snapshot=True
        )

        # Test redirection and modal content
        response = mock_oauth_dance(client, expected_route="signup:choose_user_kind")
        assertMessages(response, [messages.Message(messages.ERROR, snapshot)])

    @respx.mock
    def test_callback_redirect_on_sub_conflict(self, client, snapshot):
        ft_connect_user_data = FranceTravailConnectUserData.from_user_info(FT_CONNECT_USERINFO)
        user = JobSeekerFactory(
            username="another_sub", email=ft_connect_user_data.email, identity_provider=IdentityProvider.FT_CONNECT
        )

        # Test redirection and modal content
        response = mock_oauth_dance(client, expected_route="account_login")
        assertMessages(response, [messages.Message(messages.ERROR, snapshot)])

        # If we allow the update
        user.allow_next_sso_sub_update = True
        user.save()
        response = mock_oauth_dance(client, expected_route="dashboard:edit_user_info")
        assertMessages(response, [])
        user.refresh_from_db()
        assert user.allow_next_sso_sub_update is False
        assert user.username == ft_connect_user_data.username

        # If we allow the update again, but the sub does change, we still disable allow_next_sso_sub_update
        user.allow_next_sso_sub_update = True
        user.save()
        response = mock_oauth_dance(client, expected_route="dashboard:edit_user_info")
        assertMessages(response, [])
        user.refresh_from_db()
        assert user.allow_next_sso_sub_update is False

    @respx.mock
    def test_callback_redirect_on_unavailable_endpoint_token(self, client):
        respx.post(constants.FRANCETRAVAIL_CONNECT_ENDPOINT_TOKEN).mock(side_effect=httpx.ConnectTimeout("Timeout"))

        state = FranceTravailConnectState.save_state()
        url = reverse("ft_connect:callback")
        response = client.get(url, data={"code": "123", "state": state}, follow=True)
        assertRedirects(response, reverse("account_login"))
        assertMessages(
            response,
            [
                messages.Message(
                    messages.ERROR,
                    "Impossible d'obtenir le jeton de France Travail Connect. Réessayez dans quelques minutes.",
                )
            ],
        )

    @respx.mock
    def test_callback_redirect_on_unavailable_endpoint_user_info(self, client):
        response = mock_oauth_dance(client, userinfo_timeout=True, expected_route="account_login")
        assertMessages(
            response,
            [
                messages.Message(
                    messages.ERROR,
                    (
                        "Impossible d'obtenir les informations utilisateur de France Travail Connect. "
                        "Réessayez dans quelques minutes."
                    ),
                )
            ],
        )

    def test_logout_no_id_token(self, client):
        url = reverse("ft_connect:logout")
        response = client.get(url + "?")
        assert response.status_code == 400
        assert response.json()["message"] == "Le paramètre « id_token » est manquant."

    def test_logout(self, client):
        url = reverse("ft_connect:logout")
        response = client.get(url, data={"id_token": "123"})
        expected_url = (
            f"{constants.FRANCETRAVAIL_CONNECT_ENDPOINT_LOGOUT}?id_token_hint=123&"
            "redirect_uri=http%3A%2F%2Ftestserver%2Fsearch%2F"
        )
        assertRedirects(response, expected_url, fetch_redirect_response=False)

    @respx.mock
    def test_django_account_logout_from_ft_connect(self, client):
        """
        When a France Travail Connect user wants to log out from his local account,
        he should be logged out too from France Travail Connect.
        """
        # A new user answers the email tracking consent question first
        response = mock_oauth_dance(client, expected_url=email_tracking_consent_url())
        assert auth.get_user(client).is_authenticated
        logout_url = reverse("account_logout")
        assertContains(response, logout_url)
        assert client.session.get(constants.FRANCETRAVAIL_CONNECT_SESSION_TOKEN)

        response = client.post(logout_url)
        expected_redirection = reverse("ft_connect:logout")
        # For simplicity, exclude GET params. They are tested elsewhere anyway..
        assert response.url.startswith(expected_redirection)

        response = client.get(response.url)
        # The following redirection is tested in self.test_logout_with_redirection
        assert response.status_code == 302
        assert not auth.get_user(client).is_authenticated

    @respx.mock
    def test_creates_audit_trail(self, client):
        user_info = FT_CONNECT_USERINFO.copy()
        mock_oauth_dance(client, user_info=user_info, expected_url=email_tracking_consent_url())
        trail = AuditTrail.objects.get()
        assert trail.event_type == AuditTrailEventType.LOG_IN
        assert trail.data == {"idp": "FranceTravail"}
        assert trail.browser_id

    @pytest.mark.parametrize("deactivate_other_user", [False, True], ids=["active", "deactivated"])
    @respx.mock
    def test_switching_account_keeps_ft_connect_token(self, client, deactivate_other_user):
        other_user = JobSeekerFactory()
        client.force_login(other_user)
        if deactivate_other_user:
            with triggers.fake_context():
                deactivate_users([other_user])

        mock_oauth_dance(client, user_info=FT_CONNECT_USERINFO.copy(), expected_url=email_tracking_consent_url())

        user = auth.get_user(client)
        assert user.email == FT_CONNECT_USERINFO["email"]
        assert client.session.get(constants.FRANCETRAVAIL_CONNECT_SESSION_TOKEN)
        trail = AuditTrail.objects.get(user=user)
        assert trail.event_type == AuditTrailEventType.LOG_IN
        assert trail.data == {"idp": "FranceTravail"}

        response = client.post(reverse("account_logout"))
        assert response.url.startswith(reverse("ft_connect:logout"))


@pytest.mark.parametrize("identity_provider", [IdentityProvider.DJANGO, IdentityProvider.FRANCE_CONNECT])
def test_create_ft_connect_user_with_already_existing_email_fails(identity_provider):
    """
    In OIDC, SSO provider + username represents unicity.
    However, we require that emails are unique as well.
    """
    ft_connect_user_data = FranceTravailConnectUserData.from_user_info(FT_CONNECT_USERINFO)
    JobSeekerFactory(
        username="another_username",
        email=ft_connect_user_data.email,
        identity_provider=identity_provider,
    )
    with pytest.raises(EmailInUseException):
        ft_connect_user_data.create_or_update_user()


def test_create_ft_connect_user_with_already_existing_ft_connect_email_fails():
    """
    In OIDC, SSO provider + username represents unicity.
    However, we require that emails are unique as well.
    """
    ft_connect_user_data = FranceTravailConnectUserData.from_user_info(FT_CONNECT_USERINFO)
    JobSeekerFactory(
        username="another_username",
        email=ft_connect_user_data.email,
        identity_provider=IdentityProvider.FT_CONNECT,
    )
    with pytest.raises(MultipleSubSameEmailException):
        ft_connect_user_data.create_or_update_user()
