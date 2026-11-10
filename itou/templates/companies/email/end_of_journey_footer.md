---

{% if is_monthly_recap %}Ce mail récapitulatif vous est envoyé une fois par mois{% else %}Vous recevez cet e-mail{% endif %} en tant que membre de la structure {{ structure.display_name }}.
{% if notification_settings_url %}Gérer vos notifications : {{ notification_settings_url }}
{% endif %}Ce mail{% if is_monthly_recap %} récapitulatif{% endif %} vous est-il utile ? Donnez-nous votre avis : {{ feedback_form_url }}
