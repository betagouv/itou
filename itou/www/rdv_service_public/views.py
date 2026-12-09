import logging

from django.contrib import messages
from django.db import transaction
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.crypto import constant_time_compare, get_random_string
from django.views.decorators.http import require_GET, require_POST

from itou.job_applications.models import JobApplication
from itou.rdv_service_public.models import AppointmentProposal, OAuthToken
from itou.rdv_service_public.utils import (
    CannotCreateOrganisationError,
    CannotJoinOrganisationError,
    ensure_organisation_is_set_up,
    is_organisation_set_up,
)
from itou.utils.apis.rdv_service_public import (
    RdvServicePublicApiClient,
    RdvServicePublicApiError,
    RdvServicePublicInvalidTokenError,
    RdvServicePublicOAuthClient,
    RdvServicePublicRequestRefusedError,
)
from itou.utils.auth import check_request
from itou.utils.brand import product_name
from itou.utils.urls import get_absolute_url


logger = logging.getLogger(__name__)

OAUTH_SESSION_KEY = "rdv_service_public_oauth"
PENDING_APPOINTMENT_PROPOSAL_SESSION_KEY = "rdv_service_public_pending_appointment_proposal"
TECHNICAL_ERROR_MESSAGE = "Une erreur technique est survenue. Merci de recommencer."
UNAVAILABLE_MESSAGE = "RDV Service Public est momentanément indisponible. Merci de réessayer plus tard."
REQUEST_FAILED_MESSAGE = "Votre demande n’a pas pu aboutir."


def _get_job_application(request, job_application_id):
    return get_object_or_404(
        JobApplication.objects.is_active_company_member(request.user)
        .filter(to_company__allow_rdv_service_public=True)
        .select_related("job_seeker", "to_company"),
        pk=job_application_id,
    )


def _get_job_application_path(job_application):
    return reverse("apply:details_for_company", kwargs={"job_application_id": job_application.pk})


def _get_redirect_uri(request):
    return get_absolute_url(reverse("rdv_service_public:oauth_callback"), host=request.get_host())


def _redirect_with_error(request, job_application, message):
    messages.error(request, message)
    return HttpResponseRedirect(_get_job_application_path(job_application))


def _get_error_message(exc):
    if isinstance(exc, RdvServicePublicRequestRefusedError):
        return REQUEST_FAILED_MESSAGE
    return UNAVAILABLE_MESSAGE


def _redirect_after_api_error(request, job_application, exc):
    if isinstance(exc, RdvServicePublicInvalidTokenError):
        # The user revoked the access in RDV Service Public: the next attempt links the account again
        OAuthToken.objects.filter(user=request.user).delete()
        return _redirect_with_error(
            request,
            job_application,
            "Votre connexion à RDV Service Public n’est plus valide. Merci de recommencer.",
        )
    logger.exception("Error proposing an appointment in RDV Service Public")
    return _redirect_with_error(request, job_application, _get_error_message(exc))


def _redirect_to_rdv_service_public_login(request, job_application):
    state = get_random_string(32)
    request.session[OAUTH_SESSION_KEY] = {"state": state, "job_application_id": str(job_application.pk)}
    authorize_url = RdvServicePublicOAuthClient().get_authorize_url(
        redirect_uri=_get_redirect_uri(request), state=state
    )
    return HttpResponseRedirect(authorize_url)


def _redirect_to_preparation(request, job_application):
    # In the session rather than in the URL: otherwise, a malicious link could create an appointment proposal
    request.session[PENDING_APPOINTMENT_PROPOSAL_SESSION_KEY] = str(job_application.pk)
    return HttpResponseRedirect(reverse("rdv_service_public:prepare_and_propose_appointment"))


def _propose_appointment(request, job_application, api_client):
    job_seeker = job_application.job_seeker
    company = job_application.to_company
    job_application_url = get_absolute_url(_get_job_application_path(job_application))
    try:
        rdv_plan = api_client.create_rdv_plan(
            user={
                # A single RDV Service Public user per job seeker and company
                "external_id": f"{job_seeker.public_id}-{company.uid}",
                "first_name": job_seeker.first_name,
                "last_name": job_seeker.last_name,
                "email": job_seeker.email,
                "phone_number": job_seeker.phone,
                "address": job_seeker.address_on_one_line,
            },
            return_url=job_application_url,
            dossier_url=job_application_url,
        )
    except RdvServicePublicApiError as exc:
        if isinstance(exc, RdvServicePublicRequestRefusedError) and "phone_number" in exc.invalid_fields:
            # The phone number is free text in Les Emplois, RDV Service Public checks it
            return _redirect_with_error(
                request,
                job_application,
                "RDV Service Public n’accepte pas le numéro de téléphone du candidat. Corrigez-le, puis recommencez.",
            )
        return _redirect_after_api_error(request, job_application, exc)

    AppointmentProposal.objects.create(
        company=company,
        job_seeker=job_seeker,
        created_by=request.user,
        rdv_service_public_plan_id=rdv_plan.id,
        rdv_service_public_user_id=rdv_plan.user_id,
    )
    return HttpResponseRedirect(rdv_plan.url)


