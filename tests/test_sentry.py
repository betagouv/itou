import copy
import json
import logging
import re
import urllib.parse

import httpx
import pytest
import respx
import sentry_sdk
from django.apps import apps
from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.db import DatabaseError
from django.http import HttpResponseServerError
from django.urls import include, path
from django.utils.functional import SimpleLazyObject
from rest_framework.permissions import IsAuthenticated
from rest_framework.test import APIClient
from rest_framework.views import APIView
from sentry_sdk._types import SENSITIVE_DATA_SUBSTITUTE, AnnotatedValue
from sentry_sdk.utils import iter_event_stacktraces

from config.sentry import (
    PII_SCRUBBING_FAILED,
    SENSITIVE_API_PARAMETERS,
    SENSITIVE_KEY_FRAGMENTS,
    _is_sensitive_key,
    scrub_sensitive_data,
    scrubbed_repr,
    sentry_init,
    strip_sentry_sensitive_data,
    strip_sentry_sensitive_data_from_span,
)
from itou.api.auth import ServiceTokenAuthentication
from itou.api.models import ServiceToken
from itou.archive.tasks import async_delete_contact
from itou.eligibility.enums import AdministrativeCriteriaKind
from itou.eligibility.tasks import certify_criterion_with_api_particulier
from itou.nexus.enums import Service
from itou.users.enums import UserKind
from itou.utils.apis import api_particulier
from itou.utils.apis.france_travail_agent import get_user_data
from itou.utils.apis.geocoding import call_ban_geocoding_api
from itou.utils.apis.pole_emploi import Endpoints, PoleEmploiAPIException, PoleEmploiRoyaumePartenaireApiClient
from itou.utils.mocks.pole_emploi import RESPONSES, ResponseKind
from itou.utils.redaction import ANONYMOUS_USER_ID, REDACTED
from itou.www.middleware import sentry_user_id
from tests.companies.factories import CompanyMembershipFactory
from tests.eligibility.factories import IAEEligibilityDiagnosisFactory
from tests.users.factories import JobSeekerFactory


pytestmark = pytest.mark.usefixtures("sentry", "clean_sentry_scope")

# What `data_collection` makes the SDK substitute, before_send substitutes ours
REDACTION_MARKERS = (REDACTED, SENSITIVE_DATA_SUBSTITUTE)

# An API parameter reaches the event raw, in a request kwarg or an exception message (`prenoms[]`),
# or percent-encoded, in the query string of a URL (`prenoms%5B%5D`)
API_PARAMETER_SPELLINGS = frozenset(
    spelling for name in SENSITIVE_API_PARAMETERS for spelling in (name, urllib.parse.quote(name, safe=""))
)


@pytest.fixture(name="clean_sentry_scope")
def clean_sentry_scope_fixture():
    """Isolate the test from the breadcrumbs and event processors left behind by the previous ones.

    The SDK keeps its scopes for the whole process, and an event is built from the
    breadcrumbs of the isolation scope *and* of the current one. Without forking
    both, every HTTP request and INFO log of the test suite ends up in the events
    captured here. Forking means the buffers can be emptied without affecting the
    rest of the run.
    """
    with sentry_sdk.isolation_scope() as isolation_scope, sentry_sdk.new_scope() as scope:
        for forked_scope in (isolation_scope, scope):
            forked_scope.clear()  # clear the entire scope, including breadcrumbs, tags, extras, etc.
            # `clear()` keeps the event processors. The test client bypasses the per-request fork
            # of the SDK, so those added by `sentry_user_id` in earlier tests are still there
            forked_scope._event_processors.clear()
        yield


@pytest.fixture(autouse=True)
def forget_reported_span_scrubbing_failures(monkeypatch):
    """Each test meets the failures of the span scrubber as if for the first time."""
    monkeypatch.setattr("config.sentry._reported_span_scrubbing_failures", set())


@pytest.fixture(name="prepare_event_spy")
def prepare_event_spy_fixture(mocker):
    return mocker.spy(sentry_sdk.client._Client, "_prepare_event")


@pytest.fixture(name="captured_event")
def captured_event_fixture(prepare_event_spy):
    """Return the one event the test captured."""

    def captured_event():
        assert prepare_event_spy.call_count == 1
        return prepare_event_spy.spy_return

    return captured_event


def event_payload(event):
    """Serialize an event, minus the source lines Sentry attaches to every frame.

    Those lines quote our own source, which names the sensitive keys verbatim (`profile.nir`,
    `job_seeker.first_name`, …), and no scan can tell them apart from a leaked value. They are
    checked-in code, never personal data.

    Values the SDK scrubbed are rendered as their placeholder: `AnnotatedValue` is not JSON
    serializable, and its repr would hide that placeholder behind an object address, which no
    assertion below could tell from a leak.
    """
    event = copy.deepcopy(event)
    for stacktrace in iter_event_stacktraces(event):
        for frame in stacktrace.get("frames", []):
            for source_key in ["pre_context", "context_line", "post_context"]:
                frame.pop(source_key, None)
    # `ensure_ascii` would escape the accents of a French name, hiding it from the scans below.
    return json.dumps(
        event,
        default=lambda value: value.value if isinstance(value, AnnotatedValue) else repr(value),
        ensure_ascii=False,
    )


