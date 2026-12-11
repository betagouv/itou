from django import template
from django.urls import reverse_lazy
from django.utils.text import slugify

from itou.institutions.enums import InstitutionKind
from itou.utils.errors import silently_report_exception
from itou.www.directory_views.perms import can_access_directory
from itou.www.geiq_assessments_views.views import (
    INSTITUTION_KINDS_CAN_VIEW_ASSESSMENT_LIST,
    employer_has_access_to_assessments,
)
from itou.www.professionals_views.utils import can_access_authorizations_view


register = template.Library()


class NavItem:
    def __init__(
        self,
        *,
        icon=None,
        label,
        target,
        active_view_names,
        is_new=False,
        is_beta=False,
        matomo_event_category=None,
        matomo_event_name=None,
        matomo_event_option=None,
    ):
        self.icon = icon
        self.label = label
        self.target = target
        self.active_view_names = active_view_names
        self.is_new = is_new
        self.is_beta = is_beta
        self.matomo_event_category = matomo_event_category
        self.matomo_event_name = matomo_event_name
        self.matomo_event_option = matomo_event_option
        self.active = False

    def __repr__(self):
        return f"NavItem(label={self.label})"


class NavGroup:
    def __init__(self, *, icon, label, items):
        self.icon = icon
        self.label = label
        self.items = items
        self.slug = slugify(label)

    @property
    def active(self):
        return any(item.active for item in self.items)

    @property
    def is_new(self):
        return any(item.is_new for item in self.items)

    @property
    def is_beta(self):
        return any(item.is_beta for item in self.items)

    def __repr__(self):
        return f"NavGroup(label={self.label})"


