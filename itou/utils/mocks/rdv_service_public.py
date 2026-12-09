# Responses of RDV Service Public: Doorkeeper for /oauth/token, RDV-Solidarités blueprints for /api/v1/

RDV_SERVICE_PUBLIC_TOKEN_BODY = {
    "access_token": "access-token",
    "token_type": "Bearer",
    "expires_in": 7200,
    "refresh_token": "refresh-token",
    "scope": "write",
    "created_at": 1762938000,
}

RDV_SERVICE_PUBLIC_AGENT_BODY = {
    "agent": {
        "id": 42,
        "first_name": "Alice",
        "last_name": "Martin",
        "email": "alice.martin@example.com",
    },
}

RDV_SERVICE_PUBLIC_RDV_PLAN_BODY = {
    "rdv_plan": {
        "id": 1234,
        "user_id": 5678,
        "created_at": "2026-11-12T10:00:00.000+01:00",
        "updated_at": "2026-11-12T10:00:00.000+01:00",
        "url": "https://rdv-service-public.fake/agents/rdv_plans/1234",
        "rdv": None,
    },
}

RDV_SERVICE_PUBLIC_ORGANISATION_BODY = {
    "organisation": {
        "id": 812,
        "name": "ETTI Une nouvelle chance",
        "phone_number": "0102030405",
        "email": None,
        "website": None,
        "verticale": "rdv_mairie",
    },
}

RDV_SERVICE_PUBLIC_ORGANISATIONS_BODY = {
    "organisations": [RDV_SERVICE_PUBLIC_ORGANISATION_BODY["organisation"]],
    "meta": {"current_page": 1, "next_page": None, "prev_page": None, "total_pages": 1, "total_count": 1},
}

RDV_SERVICE_PUBLIC_MOTIF_BODY = {
    "id": 31,
    "name": "Entretien d'embauche",
    "location_type": "phone",
    "deleted_at": None,
    "bookable_publicly": False,
    "service_id": None,
    "organisation_id": 812,
    "collectif": False,
    "follow_up": False,
    "instruction_for_rdv": None,
    "bookable_by": "agents",
    "default_duration_in_min": 30,
    "min_public_booking_delay": 1800,
    "max_public_booking_delay": 7889238,
    "motif_category": None,
}

RDV_SERVICE_PUBLIC_LIEU_BODY = {
    "id": 57,
    "name": "ETTI Une nouvelle chance",
    "address": "1 rue de la Paix, 75002 Paris",
    "phone_number": None,
    "organisation_id": 812,
    "latitude": 48.8686,
    "longitude": 2.3314,
    "single_use": False,
}
