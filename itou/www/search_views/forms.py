from data_inclusion.schema import v1 as data_inclusion_v1
from django import forms
from django.http import QueryDict
from django.urls import reverse_lazy
from django.utils.datastructures import MultiValueDict
from django.utils.text import format_lazy
from django_select2.forms import Select2Widget

from itou.cities.models import City
from itou.common_apps.address.departments import (
    DEPARTMENTS,
    DEPARTMENTS_ADJACENCY,
    DEPARTMENTS_WITH_DISTRICTS,
    format_district,
)
from itou.companies.enums import CompanyKind
from itou.jobs.models import ROME_DOMAINS
from itou.search.models import MAX_SAVED_SEARCHES_COUNT, SavedSearch
from itou.utils.widgets import RemoteAutocompleteSelect2Widget


class CompanySearchForm(forms.Form):
    DISTANCE_CHOICES = [(i, (f"{i} km")) for i in [2, 5, 10, 15, 25, 50, 100]]
    DISTANCE_DEFAULT = 25

    KIND_CHOICES = [(k, f"{k} - {v}") for k, v in CompanyKind.choices if k not in (CompanyKind.EA, CompanyKind.EATT)]

    distance = forms.ChoiceField(
        label="Distance",
        required=False,
        initial=DISTANCE_DEFAULT,
        choices=DISTANCE_CHOICES,
        widget=forms.RadioSelect,
    )

    city = forms.ModelChoiceField(
        queryset=City.objects,
        label="Ville",
        to_field_name="slug",
        widget=RemoteAutocompleteSelect2Widget(
            attrs={
                "class": "form-control",
                "data-ajax--url": format_lazy("{}?slug=", reverse_lazy("autocomplete:cities")),
                "data-ajax--delay": 250,
                "data-minimum-input-length": 1,
                "data-placeholder": "Ville ou code postal",
            }
        ),
    )

    kinds = forms.MultipleChoiceField(
        label="Types de structure",
        choices=[],  # overridden in __init__
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    def __init__(self, data: MultiValueDict | None = None, **kwargs):
        initial = kwargs.get("initial", {})
        if data:
            # Use the initial values as default values and extend them with the user data.
            # Useful to render the default distance values as checked in radio widgets.
            data = MultiValueDict({**{k: [v] for k, v in initial.items()}, **data})
        super().__init__(data, **kwargs)

        # dynamic resolution of KIND_CHOICES which isn't the same in this class
        # and in its child class JobDescriptionSearchForm
        self.fields["kinds"].choices = self.KIND_CHOICES

        # user-friendly message when trying to submit EA/EATT kinds which are
        # available only in JobDescriptionSearchForm
        excluded_kinds = {CompanyKind.EA, CompanyKind.EATT}
        submitted_kinds = set(data.getlist("kinds")) if data else set()
        if submitted_kinds & excluded_kinds:
            available_kinds = {k for k, _ in self.KIND_CHOICES}
            if excluded_kinds.isdisjoint(available_kinds):
                self.fields["kinds"].error_messages["invalid_choice"] = (
                    "Les filtres EA et EATT sont disponibles uniquement "
                    'dans l\'onglet "Poste(s) ouvert(s) au recrutement".'
                )

    def clean_distance(self):
        distance = self.cleaned_data["distance"]
        if not distance:
            distance = self.fields["distance"].initial
        return distance

    def add_field_departements(self, city):
        departments = sorted([city.department, *DEPARTMENTS_ADJACENCY.get(city.department, ())])
        choices = ((department, DEPARTMENTS[department]) for department in departments)
        self.fields["departments"] = forms.ChoiceField(
            label="Départements",
            required=False,
            choices=choices,
            widget=forms.CheckboxSelectMultiple(),
        )

    def add_field_districts(self, department, districts):
        # Build list of choices
        choices = ((district, format_district(district, department)) for district in districts)
        field_name = f"districts_{department}"
        self.fields[field_name] = forms.ChoiceField(
            label=f"Arrondissements de {DEPARTMENTS_WITH_DISTRICTS[department]['city']}",
            required=False,
            choices=choices,
            widget=forms.CheckboxSelectMultiple(),
        )

    def add_field_company(self, companies):
        # Build list of choices
        self.fields["company"] = forms.ChoiceField(
            label="Nom de la structure",
            required=False,
            choices=sorted(companies, key=lambda item: item[1]),
            widget=Select2Widget(attrs={"data-placeholder": "Nom de la structure"}),
        )


class NewSavedSearchForm(forms.ModelForm):
    prefix = "saved_search"

    class Meta:
        model = SavedSearch
        fields = ["name", "query_params"]
        labels = {"name": "Nom de cette recherche"}
        widgets = {
            "query_params": forms.HiddenInput,
        }

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.user = user

    def clean_query_params(self):
        query_params = self.cleaned_data["query_params"]
        query_dict = QueryDict(query_params, mutable=True)

        # We don’t want to save the page number nor the job seeker for whom we might be applying
        query_dict.pop("page", None)
        query_dict.pop("job_seeker_public_id", None)

        return query_dict.urlencode()

    def clean(self):
        super().clean()
        saved_searches_count = SavedSearch.objects.filter(user=self.instance.user).count()
        if saved_searches_count >= MAX_SAVED_SEARCHES_COUNT:
            raise forms.ValidationError(
                f"Le nombre maximum de recherches enregistrées ({MAX_SAVED_SEARCHES_COUNT}) a été atteint."
            )

    def _post_clean(self):
        super()._post_clean()
        try:
            # Validate UniqueConstraint(fields=["user", "name"], …) despite user field not being in the form
            self.instance.validate_constraints()
        except forms.ValidationError as e:
            self._update_errors(e)


class UniversalFiltersForm(forms.Form):
    """The filters of the universal search: the most used of the former pages (distance, kinds, job domains), and
    for the services how they are met and their criteria (what they cost, whom they are for, what they ask)."""

    distance = forms.TypedChoiceField(
        label="Distance",
        required=False,
        coerce=int,
        empty_value=None,
        choices=[("", "Distance habituelle"), *CompanySearchForm.DISTANCE_CHOICES],
    )
    kinds = forms.MultipleChoiceField(
        label="Types de structure",
        required=False,
        choices=CompanySearchForm.KIND_CHOICES,
        widget=forms.CheckboxSelectMultiple,
    )
    domains = forms.MultipleChoiceField(
        label="Domaines métier",
        required=False,
        choices=sorted(ROME_DOMAINS.items()),
        widget=forms.CheckboxSelectMultiple,
    )
    reception = forms.ChoiceField(
        label="Mode d'accueil",
        required=False,
        choices=[("", "Sur place et à distance"), ("in_person", "Sur place"), ("remote", "À distance")],
        widget=forms.RadioSelect,
    )
    criteria = forms.MultipleChoiceField(
        label="Critères",
        required=False,
        choices=[("free", "Gratuit"), ("no_conditions", "Sans condition requise")],
        widget=forms.CheckboxSelectMultiple,
    )
    publics = forms.MultipleChoiceField(
        label="Public",
        required=False,
        # Why: a service for everyone matches every public chosen
        choices=[(p.value, p.label) for p in data_inclusion_v1.Public if p != data_inclusion_v1.Public.TOUS_PUBLICS],
        widget=forms.CheckboxSelectMultiple,
    )
    categories = forms.MultipleChoiceField(
        label="Thématique",
        required=False,
        choices=[(c.value, c.label) for c in data_inclusion_v1.Categorie],
        widget=forms.CheckboxSelectMultiple,
    )
    service_kinds = forms.MultipleChoiceField(
        label="Type de service",
        required=False,
        choices=[(t.value, t.label) for t in data_inclusion_v1.TypeService],
        widget=forms.CheckboxSelectMultiple,
    )
