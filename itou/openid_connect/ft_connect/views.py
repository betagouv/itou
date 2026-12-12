import json
import logging

import httpx
import jwt
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.core.cache import cache
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import crypto
from django.utils.html import format_html
from django.utils.http import urlencode
from itoutils.urls import add_url_params

from itou.external_data.tasks import huey_import_user_ft_data
from itou.openid_connect.errors import redirect_with_error_sso_email_conflict_on_registration
from itou.openid_connect.ft_connect import constants
from itou.openid_connect.ft_connect.models import FranceTravailConnectState, FranceTravailConnectUserData
from itou.openid_connect.models import (
    EmailInUseException,
    InactiveUserException,
    InvalidKindException,
    MultipleSubSameEmailException,
    MultipleUsersFoundException,
)
from itou.openid_connect.utils import init_user_nir_from_session, login_with_session_data
from itou.users.enums import IdentityProvider
from itou.utils import constants as global_constants, triggers
from itou.utils.readonly import http_methods
from itou.utils.urls import get_absolute_url
from itou.utils.views import with_triggers_context


logger = logging.getLogger(__name__)


def _redirect_to_job_seeker_login_on_error(error_msg, request, extra_tags=""):
    messages.error(request, error_msg, extra_tags)
    return HttpResponseRedirect(reverse("account_login"))


FRANCE_TRAVAIL_CONNECT_KEY = "ft-connect-key"


def get_rsa_key():
    if key := cache.get(FRANCE_TRAVAIL_CONNECT_KEY):
        return key

    jwks = httpx.get(constants.FRANCETRAVAIL_CONNECT_ENDPOINT_JWKS, timeout=5)
    keys = jwks.json()["keys"]
    if len(keys) > 1:
        logger.error("More than one key in FranceTravail Connect JWKS")
    rsa256_keys = [key for key in keys if key["kty"] == "RSA"]
    if not rsa256_keys:
        raise ValueError("No RSA key found in FranceTravail Connect JWKS")
    key = rsa256_keys[0]
    cache.set(FRANCE_TRAVAIL_CONNECT_KEY, key, 24 * 60 * 60)
    return key


@login_not_required
def ft_connect_authorize(request):
    # The redirect_uri should be defined in the France Travail Connect settings to be allowed
    # NB: the integration platform allows "http://127.0.0.1:8000/ft_connect/callback"
    redirect_uri = get_absolute_url(reverse("ft_connect:callback"), host=request.get_host())
    nonce = crypto.get_random_string(12)
    state = FranceTravailConnectState.save_state(nonce=nonce)
    data = {
        "response_type": "code",
        "client_id": settings.API_ESD["KEY"],
        "redirect_uri": redirect_uri,
        "scope": constants.FRANCETRAVAIL_CONNECT_SCOPES,
        "state": state,
        "nonce": nonce,
        "realm": "/individu",  # France Travail Connect specificity
    }
    url = constants.FRANCETRAVAIL_CONNECT_ENDPOINT_AUTHORIZE
    return HttpResponseRedirect(f"{url}?{urlencode(data)}")


