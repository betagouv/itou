import logging
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import UserPassesTestMixin
from django.core.exceptions import PermissionDenied
from django.core.files.storage import default_storage
from django.db.models import Exists, F, OuterRef, Prefetch, Subquery
from django.db.models.base import Coalesce
from django.http import Http404, HttpResponseBadRequest, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views import View
from django.views.generic import DetailView, ListView, TemplateView
from formtools.wizard.views import NamedUrlSessionWizardView

from itou.approvals import enums as approvals_enums, notifications
from itou.approvals.constants import PROLONGATION_REPORT_FILE_REASONS
from itou.approvals.models import (
    Approval,
    Prolongation,
    ProlongationRequest,
    ProlongationRequestDenyInformation,
    Suspension,
)
from itou.approvals.perms import (
    PERMS_READ_AND_WRITE,
    can_declare_prolongation,
    can_view_approval_details,
    is_ft_prescriber_and_allowed_to_manage_suspension,
    is_ft_prescriber_and_allowed_to_suspend,
    prolongation_derogation_session_key,
)
from itou.approvals.utils import can_close_approval, close_approval, last_hire_was_made_by_siae
from itou.companies.models import Contract
from itou.employee_record.enums import Status
from itou.employee_record.models import EmployeeRecord
from itou.files.models import save_file
from itou.job_applications.enums import JobApplicationState
from itou.job_applications.models import JobApplication
from itou.utils import constants as global_constants
from itou.utils.db import (
    ExclusionViolationError,
    UniqueViolationError,
    maybe_exclusion_violation,
    maybe_unique_violation,
)
from itou.utils.pagination import ItouPaginator, pager
from itou.utils.perms.company import get_current_company_or_404
from itou.utils.perms.prescriber import get_current_org_or_404, is_authorized_ft_prescriber
from itou.utils.perms.utils import can_view_personal_information
from itou.utils.readonly import ReadonlyViewMixin, http_methods
from itou.utils.storage.s3 import TEMPORARY_STORAGE_PREFIX
from itou.utils.tokens import prolongation_derogation_token_generator
from itou.utils.urls import get_safe_url
from itou.www.approvals_views.forms import (
    ApprovalForm,
    CloseApprovalForm,
    ContractStatus,
    ProlongationRequestDenyInformationProposedActionsForm,
    ProlongationRequestDenyInformationReasonExplanationForm,
    ProlongationRequestDenyInformationReasonForm,
    ProlongationRequestFilterForm,
    SuspensionEndDateForm,
    SuspensionForm,
    get_prolongation_form,
)


logger = logging.getLogger(__name__)


def _add_contract_data(queryset, siae):
    """
    The contract data (their end dates) is used to filter out job seekers that have not been assisted by a company
    for a while.
    We don't have a clear link between the approval and a contract, so we consider the contracts that overlap with
    the approval dates (ie. exclude contracts that started and ended before the approval start date, or that started
    and ended after the approval end date)
    If no contract is found (eg. when a company just hired a job seeker, the contract is not immediately available)
    use the accepted job application's `hiring_end_at`. If it has been left unfilled, use the approval's end date.
    """
    contracts_qs = (
        Contract.objects.filter(job_seeker=OuterRef("user"), company=siae)
        .annotate(end_date_or_today=Coalesce("end_date", timezone.localdate()))
        .exclude(end_date_or_today__lt=OuterRef("start_at"))
        .exclude(start_date__gt=OuterRef("end_at"))
    )
    job_applications_qs = JobApplication.objects.filter(
        state=JobApplicationState.ACCEPTED, to_company=siae, approval=OuterRef("pk")
    )

    return queryset.annotate(
        contract_end_at=Coalesce(
            Subquery(contracts_qs.order_by("-end_date_or_today").values("end_date_or_today")[:1]),
            Subquery(job_applications_qs.order_by("-hiring_end_at").values("hiring_end_at")[:1]),
            F("end_at"),
        )
    )


class ApprovalBaseViewMixin:
    model = Approval

    def __init__(self):
        super().__init__()
        self.siae = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.siae = get_current_company_or_404(request)

        if not self.siae.is_subject_to_iae_rules:
            raise PermissionDenied

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["siae"] = self.siae
        return context


