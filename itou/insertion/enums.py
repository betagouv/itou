import enum

from django.db import models


class GenericReferenceItemSource(models.TextChoices):
    DATA_INCLUSION = "DATA_INCLUSION", "data·inclusion"
    DORA = "DORA", "DORA"


class GenericReferenceItemKind(models.TextChoices):
    FEE = "FEE", "Frais"
    MOBILIZATION = "MOBILIZATION", "Mode de mobilisation"
    MOBILIZATION_PUBLIC = "MOBILIZATION_PUBLIC", "Personne mobilisatrices"
    NETWORK = "NETWORK", "Réseau porteur"
    PUBLIC = "PUBLIC", "Public"
    RECEPTION = "RECEPTION", "Mode d'accueil"
    SERVICE_KIND = "SERVICE_KIND", "Type de service"
    SOURCE = "SOURCE", "Source"
    THEMATIC = "THEMATIC", "Thématique"


class MobilizationEventKind(models.TextChoices):
    SERVICE_ORIENTATION = "service_orientation", "Orientation vers un service"
    SERVICE_EXT_LINK = "service_ext_link", "Orientation via un lien externe ou clic sur un lien de démarche à réaliser"
    # Deprecated: replaced by SERVICE_CONTACT_EMAIL and SERVICE_CONTACT_PHONE, kept for existing rows.
    SERVICE_CONTACT = "service_contact", "Affichage des informations de contact du service"
    SERVICE_CONTACT_EMAIL = "service_contact_email", "Clic sur « Envoyer un email » au service"
    SERVICE_CONTACT_PHONE = "service_contact_phone", "Clic sur « Appeler » le service"
    STRUCTURE_CONTACT = "structure_contact", "Affichage des informations de contact de la structure"


class BeneficiaryContactPreference(models.TextChoices):
    PHONE = "TELEPHONE", "téléphone"
    EMAIL = "EMAIL", "e-mail"
    REFERENT = "REFERENT", "via le conseiller référent"
    OTHER = "AUTRE", "autre"


class OrientationStatus(models.TextChoices):
    PENDING = "OUVERTE", "En cours de traitement"
    ACCEPTED = "VALIDÉE", "Validée"
    EXPIRED = "EXPIRÉE", "Expirée"
    REFUSED = "REFUSÉE", "Déclinée"
    DIRECT_CONTACT = "CONTACT", "Prise de contact"


class OrientationContactKind(models.TextChoices):
    """How the sender contacted the service before saving the orientation."""

    PHONE = "tel", "téléphone"
    EMAIL = "email", "e-mail"


# The iMER registered when the sender clicks "Appeler" / "Envoyer un email" on the service card.
CONTACT_KIND_TO_MOBILIZATION_EVENT_KIND = {
    OrientationContactKind.PHONE: MobilizationEventKind.SERVICE_CONTACT_PHONE,
    OrientationContactKind.EMAIL: MobilizationEventKind.SERVICE_CONTACT_EMAIL,
}


class OrientationTransition(enum.StrEnum):
    ACCEPT = "accept"
    REFUSE = "refuse"
    EXPIRE = "expire"
    # A "prise de contact" is processed by its sender, not by the service: no e-mail is sent.
    CONTACT_ACCEPT = "contact_accept"
    CONTACT_REFUSE = "contact_refuse"


class OrientationRefusalReason(models.TextChoices):
    NOT_REACHABLE = "not_reachable", "Usager non joignable"
    DID_NOT_COME_TO_INTERVIEW = "did_not_come_to_interview", "Usager ne s’étant pas présenté à l’entretien"
    HIRED_ELSEWHERE = "hired_elsewhere", "Usager indisponible : en emploi"
    TRAINING = "training", "Usager indisponible : en formation"
    NOT_ELIGIBLE = "not_eligible", "Usager non éligible (ne répond pas aux pré-requis)"
    NOT_MOBILE = "not_mobile", "Usager non mobile"
    NOT_INTERESTED = "not_interested", "Usager non intéressé"
    INCOMPATIBLE = "incompatible", "Un ou plusieurs freins périphériques empêchent l’usager de poursuivre"
    SESSION_FULL = "session_full", "Session complète"
    DUPLICATE = "duplicate", "Orientation en doublon"
    OTHER = "other", "Autre (détails dans le message ci-dessous)"
