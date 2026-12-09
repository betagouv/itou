from django.urls import reverse
from rest_framework.authtoken.models import Token

from itou.users.enums import IdentityProvider
from tests.users.factories import DEFAULT_PASSWORD, ProfessionalFactory


def test_token_auth_with_login_password(client, caplog):
    """Getting a token via login/password is deprecated since 2026-12-09."""
    user = ProfessionalFactory(with_password=True, identity_provider=IdentityProvider.DJANGO)
    response = client.post(reverse("v1:token-auth"), data={"username": user.email, "password": DEFAULT_PASSWORD})
    assert "login/mot de passe n’est plus autorisée" in response.text
    assert response.status_code == 400
    assert not Token.objects.exists()
    assert f"User {user.pk} still uses" in caplog.text


def test_token_auth_with_login_password_wrong_password(client, caplog):
    """Getting a token via login/password is deprecated since 2026-12-09."""
    user = ProfessionalFactory(with_password=True, identity_provider=IdentityProvider.DJANGO)
    response = client.post(
        reverse("v1:token-auth"), data={"username": user.email, "password": DEFAULT_PASSWORD + "_but_wrong"}
    )
    assert response.status_code == 400
    assert "login/mot de passe n’est plus autorisée" in response.text
    assert not Token.objects.exists()
    assert f"User {user.pk} still uses" not in caplog.text  # No need to log if it would have not worked


def test_token_auth_with_token(client):
    user = ProfessionalFactory()
    token = Token(user=user)
    assert Token.objects.count() == 0

    url = reverse("v1:token-auth")
    response = client.post(url, data={"username": "__token__", "password": token.key})
    assert response.status_code == 400

    token.save()
    response = client.post(url, data={"username": "__token__", "password": token.key})
    assert response.json() == {"token": token.key}

    # Don't crash on missing field
    response = client.post(url, data={"username": "__token__"})
    assert response.status_code == 400