def assert_sensitive_values_are_redacted(payload):
    """Assert every API parameter found in the event is followed by a redaction marker.

    The birth date and the birth place are digits, which collide with unrelated numbers of
    the event (package versions, event ids, …), so they cannot be looked up as-is: they are
    checked through the key that carries them.

    Only `SENSITIVE_API_PARAMETERS` are looked up this way. The names and fragments such as
    `first_name` are ordinary words that the event mentions without carrying a value (a Django
    field list, a line of our own source), and `SENSITIVE_API_RESPONSE_FIELDS` never appear in
    a request, so both are checked by value in the tests instead.
    """
    # Longest first: "prenom" must not match where "prenoms%5B%5D" is meant.
    spellings = sorted(API_PARAMETER_SPELLINGS, key=lambda spelling: (-len(spelling), spelling))
    keys = "|".join(re.escape(spelling) for spelling in spellings)
    # A key is only interesting when a value follows it.
    for match in re.finditer(rf"\b(?:{keys})(?=[=:'\"\\])(.{{0,32}})", payload):
        # What separates a key from its value depends on where it appears: "=" in a query
        # string, "': '" in the repr of the params dict, escaped quotes in nested JSON…
        value = match.group(1).lstrip("\\'\": =")
        assert value.startswith(REDACTION_MARKERS), f"PII in the Sentry event: {match.group(0)}"


def assert_no_pii(payload, *values):
    """Assert that none of `values` is in the event, whatever its case, nor any API parameter value."""
    assert '"vars"' in payload  # guard against a false negative
    for value in values:
        assert value.upper() not in payload.upper()
    assert_sensitive_values_are_redacted(payload)


def test_before_send_http_breadcrumb_sanitizer(respx_mock, captured_event):
    url = "https://example.com/"
    params = {
        "foobar": 34,
        "nomNaissance": "Martin",
        "prenoms[]": "Jean",
        "jourDateNaissance": 12,
        "moisDateNaissance": 5,
        "anneeDateNaissance": 1980,
    }
    respx_mock.get(url, params=params).mock(return_value=httpx.Response(418))
    httpx.get(url, params=params)
    sentry_sdk.capture_message("Test message")
    event = captured_event()
    assert event["message"] == "Test message"
    http_breadcrumbs = [breadcrumb for breadcrumb in event["breadcrumbs"]["values"] if breadcrumb["type"] == "http"]
    [http_breadcrumb] = http_breadcrumbs
    # Every value goes, `foobar` included: an outgoing query string is redacted whatever its
    # parameters are, so a client added tomorrow needs no entry in any list
    assert http_breadcrumb["data"]["http.query"] == (
        "foobar=_REDACTED_&nomNaissance=_REDACTED_&prenoms%5B%5D=_REDACTED_"
        "&jourDateNaissance=_REDACTED_&moisDateNaissance=_REDACTED_&anneeDateNaissance=_REDACTED_"
    )


@pytest.fixture(name="certifiable_diagnosis")
def certifiable_diagnosis_fixture():
    return IAEEligibilityDiagnosisFactory(
        certifiable=True,
        criteria_kinds=[AdministrativeCriteriaKind.RSA],
        job_seeker__first_name="Jean-Michel",
        job_seeker__last_name="Tardiveau",
        # born in France also sends the birth place to the API
        job_seeker__born_outside_france=False,
        job_seeker__born_in_france=True,
    )


@pytest.mark.usefixtures("api_particulier_settings")
@pytest.mark.parametrize(
    "mock_kwargs,exception",
    [
        pytest.param(
            {"return_value": httpx.Response(502, text="Bad Gateway (non-JSON response)")},
            httpx.HTTPStatusError,
            id="down",
        ),
        pytest.param({"side_effect": httpx.ConnectTimeout("timed out")}, httpx.TransportError, id="unreachable"),
    ],
)
def test_no_pii_in_event_when_api_particulier_fails(
    respx_mock, certifiable_diagnosis, captured_event, mock_kwargs, exception
):
    """The identity of the job seeker must not reach Sentry when API Particulier fails.

    An error response puts the URL, query string included, in the message of the exception. A
    transport error raises from inside httpx, whose own frames hold the query parameters: nothing
    the client does can scrub those frames, so this is the case the per-call-site redaction in
    api_particulier._request cannot cover.
    """
    criterion = certifiable_diagnosis.selected_administrative_criteria.get()
    endpoint = api_particulier.ENDPOINTS[AdministrativeCriteriaKind.RSA]
    respx_mock.get(settings.API_PARTICULIER_BASE_URL + endpoint).mock(**mock_kwargs)

    # This is what the Huey integration does with a failing task
    try:
        certify_criterion_with_api_particulier(criterion)
    except exception:
        sentry_sdk.capture_exception()
    else:
        pytest.fail("API Particulier errors should bubble up so that the task is retried.")

    job_seeker = certifiable_diagnosis.job_seeker
    assert_no_pii(event_payload(captured_event()), job_seeker.first_name, job_seeker.last_name)