# This is quite verbose, and having a registry of entries helps with testing.
NAV_ENTRIES = {
    # Logged in users.
    "home": NavItem(
        label="Accueil",
        icon="ri-home-line",
        target=reverse_lazy("dashboard:index"),
        active_view_names=["dashboard:index", "dashboard:index_stats", "home:hp"],
    ),
    "employers-search": NavItem(
        label="Un emploi inclusif",
        target=reverse_lazy("search:employers_results"),
        active_view_names=[
            "search:employers_home",
            "search:employers_results",
            "search:job_descriptions_results",
        ],
    ),
    "prescribers-search": NavItem(
        label="Un accompagnement",
        target=reverse_lazy("search:prescribers_results"),
        active_view_names=["search:prescribers_home", "search:prescribers_results"],
    ),
    "services-search": NavItem(
        label="Un service d'insertion",
        target=reverse_lazy("search:services_results"),
        active_view_names=["search:services_home", "search:services_results"],
    ),
    "professional-directory": NavItem(
        label="Annuaire pro",
        icon="ri-contacts-book-line",
        target=reverse_lazy("directory:people_results"),
        active_view_names=[
            "directory:people_results",
        ],
        is_beta=True,
    ),
    # Job seekers.
    "job-seeker-job-apps": NavItem(
        label="Mes candidatures",
        icon="ri-draft-line",
        target=reverse_lazy("apply:list_for_job_seeker"),
        active_view_names=["apply:list_for_job_seeker"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="mes-candidatures",
    ),
    # Prescribers.
    "prescriber-jobseekers-user": NavItem(
        label="Usagers accompagnés",
        target=reverse_lazy("job_seekers_views:list"),
        active_view_names=["job_seekers_views:list", "job_seekers_views:list_organization"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="candidats-utilisateur",
    ),
    "prescriber-approval-prolongations": NavItem(
        label="Prolongations de PASS\xa0IAE",
        target=reverse_lazy("approvals:prolongation_requests_list", query={"only_pending": "on"}),
        active_view_names=["approvals:prolongation_requests_list"],
    ),
    "prescriber-job-apps": NavItem(
        label="Candidatures vers des emplois",
        icon="ri-draft-line",
        target=reverse_lazy("apply:list_prescriptions"),
        active_view_names=["apply:list_prescriptions", "apply:list_prescriptions_exports"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="candidatures",
    ),
    "prescriber-orientations": NavItem(
        label="Orientations vers des services",
        target=reverse_lazy("insertion_views:orientations_list"),
        active_view_names=["insertion_views:orientations_list", "insertion_views:orientation_details_for_sender"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="orientations-prescripteurs",
    ),
    "prescriber-overview": NavItem(
        label="Fiche de présentation",
        target=reverse_lazy("prescribers_views:overview"),
        active_view_names=["prescribers_views:overview"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="prescriber-presentation",
    ),
    "prescriber-edit-organization": NavItem(
        label="Modifier les informations",
        target=reverse_lazy("prescribers_views:edit_organization"),
        active_view_names=["prescribers_views:edit_organization"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="prescriber-edit-organization",
    ),
    "prescriber-members": NavItem(
        label="Collaborateurs",
        target=reverse_lazy("prescribers_views:members"),
        active_view_names=["prescribers_views:members"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="collaborateurs",
    ),
    # Employers.
    "employer-job-apps": NavItem(
        label="Demandes reçues",
        icon="ri-mail-download-line",
        target=reverse_lazy("apply:list_for_siae"),
        active_view_names=["apply:list_for_siae", "apply:list_for_siae_exports"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="candidatures",
    ),
    "employer-job-apps-sent": NavItem(
        label="Candidatures vers des emplois",
        target=reverse_lazy("apply:list_prescriptions"),
        active_view_names=["apply:list_prescriptions", "apply:list_prescriptions_exports"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="candidatures-envoyees",
    ),
    "employer-orientations": NavItem(
        label="Orientations vers des services",
        target=reverse_lazy("insertion_views:orientations_list"),
        active_view_names=["insertion_views:orientations_list", "insertion_views:orientation_details_for_sender"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="orientations-employeurs",
    ),
    "employer-assignments": NavItem(
        label="Usagers accompagnés",
        target=reverse_lazy("job_seekers_views:list_organization"),
        active_view_names=["job_seekers_views:list_organization"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="accompagnements-siae",
    ),
    "employer-approvals": NavItem(
        label="PASS IAE",
        target=reverse_lazy("approvals:list"),
        active_view_names=["approvals:list"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="salaries-pass-iae",
    ),
    "employer-employee-records": NavItem(
        label="Fiches salarié ASP",
        target=reverse_lazy("employee_record_views:list"),
        active_view_names=["employee_record_views:list"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="fiches-salaries-asp",
    ),
    "employer-company": NavItem(
        label="Fiche de présentation",
        target=reverse_lazy("companies_views:overview"),
        active_view_names=["companies_views:overview"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="structure-presentation",
    ),
    "employer-jobs": NavItem(
        label="Fiches de poste",
        target=reverse_lazy("companies_views:job_description_list"),
        active_view_names=["companies_views:job_description_list"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="fiches-de-postes",
    ),
    "employer-members": NavItem(
        label="Collaborateurs",
        target=reverse_lazy("companies_views:members"),
        active_view_names=["companies_views:members"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="collaborateurs",
    ),
    "employer-financial-annexes": NavItem(
        label="Annexes financières",
        target=reverse_lazy("companies_views:show_financial_annexes"),
        active_view_names=["companies_views:show_financial_annexes"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="annexes-financieres",
    ),
    "employer-geiq-assessments": NavItem(
        label="Bilan d’exécution",
        icon="ri-list-check-3",
        target=reverse_lazy("geiq_assessments_views:list_for_geiq"),
        active_view_names=[
            "geiq_assessments_views:list_for_geiq",
            "geiq_assessments_views:create",
            "geiq_assessments_views:details_for_geiq",
            "geiq_assessments_views:assessment_kpi",
            "geiq_assessments_views:assessment_result",
            "geiq_assessments_views:upload_action_financial_assessment",
            "geiq_assessments_views:assessment_comment",
            "geiq_assessments_views:assessment_contracts_list",
            "geiq_assessments_views:assessment_contracts_details",
        ],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="geiq-bilan-execution",
    ),
    # Institutionals.
    "institutional-organizations-list": NavItem(
        label="Listes des organisations",
        target=reverse_lazy("institutions_views:organizations_list"),
        active_view_names=["institutions_views:organizations_list"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="liste-organisations",
    ),
    "institutional-members": NavItem(
        label="Collaborateurs",
        target=reverse_lazy("institutions_views:members"),
        active_view_names=["institutions_views:members"],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="annexes-financieres",
    ),
    "institutional-geiq-assessments": NavItem(
        label="Bilans d’exécution GEIQ",
        icon="ri-list-check-3",
        target=reverse_lazy("geiq_assessments_views:list_for_institution"),
        active_view_names=[
            "geiq_assessments_views:details_for_institution",
            "geiq_assessments_views:list_for_institution",
        ],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="institution-geiq-bilan-execution",
    ),
    # Professionals
    "professionals-authorizations-list": NavItem(
        label="Gestion des habilitations",
        target=reverse_lazy("professionals_views:authorizations_list"),
        active_view_names=[
            "professionals_views:authorizations_list",
            "professionals_views:authorizations_details",
        ],
        matomo_event_category="offcanvasNav",
        matomo_event_name="clic",
        matomo_event_option="professionnels-liste-habilitations",
    ),
}


def is_active(request, menu_item):
    return request.resolver_match.view_name in menu_item.active_view_names


@register.inclusion_tag("utils/templatetags/nav.html")
def nav(request):
    menu_items: list[NavItem | NavGroup] = [NAV_ENTRIES["home"]]
    try:
        if request.user.is_job_seeker:
            menu_items.append(NAV_ENTRIES["job-seeker-job-apps"])
        elif request.from_prescriber:
            if can_access_authorizations_view(request):
                menu_items.append(
                    NavGroup(
                        label="Territoire",
                        icon="ri-global-line",
                        items=[
                            NAV_ENTRIES["professionals-authorizations-list"],
                        ],
                    )
                )
            menu_items.append(
                NavGroup(
                    label="Demandes envoyées",
                    icon="ri-mail-send-line",
                    items=[
                        NAV_ENTRIES["prescriber-job-apps"],
                        NAV_ENTRIES["prescriber-orientations"],
                    ],
                )
            )
            jobseekers_items = [
                NAV_ENTRIES["prescriber-jobseekers-user"],
            ]
            if request.from_authorized_prescriber:
                jobseekers_items.append(NAV_ENTRIES["prescriber-approval-prolongations"])
            menu_items.append(NavGroup(label="Accompagnements", icon="ri-team-line", items=jobseekers_items))
            organization_items = [
                (
                    NAV_ENTRIES["prescriber-overview"]
                    if request.current_organization.is_authorized
                    else NAV_ENTRIES["prescriber-edit-organization"]
                ),
                NAV_ENTRIES["prescriber-members"],
            ]
            menu_items.append(
                NavGroup(
                    label="Organisation",
                    icon="ri-community-line",
                    items=organization_items,
                )
            )
        elif request.from_employer and request.current_organization:
            menu_items.append(NAV_ENTRIES["employer-job-apps"])
            menu_items.append(
                NavGroup(
                    label="Demandes envoyées",
                    icon="ri-mail-send-line",
                    items=[
                        NAV_ENTRIES["employer-job-apps-sent"],
                        NAV_ENTRIES["employer-orientations"],
                    ],
                )
            )
            employee_group_items = []
            if request.current_organization.is_subject_to_iae_rules:
                employee_group_items.append(NAV_ENTRIES["employer-approvals"])
                if request.current_organization.can_use_employee_record:
                    employee_group_items.append(NAV_ENTRIES["employer-employee-records"])
            employee_group_items.append(NAV_ENTRIES["employer-assignments"])
            menu_items.append(NavGroup(label="Accompagnements", icon="ri-team-line", items=employee_group_items))
            if employer_has_access_to_assessments(request):
                menu_items.append(NAV_ENTRIES["employer-geiq-assessments"])
            company_group_items = [NAV_ENTRIES["employer-company"], NAV_ENTRIES["employer-jobs"]]
            if request.current_organization.is_active:
                company_group_items.append(NAV_ENTRIES["employer-members"])
            if request.current_organization.convention_can_be_accessed_by(request.user):
                company_group_items.append(NAV_ENTRIES["employer-financial-annexes"])
            menu_items.append(NavGroup(label="Structure", icon="ri-community-line", items=company_group_items))
        elif request.from_institution:
            territory_items = []
            if can_access_authorizations_view(request):
                territory_items.append(NAV_ENTRIES["professionals-authorizations-list"])
            if request.current_organization.kind in [InstitutionKind.DDETS_IAE, InstitutionKind.DREETS_IAE]:
                territory_items.append(NAV_ENTRIES["institutional-organizations-list"])
            if territory_items:
                menu_items.append(
                    NavGroup(
                        label="Territoire",
                        icon="ri-global-line",
                        items=territory_items,
                    )
                )
            menu_items.append(
                NavGroup(
                    label="Organisation",
                    icon="ri-community-line",
                    items=[NAV_ENTRIES["institutional-members"]],
                )
            )
            if request.current_organization.kind in INSTITUTION_KINDS_CAN_VIEW_ASSESSMENT_LIST:
                menu_items.append(NAV_ENTRIES["institutional-geiq-assessments"])
        if can_access_directory(request):
            menu_items.append(NAV_ENTRIES["professional-directory"])
        menu_items.append(
            NavGroup(
                label="Rechercher",
                icon="ri-search-line",
                items=[
                    NAV_ENTRIES["employers-search"],
                    NAV_ENTRIES["services-search"],
                    NAV_ENTRIES["prescribers-search"],
                ],
            )
        )

        if request.resolver_match:
            for group_or_item in menu_items:
                try:
                    for item in group_or_item.items:
                        item.active = is_active(request, item)
                except AttributeError:
                    group_or_item.active = is_active(request, group_or_item)
    except Exception as e:
        silently_report_exception(e)
    return {"menu_items": menu_items}
