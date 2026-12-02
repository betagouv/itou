import dataclasses
import json
from operator import itemgetter
from unittest import mock
from urllib.parse import quote, urlencode

import httpx
import pytest
import respx
from django.contrib import auth, messages
from django.contrib.auth import get_user
from django.contrib.messages import Message
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.urls import reverse
from django.utils import crypto, timezone
from django_otp.oath import TOTP
from freezegun import freeze_time
from itoutils.urls import add_url_params
from pytest_django.asserts import (
    assertContains,
    assertMessages,
    assertQuerySetEqual,
    assertRedirects,
)

from itou.audit_trail.models import AuditTrail, AuditTrailEventType
from itou.openid_connect.constants import OIDC_STATE_CLEANUP
from itou.openid_connect.models import InvalidKindException, RegisterForbiddenException
from itou.openid_connect.pro_connect import constants
from itou.openid_connect.pro_connect.enums import ProConnectChannel
from itou.openid_connect.pro_connect.models import (
    ProConnectAuthentication,
    ProConnectState,
    ProConnectUserData,
)
from itou.prescribers.models import PrescriberOrganization
from itou.users import enums as users_enums
from itou.users.enums import IdentityProvider, UserKind
from itou.users.models import User
from itou.utils import constants as global_constants, triggers
from itou.utils.urls import get_absolute_url, get_url_param_value
from tests.job_applications.factories import JobApplicationFactory
from tests.openid_connect.pro_connect.testing import ID_TOKEN_DATA
from tests.otp.factories import ItouTOTPDeviceFactory
from tests.prescribers.factories import PrescriberMembershipFactory, PrescriberOrganizationFactory
from tests.users.factories import JobSeekerFactory, PrescriberFactory, ProfessionalFactory, UserFactory
from tests.utils.testing import accept_legal_terms, answer_email_tracking_consent