def _set_up_organisation_and_propose_appointment(request, job_application, api_client):
    """Outside of any transaction, so that the organisation and the refreshed tokens of colleagues are recorded
    even if the proposal fails."""
    company = job_application.to_company
    try:
        ensure_organisation_is_set_up(company, request.user, api_client)
    except CannotCreateOrganisationError:
        return _redirect_with_error(
            request,
            job_application,
            "Vous utilisez déjà RDV Service Public pour une autre structure. "
            f"Pour ouvrir l’espace de {company.display_name}, un collègue qui n’a pas encore de compte "
            "RDV Service Public doit proposer le premier rendez-vous.",
        )
    except CannotJoinOrganisationError:
        return _redirect_with_error(
            request,
            job_application,
            "Nous ne pouvons pas vous ajouter à l’espace RDV Service Public de votre structure. "
            "Demandez à un collègue qui l’utilise de vous y ajouter depuis RDV Service Public, "
            "ou contactez le support.",
        )
    except RdvServicePublicApiError as exc:
        return _redirect_after_api_error(request, job_application, exc)
    with transaction.atomic():
        return _propose_appointment(request, job_application, api_client)


@check_request(lambda request: request.from_employer)
@require_POST
def propose_appointment(request, job_application_id):
    job_application = _get_job_application(request, job_application_id)
    if not job_application.job_seeker.email:
        # RDV Service Public sends invitations by email only
        return _redirect_with_error(
            request,
            job_application,
            "Le candidat doit avoir une adresse e-mail pour que vous puissiez lui proposer un rendez-vous.",
        )

    token = OAuthToken.objects.filter(user=request.user).first()
    if token is None:
        return _redirect_to_rdv_service_public_login(request, job_application)
    if token.needs_refresh:
        return _redirect_to_preparation(request, job_application)

    api_client = RdvServicePublicApiClient(token.access_token)
    try:
        organisation_is_set_up = is_organisation_set_up(job_application.to_company, api_client)
    except RdvServicePublicApiError as exc:
        return _redirect_after_api_error(request, job_application, exc)
    if not organisation_is_set_up:
        return _redirect_to_preparation(request, job_application)
    return _propose_appointment(request, job_application, api_client)


@transaction.non_atomic_requests  # The token and the organisation must be committed even if the proposal fails
@check_request(lambda request: request.from_employer)
@require_GET
def prepare_and_propose_appointment(request):
    job_application_id = request.session.pop(PENDING_APPOINTMENT_PROPOSAL_SESSION_KEY, None)
    if job_application_id is None:
        messages.error(request, TECHNICAL_ERROR_MESSAGE)
        return HttpResponseRedirect(reverse("dashboard:index"))
    job_application = _get_job_application(request, job_application_id)

    try:
        token = OAuthToken.get_fresh(request.user)
    except RdvServicePublicApiError as exc:
        logger.exception("Error refreshing a RDV Service Public token")
        return _redirect_with_error(request, job_application, _get_error_message(exc))
    if token is None:
        return _redirect_to_rdv_service_public_login(request, job_application)
    return _set_up_organisation_and_propose_appointment(
        request, job_application, RdvServicePublicApiClient(token.access_token)
    )


@transaction.non_atomic_requests  # The token and the organisation must be committed even if the proposal fails
@check_request(lambda request: request.from_employer)
@require_GET
def oauth_callback(request):
    oauth_session = request.session.pop(OAUTH_SESSION_KEY, None)
    if not oauth_session or not constant_time_compare(request.GET.get("state", ""), oauth_session["state"]):
        messages.error(request, TECHNICAL_ERROR_MESSAGE)
        return HttpResponseRedirect(reverse("dashboard:index"))
    job_application = _get_job_application(request, oauth_session["job_application_id"])

    if error := request.GET.get("error"):
        if error == "access_denied":
            return _redirect_with_error(
                request,
                job_application,
                f"Vous devez autoriser {product_name()} à accéder à RDV Service Public pour proposer un rendez-vous.",
            )
        logger.error("RDV Service Public authorization failed: %s", error)
        return _redirect_with_error(request, job_application, UNAVAILABLE_MESSAGE)

    try:
        code = request.GET["code"]
    except KeyError:
        logger.error("RDV Service Public authorization returned no code")
        return _redirect_with_error(request, job_application, TECHNICAL_ERROR_MESSAGE)

    try:
        token_data = RdvServicePublicOAuthClient().get_token(code=code, redirect_uri=_get_redirect_uri(request))
        api_client = RdvServicePublicApiClient(token_data.access_token)
        agent = api_client.get_me()
    except RdvServicePublicApiError as exc:
        logger.exception("Error linking a RDV Service Public account")
        return _redirect_with_error(request, job_application, _get_error_message(exc))

    # The token is for the account logged in to RDV Service Public in this browser, which may not be the user's
    if agent.email.lower() != request.user.email.lower():
        return _redirect_with_error(
            request,
            job_application,
            f"Vous êtes connecté à RDV Service Public avec le compte {agent.email}. "
            "Déconnectez-vous de RDV Service Public, puis recommencez.",
        )

    OAuthToken.save_for_user(request.user, token_data, agent_id=agent.id)
    return _set_up_organisation_and_propose_appointment(request, job_application, api_client)
