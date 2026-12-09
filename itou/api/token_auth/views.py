import logging

from django.urls import reverse
from rest_framework import serializers
from rest_framework.authtoken import views as drf_authtoken_views
from rest_framework.authtoken.models import Token
from rest_framework.response import Response

from itou.api import AUTH_TOKEN_EXPLANATION_TEXT
from itou.api.throttling import FailSafeAnonRateThrottle
from itou.utils.auth import LoginNotRequiredMixin
from itou.utils.urls import get_absolute_url


logger = logging.getLogger(__name__)


TOKEN_ID_STR = "__token__"


class ObtainAuthToken(LoginNotRequiredMixin, drf_authtoken_views.ObtainAuthToken):
    """**API obsolète**, pour rétro-compatibilité uniquement.

    Cette API n’existe que pour conserver une compatibilité avec les
    logiciels existants nécessitant une configuration via un nom
    d’utilisateur et un mot de passe.

    Utilisez `__token__` comme nom d’utilisateur, et votre jeton d’API
    comme mot de passe.

    Cette API ne fait rien et n’a aucun effet de bord : elle renvoie
    le jeton (fourni dans le champ `password`) s’il est valide, ou une
    erreur `400` si le jeton n’est pas valide.

    **Cette API est obsolète et sera retirée dans le futur.**
    """

    throttle_classes = [FailSafeAnonRateThrottle]

    def post(self, request, *args, **kwargs):
        if request.data.get("username") != TOKEN_ID_STR:
            self.log_deprecated_use(request)
            raise serializers.ValidationError(
                "La création de jetons par login/mot de passe n’est plus autorisée. Consultez "
                + get_absolute_url(reverse("v1:documentation", args=("employeurs",), fragment="tag/token-auth"))
                + " pour en savoir plus.",
                code="authorization",
            )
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
            raise serializers.ValidationError("Impossible de se connecter avec le token fourni.", code="authorization")

    def log_deprecated_use(self, request):
        """Log if a user tries to use this API with a valid login/password pair."""
        serializer = self.get_serializer(data=request.data)
        if serializer.is_valid():
            logger.info(
                "User %s still uses /api/v1/token-auth/ with a login/password pair!",
                serializer.validated_data["user"].pk,
            )


tag_description = f"""\
**API obsolète**

**Cette API était utilisée avant la mise en place des jetons d’accès.**

La procédure pour se connecter aux APIs est maintenant de :

{AUTH_TOKEN_EXPLANATION_TEXT}
"""