class TestProConnectModel:
    def test_state_delete(self):
        state = ProConnectState.objects.create(state="foo")

        ProConnectState.objects.cleanup()

        state.refresh_from_db()
        assert state is not None

        # Set creation time for the state so that the state is expired
        state.created_at = timezone.now() - OIDC_STATE_CLEANUP * 2
        state.save()

        ProConnectState.objects.cleanup()

        with pytest.raises(ProConnectState.DoesNotExist):
            state.refresh_from_db()

    def test_state_is_valid(self):
        with freeze_time("2022-09-13 12:00:01"):
            state = ProConnectState.save_state()
            assert isinstance(state, str)
            assert ProConnectState.get_from_state(state).is_valid()

            state = ProConnectState.save_state()
        with freeze_time("2022-10-13 12:00:01"):
            assert not ProConnectState.get_from_state(state).is_valid()

    def test_create_user_from_user_info(self, pro_connect):
        """
        Nominal scenario: there is no user with the ProConnect ID or ProConnect email
        that is sent, so we create one.
        Similar to france_connect.tests.FranceConnectTest.test_create_django_user
        but with more tests.
        """
        pc_user_data = ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)
        assert not User.objects.filter(username=pc_user_data.username).exists()
        assert not User.objects.filter(email=pc_user_data.email).exists()

        now = timezone.now()
        # Because external_data_source_history is a JSONField
        # dates are actually stored as strings in the database
        now_str = json.loads(DjangoJSONEncoder().encode(now))
        with mock.patch("django.utils.timezone.now", return_value=now):
            user, created = pc_user_data.create_or_update_user()
        assert created
        assert user.email == pro_connect.oidc_userinfo["email"]
        assert user.last_name == pro_connect.oidc_userinfo["usual_name"]
        assert user.first_name == pro_connect.oidc_userinfo["given_name"]
        assert user.username == pro_connect.oidc_userinfo["sub"]

        user.refresh_from_db()
        expected = [
            {
                "field_name": field.name,
                "value": getattr(user, field.name),
                "source": "PC",
                "created_at": now_str,
            }
            for field in dataclasses.fields(pc_user_data)
            if field.name != "kind"
        ]
        assert sorted(user.external_data_source_history, key=itemgetter("field_name")) == sorted(
            expected, key=itemgetter("field_name")
        )

    def test_create_user_from_user_info_with_already_existing_id(self, pro_connect):
        """
        If there already is an existing user with this ProConnect id, we do not create it again,
        we use it and we update it.
        """
        pc_user_data = ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)
        ProfessionalFactory(
            username=pc_user_data.username,
            last_name="will_be_forgotten",
            identity_provider=users_enums.IdentityProvider.PRO_CONNECT,
        )
        with triggers.fake_context():
            user, created = pc_user_data.create_or_update_user()
        assert not created
        assert user.last_name == pro_connect.oidc_userinfo["usual_name"]
        assert user.first_name == pro_connect.oidc_userinfo["given_name"]
        assert user.external_data_source_history[0]["source"] == "PC"

    def test_create_user_from_user_info_with_already_existing_id_but_from_other_sso(self, pro_connect):
        """
        If there already is an existing user with this ProConnect id, but it comes from another SSO.
        The email is also different, so it will crash while trying to create a new user.
        """
        pc_user_data = ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)
        ProfessionalFactory(
            username=pc_user_data.username,
            last_name="will_be_forgotten",
            identity_provider=users_enums.IdentityProvider.DJANGO,
            email="random@email.com",
        )
        with pytest.raises(ValidationError):
            pc_user_data.create_or_update_user()

    def test_create_user_from_user_info_with_already_existing_email_but_other_sub(self, pro_connect):
        """
        If there already is an existing user with this email but another ProConnect sub,
        allow login and update the sub.
        """
        pc_user_data = ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)
        ProfessionalFactory(
            username="another_sub",
            identity_provider=users_enums.IdentityProvider.PRO_CONNECT,
            email=pc_user_data.email,
        )
        with triggers.fake_context():
            user, created = pc_user_data.create_or_update_user()
        assert not created
        assert user.username == pro_connect.oidc_userinfo["sub"]
        assert user.last_name == pro_connect.oidc_userinfo["usual_name"]
        assert user.first_name == pro_connect.oidc_userinfo["given_name"]
        assert user.external_data_source_history[0]["source"] == "PC"

    def test_join_org(self, caplog, pro_connect):
        # New membership.
        organization = PrescriberOrganizationFactory(france_travail=True)
        assert organization.active_members.count() == 0
        pc_user_data = ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)
        user, _ = pc_user_data.create_or_update_user()
        assert pc_user_data.join_org(user=user, safir=organization.code_safir_pole_emploi) == organization

        assert organization.active_members.count() == 1
        assert organization.has_admin(user)

        # User is already a member.
        assert pc_user_data.join_org(user=user, safir=organization.code_safir_pole_emploi) is None
        assert organization.active_members.count() == 1
        assert organization.has_admin(user)

        # Organization does not exist.
        safir = "12345"
        with pytest.raises(PrescriberOrganization.DoesNotExist):
            pc_user_data.join_org(user=user, safir=safir)

        assert f"Organization with SAFIR {safir} does not exist. Unable to add user {user}." in caplog.messages
        assert organization.active_members.count() == 1
        assert organization.has_admin(user)

    def test_get_existing_user_with_same_email_django(self, pro_connect):
        """
        If there already is an existing django user with email ProConnect sent us, we do not create it again,
        We user it and we update it with the data form the identity_provider.
        """
        pc_user_data = ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)
        ProfessionalFactory(email=pc_user_data.email, identity_provider=users_enums.IdentityProvider.DJANGO)
        with triggers.fake_context():
            user, created = pc_user_data.create_or_update_user()
        assert not created
        assert user.last_name == pro_connect.oidc_userinfo["usual_name"]
        assert user.first_name == pro_connect.oidc_userinfo["given_name"]
        assert user.username == pro_connect.oidc_userinfo["sub"]
        assert user.identity_provider == users_enums.IdentityProvider.PRO_CONNECT

    def test_update_user_from_user_info(self, pro_connect):
        user = ProfessionalFactory(**dataclasses.asdict(ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)))
        pc_user = ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)

        new_pc_user = ProConnectUserData(
            first_name="Jean", last_name="Gabin", username=pc_user.username, email="jean@lestontons.fr"
        )
        now = timezone.now()
        # Because external_data_source_history is a JSONField
        # dates are actually stored as strings in the database
        now_str = json.loads(DjangoJSONEncoder().encode(now))
        with (
            mock.patch("django.utils.timezone.now", return_value=now),
            triggers.fake_context(),
        ):
            user, created = new_pc_user.create_or_update_user()
        assert not created

        user.refresh_from_db()
        expected = [
            {
                "field_name": field.name,
                "value": getattr(user, field.name),
                "source": "PC",
                "created_at": now_str,
            }
            for field in dataclasses.fields(pc_user)
            if field.name != "kind"
        ]
        assert sorted(user.external_data_source_history, key=itemgetter("field_name")) == sorted(
            expected, key=itemgetter("field_name")
        )

    def test_create_or_update_user_raise_too_many_kind_exception(self, pro_connect):
        pc_user_data = ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)

        JobSeekerFactory(username=pc_user_data.username, email=pc_user_data.email)
        with pytest.raises(InvalidKindException):
            pc_user_data.create_or_update_user()

    def test_login_only(self, pro_connect):
        pc_user_data = ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)
        with pytest.raises(RegisterForbiddenException), triggers.fake_context():
            pc_user_data.create_or_update_user(login_only=True)

        ProfessionalFactory(email=pc_user_data.email, identity_provider=users_enums.IdentityProvider.DJANGO)
        pc_user_data.create_or_update_user(login_only=True)


class TestProConnectAuthorizeView:
    def test_authorize_endpoint(self, client, pro_connect):
        url = pro_connect.authorize_url
        response = client.get(url, follow=False)
        assert response.url.startswith(constants.PRO_CONNECT_ENDPOINT_AUTHORIZE)
        pc_state = ProConnectState.get_from_state(get_url_param_value(response.url, "state"))
        assert pc_state.nonce is not None
        assert f"nonce={pc_state.nonce}" in response.url

    def test_authorize_endpoint_for_registration(self, client, pro_connect):
        url = f"{pro_connect.authorize_url}?register=true"
        response = client.get(url, follow=False)
        assert response.url.startswith(constants.PRO_CONNECT_ENDPOINT_AUTHORIZE)
        pc_state = ProConnectState.get_from_state(get_url_param_value(response.url, "state"))
        assert pc_state.nonce is not None
        assert f"nonce={pc_state.nonce}" in response.url

    def test_authorize_endpoint_with_params(self, client, pro_connect):
        email = "porthos@touspourun.com"
        params = {"user_email": email, "channel": "invitation"}
        url = f"{pro_connect.authorize_url}?{urlencode(params)}"
        response = client.get(url, follow=False)
        assert f"login_hint={quote(email)}" in response.url
        pc_state = ProConnectState.get_from_state(get_url_param_value(response.url, "state"))
        assert pc_state.data["user_email"] == email
        assert pc_state.nonce is not None
        assert f"nonce={pc_state.nonce}" in response.url

    def test_next_url(self, client, pro_connect, caplog):
        url = f"{pro_connect.authorize_url}?{urlencode({'next_url': 'https://external.url.com'})}"
        response = client.get(url, follow=False)
        assertRedirects(response, reverse("search:home"))
        assert caplog.records[0].message == "Forbidden external url"


