import logging
import warnings
from email.headerregistry import Address
from itertools import batched

import sentry_sdk
from anymail.exceptions import AnymailError
from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.mail.backends.base import BaseEmailBackend
from django.db import ProgrammingError, connection, transaction
from huey.contrib.djhuey import on_commit_task
from huey.exceptions import CancelExecution
from requests.exceptions import InvalidJSONError

from itou.emails.models import Email
from itou.emails.utils import generate_html_alternative
from itou.utils.enums import ItouEnvironment


logger = logging.getLogger("itou.emails")

# Mailjet max number of recipients (CC, BCC, TO)
_MAILJET_MAX_RECIPIENTS = 50
_EMAIL_KEYS = ("from_email", "reply_to", "cc", "bcc", "subject", "body", "alternatives")


def sanitize_mailjet_recipients(email_message):
    """
    Mailjet API has a **50** number limit for anytype of email recipient:
    * TO
    * CC
    * BCC

    This function:
    * partitions email recipients with more than 50 elements
    * creates new emails with a number of recipients in the Mailjet limit
    * **only** checks for `TO` recipients owerflows

    `email_message` is an EmailMultiAlternatives object (not serialized)

    Returns a **list** of "sanitized" emails.
    """

    if len(email_message.to) <= _MAILJET_MAX_RECIPIENTS:
        # We're ok, return a list containing the original message
        return [email_message]

    sanitized_emails = []
    to_chunks = batched(email_message.to, _MAILJET_MAX_RECIPIENTS)
    # We could also combine to, cc and bcc, but it's useless for now

    for to_chunk in to_chunks:
        copy_kvs = {k: email_message.__dict__[k] for k in _EMAIL_KEYS}
        copy_email = EmailMultiAlternatives(**copy_kvs)
        copy_email.to = to_chunk
        sanitized_emails.append(copy_email)

    return sanitized_emails


# Custom async email backend wrapper
# ----------------------------------

# Settings are explicit for humans, but this is what Huey needs
_NB_RETRIES = int(
    settings.SEND_EMAIL_RETRY_TOTAL_TIME_IN_SECONDS / settings.SEND_EMAIL_DELAY_BETWEEN_RETRIES_IN_SECONDS
)


@on_commit_task(retries=_NB_RETRIES, retry_delay=settings.SEND_EMAIL_DELAY_BETWEEN_RETRIES_IN_SECONDS, context=True)
def _async_send_message(email_id, *, task=None):
    with transaction.atomic():
        try:
            email = Email.objects.select_for_update(of=("self",), no_key=True).get(pk=email_id)
        except Email.DoesNotExist:
            # Email deleted from django admin, stop trying to send it.
            logger.warning("Not sending email_id=%d, it does not exist in the database.", email_id)
            return
        message = EmailMultiAlternatives(
            from_email=email.from_email,
            reply_to=email.reply_to,
            to=email.to,
            cc=email.cc,
            bcc=email.bcc,
            subject=email.subject,
            body=email.body_text,
        )
        if isinstance(message.from_email, Address):
            # https://github.com/anymail/django-anymail/pull/510
            message.from_email = str(message.from_email)
        if email.body_html:
            message.attach_alternative(email.body_html, "text/html")
        try:
            with get_connection(backend=settings.ASYNC_EMAIL_BACKEND) as connection:
                connection.send_messages([message])
        except AnymailError as e:
            if e.response is not None:
                try:
                    email.esp_response = e.response.json()
                except InvalidJSONError:
                    logger.exception(
                        "Received invalid response from Mailjet, email_id=%d. Payload: %s",
                        email_id,
                        e.response.text,
                    )
            else:
                logger.exception("Could not reach Email Service Provider.")
            success = False
        else:
            try:
                email.esp_response = message.anymail_status.esp_response.json()
            except AttributeError:
                # anymail_status is None in development and default test environments.
                if settings.ASYNC_EMAIL_BACKEND in [
                    "django.core.mail.backends.console.EmailBackend",
                    "django.core.mail.backends.locmem.EmailBackend",
                ]:
                    success = True
                else:
                    raise
            else:
                [result] = email.esp_response["Messages"]
                success = result["Status"] == "success"
        email.save(update_fields=["esp_response"])
        # Commit the email status to the DB.
    if not success:
        if task.retries:
            raise CancelExecution(retry=True)
        # Last attempt failed, let’s get a report.
        sentry_sdk.capture_message(f"Could not send {email.pk=}.", "error")
        return 0
    return 1


class AsyncEmailBackend(BaseEmailBackend):
    """Custom async email backend wrapper

    Decorating a method with `@task` does not work (no static context).
    Only functions can be Huey tasks.

    This class:
    * wraps an email backend defined in `settings.ASYNC_EMAIL_BACKEND`
    * delegate the actual email sending to a function with *serializable* parameters

    See `_async_send_messages` for more on details on the serialization and
    asynchronous processing
    """

    def send_messages(self, email_messages):
        if not email_messages:
            return
        if not connection.in_atomic_block:
            raise ProgrammingError("Sending email requires an active database transaction.")
        emails_count = 0
        for message in email_messages:
            has_html_alternative = "text/html" in (alt.mimetype for alt in message.alternatives)
            log_warning = not has_html_alternative
            if not has_html_alternative:
                # Plain-text emails sent by third-party libraries (django-allauth).
                message.attach_alternative(generate_html_alternative(message.body), "text/html")
            for mjemail in sanitize_mailjet_recipients(message):
                # Send each email in a separate task, so that Huey retry mecanism only
                # retries the failed email.
                email = Email.from_email_message(mjemail)
                email.save()
                if not [*mjemail.to, *mjemail.cc, *mjemail.bcc]:
                    warnings.warn(f"Email {email.pk} has no recipients, ignoring.")
                    continue
                if log_warning:
                    if settings.ITOU_ENVIRONMENT == ItouEnvironment.TEST:
                        if email.subject not in {
                            # allauth
                            "[TEST] Confirmez votre adresse e-mail",
                            "[TEST] Réinitialisation de votre mot de passe",
                            "[TEST] E-mail de réinitialisation du mot de passe",
                            # test_send_messages_warns_when_generating_html_body
                            "test_send_messages_warns_when_generating_html_body",
                        }:
                            warnings.warn(f"{email.subject}", UserWarning)
                    # The django-allauth project sends plain-text emails, with
                    # no HTML alternatives. Brevo requires an HTML body,
                    # otherwise it tries to convert the plain text to HTML,
                    # doing worse than generate_html_alternative.
                    logger.warning(
                        f"Generated HTML alternative for message {email.pk=}, "
                        "provide it to avoid fragile automatic generation."
                    )
                emails_count += 1
                _async_send_message(email.pk)
        return emails_count
