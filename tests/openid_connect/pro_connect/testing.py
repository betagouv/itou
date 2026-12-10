from copy import deepcopy
from urllib.parse import urlencode

import httpx
import jwt
import respx
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.urls import reverse
from django.utils import crypto, timezone
from itoutils.urls import add_url_params
from pytest_django.asserts import assertContains, assertRedirects

from itou.openid_connect.pro_connect import constants
from itou.users.enums import IdentityProvider
from itou.utils.urls import get_url_param_value


OIDC_USERINFO = {
    "given_name": "Michel",
    "usual_name": "AUDIARD",
    "email": "michel@lestontons.fr",
    "sub": "af6b26f9-85cd-484e-beb9-bea5be13e30f",
    "idp_id": "3a47433c-9bf2-48ec-9ac5-33d4fe3afdf7",
}

OIDC_USERINFO_FT_WITH_SAFIR = OIDC_USERINFO | {
    "email": "michel@francetravail.fr",
    "idp_id": settings.PRO_CONNECT_FT_IDP_HINT,
    "custom": {"structureTravail": "95021"},
}


ID_TOKEN_DATA = {
    "sub": OIDC_USERINFO["sub"],
    "aud": settings.PRO_CONNECT_CLIENT_ID,
    "acr": "https://proconnect.gouv.fr/assurance/consistency-checked",
    "amr": ["pwd"],
    # There are other attributes, but they are not needed.
}


def _encode_id_token(id_token_data):
    return jwt.encode(
        payload=id_token_data,
        key=settings.PRO_CONNECT_CLIENT_SECRET,
        algorithm="HS256",
    )


# Make sure to use respx_mock fixture or @respx.mock decorator on tests using this helper.
def mock_oauth_dance(
    client,
    previous_url=None,
    next_url=None,
    expected_redirect_url=None,
    user_email=None,
    user_info_email=None,
    channel=None,
    oidc_userinfo=None,
    id_token_data=None,
    expected_failure=False,  # login flow failed, redirect to logout
    matching_nonces=True,
):
    user_info = oidc_userinfo or OIDC_USERINFO.copy()

    # Authorize params depend on user kind.
    authorize_params = {
        "previous_url": previous_url,
        "next_url": next_url,
        "user_email": user_email,
        "channel": channel,
    }
    authorize_params = {k: v for k, v in authorize_params.items() if v}

    authorize_url = f"{reverse('pro_connect:authorize')}?{urlencode(authorize_params)}"
    response = client.get(authorize_url)
    assert response.url.startswith(constants.PRO_CONNECT_ENDPOINT_AUTHORIZE)

    state = get_url_param_value(response.url, "state")
    nonce = get_url_param_value(response.url, "nonce") if matching_nonces else crypto.get_random_string(length=12)

    id_token_data = id_token_data or deepcopy(ID_TOKEN_DATA)
    id_token_data["nonce"] = nonce
    id_token = _encode_id_token(id_token_data)
    token_json = {
        "access_token": "access_token",
        "token_type": "Bearer",
        "expires_in": 60,
        "id_token": id_token,
    }
    respx.post(constants.PRO_CONNECT_ENDPOINT_TOKEN).mock(return_value=httpx.Response(200, json=token_json))

    if user_info_email:
        user_info["email"] = user_info_email
    # Put a issued at in the future to ensure we don't check it
    user_info = user_info | {"aud": constants.PRO_CONNECT_CLIENT_ID, "iat": timezone.now() + relativedelta(hours=1)}
    user_info_jwt = jwt.encode(payload=user_info, key=constants.PRO_CONNECT_CLIENT_SECRET, algorithm="HS256")
    respx.get(constants.PRO_CONNECT_ENDPOINT_USERINFO).mock(return_value=httpx.Response(200, content=user_info_jwt))

    url = reverse("pro_connect:callback")
    response = client.get(url, data={"code": "123", "state": state})
    # If a expected_redirect_url was provided, check it redirects there
    # If not, the default redirection is next_url if provided, or welcoming_tour for new users
    default_redirect_url = (
        reverse("dashboard:index") if response.wsgi_request.from_institution else reverse("welcoming_tour:index")
    )
    expected = expected_redirect_url or next_url or default_redirect_url
    if expected_failure:
        assert expected_redirect_url is None, "No expected_redirect_url when expecting a failure"
        expected = reverse(
            "pro_connect:logout",
            query={
                "redirect_url": previous_url or reverse("search:home"),
                "token": id_token,
            },
        )
    assertRedirects(response, expected, fetch_redirect_response=False)
    return response, id_token


def assert_and_mock_forced_logout(client, response, id_token, expected_redirect_url=reverse("search:home")):
    expected_logout_url = add_url_params(
        reverse("pro_connect:logout"),
        {"redirect_url": expected_redirect_url, "token": id_token},
    )
    assertRedirects(response, expected_logout_url, fetch_redirect_response=False)
    response = client.get(response.url)
    assert response.status_code == 302

    state = get_url_param_value(response.url, "state")
    post_logout_redirect_uri = f"http://testserver{reverse('pro_connect:logout_callback')}"
    assert response.url == add_url_params(
        constants.PRO_CONNECT_ENDPOINT_LOGOUT,
        {
            "id_token_hint": id_token,
            "state": state,
            "post_logout_redirect_uri": post_logout_redirect_uri,
        },
    )

    response = client.get(add_url_params(post_logout_redirect_uri, {"state": state}))
    assertRedirects(response, expected_redirect_url)
    return response


class ProConnectSetup:
    oidc_userinfo = OIDC_USERINFO
    oidc_userinfo_with_safir = OIDC_USERINFO_FT_WITH_SAFIR
    identity_provider = IdentityProvider.PRO_CONNECT
    session_key = constants.PRO_CONNECT_SESSION_KEY
    id_token = None  # Set when calling mock_oauth_dance and used in assert_and_mock_forced_logout

    def assertContainsButton(self, response):
        assertContains(response, 'class="proconnect-button"')

    @property
    def authorize_url(self):
        return reverse("pro_connect:authorize")

    @property
    def logout_url(self):
        return reverse("pro_connect:logout")

    def mock_oauth_dance(self, *args, **kwargs):
        response, id_token = mock_oauth_dance(*args, **kwargs)
        self.id_token = id_token
        return response

    def assert_and_mock_forced_logout(self, *args, **kwargs):
        assert self.id_token
        return assert_and_mock_forced_logout(*args, id_token=self.id_token, **kwargs)