@respx.mock
def test_no_pii_in_event_when_france_travail_fails(captured_event):
    """France Travail receives the NIR, which _request holds as a local while it raises."""
    respx.post("https://auth.fr/connexion/oauth2/access_token?realm=%2Fpartenaire").respond(
        200, json={"token_type": "foo", "access_token": "batman", "expires_in": 3600}
    )
    respx.post("https://pe.fake/rechercheindividucertifie/v1/rechercheIndividuCertifie").respond(
        500, json={"message": "Internal Server Error"}
    )
    job_seeker = JobSeekerFactory(first_name="Jean-Michel", last_name="Tardiveau")
    profile = job_seeker.jobseeker_profile
    api_client = PoleEmploiRoyaumePartenaireApiClient("https://pe.fake", "https://auth.fr", "foobar", "pe-secret")

    try:
        api_client.recherche_individu_certifie(
            job_seeker.first_name, job_seeker.last_name, profile.birthdate, profile.nir
        )
    except PoleEmploiAPIException:
        sentry_sdk.capture_exception()
    else:
        pytest.fail("A 500 from France Travail should raise.")

    assert_no_pii(event_payload(captured_event()), profile.nir, job_seeker.first_name, job_seeker.last_name)


@pytest.fixture(name="france_travail_agent_api")
def france_travail_agent_api_fixture(settings, respx_mock):
    """Mock the France Travail agent API up to the call that fails.

    Only the routes actually reached are registered: `respx_mock` asserts they all are.
    """
    settings.API_ESD = {
        "BASE_URL": "https://pe.fake",
        "AUTH_BASE_URL_AGENT": "https://auth.fr",
        "KEY": "foobar",
        "SECRET": "pe-secret",
    }
    respx_mock.post(f"{settings.API_ESD['AUTH_BASE_URL_AGENT']}/connexion/oauth2/access_token?realm=%2Fagent").respond(
        200, json={"token_type": "Bearer", "access_token": "Catwoman", "expires_in": 1499}
    )
    respx_mock.post(f"{settings.API_ESD['BASE_URL']}{Endpoints.RECHERCHER_USAGER_NUMERO_FRANCE_TRAVAIL}").respond(
        200, json=RESPONSES[Endpoints.RECHERCHER_USAGER_NUMERO_FRANCE_TRAVAIL][ResponseKind.CERTIFIED]
    )
    respx_mock.get(settings.API_ESD["BASE_URL"] + Endpoints.INFORMATIONS_ADMINISTRATIVES_USAGER).respond(
        200, json=RESPONSES[Endpoints.INFORMATIONS_ADMINISTRATIVES_USAGER][ResponseKind.CERTIFIED]
    )
    # The identity is already fetched and parsed when this one blows up
    respx_mock.get(settings.API_ESD["BASE_URL"] + Endpoints.STATUT_USAGER).respond(500, json={"message": "Boom"})


@pytest.mark.usefixtures("france_travail_agent_api")
def test_no_pii_in_event_when_france_travail_user_data_fails(captured_event):
    """France Travail answers with the identity of the job seeker, under its own field names.

    When a call fails, `get_user_data` logs the error, and the logging integration sends it to
    Sentry with the local variables of every frame of the traceback. Two of those locals are a
    problem:

    * the raw API response: its keys (`etatCivil`, `prenom`, …) are not request parameters,
      so the list of sensitive keys does not cover them.
    * the parsed `AdministrativeData`: it is serialized as a string (its repr), and a string
      has no keys left to match, so key based scrubbing cannot redact what is inside.

    That is why this test looks for the values themselves instead of relying on key names.
    """
    ft_id = "ft-id-of-jean-michel"

    assert get_user_data(ft_id) is None

    identity = RESPONSES[Endpoints.INFORMATIONS_ADMINISTRATIVES_USAGER][ResponseKind.CERTIFIED]
    address = identity["adresses"][0]
    assert_no_pii(
        event_payload(captured_event()),
        ft_id,  # what every frame down to the failing call holds as a local
        identity["etatCivil"]["nom"],
        identity["etatCivil"]["prenom"],
        identity["etatCivil"]["nir"],
        identity["emails"][0]["adresseEmail"],
        identity["telephones"][0]["numeroTelephone"],
        address["numeroTypeLibelleVoie"],
        address["complementAdresse"],
        address["libelleCommune"],
    )


def test_no_pii_in_a_mapping_nested_deeper_than_the_sdk_serializes(captured_event):
    """Past 5 levels, the SDK serializes a mapping as its repr: a string, where keys are text.

    The value of a sensitive key can be a mapping itself, whose own keys name nobody, so it is
    only redacted as long as the keys are keys.
    """
    response = {
        "data": {"individu": {"etatCivil": {"identite": {"nom": "TARDIVEAU", "adresse": {"ligne": "Croix-Nivert"}}}}}
    }

    try:
        response["data"]["individu"]["statut"]
    except KeyError:
        sentry_sdk.capture_exception()

    payload = event_payload(captured_event())
    assert "{'nom': " in payload  # guard against a false negative: the mapping did become a string
    assert_no_pii(payload, "TARDIVEAU", "Croix-Nivert")


def test_no_credential_in_a_json_body_held_as_a_string(respx_mock, captured_event):
    """httpx holds the body it sends as a string, which no key based scrubbing reads.

    Such as the old and new passwords of `itou.utils.apis.api_entreprise.renew_password`.
    """
    respx_mock.post("https://api.insee.fake/renew").mock(side_effect=httpx.ConnectTimeout("timed out"))

    try:
        httpx.post(
            "https://api.insee.fake/renew",
            content=json.dumps({"oldPassword": "0ld-s3cr3t", "newPassword": "n3w-s3cr3t"}),
        )
    except httpx.ConnectTimeout:
        sentry_sdk.capture_exception()

    payload = event_payload(captured_event())
    assert "oldPassword" in payload  # guard against a false negative
    assert_no_pii(payload, "0ld-s3cr3t", "n3w-s3cr3t")