class TestProConnectCallbackView:
    def test_callback_invalid_state(self, client, pro_connect):
        url = reverse("pro_connect:callback")
        response = client.get(url, data={"code": "123", "state": "000"})
        assert response.status_code == 302

    def test_callback_no_state(self, client):
        url = reverse("pro_connect:callback")
        response = client.get(url, data={"code": "123"})
        assert response.status_code == 302

    def test_callback_no_code(self, client):
        url = reverse("pro_connect:callback")
        response = client.get(url)
        assert response.status_code == 302

    def test_callback_professional_created(self, client, pro_connect):
        ### User does not exist.
        pro_connect.mock_oauth_dance(client)
        user = User.objects.get(email=pro_connect.oidc_userinfo["email"])
        assert user.first_name == pro_connect.oidc_userinfo["given_name"]
        assert user.last_name == pro_connect.oidc_userinfo["usual_name"]
        assert user.username == pro_connect.oidc_userinfo["sub"]
        assert user.has_sso_provider
        assert user.kind == UserKind.PROFESSIONAL
        assert user.identity_provider == users_enums.IdentityProvider.PRO_CONNECT

    def test_callback_record_authentication(self, client, pro_connect):
        pro_connect.mock_oauth_dance(client)
        user = User.objects.get(email=pro_connect.oidc_userinfo["email"])
        record = ProConnectAuthentication.objects.get()
        assert record.user_public_id == user.public_id
        assert record.amr == ["pwd"]
        assert record.idp_id == "3a47433c-9bf2-48ec-9ac5-33d4fe3afdf7"

    def test_callback_existing_django_user(self, client, pro_connect):
        # User created with django already exists on Itou but some attributes differs.
        # Update all fields
        ProfessionalFactory(
            first_name="Bernard",
            last_name="Blier",
            username="bernard_blier",
            email=pro_connect.oidc_userinfo["email"],
            identity_provider=users_enums.IdentityProvider.DJANGO,
        )
        pro_connect.mock_oauth_dance(client)
        user = User.objects.get(email=pro_connect.oidc_userinfo["email"])
        assert user.first_name == pro_connect.oidc_userinfo["given_name"]
        assert user.last_name == pro_connect.oidc_userinfo["usual_name"]
        assert user.username == pro_connect.oidc_userinfo["sub"]
        assert user.has_sso_provider
        assert user.identity_provider == users_enums.IdentityProvider.PRO_CONNECT

    def test_callback_allows_professionals(self, client, pro_connect):
        pc_user_data = ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)
        user = ProfessionalFactory(username=pc_user_data.username, email=pc_user_data.email)
        kind = user.kind

        pro_connect.mock_oauth_dance(client)
        user.refresh_from_db()
        assert user.kind == kind  # kind didn't change
        assert get_user(client).is_authenticated is True

    def test_callback_refuses_job_seekers(self, client, pro_connect):
        pc_user_data = ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)
        user = UserFactory(username=pc_user_data.username, email=pc_user_data.email, kind=UserKind.JOB_SEEKER)

        pro_connect.mock_oauth_dance(client, expected_failure=True)
        user.refresh_from_db()
        assert user.kind == UserKind.JOB_SEEKER
        assert get_user(client).is_authenticated is False

        pro_connect.mock_oauth_dance(client, expected_failure=True)
        user.refresh_from_db()
        assert user.kind == UserKind.JOB_SEEKER
        assert get_user(client).is_authenticated is False

        pro_connect.mock_oauth_dance(client, expected_failure=True)
        user.refresh_from_db()
        assert user.kind == UserKind.JOB_SEEKER
        assert get_user(client).is_authenticated is False

        pro_connect.mock_oauth_dance(client, expected_failure=True)
        user.refresh_from_db()
        assert user.kind == UserKind.JOB_SEEKER
        assert get_user(client).is_authenticated is False

    def test_callback_redirect_professional_on_too_many_kind_exception(self, client, pro_connect):
        pc_user_data = ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)

        user = JobSeekerFactory(username=pc_user_data.username, email=pc_user_data.email)
        response = pro_connect.mock_oauth_dance(client, expected_failure=True)
        response = client.get(reverse("search:home"))
        assertContains(response, "existe déjà avec cette adresse e-mail")
        assertContains(response, "pour devenir professionnel sur la plateforme")
        user.delete()

    def test_callback_redirect_on_inactive_user_exception(self, client, pro_connect):
        pc_user_data = ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)

        user = UserFactory(
            username=pc_user_data.username,
            email=pc_user_data.email,
            kind=UserKind.PROFESSIONAL,
            is_active=False,
        )
        response = pro_connect.mock_oauth_dance(client, expected_failure=True)
        assertMessages(
            response,
            [
                messages.Message(
                    messages.ERROR,
                    (
                        "La connexion via ProConnect a fonctionné mais le compte lié sur La plateforme de l’inclusion "
                        "est désactivé. Veuillez vous rapprocher du support pour débloquer la situation en suivant "
                        '<a href="https://aide.emplois.inclusion.beta.gouv.fr/hc/fr">ce lien</a> et en leur '
                        f"fournissant l’identifiant public de ce compte : {user.public_id}."
                    ),
                )
            ],
        )

    def test_callback_update_sub_on_sub_conflict(self, client, pro_connect):
        oidc_user_data = ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)
        user = ProfessionalFactory(
            username="another_sub", email=oidc_user_data.email, identity_provider=IdentityProvider.PRO_CONNECT
        )

        pro_connect.mock_oauth_dance(client)
        user.refresh_from_db()
        assert user.username == pro_connect.oidc_userinfo["sub"]

    def test_callback_updating_email_collision(self, client, pro_connect):
        ProfessionalFactory(
            first_name="Bernard",
            last_name="Blier",
            username="bernard_blier",
            email=pro_connect.oidc_userinfo["email"],
            identity_provider=users_enums.IdentityProvider.DJANGO,
        )
        ProfessionalFactory(
            first_name=pro_connect.oidc_userinfo["given_name"],
            last_name=pro_connect.oidc_userinfo["usual_name"],
            username=pro_connect.oidc_userinfo["sub"],
            email="random@email.com",
            identity_provider=users_enums.IdentityProvider.PRO_CONNECT,
        )
        response = pro_connect.mock_oauth_dance(client)
        response = client.get(response.url, follow=True)
        assertMessages(
            response,
            [
                Message(
                    messages.ERROR,
                    "L'adresse e-mail que nous a transmis ProConnect est différente de celle qui est enregistrée "
                    "sur la plateforme des emplois, et est déjà associé à un autre compte. "
                    "Nous n'avons donc pas pu mettre à jour random@email.com en "
                    f"{pro_connect.oidc_userinfo['email']}. Veuillez vous rapprocher du support pour débloquer la "
                    f"situation en suivant <a href='{global_constants.ITOU_HELP_CENTER_URL}'>ce lien</a>.",
                )
            ],
        )

    def test_callback_update_FT_organization(self, client, pro_connect):
        user = ProfessionalFactory(**dataclasses.asdict(ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)))
        org = PrescriberOrganizationFactory(france_travail=True, code_safir_pole_emploi="95021")
        assert not org.members.exists()

        pro_connect.mock_oauth_dance(
            client,
            oidc_userinfo=pro_connect.oidc_userinfo_with_safir.copy(),
        )
        assertQuerySetEqual(org.members.all(), [user])

    def test_failed_callback_keeps_the_current_pro_connect_session(self, client, pro_connect):
        user = ProfessionalFactory(email="aramis@francetravail.fr", identity_provider=IdentityProvider.PRO_CONNECT)
        PrescriberMembershipFactory(user=user, organization__france_travail=True)
        client.force_login(user)
        pro_connect_session = {
            "token": "id_token",
            "pro_connect_idp_id": "previous_idp",
            "amr": ["pwd"],
            "acr": "previous_acr",
        }
        session = client.session
        session[constants.PRO_CONNECT_SESSION_KEY] = pro_connect_session
        session.save()
        organization = PrescriberOrganizationFactory(france_travail=True, code_safir_pole_emploi="95021")

        # Another ProConnect identity, from another France Travail structure, fails to log in
        pro_connect.mock_oauth_dance(
            client,
            user_email="someone.else@francetravail.fr",
            oidc_userinfo=pro_connect.oidc_userinfo_with_safir.copy(),
            expected_failure=True,
        )

        assert get_user(client) == user
        assert client.session[constants.PRO_CONNECT_SESSION_KEY] == pro_connect_session
        assert organization.active_members.count() == 0

    @pytest.mark.parametrize("idp_id", ["france_travail", "another-idp", None])
    def test_callback_ft_structure_from_another_identity_provider(self, caplog, client, pro_connect, idp_id):
        organization = PrescriberOrganizationFactory(france_travail=True, code_safir_pole_emploi="95021")
        oidc_userinfo = pro_connect.oidc_userinfo_with_safir.copy()
        if idp_id is None:
            del oidc_userinfo["idp_id"]
        elif idp_id != "france_travail":
            oidc_userinfo["idp_id"] = idp_id

        pro_connect.mock_oauth_dance(client, oidc_userinfo=oidc_userinfo)

        # The agent is still added to the structure, the claim is only logged for now
        assertQuerySetEqual(organization.members.all(), [User.objects.get(email=oidc_userinfo["email"])])
        idp_errors = [
            record
            for record in caplog.records
            if record.getMessage()
            == "ProConnect sent a structureTravail claim from another identity provider than France Travail"
        ]
        if idp_id == "france_travail":
            assert idp_errors == []
        else:
            [record] = idp_errors
            assert record.levelname == "ERROR"
            assert record.idp_id == (idp_id or "")

    def test_callback_ft_users_join_notice(self, client, pro_connect):
        # Already accepted the legal terms, which would be asked first otherwise
        ProfessionalFactory(
            **dataclasses.asdict(ProConnectUserData.from_user_info(pro_connect.oidc_userinfo_with_safir))
        )
        organization = PrescriberOrganizationFactory(france_travail=True, code_safir_pole_emploi="95021")
        PrescriberMembershipFactory(organization=organization)
        join_notice = Message(
            messages.SUCCESS,
            f"Votre compte a été rattaché à « {organization.display_name} », "
            "la structure France Travail indiquée par ProConnect.",
        )
        signup_url = reverse("signup:choose_pro_membership_kind")

        response = pro_connect.mock_oauth_dance(
            client, next_url=signup_url, oidc_userinfo=pro_connect.oidc_userinfo_with_safir.copy()
        )
        response = client.get(response.url)
        assert response.status_code == 200
        assertMessages(response, [join_notice])

        # Already a member: no notice at the next login
        response = pro_connect.mock_oauth_dance(
            client, next_url=signup_url, oidc_userinfo=pro_connect.oidc_userinfo_with_safir.copy()
        )
        response = client.get(response.url)
        assert response.status_code == 200
        assertMessages(response, [])

    def test_callback_ft_users_with_no_org(self, client, pro_connect):
        ProfessionalFactory(**dataclasses.asdict(ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)))

        oidc_userinfo = pro_connect.oidc_userinfo.copy()
        oidc_userinfo["email"] = "prenom.nom@francetravail.fr"
        response = pro_connect.mock_oauth_dance(
            client,
            oidc_userinfo=oidc_userinfo,
        )
        # fetch post login page to trigger perm middleware
        response = client.get(response.url, follow=True)
        assertRedirects(response, reverse("logout:warning", kwargs={"kind": "ft_no_ft_organization"}))

        response = client.post(reverse("account_logout"))
        pro_connect.assert_and_mock_forced_logout(client, response)
        assert get_user(client).is_authenticated is False

    def test_callback_ft_users_unknown_safir(self, client, pro_connect):
        ProfessionalFactory(**dataclasses.asdict(ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)))

        oidc_userinfo = pro_connect.oidc_userinfo_with_safir.copy()
        response = pro_connect.mock_oauth_dance(
            client,
            oidc_userinfo=oidc_userinfo,
        )
        # fetch post login page to trigger perm middleware
        response = client.get(response.url, follow=True)
        assertRedirects(response, reverse("logout:warning", kwargs={"kind": "ft_no_ft_organization"}))
        assertMessages(
            response,
            [
                Message(
                    messages.WARNING,
                    "L’agence indiquée par NEPTUNE (code SAFIR 95021) n’est pas référencée dans notre service. "
                    "Cela arrive quand vous appartenez à un Point Relais mais que vous êtes rattaché à une agence "
                    "mère sur la plateforme des emplois. "
                    f"Dans ce cas, <a href='{reverse('signup:prescriber_search_ft_org')}'>saisissez le code SAFIR "
                    "de votre agence mère</a> pour demander à l’un de ses membres de vous inviter. "
                    "Si vous pensez qu’il y a une erreur, vérifiez que le code SAFIR est le bon "
                    f"puis <a href='{global_constants.ITOU_HELP_CENTER_URL}'>contactez le support</a> en indiquant "
                    "le code SAFIR.",
                ),
            ],
        )

        response = client.post(reverse("account_logout"))
        pro_connect.assert_and_mock_forced_logout(client, response)
        assert get_user(client).is_authenticated is False

    def test_callback_ft_users_unknown_safir_already_in_org(self, client, pro_connect):
        user = ProfessionalFactory(**dataclasses.asdict(ProConnectUserData.from_user_info(pro_connect.oidc_userinfo)))
        org = PrescriberOrganizationFactory(france_travail=True, code_safir_pole_emploi="00000")
        org.add_or_activate_membership(user)

        oidc_userinfo = pro_connect.oidc_userinfo_with_safir.copy()
        oidc_userinfo["email"] = "prenom.nom@francetravail.fr"
        response = pro_connect.mock_oauth_dance(
            client,
            oidc_userinfo=oidc_userinfo,
        )
        assert get_user(client).is_authenticated is True
        assertMessages(
            response,
            [
                Message(
                    messages.WARNING,
                    "L’agence indiquée par NEPTUNE (code SAFIR 95021) n’est pas référencée dans notre service. "
                    "Cela arrive quand vous appartenez à un Point Relais mais que vous êtes rattaché à une agence "
                    "mère sur la plateforme des emplois. "
                    f"Dans ce cas, <a href='{reverse('signup:prescriber_search_ft_org')}'>saisissez le code SAFIR "
                    "de votre agence mère</a> pour demander à l’un de ses membres de vous inviter. "
                    "Si vous pensez qu’il y a une erreur, vérifiez que le code SAFIR est le bon "
                    f"puis <a href='{global_constants.ITOU_HELP_CENTER_URL}'>contactez le support</a> en indiquant "
                    "le code SAFIR.",
                )
            ],
        )

    def test_callback_mismatched_nonce(self, client, pro_connect, caplog):
        pro_connect.mock_oauth_dance(
            client,
            expected_redirect_url=reverse("search:home"),
            matching_nonces=False,
        )
        assert User.objects.count() == 0
        assert get_user(client).is_authenticated is False
        assert "ProConnect id_token nonce mismatch" in caplog.messages

    @pytest.mark.parametrize(
        "error_kwargs",
        [
            pytest.param({"json": {"details": "Bad request"}}, id="json"),
            pytest.param({"text": "Bad request"}, id="text"),
        ],
    )
    @pytest.mark.usefixtures("pro_connect")
    def test_bad_request_log(self, caplog, client, error_kwargs):
        respx.post(constants.PRO_CONNECT_ENDPOINT_TOKEN).mock(return_value=httpx.Response(400, **error_kwargs))
        nonce = crypto.get_random_string(length=12)
        state = ProConnectState.save_state(data={}, nonce=nonce)
        response = client.get(reverse("pro_connect:callback"), data={"code": "123", "state": state})
        assertRedirects(response, reverse("search:home"))
        found = 0
        for record in caplog.records:
            if record.message == "Bad request in pro_connect_callback":
                found += 1
                [error_content] = error_kwargs.values()
                assert record.error == error_content
        assert found == 1


