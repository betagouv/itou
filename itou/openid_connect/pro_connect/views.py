import dataclasses
import json
import logging

import httpx
import jwt
from allauth.account.adapter import get_adapter
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_not_required
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils import crypto
from django.utils.html import format_html
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django_otp import login as otp_login
from itoutils.urls import add_url_params

from itou.openid_connect.errors import redirect_with_error_sso_email_conflict_on_registration
from itou.openid_connect.models import (
    EmailInUseException,
    InactiveUserException,
    InvalidKindException,
    MultipleUsersFoundException,
    RegisterForbiddenException,
)
from itou.openid_connect.pro_connect import constants
from itou.openid_connect.pro_connect.enums import ProConnectChannel
from itou.openid_connect.pro_connect.models import (
    ProConnectAuthentication,
    ProConnectState,
    ProConnectUserData,
)
from itou.otp.models import ItouTOTPDevice
from itou.otp.signals import user_logged_in_with_2fa
from itou.otp.utils import create_placeholder_for_external_totp_device
from itou.prescribers.models import PrescriberOrganization
from itou.users.enums import IdentityProvider
from itou.users.models import User
from itou.utils import constants as global_constants
from itou.utils.brand import product_name
from itou.utils.readonly import http_methods
from itou.utils.urls import get_absolute_url, get_safe_url, get_zendesk_form_url
from itou.utils.views import with_triggers_context
from itou.www.invitations_views.helpers import accept_all_pending_invitations


logger = logging.getLogger(__name__)


@dataclasses.dataclass
class ProConnectStateData:
    previous_url: str | None = None
    next_url: str | None = None
    user_email: str | None = None
    # Tells us where did the user came from so that we can adapt
    # error messages in the callback view.
    channel: str | None = None


def _redirect_to_login_page_on_error(error_msg=None, request=None):
    if request:
        messages.error(request, "Une erreur technique est survenue. Merci de recommencer.")
    if error_msg:
        logger.error(error_msg, exc_info=True)
    return HttpResponseRedirect(reverse("search:home"))


def _generate_pro_params_from_session(pc_data, host):
    redirect_uri = get_absolute_url(reverse("pro_connect:callback"), host=host)
    nonce = crypto.get_random_string(length=12)
    state = ProConnectState.save_state(data=pc_data, nonce=nonce)
    data = {
        "response_type": "code",
        "client_id": constants.PRO_CONNECT_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "acr_values": "eidas1",
        "scope": constants.PRO_CONNECT_SCOPES,
        "state": state,
        "nonce": nonce,
    }
    data.update(
        {
            "claims": json.dumps(
                {
                    "id_token": {
                        # Ask ProConnect to return the `amr` claim, which
                        # tells us which authentication methods have been
                        # used.
                        "amr": {"essential": True},
                        # Request the use of 2FA _if possible_. Until all
                        # identity providers implement 2FA, we must NOT
                        # mention `"essential": True`. If we do, we'll get
                        # an error in `pro_connect_callback` (missing
                        # "code" ) that says that the requested ACRs could
                        # not be satisfied.
                        "acr": {
                            "essential": False,
                            "values": [
                                "eidas2",
                                "eidas3",
                            ],
                        },
                    },
                }
            )
        }
    )

    if pc_data.get("channel") == ProConnectChannel.MAP_CONSEILLER:
        data["idp_hint"] = constants.PRO_CONNECT_FT_IDP_HINT
    if user_email := pc_data.get("user_email"):
        data["login_hint"] = user_email
    return data


def _add_user_kind_error_message(request, existing_user):
    messages.error(
        request,
        format_html(
            "Un compte {} existe déjà avec cette adresse e-mail. "
            "Vous devez créer un compte ProConnect avec une autre adresse e-mail pour "
            "devenir professionnel sur la plateforme. Besoin d'aide ? "
            "<a href='{}' target='_blank'>Contactez-nous</a>.",
            existing_user.get_kind_display(),
            get_zendesk_form_url(request),
        ),
    )