def test_no_pii_in_event_when_geocoding_fails(respx_mock, settings, captured_event):
    """The home address of the job seeker travels in the query string of the geocoding call.

    It leaks twice over: through the `HttpxIntegration` breadcrumb, whose `http.query` is the
    query string itself, and through the INFO log below it, whose message quotes the whole URL.
    Neither name appears in the list of sensitive parameters (q and postcode do not look sensitive),
    so these two are redacted whatever their value.
    """
    settings.API_GEOPF_BASE_URL = "http://ban-api"
    address, post_code = "112 rue de la Croix-Nivert", "75015"
    respx_mock.get("http://ban-api/geocodage/search/").respond(500, text="Internal Server Error")

    assert call_ban_geocoding_api(address, post_code=post_code) is None
    # Breadcrumbs are only sent attached to an event: capture one so the ones recorded above show up in the payload.
    sentry_sdk.capture_message("Test message")

    payload = event_payload(captured_event())
    assert "ban-api" in payload  # guard against a false negative
    for pii in [address, post_code, "rue+de+la+Croix-Nivert"]:
        assert pii not in payload


def test_our_own_query_string_stays_readable():
    """Blanket redaction is for outgoing calls: the filters of our own pages are worth keeping.

    Sentry stores our request as a `url` without the query and a `query_string` without the
    host, so neither looks like the outgoing URL the blanket rule matches. What is left there
    is the denylist, on parameter names.
    """
    event = {
        "request": {
            "url": "https://emplois.inclusion.beta.gouv.fr/admin/users/user/",
            "query_string": "page=2&status=new&nir=180081380021",
        }
    }

    scrubbed = scrub_sensitive_data(event)

    assert scrubbed["request"]["query_string"] == f"page=2&status=new&nir={REDACTED}"


def test_contact_details_are_scrubbed_wherever_they_are_keyed():
    """The RDV-Insertion invitation payload, which `capture_exception` serializes as a frame local."""
    data = {
        "user": {
            "first_name": "Jean-Michel",
            "last_name": "Tardiveau",
            "title": "monsieur",
            "role": "demandeur",
            "email": "jean-michel@example.com",
            "phone_number": "0612345678",
            "birth_date": "25/07/1979",
            "address": "112 rue de la Croix-Nivert, 75015 Paris",
        }
    }

    scrubbed = scrub_sensitive_data(data)["user"]

    assert scrubbed == {
        "first_name": REDACTED,
        "last_name": REDACTED,
        "title": "monsieur",  # not identifying on its own, and it tells the invitation apart
        "role": "demandeur",
        "email": REDACTED,
        "phone_number": REDACTED,
        "birth_date": REDACTED,
        "address": REDACTED,
    }


def test_credentials_are_scrubbed():
    """The OIDC token exchanges keep their `client_secret` in a frame local while they raise.

    A leaked secret is a rotation incident rather than a privacy one, but it reaches Sentry the
    same way. `DEFAULT_DENYLIST` matches keys exactly, so its `secret` never covered this one.
    """
    data = {"client_id": "itou", "client_secret": "s3cr3t", "code": "abc", "grant_type": "authorization_code"}

    assert scrub_sensitive_data(data) == {
        "client_id": "itou",
        "client_secret": REDACTED,
        "code": "abc",
        "grant_type": "authorization_code",
    }


def test_degraded_event_when_scrubbing_fails(mocker, captured_event):
    """A crash in the scrubber must not leak the event, nor silence the alert."""
    mocker.patch("config.sentry.scrub_sensitive_data", side_effect=RuntimeError("boom for jean-michel@example.com"))

    try:
        raise ValueError("original error")
    except ValueError:
        sentry_sdk.capture_exception()

    event = captured_event()
    assert event["message"] == PII_SCRUBBING_FAILED
    assert event["tags"]["pii_scrubbing"] == "failed"
    assert event["tags"]["exception_type"] == "ValueError"
    # Why the scrubber failed, but not its message, which can quote what it was scrubbing
    assert event["tags"]["pii_scrubbing_error"] == "RuntimeError"
    assert event["tags"]["pii_scrubbing_location"].startswith("sentry.py:")
    # Grouped by the original error, so that muting one issue does not mute them all
    assert event["fingerprint"] == ["pii-scrubbing-failed", "ValueError"]
    assert event["event_id"]  # `capture_event` reads it to build the envelope header
    payload = event_payload(event)
    # The stack frames are the whole point: they are what carries the local variables.
    assert '"vars"' not in payload
    assert "jean-michel" not in payload


