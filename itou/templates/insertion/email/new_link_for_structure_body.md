{% extends "layout/base_email_text_body.md" %}
{% block body %}
Bonjour,

Un nouveau lien a été demandé pour accéder à une orientation réalisée par {{ orientation.sender.get_full_name }} de la structure {{ orientation.sender_organization.display_name }} pour le service {{ orientation.service.name }}.

Afin de visualiser les détails de la demande et de contacter la personne orientée ou la personne prescriptrice, cliquez sur le lien suivant :
{{ process_link }}

Si vous n’êtes pas à l’origine de cette demande, vous pouvez ignorer ce message.

---
Le saviez-vous ?
Le formulaire d’orientation DORA est maintenant intégré {% brand "à" %}. Cela permet aux prescripteurs et orienteurs de gérer au même endroit les candidatures en IAE, GEIQ, OPCS, et les orientations vers des services d’insertion.
DORA reste l’annuaire de référence pour toute offre de service d'insertion.
{% endblock body %}
