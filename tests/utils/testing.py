import copy
import datetime
import importlib
import io
import random
import re
from collections import defaultdict
from itertools import chain

import openpyxl
from bs4 import BeautifulSoup
from bs4.formatter import HTMLFormatter
from django.conf import Path
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.files.storage import default_storage
from django.http import HttpResponse
from django.template import Template
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, TestCase
from django.test.utils import TestContextDecorator
from django.urls import reverse
from django.utils import timezone
from pytest_django.asserts import assertContains, assertNotContains

from itou.common_apps.address.departments import DEPARTMENTS
from itou.utils.legal_terms import get_terms_versions
from itou.utils.session import SessionNamespace, SessionNamespaceException
from itou.www.insertion_views.views import DORA_CAMPAIGN_SESSION_KEY


# SAVEPOINT + RELEASE from the ATOMIC_REQUESTS transaction
BASE_NUM_QUERIES = 2


# Used to find the session namespace by elimination
def session_names_without_known_keys(session):
    session_names = []
    for k in session.keys():
        if k in [
            "_auth_user_id",
            "_auth_user_backend",
            "_auth_user_hash",
            "current_organization",
            "_csrftoken",
            DORA_CAMPAIGN_SESSION_KEY,
        ]:
            continue
        if k.endswith("_session_kind"):
            continue
        session_names.append(k)
    return session_names


def get_session_name(session, session_kind, ignore=()):
    data = session_names_without_known_keys(session)
    found_names = []
    for session_name in data:
        if session_name in ignore:
            continue
        try:
            SessionNamespace(session, session_kind, session_name)
            found_names.append(session_name)
        except SessionNamespaceException:
            pass
    if len(found_names) > 1:
        raise ValueError("Too many sessions with this kind")
    if len(found_names) == 1:
        return found_names[0]
    return None


def assert_bonjour(mailoutbox):
    bonjour_re = re.compile(r"^Bonjour", re.MULTILINE)
    for mail in mailoutbox:
        assert bonjour_re.search(mail.body)


def remove_greetings(body):
    greetings, message = body.split("\n", maxsplit=1)
    assert greetings.startswith("Bonjour")
    return message


def pretty_indented(soup, indent=4):
    if isinstance(soup, str):
        soup = BeautifulSoup(soup, "html5lib")
    return soup.prettify(formatter=HTMLFormatter(indent=indent))


def remove_static_hash(content):
    return re.sub(r"\.[\da-f]{12}\.(svg|png|jpg|pdf)\b", r".\1", content)


def parse_response_to_soup(response, selector=None, no_html_body=False, replace_in_attr=None):
    soup = BeautifulSoup(response.content, "html5lib", from_encoding=response.charset or "utf-8")
    if no_html_body:
        # If a title is in the response, keep it by injecting it in the body
        # to be processed by update_page_with_htmx
        title = soup.find("title")
        # If the provided HTML does not contain <html><body> tags
        # html5lib will always add them around the response:
        # ignore them
        soup = soup.body
        if title:
            soup.append(title)
    if selector is not None:
        [soup] = soup.select(selector)
    title = soup.title
    if title:
        title.string = re.sub(r"\s+", " ", title.string)
    for csrf_token_input in soup.find_all("input", attrs={"name": "csrfmiddlewaretoken"}):
        csrf_token_input["value"] = "NORMALIZED_CSRF_TOKEN"
    if "nonce" in soup.attrs:
        soup["nonce"] = "NORMALIZED_CSP_NONCE"
    for csp_nonce_script in soup.find_all("script", {"nonce": True}):
        csp_nonce_script["nonce"] = "NORMALIZED_CSP_NONCE"
    for img in chain(
        soup.find_all("img", attrs={"src": True}), soup.find_all("input", attrs={"type": "image", "src": True})
    ):
        img["src"] = remove_static_hash(img["src"])
    for img in soup.find_all("source", attrs={"srcset": True}):
        img["srcset"] = remove_static_hash(img["srcset"])
    if replace_in_attr:
        replace_in_attr = list(replace_in_attr)
        # Get the list of the attrs (deduplicated) we should search for replacement
        attr_replacements = defaultdict(list)
        for attr, from_str, to_str in replace_in_attr:
            attr_replacements[attr].append((from_str, to_str))
        for attr, replacements in attr_replacements.items():
            nodes = (
                # Search and replace in descendant nodes
                *soup.find_all(attrs={attr: True}),
                # Also replace attributes in the top node
                *([soup] if attr in soup.attrs else []),
            )
            for node in nodes:
                for from_str, to_str in replacements:
                    node.attrs.update({attr: node.attrs[attr].replace(from_str, to_str)})
    return soup