class TestProConnectLogin:
    def test_normal_signin(self, client, pro_connect):
        """
        A user has created an account with ProConnect.
        He logs out.
        He can log in again later.
        """
        # Create an account with ProConnect.
        response = pro_connect.mock_oauth_dance(client)
        # artificially add a membership
        user = User.objects.get()
        PrescriberMembershipFactory(user=user)
        # completes welcoming tour
        response = client.get(response.url, follow=True)
        response = accept_legal_terms(client, response)
        answer_email_tracking_consent(client, response)

        # Then log out.
        response = client.post(reverse("account_logout"))
        pro_connect.assert_and_mock_forced_logout(client, response)

        # Then log in again.
        pre_login_url = reverse("account_login")
        response = client.post(pre_login_url, {"email": user.email})
        params = {
            "previous_url": pre_login_url,
            "user_email": user.email,
        }
        pro_connect_url = add_url_params(pro_connect.authorize_url, params)
        assertRedirects(response, pro_connect_url, fetch_redirect_response=False)

        before_auth = timezone.now()
        response = pro_connect.mock_oauth_dance(
            client,
            expected_redirect_url=reverse("dashboard:index"),
        )

        user = User.objects.get(email=pro_connect.oidc_userinfo["email"])
        assert user.last_login > before_auth