def test_last_resort_event_when_the_degraded_event_fails_too(mocker, captured_event):
    """The fallback of the fallback must still be an event Sentry can send."""
    mocker.patch("config.sentry.scrub_sensitive_data", side_effect=RuntimeError("boom"))
    mocker.patch("config.sentry.degraded_event", side_effect=RuntimeError("boom too"))
    transport = mocker.patch.object(sentry_sdk.get_client(), "transport")

    try:
        raise ValueError("original error")
    except ValueError:
        event_id = sentry_sdk.capture_exception()

    assert captured_event() == {
        "event_id": event_id,
        "message": PII_SCRUBBING_FAILED,
        "level": "error",
        "tags": {"pii_scrubbing": "failed"},
    }
    # Without `event_id`, `capture_event` raises while building the envelope header and
    # `capture_internal_exceptions` swallows it: the alert would be lost just as silently.
    assert transport.capture_envelope.call_count == 1


def test_scrubbing_reaches_nested_frame_variables():
    """`before_send` is the only scrubbing layer, so it has to reach every depth on its own.

    sentry-sdk 3.0 removed the SDK's `EventScrubber`, which used to run first and which this
    asserted on. Nothing else looks inside the params dict a frame holds.
    """
    frame = {"vars": {"nir": "180081380021", "params": {"nomNaissance": "TARDIVEAU"}}}

    scrubbed = scrub_sensitive_data({"exception": {"values": [{"stacktrace": {"frames": [frame]}}]}})

    scrubbed_frame = scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]
    assert scrubbed_frame["vars"] == {"nir": REDACTED, "params": {"nomNaissance": REDACTED}}


@pytest.mark.parametrize(
    "key,expected",
    [
        # Personal fields, whether a list names them or only a fragment matches them
        ("nomNaissance", True),
        ("date_naissance", True),
        ("birth_place", True),  # the field a list of key names kept missing
        ("birth_country_id", True),
        ("adresseEmail", True),
        ("numeroTelephone", True),
        ("address_line_1", True),
        ("contact_phone", True),
        ("client_secret", True),
        # Names, whatever prefixes them
        ("referent_first_name", True),
        ("user_first_name", True),
        ("job_seeker_last_name", True),
        ("candidat_nom", True),
        ("contact_full_name", True),
        ("hexa_lane_name", True),
        ("ip", True),
        # The temporary number standing in for a missing NIR, whatever surrounds it
        ("ntt", True),
        ("existing_ntt", True),
        ("ntt_parts", True),
        # The France Travail identifier, under each of its names
        ("pole_emploi_id", True),
        ("job_seeker_france_travail_id", True),
        ("ft_id", True),
        # Credentials, which `data_collection` stopped the SDK from scrubbing for us
        ("password", True),
        ("authorization", True),
        ("proxy_authorization", True),
        ("sessionid", True),
        ("x_forwarded_for", True),
        ("x_real_ip", True),
        ("remote_addr", True),
        ("key", True),  # the TOTP secret of the OTP views
        ("sid", True),
        ("auth", True),
        ("cookie", True),
        ("private_key", True),
        # Ordinary words a fragment must not swallow, and the exceptions to it
        ("template_name", False),
        ("model_name", False),
        ("cache_key", False),
        ("residence", False),
        ("draft_id", False),
        ("author", False),
        ("denominationUniteLegale", False),
        ("nombre", False),
        ("description", False),
        ("siret", False),
        ("content_type", False),  # unlike the camelCase `contentType`, which holds `ntt`
        ("email_id", False),
        ("lack_of_nir_reason", False),
        ("lack_of_pole_emploi_id_reason", False),
        ("pe_obfuscated_nir", False),
        ("require_phone_interview", False),
        ("authorization_status", False),  # the habilitation of a prescriber organization, not a credential
        ("training_session", False),
        ("email_address_id", False),
        ("email_address", True),  # the allauth `EmailAddress` that the ID above points at
        ("email_tracking_consent", False),
    ],
)
def test_is_sensitive_key(key, expected):
    assert _is_sensitive_key(key) is expected


def test_data_collection_leaves_no_category_to_its_default():
    """Opting into `data_collection` makes every field left out fall back to collecting.

    Asserting the whole resolved mapping is what stops a later edit, or an SDK upgrade adding a
    category, from quietly turning collection back on.
    """
    assert sentry_sdk.get_client().options["data_collection"] == {
        "user_info": False,
        "cookies": {"mode": "off"},
        "http_headers": {"request": {"mode": "denylist", "terms": ["forwarded", "-ip", "remote-", "via", "-user"]}},
        "http_bodies": ["incoming_request"],
        "url_query_params": {"mode": "denylist", "terms": sorted(SENSITIVE_KEY_FRAGMENTS)},
        "graphql": {"document": False, "variables": False},
        "gen_ai": {"inputs": False, "outputs": False},
        "mcp": {"inputs": False, "outputs": False},
        "database_query_data": False,
        "stack_frame_variables": True,
        "frame_context_lines": 5,
        "queues": True,
    }


def test_failing_task_reports_its_arguments_without_the_personal_ones(
    respx_mock, django_capture_on_commit_callbacks, brevo_client, prepare_event_spy
):
    """Which record a task was working on is the first thing to know when it fails.

    `data_collection["queues"]` is what puts the arguments back, and passing the personal ones
    by keyword is what lets the scrubbing reach them: `args` is a bare list of values. The last
    attempt also logs the email, which rides along as a breadcrumb, where no key protects it.
    """
    email = "jean-michel@example.com"
    respx_mock.delete(f"{settings.BREVO_API_URL}/contacts/{email}?identifierType=email_id").mock(
        side_effect=httpx.ConnectTimeout("timed out")
    )

    with django_capture_on_commit_callbacks(execute=True):
        async_delete_contact(email=email, retries=0)

    # Every event captured while the task runs carries its arguments, dropped ones excepted
    events = [event for event in prepare_event_spy.spy_return_list if event]
    assert events  # guard against a false negative
    for event in events:
        huey_job = event["extra"]["huey-job"]
        assert huey_job["task"] == "async_delete_contact"
        assert huey_job["kwargs"]["email"] == REDACTED
        breadcrumb_messages = [breadcrumb["message"] for breadcrumb in event["breadcrumbs"]["values"]]
        assert f"Attempting to delete email {REDACTED}, remaining 0 retries" in breadcrumb_messages
        assert email.upper() not in event_payload(event).upper()