class ItouClient(Client):
    def request(self, **request):
        with TestCase.captureOnCommitCallbacks(execute=True):
            response = super().request(**request)
        content_type = response["Content-Type"].split(";")[0]
        if content_type == "text/html" and response.content:
            content = response.text
            # Detect unwanted inline JS
            assert " onclick=" not in content
            assert " onbeforeinput=" not in content
            assert " onbeforeinput=" not in content
            assert " onchange=" not in content
            assert " oncopy=" not in content
            assert " oncut=" not in content
            assert " ondrag=" not in content
            assert " ondragend=" not in content
            assert " ondragenter=" not in content
            assert " ondragleave=" not in content
            assert " ondragover=" not in content
            assert " ondragstart=" not in content
            assert " ondrop=" not in content
            assert " oninput=" not in content
            assert "<script>" not in content
            # Detect rendering issues in templates
            assert "{{" not in content
            assert "{%" not in content

            if request.get("HTTP_HX_REQUEST") != "true":  # Do not check htmx requests that contain partial documents
                # Check HTML consistency (use lxml parser for speed)
                soup = BeautifulSoup(content, "lxml")

                tag_with_ids = soup.find_all(id=True)
                ids = {tag.attrs["id"] for tag in tag_with_ids}
                # Check for for duplicate ids
                assert len(ids) == len(tag_with_ids)

                for tag in soup.find_all(attrs={"aria-labelledby": True}):
                    assert tag.attrs["aria-labelledby"] in ids

                for tag in soup.find_all(attrs={"aria-controls": True}):
                    assert tag.attrs["aria-controls"] in ids

                for tag in soup.find_all(attrs={"data-bs-target": True}):
                    if tag.attrs["data-bs-target"][0] == "#":
                        assert tag.attrs["data-bs-target"][1:] in ids

        return response


class reload_module(TestContextDecorator):
    def __init__(self, module):
        self._module = module
        self._original_values = {key: getattr(module, key) for key in dir(module) if not key.startswith("__")}
        super().__init__()

    def enable(self):
        importlib.reload(self._module)

    def disable(self):
        for key, value in self._original_values.items():
            setattr(self._module, key, value)


def get_rows_from_streaming_response(response):
    """Helper to read streamed XLSX files in tests"""

    content = b"".join(response.streaming_content)
    workbook = openpyxl.load_workbook(io.BytesIO(content))
    worksheet = workbook.active
    return [[cell.value if cell.value is not None else "" for cell in row] for row in worksheet.rows]


def excel_date_format(value):
    if isinstance(value, datetime.datetime):
        return datetime.datetime.combine(timezone.make_naive(value).date(), datetime.time.min)
    if isinstance(value, datetime.date):
        return datetime.datetime.combine(value, datetime.time.min)


def assert_previous_step(response, url, back_to_list=False):
    previous_step = render_to_string("layout/previous_step.html", {"back_url": url})
    if back_to_list:
        assertContains(response, "Retour à la liste")
    else:
        assertNotContains(response, "Retour à la liste")
    assertContains(response, previous_step)


def accept_legal_terms(client, response, next_url=None, follow=True):
    """Helper to accept legal terms in tests, following redirections if needed.

    Handles both followed responses (200 on the legal-terms page) and
    unfollowed redirects (302 pointing somewhere that eventually leads
    to the legal-terms page through the TermsAcceptanceMiddleware).
    """
    legal_terms_url = reverse("legal-terms")
    # follow any pending redirects to reach the legal-terms page
    if response.status_code == 302:
        response = client.get(response.url, follow=True)
    assert response.wsgi_request.path == legal_terms_url, (
        f"Expected to end up on {legal_terms_url}, but landed on {response.wsgi_request.path}"
    )
    redirect_target = response.wsgi_request.GET.get("next") or next_url
    latest_terms = get_terms_versions()[0]
    return client.post(
        legal_terms_url,
        data={"next": redirect_target, "terms_slug": latest_terms.slug},
        follow=follow,
    )


