{% extends "layout/base_email_text_body.md" %}
{% block body %}
Bonjour,

{{ prescriber.get_full_name }} ({{ report.notified_prescriber_organization.display_name }}) vous transmet un bilan de fin d’accompagnement rempli par {{ report.author.get_full_name }}{% if report.company %} ({{ report.company.display_name }}){% endif %} pour un salarié en fin de contrat de travail. {{ prescriber.get_full_name }} n’accompagne plus cette personne et ne sait pas qui l’accompagne désormais.

Merci de transmettre ce bilan à la personne qui l’accompagne. Pour cela, connectez-vous avec un compte de {{ report.notified_prescriber_organization.display_name }}, puis utilisez « Transmettre ce bilan à un collègue » sur la page du bilan :
{{ report_url }}
{% endblock body %}