@pytest.fixture(name="sent_spans")
def sent_spans_fixture(monkeypatch, mocker):
    """Sample every span, and return the spans as the SDK queues them for sending."""
    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "1")
    sentry_init()
    add = mocker.patch.object(sentry_sdk.get_client().span_batcher, "add")

    def sent_spans():
        return [call.args[0] for call in add.call_args_list]

    return sent_spans


def test_span_name_and_attributes_are_scrubbed():
    """Spans carry the URL of outgoing requests, and the URL and the headers of our own."""
    span = {
        "trace_id": "4b0e4f7d9c0e4a3f8a1b2c3d4e5f6a7b",
        "span_id": "8a1b2c3d4e5f6a7b",
        "name": "GET https://api.brevo.com/v3/contacts/jean-michel@example.com",
        "status": "ok",
        "is_segment": False,
        "start_timestamp": 1764000000.0,
        "attributes": {
            "sentry.op": "http.client",
            "url.query": "nomNaissance=TARDIVEAU&q=112+rue+de+la+Croix-Nivert&page=2",
            # The value of a header is a list since sentry-sdk 3.0
            "http.request.header.referer": ["https://emplois.inclusion.gouv.fr/?email=jean-michel@example.com"],
            "user.id": "42",
            "user.email": "jean-michel@example.com",
            "user.name": "jean-michel",
        },
    }

    scrubbed = strip_sentry_sensitive_data_from_span(span, {})

    assert scrubbed["name"] == f"GET https://api.brevo.com/v3/contacts/{REDACTED}"
    assert scrubbed["attributes"] == {
        "sentry.op": "http.client",
        # An outgoing query string is redacted whatever its parameters are, as in a breadcrumb
        "url.query": f"nomNaissance={REDACTED}&q={REDACTED}&page=2",
        "http.request.header.referer": [f"https://emplois.inclusion.gouv.fr/?email={REDACTED}"],
        "user.id": "42",
    }


def test_sent_spans_are_scrubbed(respx_mock, sent_spans):
    """The SDK only reads back the name and the attributes of what `before_send_span` returns."""
    url = "https://api.brevo.com/v3/contacts/jean-michel@example.com"
    params = {"q": "112 rue de la Croix-Nivert", "page": 2}
    respx_mock.get(url, params=params).respond(200)

    with sentry_sdk.start_span(name="sync"):
        httpx.get(url, params=params)

    [http_span] = [span for span in sent_spans() if span["attributes"].get("sentry.op") == "http.client"]
    assert http_span["attributes"]["http.response.status_code"] == 200  # guard against a false negative
    assert http_span["name"] == f"GET https://api.brevo.com/v3/contacts/{REDACTED}"
    assert http_span["attributes"]["url.query"] == f"q={REDACTED}&page=2"
    payload = repr([(span["name"], span["attributes"]) for span in sent_spans()])
    for pii in ["jean-michel", "Croix"]:
        assert pii not in payload


def test_span_is_degraded_when_scrubbing_fails(mocker, caplog):
    """A span can't be dropped any more, and the SDK sends it as it was if the hook raises."""
    mocker.patch("config.sentry.scrub_sensitive_data", side_effect=RuntimeError("boom for jean-michel@example.com"))
    span = {
        "name": "GET https://api.brevo.com/v3/contacts/jean-michel@example.com",
        "attributes": {
            "sentry.op": "http.client",
            "http.response.status_code": 404,
            "url.full": "https://api.brevo.com/v3/contacts/jean-michel@example.com",
        },
    }

    degraded = strip_sentry_sensitive_data_from_span(span, {})

    assert degraded["name"] == PII_SCRUBBING_FAILED
    assert degraded["attributes"].pop("pii_scrubbing_location").startswith("sentry.py:")
    assert degraded["attributes"] == {
        "sentry.op": "http.client",
        "http.response.status_code": 404,
        "pii_scrubbing": "failed",
        "pii_scrubbing_error": "RuntimeError",
    }
    # Why it failed must be told somewhere
    [record] = caplog.records
    assert record.name == "config.sentry"
    assert record.levelno == logging.ERROR
    assert record.getMessage().startswith("Degraded a span, scrubbing it raised RuntimeError at sentry.py:")
    assert "jean-michel" not in caplog.text


def test_last_resort_span_when_the_degraded_span_fails_too(mocker):
    mocker.patch("config.sentry.scrub_sensitive_data", side_effect=RuntimeError("boom"))
    mocker.patch("config.sentry.degraded_span", side_effect=RuntimeError("boom too"))
    span = {"name": "GET https://api.brevo.com/v3/contacts/jean-michel@example.com", "attributes": {}}

    assert strip_sentry_sensitive_data_from_span(span, {}) == {
        "name": PII_SCRUBBING_FAILED,
        "attributes": {"pii_scrubbing": "failed"},
    }


