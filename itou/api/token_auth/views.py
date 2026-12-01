import logging

from rest_framework import serializers
from rest_framework.authtoken import views as drf_authtoken_views
from rest_framework.authtoken.models import Token
from rest_framework.authtoken.serializers import AuthTokenSerializer
from rest_framework.response import Response
from rest_framework.serializers import ValidationError

from itou.api import AUTH_TOKEN_EXPLANATION_TEXT
from itou.utils.auth import LoginNotRequiredMixin


logger = logging.getLogger(__name__)


TOKEN_ID_STR = "__token__"


class ItouAuthTokenSerializer(AuthTokenSerializer):
    def validate(self, attrs):
        attrs = super().validate(attrs)
        user = attrs["user"]
        if user.has_sso_provider:
            msg = "Ce compte ne peut pas se connecter avec un username et mot de passe."
            raise serializers.ValidationError(msg, code="authorization")
        return attrs


class ObtainAuthToken(LoginNotRequiredMixin, drf_authtoken_views.ObtainAuthToken):
    """Endpoint for backward compatibility only.

    Historical third-party software consuming our API can only be
    configured to use a login/password pair. They use this API to get a
    token.

    Now, most users are using tokens, so we tell them to set username
    to `__token__` and password to their token as a workaround.
    """

    serializer_class = ItouAuthTokenSerializer

    def post(self, request, *args, **kwargs):
        if request.data.get("username") == TOKEN_ID_STR:
            password = request.data.get("password")
            try:
                token = Token.objects.get(key=password)
                return Response({"token": token.key})
            except Token.DoesNotExist:
                logger.info(
                    "Auth with special user '%s' failed: unknown token received (len=%s)",
                    TOKEN_ID_STR,
                    len(password) if password is not None else None,
                )
                raise serializers.ValidationError(
                    "Impossible de se connecter avec le token fourni.", code="authorization"
                )
        logger.info("User %r uses /api/v1/token-auth/ with a real username!", self.get_redacted_username(request))
        return super().post(request, *args, **kwargs)

    def get_redacted_username(self, request):
        username = request.data.get("username")
        if not username:
            return ""
        try:
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            user = serializer.validated_data["user"]
            return user.pk
        except ValidationError:
            return username[:3] + "…" + username[-3:]


ObtainAuthToken.__doc__ = f"""\
# XXX: only 227 admin company users left still using Django as on 2026-11-25
# but we never set unusable_password on converted users to ProConnect.
# Maybe check how many users still use login/password couples to log through here ?
**API Dépréciée**

**Cette API était utilisée avant la mise en place des jetons d’accès.**

La procédure pour se connecter aux APIs est maintenant de :

{AUTH_TOKEN_EXPLANATION_TEXT}
"""