class TestProConnectLoginWithRequiredMfa:
    def test_mfa_provided_by_proconnect(self, client, settings, pro_connect):
        settings.REQUIRE_MFA_FOR_PROS = True
        PrescriberFactory(
            email=pro_connect.oidc_userinfo["email"],
            has_completed_welcoming_tour=True,
        )

        response = pro_connect.mock_oauth_dance(
            client,
            expected_redirect_url=reverse("dashboard:index"),
            id_token_data=ID_TOKEN_DATA | {"amr": ["pwd", "mfa"]},
        )
        response = client.get(response.url)
        assertContains(response, "Tableau de bord")

    def test_allowlisted_mfa(self, client, settings, pro_connect):
        settings.REQUIRE_MFA_FOR_PROS = True
        settings.PRO_CONNECT_MFA_IDENTITY_PROVIDER_ALLOWLIST = [pro_connect.oidc_userinfo["idp_id"]]
        PrescriberFactory(
            email=pro_connect.oidc_userinfo["email"],
            has_completed_welcoming_tour=True,
        )

        response = pro_connect.mock_oauth_dance(
            client,
            expected_redirect_url=reverse("dashboard:index"),
            # "mfa" is missing, but the identity provided is
            # allowlisted because we know it implements MFA.
            id_token_data=ID_TOKEN_DATA | {"amr": ["pwd"]},
        )
        response = client.get(response.url)
        assertContains(response, "Tableau de bord")

    def test_mfa_not_provided_by_proconnect_with_no_device(self, client, settings, pro_connect):
        settings.REQUIRE_MFA_FOR_PROS = True
        user = PrescriberFactory(
            email=pro_connect.oidc_userinfo["email"],
            has_completed_welcoming_tour=True,
        )
        settings.REQUIRE_MFA_ON_ORGANIZATION_IDS = {user.prescriberorganization_set.first().id}

        response = pro_connect.mock_oauth_dance(
            client,
            expected_redirect_url=reverse("dashboard:index"),
            id_token_data=ID_TOKEN_DATA | {"amr": ["pwd"]},  # "mfa" is missing
        )
        response = client.get(response.url)
        assertRedirects(response, reverse("otp_views:enrollment_step_0_intro"))

    def test_mfa_not_provided_by_proconnect_with_existing_device(self, client, settings, pro_connect):
        settings.REQUIRE_MFA_FOR_PROS = True
        user = PrescriberFactory(
            email=pro_connect.oidc_userinfo["email"],
            has_completed_welcoming_tour=True,
        )
        settings.REQUIRE_MFA_ON_ORGANIZATION_IDS = {user.prescriberorganization_set.first().id}
        device = ItouTOTPDeviceFactory(user=user)

        dashboard_url = reverse("dashboard:index")
        response = pro_connect.mock_oauth_dance(
            client,
            expected_redirect_url=dashboard_url,
            id_token_data=ID_TOKEN_DATA | {"amr": ["pwd"]},  # "mfa" is missing
        )
        response = client.get(response.url)
        verify_otp_url = reverse("otp_views:verify_otp")
        assertRedirects(response, add_url_params(verify_otp_url, {"next": dashboard_url}))

        otp = TOTP(device.bin_key).token()
        response = client.post(verify_otp_url, data={"otp_token": otp})
        assertRedirects(response, dashboard_url)

    def test_mfa_with_null_amr_claim(self, client, settings, pro_connect):
        # ProConnect may return an explicit `null` for the `amr` claim, this
        # must not crash (`"mfa" in None`) and should fall through to internal MFA
        settings.REQUIRE_MFA_FOR_PROS = True
        user = PrescriberFactory(
            email=pro_connect.oidc_userinfo["email"],
            has_completed_welcoming_tour=True,
        )
        settings.REQUIRE_MFA_ON_ORGANIZATION_IDS = {user.prescriberorganization_set.first().id}

        response = pro_connect.mock_oauth_dance(
            client,
            expected_redirect_url=reverse("dashboard:index"),
            id_token_data=ID_TOKEN_DATA | {"amr": None},
        )
        response = client.get(response.url)
        assertRedirects(response, reverse("otp_views:enrollment_step_0_intro"))


