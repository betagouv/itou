from django import forms


class ResetRequestFilterForm(forms.Form):
    only_pending = forms.BooleanField(
        label="Voir uniquement les demandes à traiter",
        label_suffix="",
        required=False,
    )


class ResetRequestAcceptForm(forms.Form):
    attestation = forms.BooleanField(
        label="J’atteste avoir pris les mesures nécessaires pour vérifier la légitimité de la demande",
        required=True,
    )

    def __init__(self, *args, is_suspicious=False, **kwargs):
        super().__init__(*args, **kwargs)
        if is_suspicious:
            self.fields["attestation"].label = (
                "J’atteste avoir pris connaissance de l’alerte ci-dessus et avoir pris les mesures nécessaires "
                "pour vérifier la légitimité de la demande"
            )
