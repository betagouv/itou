import datetime

import pytest
from django.utils import timezone
from freezegun import freeze_time

from itou.rdv_service_public.models import OAuthToken
from itou.utils.apis.rdv_service_public import RdvServicePublicApiError, TokenData
from itou.utils.mocks.rdv_service_public import RDV_SERVICE_PUBLIC_TOKEN_BODY
from tests.rdv_service_public.factories import OAuthTokenFactory
from tests.users.factories import EmployerFactory


TOKEN_URL = "https://rdv-service-public.fake/oauth/token"


@pytest.fixture(autouse=True)
def rdvsp_settings(settings):
    settings.RDV_SERVICE_PUBLIC_BASE_URL = "https://rdv-service-public.fake"
    settings.RDV_SERVICE_PUBLIC_CLIENT_ID = "client-id"
    settings.RDV_SERVICE_PUBLIC_CLIENT_SECRET = "S3cr3t!"
    return settings


class TestGetFresh:
    def test_no_token(self, respx_mock):
        # The token of another user
        OAuthTokenFactory()
        assert OAuthToken.get_fresh(EmployerFactory()) is None

    def test_valid_token(self, respx_mock):
        token = OAuthTokenFactory(expires_at=timezone.now() + datetime.timedelta(minutes=2))

        fresh_token = OAuthToken.get_fresh(token.user)
        assert fresh_token == token
        assert fresh_token.access_token == token.access_token

    @freeze_time("2026-11-18 10:00")
    def test_refresh(self, respx_mock):
        token = OAuthTokenFactory(
            refresh_token="old-refresh-token",
            expires_at=timezone.now() + datetime.timedelta(seconds=30),
        )
        respx_mock.post(
            TOKEN_URL,
            data={
                "client_id": "client-id",
                "client_secret": "S3cr3t!",
                "grant_type": "refresh_token",
                "refresh_token": "old-refresh-token",
            },
        ).respond(200, json=RDV_SERVICE_PUBLIC_TOKEN_BODY)

        assert OAuthToken.get_fresh(token.user).access_token == "access-token"
        token.refresh_from_db()
        assert token.access_token == "access-token"
        assert token.refresh_token == "refresh-token"
        assert token.expires_at == datetime.datetime(2026, 11, 18, 12, 0, tzinfo=datetime.UTC)

    def test_refused(self, respx_mock):
        token = OAuthTokenFactory(expires_at=timezone.now())
        respx_mock.post(TOKEN_URL).respond(400, json={"error": "invalid_grant"})

        assert OAuthToken.get_fresh(token.user) is None
        assert not OAuthToken.objects.exists()

    def test_rdv_service_public_unavailable(self, respx_mock):
        token = OAuthTokenFactory(refresh_token="refresh-token", expires_at=timezone.now())
        respx_mock.post(TOKEN_URL).respond(500)

        with pytest.raises(RdvServicePublicApiError):
            OAuthToken.get_fresh(token.user)
        # The token is kept, to be refreshed once RDV Service Public is back
        token.refresh_from_db()
        assert token.refresh_token == "refresh-token"


class TestSaveForUser:
    def test_existing_token_keeps_its_agent_id(self):
        token = OAuthTokenFactory(rdv_service_public_agent_id=42)

        token_data = TokenData(access_token="new-access-token", refresh_token="new-refresh-token", expires_in=7200)
        OAuthToken.save_for_user(token.user, token_data, agent_id=43)
        token.refresh_from_db()
        assert token.access_token == "new-access-token"
        assert token.refresh_token == "new-refresh-token"
        assert token.rdv_service_public_agent_id == 42