@login_not_required
def pro_connect_authorize(request):
    # Start a new session.
    previous_url = get_safe_url(request, "previous_url", fallback_url=reverse("search:home"))
    next_url = request.GET.get("next_url")
    if next_url and not url_has_allowed_host_and_scheme(next_url, settings.ALLOWED_HOSTS, request.is_secure()):
        return _redirect_to_login_page_on_error(error_msg="Forbidden external url")

    pc_data = ProConnectStateData(previous_url=previous_url, next_url=next_url)

    if channel := request.GET.get("channel"):
        pc_data.channel = channel

    if user_email := request.GET.get("user_email"):
        pc_data.user_email = user_email

    data = _generate_pro_params_from_session(dataclasses.asdict(pc_data), request.get_host())

    base_url = constants.PRO_CONNECT_ENDPOINT_AUTHORIZE
    return HttpResponseRedirect(f"{base_url}?{urlencode(data)}")


def _get_token(request, code):
    # Retrieve token from ProConnect
    token_redirect_uri = get_absolute_url(reverse("pro_connect:callback"), host=request.get_host())
    data = {
        "client_id": constants.PRO_CONNECT_CLIENT_ID,
        "client_secret": constants.PRO_CONNECT_CLIENT_SECRET,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": token_redirect_uri,
    }
    response = httpx.post(
        constants.PRO_CONNECT_ENDPOINT_TOKEN,
        data=data,
        timeout=constants.PRO_CONNECT_TIMEOUT,
    )
    # Contains access_token, token_type, expires_in, id_token
    if response.status_code != 200:
        if response.status_code == 400:
            try:
                content = response.json()
            except json.decoder.JSONDecodeError, UnicodeDecodeError:
                content = response.text
            logger.warning(
                "Bad request in pro_connect_callback",
                extra={
                    "error": content,
                },
            )
        return None, _redirect_to_login_page_on_error(error_msg="Impossible to get token.", request=request)
    return response.json(), None


def _decode_token(token):
    return jwt.decode(
        token,
        key=constants.PRO_CONNECT_CLIENT_SECRET,
        algorithms=["HS256"],
        audience=constants.PRO_CONNECT_CLIENT_ID,
        # TODO: Remove once https://github.com/jpadilla/pyjwt/issues/939 is fixed
        options={"verify_iat": False},
    )


def _get_user_info(request, access_token):
    response = httpx.get(
        constants.PRO_CONNECT_ENDPOINT_USERINFO,
        params={"schema": "openid"},
        headers={"Authorization": "Bearer " + access_token},
        timeout=constants.PRO_CONNECT_TIMEOUT,
    )
    if response.status_code != 200:
        return None, _redirect_to_login_page_on_error(error_msg="Impossible to get user infos.", request=request)
    return _decode_token(response.content), None