class TestProConnectLogout:
    def test_simple_logout(self, client, pro_connect):
        pro_connect.mock_oauth_dance(client)
        logout_response = client.post(reverse("account_logout"))
        response = client.get(logout_response.url)
        post_logout_redirect_uri = get_absolute_url(reverse("pro_connect:logout_callback"), host="testserver")
        state = ProConnectState.objects.get(used_at=None).state
        signed_state = signing.Signer().sign(state)

        assertRedirects(
            response,
            add_url_params(
                constants.PRO_CONNECT_ENDPOINT_LOGOUT,
                {
                    "id_token_hint": pro_connect.id_token,
                    "state": signed_state,
                    "post_logout_redirect_uri": post_logout_redirect_uri,
                },
            ),
            fetch_redirect_response=False,
        )
        response = client.get(add_url_params(post_logout_redirect_uri, {"state": signed_state}))
        assertRedirects(response, reverse("search:home"))

    def test_logout_with_redirection(self, client, pro_connect):
        pro_connect.mock_oauth_dance(client)
        expected_redirection = reverse("search:prescribers_home")
        logout_response = client.post(reverse("account_logout"), {"redirect_url": expected_redirection})

        response = client.get(logout_response.url)
        post_logout_redirect_uri = get_absolute_url(reverse("pro_connect:logout_callback"), host="testserver")
        state = ProConnectState.objects.get(used_at=None).state
        signed_state = signing.Signer().sign(state)

        assertRedirects(
            response,
            add_url_params(
                constants.PRO_CONNECT_ENDPOINT_LOGOUT,
                {
                    "id_token_hint": pro_connect.id_token,
                    "state": signed_state,
                    "post_logout_redirect_uri": post_logout_redirect_uri,
                },
            ),
            fetch_redirect_response=False,
        )
        response = client.get(add_url_params(post_logout_redirect_uri, {"state": signed_state}))
        assertRedirects(response, expected_redirection)

    def test_django_account_logout_from_pro(self, client, pro_connect):
        """
        When a ProConnect user wants to log out from his local account,
        he should be logged out too from ProConnect.
        """
        PrescriberFactory(
            email=pro_connect.oidc_userinfo["email"],
            has_completed_welcoming_tour=True,
        )
        response = pro_connect.mock_oauth_dance(
            client,
            expected_redirect_url=reverse("dashboard:index"),
        )
        assert auth.get_user(client).is_authenticated
        # Follow the redirection.
        response = client.get(response.url, follow=True)
        logout_url = reverse("account_logout")
        assertContains(response, logout_url)
        assert client.session.get(constants.PRO_CONNECT_SESSION_KEY)

        response = client.post(logout_url)
        pro_connect.assert_and_mock_forced_logout(client, response)
        assert not auth.get_user(client).is_authenticated

    def test_django_account_logout(self, client):
        """
        When a local user wants to log out from his local account,
        he should be logged out without pro connect.
        """
        user = ProfessionalFactory()
        client.force_login(user)
        response = client.post(reverse("account_logout"))
        assertRedirects(response, reverse("search:home"))
        assert not auth.get_user(client).is_authenticated

    def test_logout_with_incomplete_state(self, client, pro_connect):
        # This happens while testing. It should never happen for real users, but it's still painful for us.

        pro_connect.mock_oauth_dance(client)

        session = client.session
        session[constants.PRO_CONNECT_SESSION_KEY]["token"] = None
        session[constants.PRO_CONNECT_SESSION_KEY]["state"] = None
        session.save()

        response = client.post(reverse("account_logout"))
        assertRedirects(response, reverse("search:home"))
        assert not auth.get_user(client).is_authenticated


