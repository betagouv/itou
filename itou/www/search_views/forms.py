from data_inclusion.schema import v1 as data_inclusion_v1
from django import forms
from django.http import QueryDict
from django.urls import reverse_lazy
from django.utils.datastructures import MultiValueDict
from django.utils.text import format_lazy
from django_select2.forms import Select2Widget
from unidecode import unidecode

from itou.cities.models import City
from itou.common_apps.address.departments import (
    DEPARTMENTS,
    DEPARTMENTS_ADJACENCY,
    DEPARTMENTS_WITH_DISTRICTS,
    format_district,
)
from itou.companies.enums import CompanyKind, ContractType, JobSourceTag
from itou.insertion.search import THEMATIC_ALIASES
from itou.jobs.models import ROME_DOMAINS
from itou.prescribers.enums import PrescriberOrganizationCategory
from itou.search.models import MAX_SAVED_SEARCHES_COUNT, SavedSearch
from itou.utils.widgets import CheckboxNestedSelectMultiple, RemoteAutocompleteSelect2Widget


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


class JobDescriptionSearchForm(CompanySearchForm):
    KIND_CHOICES = CompanyKind.for_job_description_filter()
    CONTRACT_TYPE_CHOICES = sorted(
        [(k, v) for k, v in ContractType.choices if k not in (ContractType.OTHER, ContractType.BUSINESS_CREATION)],
        key=lambda d: d[1],
    ) + [
        (JobSourceTag.FT_PEC_OFFER, JobSourceTag.FT_PEC_OFFER.label),
        (ContractType.BUSINESS_CREATION, ContractType.BUSINESS_CREATION.label),
        (ContractType.OTHER, ContractType.OTHER.label),
        ("", "Contrat non précisé"),
    ]

    contract_types = forms.MultipleChoiceField(
        label="Types de contrats",
        choices=CONTRACT_TYPE_CHOICES,
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    domains = forms.MultipleChoiceField(
        label="Domaines métier",
        choices=list(ROME_DOMAINS.items()),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    handicap = forms.MultipleChoiceField(
        label="Handicap",
        choices=[
            (JobSourceTag.FT_EA_OFFER, JobSourceTag.FT_EA_OFFER.label),
            (JobSourceTag.FT_EHE_OFFER, JobSourceTag.FT_EHE_OFFER.label),
        ],
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )


class PrescriberSearchForm(forms.Form):
    DISTANCE_CHOICES = [(i, (f"{i} km")) for i in [2, 5, 10, 15, 25, 50, 100]]
    DISTANCE_DEFAULT = 5
    CATEGORY_ALL = ""

    distance = forms.ChoiceField(
        label="Distance",
        required=False,
        initial=DISTANCE_DEFAULT,
        choices=DISTANCE_CHOICES,
        widget=forms.RadioSelect,
    )

    category = forms.ChoiceField(
        label="Type de structure",
        required=False,
        initial=CATEGORY_ALL,
        choices=[
            (CATEGORY_ALL, "Habilitées à prescrire des emplois inclusifs"),
            *PrescriberOrganizationCategory.choices,
        ],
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
                "data-minimum-input-length": 2,
                "data-placeholder": "Ville ou code postal",
            }
        ),
    )

    def __init__(self, data: MultiValueDict | None = None, **kwargs):
        initial = kwargs.get("initial", {})
        if data:
            # Use the initial values as default values and extend them with the user data.
            # Useful to render the default distance values as checked in radio widgets.
            data = MultiValueDict({**{k: [v] for k, v in initial.items()}, **data})
        super().__init__(data, **kwargs)

    def clean_distance(self):
        distance = self.cleaned_data["distance"]
        if not distance:
            distance = self.fields["distance"].initial
        return distance


class ResultsDependentMultipleChoiceField(forms.MultipleChoiceField):
    """Choices are set by the view."""

    def valid_value(self, value):
        return True


