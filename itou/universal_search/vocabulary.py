"""What the teams' vocabulary adds to an input: needs, jobs or types to read it as, and texts to search as well."""

from itou.universal_search.text import normalize


NOTHING = {"terms": [], "entities": [], "texts": [], "themes": []}


def ngrams(text):
    words = normalize(text).split()
    return [" ".join(words[i:j]) for i in range(len(words)) for j in range(i + 1, len(words) + 1)]


def reading(sources, text):
    """Entities to read the text as, texts to search as well, and needs, from every rule the text contains."""
    found = sources.vocabulary_rules(ngrams(text))
    targets = [t for ts in found.values() for t in ts]
    return {
        "terms": sorted(found),
        "entities": [t["id"] for t in targets if t["kind"] == "entity"],
        "texts": [normalize(t["label"]) for t in targets if t["kind"] == "text"],
        "themes": [t["id"].split(":", 1)[1] for t in targets if t["id"].startswith(("them:", "cat:"))],
    }