# This view expects a GET but is not readonly (it is likely to create/update an user):
# we need a transaction and a postgres context for our triggers
@login_not_required
@http_methods(db_write=["GET"])
@with_triggers_context(methods=["GET"])
def ft_connect_callback(request):
    code = request.GET.get("code")
    if code is None:
        error_msg = (
            f"{IdentityProvider.FT_CONNECT.label} n’a pas transmis le paramètre « code » "
            "nécessaire à votre authentification."
        )
        return _redirect_to_job_seeker_login_on_error(error_msg, request)

    state = request.GET.get("state")
    ft_state = FranceTravailConnectState.get_from_state(state)
    if not ft_state or not ft_state.is_valid():
        error_msg = (
            f"Le paramètre « state » fourni par {IdentityProvider.FT_CONNECT.label} et nécessaire à votre "
            "authentification n’est pas valide."
        )
        return _redirect_to_job_seeker_login_on_error(error_msg, request)

    redirect_uri = get_absolute_url(reverse("ft_connect:callback"), host=request.get_host())

    data = {
        "client_id": settings.API_ESD["KEY"],
        "client_secret": settings.API_ESD["SECRET"],
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }

    url = add_url_params(constants.FRANCETRAVAIL_CONNECT_ENDPOINT_TOKEN, {"realm": "/individu"})
    try:
        response = httpx.post(url, data=data, timeout=5)
        response.raise_for_status()
        if response.status_code not in [200, 201]:
            raise httpx.HTTPStatusError(
                f"Unexpected status code: {response.status_code}", request=response._request, response=response
            )
    except httpx.HTTPError:
        logger.error("FT Connect token request failed", exc_info=True)
        error_msg = (
            f"Impossible d'obtenir le jeton de {IdentityProvider.FT_CONNECT.label}. Réessayez dans quelques minutes."
        )
        return _redirect_to_job_seeker_login_on_error(error_msg, request)

    # Contains access_token, token_type, expires_in, id_token
    token_data = response.json()

    rsa_key = get_rsa_key()
    try:
        id_token_content = jwt.decode(
            token_data["id_token"],
            key=jwt.api_jwk.PyJWK(rsa_key).key,
            algorithms=["RS256"],
            audience=settings.API_ESD["KEY"],
            options={"verify_iat": False},
        )
    except jwt.PyJWTError as e:
        error_msg = f"Le jeton d’authentification de {IdentityProvider.FT_CONNECT.label} est invalide."
        logger.error("FT Connect id_token decode error: %s", e)
        return _redirect_to_job_seeker_login_on_error(error_msg, request)
    if id_token_content.get("nonce") != ft_state.nonce:
        error_msg = f"Le jeton d’authentification de {IdentityProvider.FT_CONNECT.label} est invalide."
        logger.error("FT Connect id_token nonce mismatch")
        return _redirect_to_job_seeker_login_on_error(error_msg, request)

    if not token_data or "access_token" not in token_data:
        error_msg = (
            f"Aucun champ « access_token » dans la réponse {IdentityProvider.FT_CONNECT.label}, "
            "impossible de vous authentifier"
        )
        return _redirect_to_job_seeker_login_on_error(error_msg, request)

    access_token = token_data["access_token"]

    # A token has been provided so it's time to fetch associated user infos
    # because the token is only valid for 5 seconds.
    url = constants.FRANCETRAVAIL_CONNECT_ENDPOINT_USERINFO

    try:
        response = httpx.get(
            url,
            params={"schema": "openid"},
            headers={"Authorization": "Bearer " + access_token},
            timeout=10,
        )
        response.raise_for_status()
        if response.status_code != 200:
            raise httpx.HTTPStatusError(
                f"Unexpected status code: {response.status_code}", request=response._request, response=response
            )
    except httpx.HTTPError:
        logger.error("FT Connect user info request failed", exc_info=True)
        error_msg = (
            f"Impossible d'obtenir les informations utilisateur de {IdentityProvider.FT_CONNECT.label}. "
            "Réessayez dans quelques minutes."
        )
        return _redirect_to_job_seeker_login_on_error(error_msg, request)

    try:
        user_data = json.loads(response.content)
    except json.decoder.JSONDecodeError:
        error_msg = "Impossible de décoder les informations utilisateur."
        return _redirect_to_job_seeker_login_on_error(error_msg, request)

    if "sub" not in user_data:
        # 'sub' is the unique identifier from {IdentityProvider.FT_CONNECT}, we need that to match a user later on
        error_msg = (
            f"Le paramètre « sub » n'a pas été retourné par {IdentityProvider.FT_CONNECT.label}. "
            "Il est nécessaire pour identifier un utilisateur."
        )
        logger.error(error_msg, exc_info=True)
        return _redirect_to_job_seeker_login_on_error(error_msg, request)

    try:
        ft_user_data = FranceTravailConnectUserData.from_user_info(user_data)
    except KeyError as e:
        if "email" in e.args:
            return HttpResponseRedirect(reverse("ft_connect:no_email"))
        messages.error(request, "Une erreur technique est survenue, impossible de vous connecter avec France Travail.")
        return HttpResponseRedirect(reverse("search:home"))

    try:
        # At this step, we can update the user's fields in DB and create a session if required
        user, _ = ft_user_data.create_or_update_user()
    except InactiveUserException as e:
        logger.info("FT Connect login attempt with inactive user: %s", e.user)
        return _redirect_to_job_seeker_login_on_error(
            e.format_message_html(IdentityProvider.FT_CONNECT), request=request
        )
    except InvalidKindException:
        messages.info(request, "Ce compte existe déjà, veuillez vous connecter.")
        return HttpResponseRedirect(reverse("account_login"))
    except MultipleSubSameEmailException as e:
        return _redirect_to_job_seeker_login_on_error(
            e.format_message_html(IdentityProvider.FT_CONNECT), request=request
        )
    except MultipleUsersFoundException as e:
        return _redirect_to_job_seeker_login_on_error(
            format_html(
                "Vous avez deux comptes sur la plateforme et nous détectons un conflit d'email : "
                "{} et {}. "
                "Veuillez vous rapprocher du support pour débloquer la situation en suivant "
                "<a href='{}'>ce lien</a>.",
                e.users[0].email,
                e.users[1].email,
                global_constants.ITOU_HELP_CENTER_URL,
            ),
            request=request,
        )
    except EmailInUseException as e:
        return redirect_with_error_sso_email_conflict_on_registration(
            request, e.user, IdentityProvider.FT_CONNECT.label
        )

    init_user_nir_from_session(request, user)

    # Fetch external data if birthdate or address is missing
    if not user.jobseeker_profile.birthdate or not user.address_on_one_line:
        triggers_context = triggers.get_current_context() or {}
        huey_import_user_ft_data(user=user, token=access_token, triggers_context=triggers_context)

    # Keep token_data["id_token"] to logout from France Travail Connect
    login_with_session_data(request, user, {constants.FRANCETRAVAIL_CONNECT_SESSION_TOKEN: token_data["id_token"]})

    next_url = reverse("dashboard:index")
    return HttpResponseRedirect(next_url)


@login_not_required
def ft_connect_no_email(request, template_name="account/ft_connect_no_email.html"):
    return render(request, template_name)


@login_not_required
def ft_connect_logout(request):
    id_token = request.GET.get("id_token")

    if not id_token:
        return JsonResponse({"message": "Le paramètre « id_token » est manquant."}, status=400)

    params = {
        "id_token_hint": id_token,
        "redirect_uri": get_absolute_url(reverse("search:home"), host=request.get_host()),
    }
    url = constants.FRANCETRAVAIL_CONNECT_ENDPOINT_LOGOUT
    complete_url = f"{url}?{urlencode(params)}"
    return HttpResponseRedirect(complete_url)