def email_tracking_consent_url(next_url=None):
    """URL of the email tracking consent page, where new users land before going to `next_url`."""
    return reverse("dashboard:email_tracking_consent", query={"next": next_url or reverse("dashboard:index")})


def answer_email_tracking_consent(client, response, consent=False, follow=True):
    """Helper to answer the email tracking consent question in tests, following redirections if needed.

    Handles both followed responses (200 on the consent page) and unfollowed redirects
    (302 pointing somewhere that eventually leads to the consent page through the EmailTrackingConsentMiddleware).
    """
    consent_url = reverse("dashboard:email_tracking_consent")
    if response.status_code == 302:
        response = client.get(response.url, follow=True)
    assert response.wsgi_request.path == consent_url, (
        f"Expected to end up on {consent_url}, but landed on {response.wsgi_request.path}"
    )
    post_data = {"email_tracking_consent": str(consent)}
    # The full path keeps the `next` parameter
    return client.post(response.wsgi_request.get_full_path(), data=post_data, follow=follow)


def create_fake_postcode(ignore=None):
    departments_to_choose_from = set(DEPARTMENTS) - set(ignore or [])
    department = random.choice(list(departments_to_choose_from))
    if department == "2A":
        department = random.choice(["200", "201", "207"])
    elif department == "2B":
        department = random.choice(["202", "204", "206"])
    # Corsica and some DROM-COM department being 3 digits long,
    # return value may be longer than 5. Cut it.
    return f"{department}{int(random.randint(0, 999)):03}"[:5]


def load_template(path):
    return Template((Path("itou/templates") / path).read_text())


def normalize_fields_history(fields_history):
    if not fields_history:
        return fields_history

    normalized_fields_history = copy.deepcopy(fields_history)
    for entry in normalized_fields_history:
        if entry["_timestamp"]:
            entry["_timestamp"] = "[TIMESTAMP]"
        if entry["_context"] and "request_id" in entry["_context"]:
            entry["_context"]["request_id"] = "[REQUEST ID]"
        if entry["_context"] and "run_uid" in entry["_context"]:
            entry["_context"]["run_uid"] = "[RUN UID]"

    return normalized_fields_history


def default_storage_ls_files(directory=""):
    # List all files in default_storage in a recusrive way
    # Always call without subdirectory
    result = []
    subdirectories, files = default_storage.listdir(directory)
    result += files
    for subdirectory in subdirectories:
        result += [f"{subdirectory}/{file}" for file in default_storage_ls_files(subdirectory)]
    return sorted(result)


def get_response_for_middlewaremixin(request):
    """
    `SessionMiddleware` inherits from `MiddlewareMixin` which requires
    a `get_response` argument since Django 4.0:
    https://github.com/django/django/pull/11828

    An empty `HttpResponse` does the trick.
    """
    return HttpResponse()


def get_request(user, with_perms_middleware=True):
    from itou.otp.middleware import OtpMiddleware
    from itou.utils.perms.middleware import ItouCurrentOrganizationMiddleware

    factory = RequestFactory()
    request = factory.get("/")
    request.user = user
    SessionMiddleware(get_response_for_middlewaremixin)(request)
    MessageMiddleware(get_response_for_middlewaremixin)(request)
    if with_perms_middleware:
        # `ItouCurrentOrganizationMiddleware` uses `User.is_verified`,
        # which is set by needs `OtpMiddleware`
        OtpMiddleware(get_response_for_middlewaremixin)(request)
        ItouCurrentOrganizationMiddleware(get_response_for_middlewaremixin)(request)
    return request


PAGINATION_PAGE_ONE_MARKUP = """
    <li class="page-item active">
        <a class="page-link" aria-label="Page 1" aria-current="page" href="%s">1</a>
    </li>"""


def check_and_filter_out_advisory_lock_messages(messages) -> list[str]:
    # These messages are emitted when a management command acquires
    # its advisory lock.
    m = re.match("^Trying to acquire advisory lock for command:(?P<rest>.*)", messages[0])
    assert m is not None
    assert messages[1] == f"Acquired advisory lock for command:{m.group('rest')}"
    return messages[2:]