class TestProConnectMapChannel:
    def test_happy_path(self, client, pro_connect):
        job_application = JobApplicationFactory(
            sent_by_authorized_prescriber=True,
            sender_prescriber_organization__france_travail=True,
            sender_prescriber_organization__code_safir_pole_emploi="95021",
        )
        prescriber = job_application.sender
        prescriber.email = pro_connect.oidc_userinfo["email"]
        prescriber.username = pro_connect.oidc_userinfo["sub"]
        with triggers.fake_context():
            prescriber.save()
        url_from_map = "{path}?channel={channel}".format(
            path=reverse("apply:details_for_prescriber", kwargs={"job_application_id": job_application.pk}),
            channel=ProConnectChannel.MAP_CONSEILLER.value,
        )

        response = client.get(url_from_map, follow=True)
        # Starting point of both the oauth_dance and `pro_connect.mock_oauth_dance()`.
        pc_endpoint = response.redirect_chain[-1][0]
        assert pc_endpoint.startswith(constants.PRO_CONNECT_ENDPOINT_AUTHORIZE)
        assert f"idp_hint={constants.PRO_CONNECT_FT_IDP_HINT}" in pc_endpoint

        response = pro_connect.mock_oauth_dance(
            client,
            next_url=url_from_map,
            expected_redirect_url=url_from_map,
            channel=ProConnectChannel.MAP_CONSEILLER,
        )
        assert auth.get_user(client).is_authenticated

        response = client.get(response.url)
        assert response.status_code == 200

    def test_create_user(self, client, pro_connect):
        # Application sent by a colleague from the same agency but not by the prescriber himself.
        job_application = JobApplicationFactory(
            sent_by_authorized_prescriber=True,
            sender_prescriber_organization__france_travail=True,
            sender_prescriber_organization__code_safir_pole_emploi="95021",
        )

        # Prescriber does not belong to this organization on Itou but
        # ProConnect says that he is allowed to join it.
        # A new user should be created automatically, only when coming from MAP conseiller,
        # and then be able to see a job application details.
        url_from_map = "{path}?channel={channel}".format(
            path=reverse("apply:details_for_prescriber", kwargs={"job_application_id": job_application.pk}),
            channel=ProConnectChannel.MAP_CONSEILLER.value,
        )

        response = client.get(url_from_map, follow=True)
        # Starting point of both the oauth_dance and `pro_connect.mock_oauth_dance()`.
        pc_endpoint = response.redirect_chain[-1][0]
        assert pc_endpoint.startswith(constants.PRO_CONNECT_ENDPOINT_AUTHORIZE)

        response = pro_connect.mock_oauth_dance(
            client,
            next_url=url_from_map,
            expected_redirect_url=url_from_map,
            channel=ProConnectChannel.MAP_CONSEILLER,
            oidc_userinfo=pro_connect.oidc_userinfo_with_safir.copy(),
        )
        assert job_application.sender_prescriber_organization.members.count() == 2
        assert auth.get_user(client).is_authenticated

        response = client.get(response.url)
        response = accept_legal_terms(client, response)
        assert response.status_code == 200

    def test_create_user_organization_not_found(self, client, pro_connect):
        # Application sent by a colleague from the same agency but not by the prescriber himself.
        job_application = JobApplicationFactory(
            sent_by_authorized_prescriber=True,
            sender_prescriber_organization__france_travail=True,
            sender_prescriber_organization__code_safir_pole_emploi=11111,
        )

        # Prescriber does not belong to this organization on Itou but
        # ProConnect says that he is allowed to join it.
        # A new user should be created automatically and redirected to the job application details page.
        url_from_map = "{path}?channel={channel}".format(
            path=reverse("apply:details_for_prescriber", kwargs={"job_application_id": job_application.pk}),
            channel=ProConnectChannel.MAP_CONSEILLER.value,
        )

        response = client.get(url_from_map, follow=True)
        # Starting point of both the oauth_dance and `pro_connect.mock_oauth_dance()`.
        pc_endpoint = response.redirect_chain[-1][0]
        assert pc_endpoint.startswith(constants.PRO_CONNECT_ENDPOINT_AUTHORIZE)

        response = pro_connect.mock_oauth_dance(
            client,
            next_url=url_from_map,
            channel=ProConnectChannel.MAP_CONSEILLER,
            oidc_userinfo=pro_connect.oidc_userinfo_with_safir.copy(),
        )
        assert job_application.sender_prescriber_organization.members.count() == 1

        # fetch post login page to trigger perm middleware
        response = client.get(response.url, follow=True)
        assertRedirects(response, reverse("logout:warning", kwargs={"kind": "ft_no_ft_organization"}))
        assertMessages(
            response,
            [
                Message(
                    messages.WARNING,
                    "L’agence indiquée par NEPTUNE (code SAFIR 95021) n’est pas référencée dans notre service. "
                    "Cela arrive quand vous appartenez à un Point Relais mais que vous êtes rattaché à une agence "
                    "mère sur la plateforme des emplois. "
                    f"Dans ce cas, <a href='{reverse('signup:prescriber_search_ft_org')}'>saisissez le code SAFIR "
                    "de votre agence mère</a> pour demander à l’un de ses membres de vous inviter. "
                    "Si vous pensez qu’il y a une erreur, vérifiez que le code SAFIR est le bon "
                    f"puis <a href='{global_constants.ITOU_HELP_CENTER_URL}'>contactez le support</a> en indiquant "
                    "le code SAFIR.",
                ),
            ],
        )

        response = client.post(reverse("account_logout"))
        pro_connect.assert_and_mock_forced_logout(client, response)
        assert get_user(client).is_authenticated is False

    def test_creates_audit_trail(self, client, pro_connect):
        pro_connect.mock_oauth_dance(client)
        trail = AuditTrail.objects.get()
        assert trail.event_type == AuditTrailEventType.LOG_IN
        assert trail.data == {
            "idp": "ProConnect",
            "amr": ["pwd"],
            "acr": "https://proconnect.gouv.fr/assurance/consistency-checked",
            "pro_connect_idp_id": "3a47433c-9bf2-48ec-9ac5-33d4fe3afdf7",
        }
        assert trail.browser_id


class TestProConnectNexusChannel:
    def test_callback_existing_user(self, client, pro_connect):
        ProfessionalFactory(email=pro_connect.oidc_userinfo["email"])

        pro_connect.mock_oauth_dance(
            client,
            channel=ProConnectChannel.NEXUS.value,
        )
        assert get_user(client).is_authenticated is True

    def test_callback_new_user(self, client, pro_connect):
        pro_connect.mock_oauth_dance(
            client,
            channel=ProConnectChannel.NEXUS.value,
            expected_redirect_url=reverse("search:home"),  # Default previous url
        )
        assert get_user(client).is_authenticated is False
        assert not User.objects.exists()
