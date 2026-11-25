import logging
from http import HTTPStatus

from django.db import transaction

from itou.companies.models import Company
from itou.rdv_service_public.models import OAuthToken
from itou.utils.apis.rdv_service_public import (
    RdvServicePublicApiClient,
    RdvServicePublicApiError,
    RdvServicePublicInvalidTokenError,
    RdvServicePublicRequestRefusedError,
)


logger = logging.getLogger(__name__)

DEFAULT_MOTIFS = {
    "entretien-embauche": {
        "name": "Entretien d'embauche",
        "location_type": "public_office",
        "default_duration_in_min": 45,
        "color": "#99CC99",
        "bookable_by": "agents_and_prescripteurs_and_invited_users",
    },
    "information-collective": {
        "name": "Information collective",
        "location_type": "public_office",
        "collectif": True,
        "default_duration_in_min": 45,
        "color": "#6A6AF4",
        "bookable_by": "agents_and_prescripteurs_and_invited_users",
    },
    "entretien-accompagnement": {
        "name": "Entretien d'accompagnement",
        "location_type": "public_office",
        "default_duration_in_min": 45,
        "color": "#E4794A",
        "bookable_by": "agents_and_prescripteurs_and_invited_users",
    },
}


class CannotCreateOrganisationError(Exception):
    """The employer already has a space in RDV Service Public."""


class CannotJoinOrganisationError(Exception):
    """No member of the company can add the employer to its organisation."""


def is_organisation_set_up(company, api_client):
    """Whether the company has an organisation of which the owner of the token is a member."""
    return (
        company.rdv_service_public_organisation_id is not None
        and company.rdv_service_public_organisation_id in api_client.get_organisation_ids()
    )


def ensure_organisation_is_set_up(company, employer, api_client):
    """Check that the organisation of the company is set up with the employer as a member, or create it."""
    # durable=True raises an error if this block is nested in a transaction, which would delay the commit.
    with transaction.atomic(durable=True):
        # Otherwise two employers proposing an appointment at the same time would create two organisations
        company = Company.unfiltered_objects.select_for_update().get(pk=company.pk)
        agent_organisation_ids = api_client.get_organisation_ids()
        must_create_organisation = company.rdv_service_public_organisation_id is None
        if must_create_organisation:
            if agent_organisation_ids:
                raise CannotCreateOrganisationError
            organisation = _create_organisation(company, api_client)
            company.rdv_service_public_organisation_id = organisation["id"]
            company.save(update_fields=["rdv_service_public_organisation_id", "updated_at"])
    if must_create_organisation:
        _create_default_motifs_and_lieu(company, company.rdv_service_public_organisation_id, api_client)
    elif company.rdv_service_public_organisation_id not in agent_organisation_ids:
        _add_employer_to_organisation(company, employer)


def _create_organisation(company, api_client):
    organisation_attributes = {"name": company.display_name, "phone_number": company.phone, "email": company.email}
    try:
        return api_client.create_organisation(
            external_id=str(company.uid), organisation_attributes=organisation_attributes
        )
    except RdvServicePublicRequestRefusedError as exc:
        # The phone number is free text in Les Emplois, RDV Service Public checks it
        if company.phone and "phone_number" in exc.invalid_fields:
            return api_client.create_organisation(
                external_id=str(company.uid), organisation_attributes={**organisation_attributes, "phone_number": ""}
            )
        raise


def _create_default_motifs_and_lieu(company, organisation_id, api_client):
    try:
        for external_id_prefix, motif_attributes in DEFAULT_MOTIFS.items():
            api_client.create_motif(
                external_id=f"{external_id_prefix}-{company.uid}",
                motif_attributes={**motif_attributes, "organisation_id": organisation_id},
            )
        if company.address_on_one_line and company.coords:
            api_client.create_lieu(
                external_id=str(company.uid),
                lieu_attributes={
                    "organisation_id": organisation_id,
                    "name": company.display_name,
                    "address": company.address_on_one_line,
                    "latitude": company.latitude,
                    "longitude": company.longitude,
                },
            )
    except RdvServicePublicApiError:
        # Not blocking: as admins of the organisation, employers can create them in RDV Service Public
        logger.exception("Error creating the default motifs and lieu in RDV Service Public")


def _add_employer_to_organisation(company, employer):
    """With the token of another active member of the company, if they are an admin of the organisation."""
    tokens = (
        OAuthToken.objects.filter(user__in=company.active_members)
        .exclude(user=employer)
        .select_related("user")
        .order_by("-updated_at")
    )
    for token in tokens:
        try:
            if token.needs_refresh:
                token = OAuthToken.get_fresh(token.user)
                if token is None:
                    continue  # Refresh refused: get_fresh() deleted the token
            RdvServicePublicApiClient(token.access_token).add_agent_to_organisation(
                email=employer.email, organisation_id=company.rdv_service_public_organisation_id
            )
            return
        except RdvServicePublicInvalidTokenError:
            token.delete()
        except RdvServicePublicRequestRefusedError as exc:
            # 403: this colleague isn't an admin of the organisation, or not even a member, so try the next one.
            # Otherwise raise.
            if exc.response_code != HTTPStatus.FORBIDDEN:
                raise
    logger.error("No member of the company %s can add an employer to its organisation", company.pk)
    raise CannotJoinOrganisationError
