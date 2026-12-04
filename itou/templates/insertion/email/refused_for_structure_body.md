{% extends "layout/base_email_text_body.md" %}
{% block body %}
Vous venez de refuser la demande d’orientation pour {{ orientation.beneficiary.get_full_name }}.

Bonjour,

{{ orientation.sender.get_full_name }} de la structure {{ orientation.sender_organization.display_name }} vous a adressé un bénéficiaire pour le service {{ orientation.service.name }}, le {{ orientation.created_at|date:"d/m/Y" }}.

Nous vous remercions d’avoir examiné attentivement cette demande et d’y avoir répondu.

Votre décision de ne pas donner suite à cette demande pour le moment a été transmise à ou aux accompagnateur(s) de {{ orientation.beneficiary.get_full_name }}. La ou les raisons spécifiques évoquées sont les suivantes :

{% for reason in reasons %}- {{ reason }}
{% endfor %}

{% if orientation.refusal_details %}Les accompagnateurs en ont été informés au travers du message suivant :
{{ orientation.refusal_details }}{% endif %}

Il se peut que le professionnel ayant réalisé la demande souhaite vous contacter pour de plus amples informations.

Nous vous remercions par avance pour votre engagement.

Visualiser le récapitulatif de la demande :
{{ process_link }}

---
Le saviez-vous ?
Le formulaire d’orientation DORA est maintenant intégré {% brand "à" %}. Cela permet aux prescripteurs et orienteurs de gérer au même endroit les candidatures en IAE, GEIQ, OPCS, et les orientations vers des services d’insertion.
DORA reste l’annuaire de référence pour toute offre de service d'insertion.
{% endblock body %}