class ServiceSearchForm(forms.Form):
    RECEPTION_ALL_VALUE = "tous"
    MAX_KEYWORD_LENGTH = 100
    THEMATICS_BY_CATEGORY = [
        (
            category.label,
            [
                (thematic.value, thematic.label)
                for thematic in data_inclusion_v1.Thematique
                if thematic.value.startswith(category.value)
            ],
        )
        for category in data_inclusion_v1.Categorie
    ]

    city = forms.ModelChoiceField(
        queryset=City.objects,
        label="Ville",
        to_field_name="slug",
        widget=RemoteAutocompleteSelect2Widget(
            attrs={
                "class": "form-control",
                "data-ajax--url": format_lazy("{}?slug=", reverse_lazy("autocomplete:cities")),
                "data-minimum-input-length": 2,
                "data-placeholder": "Ville ou code postal",
                "data-service-search-city": "true",
            }
        ),
        required=False,
    )
    keyword = forms.CharField(
        label="Entrez un mot-clé",
        widget=forms.TextInput(attrs={"placeholder": "Mot-clé, nom de structure, thématique"}),
        required=False,
    )
    use_keyword = forms.BooleanField(
        label="Services qui contiennent le mot-clé",
        initial=True,
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "d-none"}),
    )
    categories = forms.MultipleChoiceField(
        choices=[(c.value, c.label) for c in data_inclusion_v1.Categorie],
        label="Thématique",
        widget=forms.CheckboxSelectMultiple,
        required=False,
    )
    thematics = forms.MultipleChoiceField(
        choices=THEMATICS_BY_CATEGORY,
        label="Besoins",
        widget=CheckboxNestedSelectMultiple,
        required=False,
    )
    reception = forms.ChoiceField(
        choices=[(t.value, t.label) for t in data_inclusion_v1.ModeAccueil] + [(RECEPTION_ALL_VALUE, "Tous")],
        initial=data_inclusion_v1.ModeAccueil.EN_PRESENTIEL.value,
        label="Mode d'accueil",
        required=False,
        widget=forms.RadioSelect,
    )
    services = forms.MultipleChoiceField(
        choices=[(t.value, t.label) for t in data_inclusion_v1.TypeService],
        label="Type de service",
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    funding_labels = ResultsDependentMultipleChoiceField(
        label="Financé par",
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    def _thematic_matches_keyword(self, thematic_value, keyword):
        synonyms = [unidecode(synonym).casefold() for synonym in THEMATIC_ALIASES.get(thematic_value, [])]
        return any(synonym == keyword or (len(keyword) >= 4 and keyword in synonym) for synonym in synonyms)

    def __init__(self, data=None, *args, **kwargs):
        if data is not None:
            data = data.copy()
            data.setdefault("reception", self.base_fields["reception"].initial)

        super().__init__(data, *args, **kwargs)

        if data is not None and data.get("keyword"):
            keyword = data.get("keyword")
            keyword = keyword.strip()[: self.MAX_KEYWORD_LENGTH]
            self.fields["use_keyword"].label = f"Services qui contiennent « {keyword} »"

            normalized_keyword = unidecode(keyword).casefold()

            filtered_choices = [
                (category[0], thematics)
                for category in self.fields["thematics"]._choices
                if (
                    thematics := [
                        thematic
                        for thematic in category[1]
                        if self._thematic_matches_keyword(thematic[0], normalized_keyword)
                    ]
                )
            ]
            self.fields["thematics"].choices = filtered_choices

        else:
            self.fields["thematics"].choices = []

        if not self.data.get("thematics"):
            self.data["use_keyword"] = True

    def clean(self):
        cleaned_data = super().clean()
        if not cleaned_data.get("city") and (not cleaned_data.get("keyword") or not cleaned_data.get("use_keyword")):
            raise forms.ValidationError("Veuillez renseigner une ville et/ou un mot-clé.")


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
