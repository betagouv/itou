"""Text normalization shared by indexing, querying and evaluation."""

import re

from unidecode import unidecode

from itou.universal_search.rules import MAX_INPUT_CHARS, MAX_INPUT_WORDS


PUNCTUATION = re.compile(r"[^\w\s]+")
SPACES = re.compile(r"\s+")


def normalize(text):
    """Lowercase, strip accents and punctuation, collapse spaces."""
    return SPACES.sub(" ", PUNCTUATION.sub(" ", unidecode(text or "").lower())).strip()


def slugify(text):
    """Same output as Django's slugify for the aliases we index."""
    return re.sub(r"[-\s]+", "-", re.sub(r"[^\w\s-]", "", unidecode(text).lower())).strip("-_")


def cap(text):
    """The input within the limits the search accepts, cut on a word boundary."""
    kept = " ".join((text or "").split()[:MAX_INPUT_WORDS])
    return kept if len(kept) <= MAX_INPUT_CHARS else kept[:MAX_INPUT_CHARS].rsplit(" ", 1)[0]
