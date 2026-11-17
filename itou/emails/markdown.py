from django.conf import settings
from django.utils.http import url_has_allowed_host_and_scheme
from justhtml.dom import Text


def known_domains():
    return frozenset(
        [
            *settings.ALLOWED_HOSTS,
            "diagoriente.beta.gouv.fr",
            "cloud.info.afpa.fr",
        ]
    )


def markdown_url_trusted_location(node):
    if href := node.attrs.get("href"):
        if not url_has_allowed_host_and_scheme(href, allowed_hosts=known_domains(), require_https=True):
            node.parent.replace_child(Text(node.to_text()), node)