class ApprovalListView(ReadonlyViewMixin, ApprovalBaseViewMixin, ListView):
    paginate_by = settings.PAGE_SIZE_DEFAULT
    paginator_class = ItouPaginator

    def __init__(self):
        super().__init__()
        self.form = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        if self.siae:
            self.form = ApprovalForm(self.siae.pk, self.request.GET)

    def get_template_names(self):
        return ["approvals/includes/list_results.html" if self.request.htmx else "approvals/list.html"]

    def get_queryset(self):
        form_filters = []
        if self.form.is_valid():
            form_filters += self.form.get_qs_filters()

        queryset = super().get_queryset().visible_by_company(self.siae.pk)
        if self.form.cleaned_data.get("contract_status", ContractStatus.ALL) != ContractStatus.ALL:
            queryset = _add_contract_data(queryset, self.siae)
        return (
            queryset.filter(*form_filters)
            .distinct()  # Because of the suspended_qs_filter that looks into suspensions
            .select_related("user")
            .prefetch_related("suspension_set")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["filters_form"] = self.form
        context["filters_counter"] = self.form.get_filters_counter()
        context["back_url"] = reverse("dashboard:index")
        context["num_rejected_employee_records"] = (
            EmployeeRecord.objects.for_company(self.siae).filter(status=Status.REJECTED).count()
        )
        context["mon_recap_banner_departments"] = settings.MON_RECAP_BANNER_DEPARTMENTS
        return context


class BaseApprovalDetailView(ReadonlyViewMixin, UserPassesTestMixin, DetailView):
    model = Approval
    slug_field = "public_id"
    slug_url_kwarg = "public_id"
    active_tab = None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        approval = self.object
        # Display the action buttons if the employer has accepted an application
        permissions = can_view_approval_details(self.request, approval)
        if not permissions:
            raise PermissionDenied
        context["active_tab"] = self.active_tab
        context["is_employer_with_accepted_application"] = permissions == PERMS_READ_AND_WRITE
        context["can_view_personal_information"] = can_view_personal_information(self.request, approval.user)
        context["matomo_custom_title"] = "Détail PASS IAE"
        context["back_url"] = get_safe_url(self.request, "back_url", fallback_url=reverse("dashboard:index"))

        # Display the closure button (active or disabled) to the last hiring employer
        show_close_approval_button = (
            self.request.from_employer
            and approval.is_in_progress
            and last_hire_was_made_by_siae(approval.user, self.request.current_organization)
        )
        context["show_close_approval_button"] = show_close_approval_button
        context["can_close_approval"] = show_close_approval_button and can_close_approval(approval)

        return context


class ApprovalDetailView(BaseApprovalDetailView):
    model = Approval
    slug_field = "public_id"
    slug_url_kwarg = "public_id"
    queryset = Approval.objects.select_related("user__jobseeker_profile").prefetch_related(
        # Useful for get_suspensions method and the approval remainder field
        Prefetch(
            "suspension_set",
            queryset=Suspension.objects.select_related("siae", "prescriber_organization"),
        ),
    )
    template_name = "approvals/details.html"
    active_tab = "details"

    def test_func(self):
        # More checks are performed in get_context_data method
        return self.request.from_prescriber or self.request.from_employer or self.request.user.is_job_seeker

    def get_prolongation_and_requests(self, approval):
        def _format_for_template(user, org):
            parts = []
            if user:
                parts.append(user.get_inverted_full_name())
            if org:
                parts.append(org.display_name)
            return " - ".join(parts)

        prolongations = []
        select_related = ("declared_by", "declared_by_siae")
        for prolongation in approval.prolongation_set.select_related(
            "prescriber_organization", "validated_by", *select_related
        ):
            prolongation.declared_by_for_template = _format_for_template(
                prolongation.declared_by, prolongation.declared_by_siae
            )
            prolongation.validated_by_for_template = _format_for_template(
                prolongation.validated_by, prolongation.prescriber_organization
            )
            prolongations.append(prolongation)

        for prolongation_request in approval.prolongationrequest_set.select_related(*select_related).filter(
            prolongation__isnull=True
        ):
            prolongation_request.declared_by_for_template = _format_for_template(
                prolongation_request.declared_by, prolongation_request.declared_by_siae
            )
            prolongation_request.validated_by_for_template = None  # Not validated yet
            prolongations.append(prolongation_request)
        return sorted(prolongations, key=lambda p: p.start_at, reverse=True)

    def get_suspensions(self, approval):
        suspensions = sorted(approval.suspension_set.all(), key=lambda s: s.start_at, reverse=True)
        for suspension in suspensions:
            if self.request.from_employer:
                suspension.can_be_handled_by_current_user = suspension.can_be_handled_by_siae(
                    self.request.current_organization
                )
            else:
                suspension.can_be_handled_by_current_user = is_ft_prescriber_and_allowed_to_manage_suspension(
                    self.request, suspension
                )
        return suspensions

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        approval = self.object

        context["suspensions"] = self.get_suspensions(approval)
        context["prolongations"] = self.get_prolongation_and_requests(approval)
        context["prolongation_request_pending"] = any(
            getattr(prolongation, "status", None) == approvals_enums.ProlongationRequestStatus.PENDING
            for prolongation in context["prolongations"]
        )
        is_ft_prescriber_eligible = is_ft_prescriber_and_allowed_to_suspend(self.request, approval)
        context["can_manage_suspensions"] = (
            context["is_employer_with_accepted_application"] or is_ft_prescriber_eligible
        )
        context["can_be_suspended_by_current_user"] = (
            self.request.from_employer and approval.can_be_suspended_by_siae(self.request.current_organization)
        ) or (is_ft_prescriber_eligible and approval.can_be_suspended)
        context["can_be_prolonged_by_current_user"] = (
            self.request.from_employer
            and self.request.current_organization.is_subject_to_iae_rules
            and approval.can_be_prolonged
        )

        return context


class ApprovalPrintableDisplay(ReadonlyViewMixin, ApprovalBaseViewMixin, TemplateView):
    template_name = "approvals/printable_approval.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        queryset = Approval.objects.visible_by_company(self.siae.pk).select_related("user")
        approval = get_object_or_404(queryset, public_id=self.kwargs["public_id"])

        diagnosis = approval.eligibility_diagnosis
        diagnosis_author = None
        diagnosis_author_org = None
        diagnosis_author_org_name = None

        if diagnosis:
            diagnosis_author = diagnosis.author.get_full_name()
            diagnosis_author_org = diagnosis.author_prescriber_organization or diagnosis.author_siae
            if diagnosis_author_org:
                diagnosis_author_org_name = diagnosis_author_org.display_name

        context.update(
            {
                "approval": approval,
                "itou_help_center_url": global_constants.ITOU_HELP_CENTER_URL,
                "diagnosis_author": diagnosis_author,
                "diagnosis_author_org_name": diagnosis_author_org_name,
                "matomo_custom_title": "Attestation de délivrance d'agrément",
            }
        )
        return context


def prolongation_back_url(request):
    return get_safe_url(request, "back_url", fallback_url=reverse("dashboard:index"))


def prolongable_approvals(siae):
    """The approvals `siae` may declare a prolongation for: those of an employee it hired."""
    return Approval.objects.filter(
        Exists(
            JobApplication.objects.filter(approval=OuterRef("pk"), to_company=siae, state=JobApplicationState.ACCEPTED)
        )
    )


def get_prolongable_approval_or_404(siae, approval_id):
    return get_object_or_404(prolongable_approvals(siae), pk=approval_id)


@http_methods(db_readonly=["GET", "HEAD"])
def prolongation_derogation(request, approval_id, token):
    """Open the prolongation form from a derogation link issued by the support.

    The token is stored in the session so that the whole declaration flow (the form page, its
    HTMX fragments and the final POST) keeps the deadline waiver without having to carry the
    token in every URL. It is checked again on each step, see `can_declare_prolongation`.
    """
    siae = get_current_company_or_404(request)
    approval = prolongable_approvals(siae).filter(pk=approval_id).first()
    if (
        approval is None
        or not siae.is_subject_to_iae_rules
        or not (approval.can_be_prolonged or approval.needs_prolongation_derogation)
        or not prolongation_derogation_token_generator.check_token(token, approval=approval, company=siae)
    ):
        messages.error(
            request,
            "Le token n’est peut-être plus valable ou concerne une autre structure "
            f"que celle actuellement active ({siae.display_name}).",
        )
        return HttpResponseRedirect(reverse("dashboard:index"))
    request.session[prolongation_derogation_session_key(approval=approval, company=siae)] = token
    return HttpResponseRedirect(
        reverse("approvals:declare_prolongation", kwargs={"approval_id": approval.pk}, query=request.GET or None)
    )


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
def declare_prolongation(request, approval_id, template_name="approvals/declare_prolongation.html"):
    """
    Declare a prolongation for the given approval.
    """

    siae = get_current_company_or_404(request)
    approval = get_prolongable_approval_or_404(siae, approval_id)

    if not can_declare_prolongation(request, approval=approval, company=siae):
        raise PermissionDenied()

    back_url = prolongation_back_url(request)
    preview = False

    form = get_prolongation_form(
        approval=approval,
        siae=siae,
        data=request.POST or None,
        files=request.FILES or None,
        back_url=back_url,
    )

    # The file was saved before the preview step, and its reference is stored in the session.
    # Don’t validate it.
    if request.POST.get("save"):
        try:
            del form.fields["report_file"]
        except KeyError:
            pass

    if request.method == "POST" and form.is_valid():
        prolongation = form.save(commit=False)
        prolongation.created_by = request.user
        prolongation.declared_by = request.user
        session_key = f"declare_prolongation:{siae.pk}:{approval.pk}"

        if request.POST.get("preview"):
            preview = True
            # The file cannot be re-submitted and is stored for the duration of the preview.
            try:
                prolongation_report = form.cleaned_data["report_file"]
            except KeyError:
                pass
            else:
                request.session[session_key] = default_storage.save(
                    f"{TEMPORARY_STORAGE_PREFIX}/{prolongation_report.name}", prolongation_report
                )
        elif request.POST.get("save"):
            if siae.can_upload_prolongation_report:
                try:
                    tmpfile_key = request.session.pop(session_key)
                except KeyError:
                    pass
                else:
                    with default_storage.open(tmpfile_key) as prolongation_report:
                        file = save_file(folder="prolongation_report/", file=prolongation_report)
                    prolongation.report_file = file
                    default_storage.delete(tmpfile_key)
            prolongation.save()
            prolongation.notify_authorized_prescriber()
            # A derogation link is single-use
            request.session.pop(prolongation_derogation_session_key(approval=approval, company=siae), None)
            messages.success(request, "Déclaration de prolongation enregistrée.", extra_tags="toast")
            return HttpResponseRedirect(back_url)

    context = {
        "approval": approval,
        "back_url": back_url,
        "form": form,
        "preview": preview,
        "unfold_details": form.data.get("reason") in PROLONGATION_REPORT_FILE_REASONS,
        "can_upload_prolongation_report": siae.can_upload_prolongation_report,
    }

    return render(request, template_name, context)


class DeclareProlongationHTMXFragmentView(ReadonlyViewMixin, TemplateView):
    """
    HTMX interactions on dynamic parts of the prolongation declaration form
    """

    # Select form errors to be cleared
    clear_errors = []

    def _clear_errors(self):
        # Clear given form errors if validation is not needed (but triggered)
        for error_key in self.clear_errors:
            self.form.errors.pop(error_key, None)

    def setup(self, request, approval_id, *args, **kwargs):
        super().setup(request, *args, **kwargs)

        self.siae = get_current_company_or_404(request)
        self.approval = get_prolongable_approval_or_404(self.siae, approval_id)

        if not can_declare_prolongation(request, approval=self.approval, company=self.siae):
            raise PermissionDenied()

        self.form = get_prolongation_form(
            approval=self.approval,
            siae=self.siae,
            data=request.POST or None,
            files=request.FILES or None,
            back_url=prolongation_back_url(request),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context |= {
            "approval": self.approval,
            "form": self.form,
        }
        return context

    def post(self, request, *args, **kwargs):
        try:
            self.form.is_valid()
        except TypeError:
            # django-bootstrap4 does a validation of form when rendering template by calling 'form.errors':
            # - the first logical action on the form does an HTMX reload, and a partial rendering
            # - thus triggering a 'fullclean()' on a yet incomplete form 'Prolongation' instance,
            # - even if *not* asked to do so (form has not yet been explicitly validated)
            # - leading to a TypeError (date validation processing in 'Prolongation.clean()')
            #
            # If anybody knows how to disable this behavior of bootstrap4 (if possible)...
            pass
        self._clear_errors()

        return render(request, self.template_name, self.get_context_data())


class UpdateFormForReasonView(DeclareProlongationHTMXFragmentView):
    template_name = "approvals/includes/prolongation_declaration_form.html"
    clear_errors = ("email", "end_at", "report_file")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context |= {
            "back_url": prolongation_back_url(self.request),
            "unfold_details": self.form.data.get("reason") in PROLONGATION_REPORT_FILE_REASONS,
            "can_upload_prolongation_report": self.siae.can_upload_prolongation_report,
        }
        return context


class CheckPrescriberEmailView(DeclareProlongationHTMXFragmentView):
    template_name = "approvals/includes/declaration_prescriber_email.html"
    clear_errors = ("prescriber_organization",)


class CheckContactDetailsView(DeclareProlongationHTMXFragmentView):
    template_name = "approvals/includes/declaration_contact_details.html"
    clear_errors = ("contact_email", "contact_phone")


class ProlongationRequestPermissionMixin(View):
    """Expose a get_prolongation_request_queryset giving only
    prolongation requests viewable by the currently logged-in user.
    """

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.authorized_orgs = [org for org in request.organizations if org.is_authorized]
        if not self.authorized_orgs:
            raise Http404

    def get_prolongation_request_queryset(self):
        """Filter to only prolongation request the current logged-in use is allowed to view/edit."""
        return ProlongationRequest.objects.filter(prescriber_organization__in=self.authorized_orgs).select_related(
            "approval__user"
        )


class ProlongationRequestViewMixin(ProlongationRequestPermissionMixin):
    """Mixin for prolongation request view targeting a specific prolongation request.

    For a mixin that can handle list of prolongation requests see ProlongationRequestPermissionMixin.
    """

    def setup(self, request, *args, prolongation_request_id, **kwargs):
        super().setup(request, *args, **kwargs)
        self.prolongation_request = self.get_prolongation_request(prolongation_request_id)

    def get_prolongation_request(self, prolongation_request_id):
        return get_object_or_404(self.get_prolongation_request_queryset(), pk=prolongation_request_id)

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            "prolongation_request": self.prolongation_request,
            "matomo_custom_title": "Demande de prolongation",
            "back_url": reverse("approvals:prolongation_requests_list", query={"only_pending": "on"}),
        }


class ProlongationRequestsList(ProlongationRequestPermissionMixin, ReadonlyViewMixin, TemplateView):
    template_name = "approvals/prolongation_requests/list.html"

    def get_prolongation_request_queryset(self):
        return (
            super()
            .get_prolongation_request_queryset()
            .select_related("declared_by_siae", "assigned_to")
            .filter(prescriber_organization=get_current_org_or_404(self.request))
        )

    def get_context_data(self, **kwargs):
        queryset = self.get_prolongation_request_queryset()
        form = ProlongationRequestFilterForm(data=self.request.GET)
        if form.is_valid() and form.cleaned_data["only_pending"]:
            queryset = queryset.filter(status=approvals_enums.ProlongationRequestStatus.PENDING)
        return {
            "form": form,
            "pager": pager(queryset, self.request.GET.get("page"), items_per_page=settings.PAGE_SIZE_DEFAULT),
            "back_url": reverse("dashboard:index"),
        }


class ProlongationRequestReportFileView(ProlongationRequestViewMixin, ReadonlyViewMixin, View):
    def get_prolongation_request_queryset(self):
        return (
            super().get_prolongation_request_queryset().select_related("report_file").filter(report_file__isnull=False)
        )

    def get(self, request, prolongation_request_id):
        return HttpResponseRedirect(self.get_prolongation_request(prolongation_request_id).report_file.url())


class ProlongationRequestShowView(ReadonlyViewMixin, ProlongationRequestViewMixin, TemplateView):
    template_name = "approvals/prolongation_requests/show.html"


class ProlongationRequestProcessViewMixin(ProlongationRequestViewMixin):
    """Mixin for views processing (granting or denying) a prolongation request.

    A prolongation request is processed only once: when it is no longer pending, the view redirects without
    changing it, even if the page the user comes from still offered to process it.
    """

    decision = None

    def get_prolongation_request_queryset(self):
        # Lock the prolongation request until the end of the transaction: a concurrent decision waits for this one,
        # then sees the new status
        return super().get_prolongation_request_queryset().select_for_update(of=("self",), no_key=True)

    def dispatch(self, request, *args, **kwargs):
        status = self.prolongation_request.status
        if status != approvals_enums.ProlongationRequestStatus.PENDING:
            messages.add_message(
                request,
                messages.SUCCESS if status == self.decision else messages.ERROR,
                f"La prolongation de {self.prolongation_request.approval.user.get_inverted_full_name()} "
                f"a déjà été {self.prolongation_request.get_status_display().lower()}.",
                extra_tags="toast",
            )
            return HttpResponseRedirect(reverse("approvals:prolongation_requests_list"))
        return super().dispatch(request, *args, **kwargs)


class ProlongationRequestGrantView(ProlongationRequestProcessViewMixin):
    http_method_names = ["post"]
    decision = approvals_enums.ProlongationRequestStatus.GRANTED

    def post(self, request, *args, **kwargs):
        try:
            with (
                maybe_exclusion_violation(Prolongation, "exclude_prolongation_overlapping_dates"),
                maybe_unique_violation(Prolongation, "approvals_prolongation_request_id_key"),
            ):
                self.prolongation_request.grant(request.user)
        except (ExclusionViolationError, UniqueViolationError) as e:
            messages.error(request, str(e), extra_tags="toast")
            return HttpResponseRedirect(
                reverse(
                    "approvals:prolongation_request_show",
                    kwargs={"prolongation_request_id": self.prolongation_request.pk},
                )
            )

        messages.success(
            request,
            f"La prolongation de {self.prolongation_request.approval.user.get_inverted_full_name()} "
            "a bien été acceptée.",
            extra_tags="toast",
        )
        return HttpResponseRedirect(reverse("approvals:prolongation_requests_list"))


def _show_proposed_actions_form(wizard):
    cleaned_data = wizard.get_cleaned_data_for_step("reason") or {}
    return cleaned_data.get("reason") == approvals_enums.ProlongationRequestDenyReason.IAE


class ProlongationRequestDenyView(ProlongationRequestProcessViewMixin, NamedUrlSessionWizardView):
    decision = approvals_enums.ProlongationRequestStatus.DENIED
    template_name = "approvals/prolongation_requests/deny.html"
    form_list = [
        ("reason", ProlongationRequestDenyInformationReasonForm),
        ("reason_explanation", ProlongationRequestDenyInformationReasonExplanationForm),
        ("proposed_actions", ProlongationRequestDenyInformationProposedActionsForm),
    ]
    condition_dict = {
        "proposed_actions": _show_proposed_actions_form,
    }

    def get_form_kwargs(self, step=None):
        if step == "reason":
            return {"employee": self.prolongation_request.approval.user}
        return {}

    def get_prolongation_request_queryset(self):
        return super().get_prolongation_request_queryset().select_related("deny_information")

    def done(self, form_list, *args, **kwargs):
        self.prolongation_request.deny(
            self.request.user,
            ProlongationRequestDenyInformation(**self.get_all_cleaned_data()),
        )
        messages.success(
            self.request,
            f"La prolongation de {self.prolongation_request.approval.user.get_inverted_full_name()} "
            "a bien été refusée.",
            extra_tags="toast",
        )
        return HttpResponseRedirect(reverse("approvals:prolongation_requests_list"))

    def get_step_url(self, step):
        return reverse(self.url_name, kwargs={"prolongation_request_id": self.prolongation_request.pk, "step": step})


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
def suspend(request, approval_id, template_name="approvals/suspend.html"):
    # An approval (a.k.a. PASS IAE) can be suspended either by the SIAE currently hiring the jobseeker or by an
    # authorized France Travail prescriber to whom the jobseeker is assigned.
    if request.from_employer:
        siae = get_current_company_or_404(request)
        approval = get_object_or_404(
            Approval.objects.filter(
                Exists(
                    JobApplication.objects.filter(
                        approval=OuterRef("pk"),
                        to_company=siae,
                        state=JobApplicationState.ACCEPTED,
                    )
                )
            ),
            pk=approval_id,
        )
        if not approval.can_be_suspended_by_siae(siae):
            raise PermissionDenied()
    else:
        if not is_authorized_ft_prescriber(request):
            raise Http404
        approval = get_object_or_404(
            Approval.objects.for_job_seekers_assigned_to(request.user, request.current_organization),
            pk=approval_id,
        )
        if not approval.can_be_suspended:
            raise PermissionDenied()

    back_url = get_safe_url(request, "back_url", fallback_url=reverse("dashboard:index"))
    preview = False

    form = SuspensionForm(approval=approval, data=request.POST or None, **_suspension_author_kwargs(request))
    has_ongoing_contract = Contract.objects.ongoing().filter(job_seeker=approval.user).exists()

    if request.method == "POST" and form.is_valid():
        suspension = form.save(commit=False)
        suspension.created_by = request.user

        if request.POST.get("edit"):
            preview = False
        if request.POST.get("preview"):
            preview = True
        elif request.POST.get("save"):
            suspension.save()
            messages.success(request, "Suspension effectuée.", extra_tags="toast")
            logger.info(
                "user=%s created suspension=%s (approval=%s) from %s to %s",
                request.user.pk,
                suspension.pk,
                approval.pk,
                suspension.start_at,
                suspension.end_at,
            )
            return HttpResponseRedirect(back_url)

    context = {
        "approval": approval,
        "back_url": back_url,
        "form": form,
        "preview": preview,
        "has_ongoing_contract": has_ongoing_contract,
    }
    return render(request, template_name, context)


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
def close(request, approval_id, template_name="approvals/close.html"):
    siae = get_current_company_or_404(request)
    approval = get_object_or_404(
        Approval.objects.filter(
            Exists(
                JobApplication.objects.filter(
                    approval=OuterRef("pk"),
                    to_company=siae,
                    state=JobApplicationState.ACCEPTED,
                )
            )
        ).select_related("user"),
        pk=approval_id,
    )

    if not last_hire_was_made_by_siae(approval.user, siae):
        raise Http404()

    if not can_close_approval(approval):
        raise PermissionDenied()

    back_url = get_safe_url(
        request, "back_url", fallback_url=reverse("approvals:details", kwargs={"public_id": approval.public_id})
    )

    form = CloseApprovalForm(data=request.POST if request.method == "POST" else None)

    if request.method == "POST" and form.is_valid():
        close_approval(approval, closed_by=request.user)
        notifications.ApprovalClosedForJobSeekerNotification(approval.user, siae, approval=approval).send()
        logger.info("user=%s closed approval=%s", request.user.pk, approval.pk)
        messages.success(
            request,
            f"PASS IAE clôturé||Le PASS IAE de {approval.user.get_inverted_full_name()} a bien été clôturé.",
            extra_tags="toast",
        )
        return HttpResponseRedirect(back_url)

    context = {
        "approval": approval,
        "back_url": back_url,
        "form": form,
    }
    return render(request, template_name, context)


def _transfer_suspension_to_employer_if_applicable(request, suspension):
    """
    When an employer edits a suspension issued by an authorized FT prescriber, the employer's SIAE becomes its manager,
    so the prescriber organization (i.e. France Travail) loses the ability to edit or delete the suspension.
    The prescriber organization is kept in order to remember when the suspension was initially created by FT.
    """
    if request.from_employer and suspension.prescriber_organization_id and not suspension.siae_id:
        suspension.siae = request.current_organization


def _suspension_author_kwargs(request):
    if request.from_employer:
        return {"siae": request.current_organization}
    return {"prescriber_organization": request.current_organization}


def _get_suspension(request, suspension_id):
    """Fetch the given suspension the current user is allowed to edit or delete, or raise 404/403.

    A suspension can be managed either by the SIAE currently hiring the jobseeker or by the
    authorized France Travail prescriber organization that created it, until an employer takes it over.
    """
    qs = Suspension.objects.select_related("approval__user").prefetch_related("approval__suspension_set")
    if request.from_employer:
        siae = get_current_company_or_404(request)
        suspension = get_object_or_404(
            qs.filter(
                Exists(
                    JobApplication.objects.filter(
                        approval=OuterRef("approval_id"),
                        to_company=siae,
                        state=JobApplicationState.ACCEPTED,
                    )
                )
            ),
            pk=suspension_id,
        )
        if not suspension.can_be_handled_by_siae(siae):
            raise PermissionDenied()
        return suspension

    # We make sure an unauthorized user always gets a 404 so that the existence of a suspension cannot be probed.
    if not is_authorized_ft_prescriber(request):
        raise Http404
    return get_object_or_404(
        qs.in_progress().filter(prescriber_organization=request.current_organization, siae__isnull=True),
        pk=suspension_id,
    )


@http_methods(db_readonly=["GET", "HEAD", "POST"])
def suspension_action_choice(request, suspension_id, template_name="approvals/suspension_action_choice.html"):
    suspension = _get_suspension(request, suspension_id)

    back_url = get_safe_url(
        request,
        "back_url",
        fallback_url=reverse("approvals:details", kwargs={"public_id": suspension.approval.public_id}),
    )

    if request.method == "POST":
        if request.POST.get("action") == "delete":
            return HttpResponseRedirect(
                reverse(
                    "approvals:suspension_delete",
                    kwargs={"suspension_id": suspension.id},
                    query={"back_url": back_url},
                )
            )

        if request.POST.get("action") == "update_enddate":
            return HttpResponseRedirect(
                reverse(
                    "approvals:suspension_update_enddate",
                    kwargs={"suspension_id": suspension.id},
                    query={"back_url": back_url},
                )
            )

        return HttpResponseBadRequest('invalid "action" parameter')

    context = {
        "suspension": suspension,
        "back_url": back_url,
    }
    return render(request, template_name, context)


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
def suspension_update(request, suspension_id, template_name="approvals/suspension_update.html"):
    """
    Edit the given suspension.
    """

    suspension = _get_suspension(request, suspension_id)

    back_url = get_safe_url(request, "back_url", fallback_url=reverse("dashboard:index"))

    form = SuspensionForm(
        approval=suspension.approval,
        instance=suspension,
        data=request.POST or None,
        **_suspension_author_kwargs(request),
    )
    has_ongoing_contract = Contract.objects.ongoing().filter(job_seeker=suspension.approval.user).exists()

    if request.method == "POST" and form.is_valid():
        suspension = form.save(commit=False)
        suspension.updated_by = request.user
        _transfer_suspension_to_employer_if_applicable(request, suspension)
        suspension.save()
        logger.info(
            "user=%s updated suspension=%s (approval=%s) dates from %s to %s",
            request.user.pk,
            suspension.pk,
            suspension.approval.pk,
            [str(form.initial["start_at"]), str(form.initial["end_at"])],
            [str(form.cleaned_data["start_at"]), str(form.cleaned_data["end_at"])],
        )
        messages.success(request, "Modification de suspension effectuée.", extra_tags="toast")
        return HttpResponseRedirect(back_url)

    context = {
        "suspension": suspension,
        "back_url": back_url,
        "form": form,
        "has_ongoing_contract": has_ongoing_contract,
    }
    return render(request, template_name, context)


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
def suspension_update_enddate(request, suspension_id, template_name="approvals/suspension_update_enddate.html"):
    suspension = _get_suspension(request, suspension_id)

    form = SuspensionEndDateForm(
        approval=suspension.approval,
        instance=suspension,
        data=request.POST or None,
    )

    back_url = get_safe_url(
        request,
        "back_url",
        fallback_url=reverse("approvals:details", kwargs={"public_id": suspension.approval.public_id}),
    )

    if request.method == "POST" and form.is_valid():
        previous_end_at = suspension.end_at
        suspension.end_at = form.cleaned_data["first_day_back_to_work"] - timedelta(days=1)
        suspension.updated_by = request.user
        _transfer_suspension_to_employer_if_applicable(request, suspension)
        suspension.save()
        logger.info(
            "user=%s updated suspension=%s (approval=%s) end date from %s to %s",
            request.user.pk,
            suspension.pk,
            suspension.approval.pk,
            previous_end_at,
            suspension.end_at,
        )
        messages.success(request, "Modification de suspension effectuée.", extra_tags="toast")
        return HttpResponseRedirect(back_url)

    context = {
        "suspension": suspension,
        "secondary_url": reverse(
            "approvals:suspension_action_choice",
            kwargs={"suspension_id": suspension_id},
            query={"back_url": back_url},
        ),
        "reset_url": back_url,
        "form": form,
    }
    return render(request, template_name, context)


def suspension_delete(request, suspension_id, template_name="approvals/suspension_delete.html"):
    """
    Delete the given suspension.
    """

    suspension = _get_suspension(request, suspension_id)

    back_url = get_safe_url(
        request,
        "back_url",
        fallback_url=reverse("approvals:details", kwargs={"public_id": suspension.approval.public_id}),
    )

    if request.method == "POST" and request.POST.get("confirm") == "true":
        old_pk = suspension.pk
        suspension.delete()
        logger.info(
            "user=%s deleted suspension=%s (approval=%s) which ranged from %s to %s",
            request.user.pk,
            old_pk,
            suspension.approval.pk,
            suspension.start_at,
            suspension.end_at,
        )
        messages.success(
            request,
            f"La suspension de {suspension.approval.user.get_inverted_full_name()} a bien été supprimée.",
            extra_tags="toast",
        )
        return HttpResponseRedirect(reverse("approvals:details", kwargs={"public_id": suspension.approval.public_id}))

    context = {
        "suspension": suspension,
        "secondary_url": reverse(
            "approvals:suspension_action_choice",
            kwargs={"suspension_id": suspension_id},
            query={"back_url": back_url},
        ),
        "reset_url": back_url,
        "lost_days": (timezone.localdate() - suspension.start_at).days + 1,
    }
    return render(request, template_name, context)
