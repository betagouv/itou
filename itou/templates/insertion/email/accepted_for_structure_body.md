{% extends "layout/base_email_text_body.md" %}
{% block body %}
Vous venez de valider la demande d’orientation pour {{ orientation.beneficiary.get_inverted_full_name }} ! 🎉

Bonjour,

{{ orientation.sender.get_inverted_full_name }} de la structure {{ orientation.sender_organization.display_name }} vous a adressé un bénéficiaire pour le service {{ orientation.service.name }}, le {{ orientation.created_at|date:"d/m/Y" }}.

Nous vous remercions d’avoir examiné attentivement cette demande et d’y avoir répondu favorablement.

Il se peut que le professionnel ayant réalisé la demande ou le ou la bénéficiaire souhaitent vous contacter pour de plus amples informations pratiques.

Nous vous remercions par avance pour votre engagement.

Accéder à la demande :
{{ process_link }}

---
Le saviez-vous ?
Le formulaire d’orientation DORA est maintenant intégré {% brand "à" %}. Cela permet aux prescripteurs et orienteurs de gérer au même endroit les candidatures en IAE, GEIQ, OPCS, et les orientations vers des services d’insertion.
DORA reste l’annuaire de référence pour toute offre de service d'insertion.
{% endblock body %}
