import weakref
from math import ceil

import sentry_sdk
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.db import connection
from django.http import HttpResponseRedirect, JsonResponse
from django.http.response import HttpResponse, HttpResponseServerError
from django.shortcuts import render
from django.urls import reverse
from django.utils.cache import add_never_cache_headers
from django.utils.module_loading import import_string

from itou.utils.legal_terms import terms_acceptance_required
from itou.utils.logging import current_organization_info
from itou.utils.redaction import ANONYMOUS_USER_ID
from itou.utils.throttling import FailSafeAnonRateThrottle, FailSafeUserRateThrottle


def sentry_user_id(get_response):
    """Attach the ID of the current user (and nothing else about them) to Sentry events.

    The user is read when the event is built rather than when the request comes in: the API
    authenticates inside the view, long after this middleware ran, and hijack and
    `AutoLoginMiddleware` replace `request.user` along the way. So this middleware does not
    need `request.user` to exist yet, and comes first to cover the errors of every other one.
    """

    def middleware(request):
        # weak reference so the processor, which Sentry keeps on its scope, doesn't keep the request alive
        # after the response: the processor then returns the event untouched if the request is gone
        weak_request = weakref.ref(request)

        def user_id_event_processor(event, _hint):
            request = weak_request()
            if request is None:
                return event
            try:
                user_id, tags = _sentry_user_id_and_tags(request)
            except Exception:
                # An event processor that raises drops the event, since sentry-sdk 3.0. Reading the
                # user can raise (the DB being down, for instance), and the event is better sent
                # without the user, as sentry-sdk 2.x did, than lost
                return event
            event["user"] = {"id": user_id}
            event.setdefault("tags", {}).update(tags)
            return event

        # The isolation scope is forked for each request by the SDK's WSGI middleware,
        # so this processor does not leak to the next one
        # https://docs.sentry.io/platforms/python/enriching-events/event-processors/
        sentry_sdk.get_isolation_scope().add_event_processor(user_id_event_processor)
        return get_response(request)

    return middleware


