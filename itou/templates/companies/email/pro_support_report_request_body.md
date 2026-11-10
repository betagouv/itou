{% extends "layout/base_email_text_body.md" %}
{% block body %}
Bonjour,

{{ pro_support_report_request.sender.get_full_name }} de {{ pro_support_report_request.sender_prescriber_organization.display_name }} demande votre avis sur la suite de parcours à envisager pour le salarié {{ pro_support_report_request.contract.job_seeker.get_full_name }}.

Pour la suggérer, il vous suffit de remplir le bilan disponible sur {% brand %}. Cela ne prend qu’une minute. Une fois rempli, le bilan sera transmis automatiquement au prescripteur qui suit votre salarié.

Remplir le bilan : {{ create_pro_support_report_url }}

{% include "companies/email/end_of_journey_footer.md" %}
{% endblock body %}
