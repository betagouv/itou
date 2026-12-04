import logging

from django.conf import settings
from django.contrib import messages
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse

from itou.otp.enums import ResetRequestState
from itou.otp.utils import get_reset_requests_managed_by
from itou.utils.pagination import pager
from itou.utils.readonly import http_methods, readonly_view
from itou.utils.urls import get_safe_url
from itou.www.mfa_reset_requests_views.forms import ResetRequestAcceptForm, ResetRequestFilterForm


logger = logging.getLogger(__name__)

ACCEPT_ACTION = "accept"
DENY_ACTION = "deny"
PROCESSED_BY_ADMIN_MSG = "Traitée par un administrateur de la structure."


def _get_managed_reset_requests_or_404(request):
    reset_requests, members_organizations = get_reset_requests_managed_by(
        request.user, getattr(request, "organizations", None)
    )
    if reset_requests is None:
        raise Http404
    return reset_requests, members_organizations


@readonly_view
def reset_requests_list(request, template_name="mfa_reset_requests_views/list.html"):
    reset_requests, members_organizations = _get_managed_reset_requests_or_404(request)
    form = ResetRequestFilterForm(data=request.GET)
    if form.is_valid() and form.cleaned_data["only_pending"]:
        reset_requests = reset_requests.pending()
    page = pager(reset_requests.order_by("-created_at", "-pk"), request.GET.get("page"), settings.PAGE_SIZE_DEFAULT)
    for reset_request in page:
        reset_request.organizations = members_organizations[reset_request.user_id]
    context = {
        "form": form,
        "pager": page,
        "matomo_custom_title": "Demandes de réinitialisation 2FA",
        "back_url": get_safe_url(request, "back_url", fallback_url=reverse("dashboard:index")),
    }
    return render(request, template_name, context)


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
def reset_request_details(request, reset_request_pk, template_name="mfa_reset_requests_views/details.html"):
    reset_requests, members_organizations = _get_managed_reset_requests_or_404(request)
    if request.method == "POST":
        reset_requests = reset_requests.select_for_update(of=("self",), no_key=True)
    reset_request = get_object_or_404(reset_requests, pk=reset_request_pk)
    is_suspicious = reset_request.is_suspicious
    list_url = reverse("mfa_reset_requests_views:list", query={"only_pending": "on"})
    form = ResetRequestAcceptForm(is_suspicious=is_suspicious)

    if request.method == "POST":
        if reset_request.state != ResetRequestState.PENDING:
            messages.warning(request, "Cette demande a déjà été traitée.", extra_tags="toast")
            return HttpResponseRedirect(list_url)
        user_name = reset_request.user.get_full_name()
        action = request.POST.get("action")
        if action == DENY_ACTION:
            reset_request.deny(user=request.user, msg=PROCESSED_BY_ADMIN_MSG)
            logger.info("User %s denied 2FA reset request %s", request.user.pk, reset_request.pk)
            messages.success(
                request, f"La demande de réinitialisation de {user_name} a été refusée.", extra_tags="toast"
            )
            return HttpResponseRedirect(list_url)
        if action == ACCEPT_ACTION:
            form = ResetRequestAcceptForm(data=request.POST, is_suspicious=is_suspicious)
            if form.is_valid():
                reset_request.accept(user=request.user, msg=PROCESSED_BY_ADMIN_MSG)
                logger.info("User %s accepted 2FA reset request %s", request.user.pk, reset_request.pk)
                messages.success(
                    request,
                    f"La demande de réinitialisation de {user_name} a été acceptée. "
                    "Un lien pour configurer une nouvelle double authentification lui a été envoyé.",
                    extra_tags="toast",
                )
                return HttpResponseRedirect(list_url)

    context = {
        "reset_request": reset_request,
        "matomo_custom_title": "Demande de réinitialisation 2FA",
        "organizations": members_organizations[reset_request.user_id],
        "is_suspicious": is_suspicious,
        "is_pending": reset_request.state == ResetRequestState.PENDING,
        "form": form,
        "back_url": list_url,
        "ACCEPT_ACTION": ACCEPT_ACTION,
        "DENY_ACTION": DENY_ACTION,
    }
    return render(request, template_name, context)
