from django import forms
from django.forms import widgets

from itou.companies.enums import CompanyKind
from itou.prescribers.enums import PrescriberOrganizationKind
from itou.users.enums import UserKind
from itou.users.models import User


class PeopleFilterForm(forms.Form):
    q = forms.CharField(
        label="Rechercher une personne",
        required=False,
        widget=widgets.SearchInput(
            attrs={
                "autocomplete": "off",
                "placeholder": "Rechercher une personne",
            }
        ),
    )
    kind = forms.MultipleChoiceField(
        label="Type de structure",
        choices=sorted(CompanyKind.choices + PrescriberOrganizationKind.choices),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["kind"].choices = [
            (value, label) if value != PrescriberOrganizationKind.OTHER else (value, "Autres orienteurs")
            for value, label in self.fields["kind"].choices
        ]

    def filter(self, queryset, org_fieldname):
        if kinds := self.cleaned_data["kind"]:
            queryset = queryset.filter(**{f"{org_fieldname}__kind__in": kinds})
        if self.cleaned_data["q"]:
            queryset = queryset.filter(
                user__in=User.objects.filter(kind=UserKind.PROFESSIONAL).search_by_full_name(self.cleaned_data["q"])
            )
        return queryset