def test_sent_span_is_degraded_when_scrubbing_fails(mocker, respx_mock, sent_spans):
    """What the SDK sends is what the hook returned, not the span it was given."""
    mocker.patch("config.sentry.scrub_sensitive_data", side_effect=RuntimeError("boom"))
    url = "https://api.brevo.com/v3/contacts/jean-michel@example.com"
    respx_mock.get(url).respond(200)

    with sentry_sdk.start_span(name="sync"):
        httpx.get(url)

    spans = [(span["name"], span["attributes"]) for span in sent_spans()]
    assert len(spans) == 2  # guard against a false negative
    assert {name for name, _attributes in spans} == {PII_SCRUBBING_FAILED}
    assert "jean-michel" not in repr(spans)


def test_span_scrubbing_failure_is_reported_once(mocker, respx_mock, sent_spans, captured_event, caplog):
    """A degraded span raises no alert, so its failure is sent as an error event.

    The same bug fails on every span of its kind: only the first one makes an event, all go to the logs.
    """
    mocker.patch("config.sentry.scrub_span", side_effect=RuntimeError("boom for jean-michel@example.com"))
    url = "https://api.brevo.com/v3/contacts/jean-michel@example.com"
    respx_mock.get(url).respond(200)

    with sentry_sdk.start_span(name="sync"):
        httpx.get(url)
        httpx.get(url)

    assert len(sent_spans()) == 3  # guard against a false negative
    records = [record for record in caplog.records if record.name == "config.sentry"]
    assert [record.levelno for record in records] == [logging.ERROR, logging.WARNING, logging.WARNING]
    event = captured_event()
    assert event["logentry"]["message"] == (
        "Degraded a span, scrubbing it raised %(pii_scrubbing_error)s at %(pii_scrubbing_location)s"
    )
    assert event["logentry"]["params"]["pii_scrubbing_error"] == "RuntimeError"
    assert "jean-michel" not in event_payload(event)


def test_logs_are_breadcrumbs_and_not_sentry_logs(mocker, captured_event):
    """Since sentry-sdk 3.0, the `level` of `LoggingIntegration` sends the records as Sentry logs.

    Those go through `before_send_log`, never through `before_send`, so nothing would scrub them.
    """
    capture_log = mocker.spy(sentry_sdk.client._Client, "_capture_log")

    logging.getLogger("itou").warning("Sync of %s failed", "jean-michel@example.com")
    sentry_sdk.capture_message("Test message")

    assert capture_log.call_count == 0
    breadcrumb_messages = [breadcrumb["message"] for breadcrumb in captured_event()["breadcrumbs"]["values"]]
    assert f"Sync of {REDACTED} failed" in breadcrumb_messages


@pytest.mark.parametrize(
    "logger_name", ["django.security.DisallowedHost", "django_datadog_logger.middleware.request_log"]
)
def test_ignored_loggers_send_no_event(logger_name, prepare_event_spy):
    """sentry-sdk 3.0 renamed `ignore_logger` to `ignore_logger_for_events`, and gave its name to Sentry logs."""
    logging.getLogger(logger_name).error("Boom")

    assert prepare_event_spy.call_count == 0


@pytest.mark.parametrize(
    "capture",
    [
        pytest.param(lambda: sentry_sdk.capture_message("Boom"), id="message"),
        pytest.param(lambda: logging.getLogger("itou").error("Boom"), id="error_log"),
    ],
)
def test_events_without_an_exception_carry_no_stack(capture, captured_event):
    """Since sentry-sdk 3.0, the SDK attaches the stack to them by default, local variables included."""
    capture()

    assert "threads" not in captured_event()


def test_scrubbing_hooks_are_registered():
    """The tests above call the hooks directly or go through the client: this ties both together."""
    options = sentry_sdk.get_client().options
    assert options["before_send"] is strip_sentry_sensitive_data
    assert options["before_send_span"] is strip_sentry_sensitive_data_from_span
    assert options["custom_repr"] is scrubbed_repr


def test_log_event_keeps_its_message_template(captured_event):
    """Sentry groups the events of a log without a traceback by their message template.

    The console handler redacts its own output and leaves the record alone, so the Sentry logging
    integration, which reads the same record, still gets the template and its arguments. A redacted
    message would split the events into one issue per URL.
    """
    url = httpx.URL("https://particulier.api.gouv.fr/v3/dss/identite?nomNaissance=TARDIVEAU")

    logging.getLogger("itou.utils.apis.some_client").error("Request failed for %s", url)

    event = captured_event()
    assert event["logentry"]["message"] == "Request failed for %s"
    assert "TARDIVEAU" not in event_payload(event)


@login_not_required
def boom_view(request):
    raise RuntimeError("boom")