def _sentry_user_id_and_tags(request):
    """Describe the user of `request` by an ID and tags that name no one."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        user_id = ANONYMOUS_USER_ID
    elif user.pk is None:
        # itou.api.auth.ServiceAccount is authenticated by token, without a database row
        user_id = "api_service_account"
    else:
        user_id = str(user.pk)
    # The facts `ItouDataDogJSONFormatter` already records as `usr.kind` and
    # `usr.organization_id`: they say who ran into the error without naming anyone
    tags = {key: str(value) for key, value in current_organization_info(request).items()}
    if kind := getattr(user, "kind", None):
        tags["user_kind"] = kind
    return user_id, tags


def never_cache(get_response):
    def middleware(request):
        response = get_response(request)
        if request.user.is_authenticated:
            add_never_cache_headers(response)
        return response

    return middleware


class RateLimitMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        # Django REST Framework handles the rate limiting on the API.
        if "itou.api" not in request.resolver_match.app_names:
            throttler = FailSafeUserRateThrottle() if request.user.is_authenticated else FailSafeAnonRateThrottle()
            if not throttler.allow_request(request, None):
                retry_after = throttler.wait()
                if retry_after is not None:
                    retry_after = f"{ceil(retry_after)} secondes"
                return render(request, "429.html", context={"retry_after": retry_after}, status=429)
        return None


def public_health_check(get_response):
    def middleware(request):
        """
        Bypass ALLOWED_HOSTS checks

        CleverCloud probes access this path through IP directly, we don’t want to serve
        a 400 BadRequest because the request Host header is not in the ALLOWED_HOSTS.
        """
        if request.path == "/check-health":
            body = b"Healthy\n"
            ok_response = HttpResponse(
                body,
                content_type="text/plain",
                charset="utf-8",
                # CommonMiddleware is later in the middleware chain, and it checks ALLOWED_HOSTS.
                headers={
                    "Content-Length": str(len(body)),
                },
            )
            if settings.MAINTENANCE_MODE is True:
                return ok_response

            try:
                with connection.cursor() as c:
                    c.execute("SELECT 'check-database-connection'")
                cache.get("check-cache-connection")
                default_storage.exists("check-s3-file-access.txt")
                return ok_response
            except Exception as e:
                sentry_sdk.capture_exception(e)
                return HttpResponseServerError()
        return get_response(request)

    return middleware


def maintenance(get_response):
    def middleware(request):
        if settings.MAINTENANCE_MODE is True:
            if request.content_type == "application/json":
                return JsonResponse({"error": settings.MAINTENANCE_DESCRIPTION or "maintenance en cours"}, status=503)
            request.user = AnonymousUser()  # for itou.utils.context_processors.matomo
            return render(
                request, "static/maintenance.html", context={"description": settings.MAINTENANCE_DESCRIPTION}
            )
        return get_response(request)

    return middleware


class ComplianceMiddleware:
    """Base middleware redirecting authenticated users to a compliance page they must go through before using the app.

    Subclasses define when the redirection is needed, and the name of the view it leads to. That view is exempt from
    its own redirection and from the ones of the middlewares placed after (to avoid loops between them), but not from
    the ones of the middlewares placed before: they chain in the settings order.
    """

    redirect_view_name = None
    exempted_path_prefixes = ("/accounts/",)
    exempted_app_names = (
        "logout",
        "itou.api",
        # Anyway, this should be only reachable by superusers and staff members... But we don't want
        # professionals reaching these endpoints to first go through the compliance page and then get a 403/404
        "admin",
        "itou_staff_views",
        "otp_views",
    )

    def __init__(self, get_response):
        self.get_response = get_response
        # Our own page/redirection and the ones of the compliance middlewares placed before us
        self.exempted_view_names = set()
        for middleware_path in settings.MIDDLEWARE:
            middleware = import_string(middleware_path)
            if isinstance(middleware, type) and issubclass(middleware, ComplianceMiddleware):
                self.exempted_view_names.add(middleware.redirect_view_name)
            if middleware is type(self):
                break

    def __call__(self, request):
        return self.get_response(request)

    def must_redirect(self, request):
        raise NotImplementedError

    def get_redirect_url(self, request):
        return reverse(self.redirect_view_name, query={"next": request.get_full_path()})

    def process_view(self, request, view_func, view_args, view_kwargs):
        if not getattr(view_func, "login_required", True):
            return None  # don't block public endpoints
        if not request.user.is_authenticated:
            return None
        if getattr(request.user, "is_hijacked", False):
            return None  # an admin impersonating a user must never answer in their name
        if not self.must_redirect(request):
            return None
        if request.method == "POST" or request.htmx:
            return None  # avoid a brutal redirection for HTMX requests or form submissions
        if request.path.startswith(self.exempted_path_prefixes):
            return None
        if not (match := getattr(request, "resolver_match", None)):
            return None
        if match.view_name in self.exempted_view_names:
            return None
        top_level_app_name = match.app_names[0] if match.app_names else ""
        if top_level_app_name in self.exempted_app_names:
            return None
        if getattr(view_func, "_skip_compliance_checks", False):  # views can be decorated to be exempt from the check
            return None
        return HttpResponseRedirect(self.get_redirect_url(request))


class TermsAcceptanceMiddleware(ComplianceMiddleware):
    """Middleware to ensure that professionals have accepted the latest terms before accessing the app."""

    redirect_view_name = "legal-terms"

    def must_redirect(self, request):
        return terms_acceptance_required(request.user)


class EmailTrackingConsentMiddleware(ComplianceMiddleware):
    """Middleware to ensure that users have answered whether they consent to email open tracking."""

    redirect_view_name = "dashboard:email_tracking_consent"

    def must_redirect(self, request):
        if not settings.REQUIRE_EMAIL_TRACKING_CONSENT:
            return False
        return request.user.must_answer_email_tracking_consent


class MissingPhoneMiddleware(ComplianceMiddleware):
    """Ensure that professionals have provided a valid phone number before accessing the app.

    Our support team may need it to confirm the identity of a professional who lost access to their account
    (e.g. during the process of resetting their MFA).
    """

    redirect_view_name = "dashboard:edit_user_phone"
    # Professionals going through signup may not have an organization yet, so we don't redirect them to the dashboard.
    exempted_path_prefixes = ComplianceMiddleware.exempted_path_prefixes + ("/signup/",)

    def must_redirect(self, request):
        return request.user.must_provide_phone


class RedirectToNewDomainMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        url = _get_redirect_url(request)
        if url is None:
            return None
        return HttpResponseRedirect(url)


def _get_redirect_url(request):
    if not settings.REDIRECT_TO_NEW_DOMAIN:
        return None
    if request.get_host() == settings.NEW_DOMAIN:
        return None
    if request.path.startswith("/api/"):
        # Clients of our API may not handle redirections. Let them
        # some time before redirecting (or maybe never redirect
        # them if we still see calls to the old domain in logs).
        return None
    if request.path.startswith(reverse("otp_views:verify_otp")):
        # Don't redirect to the new domain, otherwise the user will
        # end up at "new.domain/otp/verify" and it will look like the
        # user has been disconnected (which they are not).
        return None
    if request.path == reverse("france_connect:sector_identifier"):
        # We are not sure that France Connect would follow the
        # redirection. Be defensive and don't redirect.
        return None
    if request.method != "GET":
        # Don't redirect POST, DELETE, etc.: if the user visits the
        # old domain _before_ we enable the redirection for them, then
        # POST data and we redirect them to the new domain where they
        # never authenticated, they will lose data.
        # FIXME (dbaty, 2026-08-20): remove this once all users
        # are redirected to the new domain (see `if block below).
        return None
    user = request.user
    # Do not redirect authenticated users (except staff), to avoid
    # disruption by the login form appearing on the new domain when
    # the user has never logged in there.
    if user and user.is_authenticated and not user.is_staff:
        return None

    return f"https://{settings.NEW_DOMAIN}{request.get_full_path()}"