# This view expects a GET but is not readonly (it is likely to create/update an user):
# we need a transaction and a postgres context for our triggers
@login_not_required
@http_methods(db_write=["GET"])
@with_triggers_context(methods=["GET"])
def pro_connect_callback(request):
    code = request.GET.get("code")
    state = request.GET.get("state")
    if code is None or state is None:
        logger.warning(
            "Missing code or state in pro_connect_callback",
            extra={
                "error": request.GET.get("error"),
                "error_description": request.GET.get("error_description"),
            },
        )
        return _redirect_to_login_page_on_error(error_msg="Missing code or state.", request=request)

    # Check if state is valid and session exists
    pro_connect_state = ProConnectState.get_from_state(state)
    if pro_connect_state is None or not pro_connect_state.is_valid():
        return _redirect_to_login_page_on_error(request=request)

    # Get access token now to have more data in sentry
    token_data, error_redirection = _get_token(request, code)
    if error_redirection:
        return error_redirection
    access_token = token_data.get("access_token")
    if not access_token:
        return _redirect_to_login_page_on_error(error_msg="Access token field missing.", request=request)

    # Decode id_token and check nonce
    try:
        id_token_data = _decode_token(token_data["id_token"])
    except jwt.InvalidTokenError:
        return _redirect_to_login_page_on_error(error_msg="ProConnect unable to decode id_token ", request=request)
    if id_token_data.get("nonce") != pro_connect_state.nonce:
        return _redirect_to_login_page_on_error(error_msg="ProConnect id_token nonce mismatch", request=request)
    amr = id_token_data.get("amr") or ()
    acr = id_token_data.get("acr")

    # A token has been provided so it's time to fetch associated user infos
    # because the token is only valid for 5 seconds.
    # We don't really need to access user_info since all we need is already in the access_token.
    # Should we remove this ?
    user_data, error_redirection = _get_user_info(request, access_token)
    if error_redirection:
        return error_redirection
    idp_id = user_data.get("idp_id", "")

    if "sub" not in user_data:
        # 'sub' is the unique identifier from ProConnect, we need that to match a user later on.
        return _redirect_to_login_page_on_error(error_msg="Sub parameter error.", request=request)

    is_successful = True
    pc_user_data = ProConnectUserData.from_user_info(user_data)
    pc_session_email = pro_connect_state.data.get("user_email")

    if pc_session_email and pc_session_email.lower() != pc_user_data.email.lower():
        if pro_connect_state.data["channel"] == ProConnectChannel.INVITATION:
            error = (
                "L’adresse e-mail que vous avez utilisée pour vous connecter avec ProConnect "
                f"({pc_user_data.email}) "
                f"ne correspond pas à l’adresse e-mail de l’invitation ({pc_session_email})."
            )
        else:
            error = (
                "L’adresse e-mail que vous avez utilisée pour vous connecter avec ProConnect "
                f"({pc_user_data.email}) "
                f"est différente de celle que vous avez indiquée précédemment ({pc_session_email})."
            )
        messages.error(request, error)
        is_successful = False

    try:
        user, _ = pc_user_data.create_or_update_user(
            login_only=pro_connect_state.data["channel"] == ProConnectChannel.NEXUS,
        )
    except InactiveUserException as e:
        logger.info("ProConnect login attempt with inactive user: %s", e.user)
        messages.error(request, e.format_message_html(IdentityProvider.PRO_CONNECT))
        is_successful = False
    except InvalidKindException:
        existing_user = User.objects.get(email=user_data["email"])
        _add_user_kind_error_message(request, existing_user)
        is_successful = False
    except EmailInUseException as e:
        return redirect_with_error_sso_email_conflict_on_registration(
            request, e.user, IdentityProvider.PRO_CONNECT.label
        )
    except MultipleUsersFoundException as e:
        # Here we have a user trying to update his email, but with an already existing email
        # let him login, but display a message because we didn't update his email
        messages.error(
            request,
            format_html(
                "L'adresse e-mail que nous a transmis ProConnect est différente de celle qui est enregistrée "
                "sur la plateforme des emplois, et est déjà associé à un autre compte. "
                "Nous n'avons donc pas pu mettre à jour {} en {}. "
                "Veuillez vous rapprocher du support pour débloquer la situation en suivant "
                "<a href='{}'>ce lien</a>.",
                e.users[0].email,
                e.users[1].email,
                global_constants.ITOU_HELP_CENTER_URL,
            ),
        )
        user = e.users[0]
    except RegisterForbiddenException:
        messages.error(
            request,
            format_html(
                "Vous n'avez pas encore de compte avec cette adresse e-mail. "
                "Pour utiliser ce service, merci de vous créer un compte sur "
                "<a href='{}'>{}</a>",
                reverse("signup:choose_user_kind"),
                product_name(),
            ),
        )
        return HttpResponseRedirect(pro_connect_state.data["previous_url"])

    if not is_successful:
        logout_url_params = {
            "redirect_url": pro_connect_state.data["previous_url"],
            "token": token_data["id_token"],
        }
        next_url = f"{reverse('pro_connect:logout')}?{urlencode(logout_url_params)}"
        return HttpResponseRedirect(next_url)

    # Only stored once the login succeeded, so that a failed login doesn't overwrite the data of the current session
    request.session[constants.PRO_CONNECT_SESSION_KEY] = {
        # "token" is stored for logout purposes:
        "token": token_data["id_token"],
        # idp_id, amr, and acr are stored for the audit trail:
        "pro_connect_idp_id": idp_id,
        "amr": amr,
        "acr": acr,
    }

    code_safir_pole_emploi = user_data.get("custom", {}).get("structureTravail")
    # Run at every login, but only adds agents who aren't active members of their structure yet
    if user.is_professional and code_safir_pole_emploi:
        # TODO: Enforce the IdP check, by refusing the claim instead of only logging it.
        # Until then, a `structureTravail` claim sent by another identity provider is accepted on purpose,
        # as a temporary weakness: refusing it right away could stop adding France Travail agents to their
        # structure if ProConnect doesn't send the expected `idp_id` for all of them.
        if idp_id != constants.PRO_CONNECT_FT_IDP_HINT:
            logger.error(
                "ProConnect sent a structureTravail claim from another identity provider than France Travail",
                extra={"idp_id": idp_id, "user_id": user.pk},
            )
        try:
            organization = pc_user_data.join_org(user=user, safir=code_safir_pole_emploi)
        except PrescriberOrganization.DoesNotExist:
            messages.warning(
                request,
                format_html(
                    "L’agence indiquée par NEPTUNE (code SAFIR {}) n’est pas référencée dans notre service. "
                    "Cela arrive quand vous appartenez à un Point Relais mais que vous êtes rattaché à une agence "
                    "mère sur la plateforme des emplois. "
                    "Dans ce cas, <a href='{}'>saisissez le code SAFIR de votre agence mère</a> "
                    "pour demander à l’un de ses membres de vous inviter. "
                    "Si vous pensez qu’il y a une erreur, vérifiez que le code SAFIR est le bon "
                    "puis <a href='{}'>contactez le support</a> en indiquant le code SAFIR.",
                    code_safir_pole_emploi,
                    reverse("signup:prescriber_search_ft_org"),
                    global_constants.ITOU_HELP_CENTER_URL,
                ),
            )
        else:
            if organization is not None:
                messages.success(
                    request,
                    f"Votre compte a été rattaché à « {organization.display_name} », "
                    "la structure France Travail indiquée par ProConnect.",
                )

    ProConnectAuthentication.objects.create(
        user_public_id=user.public_id,
        amr=amr,
        idp_id=idp_id,
    )

    if not amr:
        # According to ProConnect documentation, the AMR should be
        # returned... but it's not always the case. We can report
        # these cases to ProConnect.
        logger.warning(
            "Pro Connect did not return AMR for user=%s, idp_id=%s",
            user.id,
            idp_id,
        )

    login(request, user)

    mfa_allowlisted_idp = idp_id in settings.PRO_CONNECT_MFA_IDENTITY_PROVIDER_ALLOWLIST
    if "mfa" in amr:
        if mfa_allowlisted_idp:
            # We should be able to remove the identity provider from
            # the allowlist.
            # This is NOT an error. But that case should be rare and
            # we are likely to forget to look for it in logs. Logging
            # as an error sends it to Sentry, where we _will_ notice
            # it.
            logger.error(
                "Allowlisted identity provider now sends `amr` claim "
                "(not an error: config should be fixed, see comments in code)",
                {"idp_id": idp_id},
            )
        if ItouTOTPDevice.objects.filter(user=user, disabled_at=None).exists():
            # We probably could remove the user's ItouTOTPDevice
            # object(s), since they will not be used anymore (as long
            # as the identity provider enforces MFA).
            logger.info(
                "Identity provider now supports MFA, internal TOTP could be deleted",
                {"idp_id": idp_id, "user_id": user.id},
            )
    if "mfa" in amr or mfa_allowlisted_idp:
        logger.info(
            "User authenticated through ProConnect with MFA, sidestep from our own MFA",
            extra={"idp_id": idp_id, "mfa_allowlisted_idp": mfa_allowlisted_idp},
        )
        otp_login(request, create_placeholder_for_external_totp_device(user))
        user_logged_in_with_2fa.send(sender=pro_connect_callback, request=request, user=user)

    accept_all_pending_invitations(request)

    next_url = pro_connect_state.data["next_url"] or get_adapter(request).get_login_redirect_url(request)
    return HttpResponseRedirect(next_url)


@login_not_required
def pro_connect_logout(request):
    token = request.GET.get("token")
    post_logout_redirect_url = reverse("pro_connect:logout_callback")
    redirect_url = get_safe_url(request, "redirect_url", fallback_url=reverse("search:home"))

    logout_state = ProConnectState.save_state(data={"redirect_url": redirect_url})

    params = {
        "id_token_hint": token,
        "state": logout_state,
        "post_logout_redirect_uri": get_absolute_url(post_logout_redirect_url, host=request.get_host()),
    }
    complete_url = add_url_params(constants.PRO_CONNECT_ENDPOINT_LOGOUT, params)
    return HttpResponseRedirect(complete_url)


@login_not_required
def pro_connect_logout_callback(request):
    state = request.GET.get("state")
    if state is None:
        return _redirect_to_login_page_on_error(error_msg="Missing state.", request=request)

    # Check if state is valid and session exists
    pro_connect_state = ProConnectState.get_from_state(state)
    if pro_connect_state is None or not pro_connect_state.is_valid():
        return _redirect_to_login_page_on_error(request=request)

    return HttpResponseRedirect(pro_connect_state.data["redirect_url"])