class BoomAPIView(APIView):
    authentication_classes = [ServiceTokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        raise RuntimeError("boom")


@login_not_required
def boom_error_view(request):
    # The real 500 page renders `layout/base.html`, which this URLconf has no context for.
    return HttpResponseServerError("boom")


# `ROOT_URLCONF` points at this module in the tests below, which need a view that fails. The real
# URLs are included as well: some middlewares reverse them on every request, such as
# `itou.audit_trail.middleware.browser_id_cookie`.
urlpatterns = [
    path("boom", boom_view),
    path("boom-api", BoomAPIView.as_view()),
    path("", include("config.urls")),
]
handler500 = boom_error_view


@pytest.fixture(name="failing_urlconf")
def failing_urlconf_fixture(settings, client):
    settings.ROOT_URLCONF = __name__
    # Without this, the test client re-raises the exception before the assertions run
    client.raise_request_exception = False


@pytest.mark.usefixtures("failing_urlconf")
def test_only_the_user_id_is_reported_for_an_authenticated_user(client, captured_event):
    """An error names the user by ID, never by identity."""
    job_seeker = JobSeekerFactory(first_name="Jean-Michel", last_name="Tardiveau")
    client.force_login(job_seeker)

    client.get("/boom")

    event = captured_event()
    assert event["user"] == {"id": str(job_seeker.pk)}
    payload = event_payload(event)
    for pii in [job_seeker.email, job_seeker.first_name, job_seeker.last_name]:
        assert pii.upper() not in payload.upper()


@pytest.mark.usefixtures("failing_urlconf")
def test_user_kind_and_organization_are_reported_as_tags(client, captured_event):
    """They say who ran into the error without naming anyone, as the logs already do."""
    membership = CompanyMembershipFactory()
    client.force_login(membership.user)

    client.get("/boom")

    event = captured_event()
    assert event["user"] == {"id": str(membership.user.pk)}
    assert event["tags"]["user_kind"] == UserKind.PROFESSIONAL
    assert event["tags"]["organization_type"] == "companies.Company"
    assert event["tags"]["organization_id"] == str(membership.company_id)


@pytest.mark.usefixtures("failing_urlconf")
def test_anonymous_user_is_reported_as_anonymous(client, captured_event):
    client.get("/boom")

    assert captured_event()["user"] == {"id": ANONYMOUS_USER_ID}


def test_error_raised_before_authentication_reports_a_user(client, mocker, captured_event):
    """The health check answers before `AuthenticationMiddleware` runs, and reports its own errors."""
    mocker.patch("itou.www.middleware.default_storage").exists.side_effect = OSError("S3 is down")

    response = client.get("/check-health")

    assert response.status_code == 500
    assert captured_event()["user"] == {"id": ANONYMOUS_USER_ID}


def test_event_is_kept_when_the_user_cannot_be_read(rf, captured_event):
    """Since sentry-sdk 3.0, an event processor that raises drops the event it was given."""

    def load_user():
        raise DatabaseError("the database is down")

    def get_response(request):
        sentry_sdk.capture_message("Test message")

    request = rf.get("/")
    # As `AuthenticationMiddleware` does, the user is only loaded from the database when read
    request.user = SimpleLazyObject(load_user)

    sentry_user_id(get_response)(request)

    event = captured_event()
    assert event["message"] == "Test message"
    assert "user" not in event


@pytest.mark.usefixtures("failing_urlconf")
def test_token_authenticated_request_is_reported_as_an_api_service_account(captured_event):
    """The API authenticates inside the view: the user is only known once the event is built."""
    token = ServiceToken.objects.create(service=Service.DATA_INCLUSION)
    api_client = APIClient(headers={"Authorization": f"Token {token.key}"}, raise_request_exception=False)

    api_client.get("/boom-api")

    assert captured_event()["user"] == {"id": "api_service_account"}


@pytest.mark.usefixtures("failing_urlconf")
def test_submitted_form_values_are_allowlisted(client, captured_event):
    """The body of a submission is attached to the event whatever `data_collection` says.

    Its field names are ours, and they carry an identity far more often than not, so this is the
    one channel where the values are redacted unless the field is known to name nobody. The names
    all survive: which fields were submitted, and which were left blank, is the debuggable part.
    """
    client.post(
        "/boom",
        {
            "email": "jean-michel@example.com",
            "nir": "180081380021",
            "birth_place": "75056",
            "city": "Paris",
            "company_id": "42",
            "pole_emploi_id": "12345678901",  # an `_id`, yet no foreign key
            "kind": "employer",
        },
    )

    assert captured_event()["request"]["data"] == {
        "email": REDACTED,
        "nir": REDACTED,
        "birth_place": REDACTED,
        "city": REDACTED,
        "company_id": "42",
        "pole_emploi_id": REDACTED,
        "kind": "employer",
    }


@pytest.mark.usefixtures("failing_urlconf")
def test_cookies_are_not_collected(client, captured_event):
    """`data_collection["cookies"]` gates the cookies of the request, session included."""
    client.force_login(JobSeekerFactory())

    client.get("/boom")

    assert "cookies" not in captured_event()["request"]


def test_classification_of_the_model_field_names(snapshot):
    """Whether the value of each model field is redacted from the events.

    The fragments match more than a list of names would, on purpose, and still miss what nobody
    spelled yet. This makes the classification of a new field show up in review rather than in
    Sentry: after a `--snapshot-update`, check the lines it added.
    """
    names = {
        name
        for model in apps.get_models()
        for field in [*model._meta.concrete_fields, *model._meta.many_to_many]
        for name in (field.name, field.attname)
    }
    assert {name: _is_sensitive_key(name) for name in sorted(names)} == snapshot
