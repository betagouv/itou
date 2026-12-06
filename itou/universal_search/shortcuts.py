"""Quick actions (⌘K): menu items and main calls to action of La plateforme, matched against the input."""

from rapidfuzz import fuzz

from itou.universal_search import rules
from itou.universal_search.rules import JOB_SEEKER, PUBLIC, SHORTCUTS, SIGNED_IN, SMALL_WORDS
from itou.universal_search.text import normalize


def allowed(role, context):
    if role == PUBLIC:
        return True
    if context == "anonymous":
        return False
    if role == SIGNED_IN:
        return True
    if role == JOB_SEEKER:
        return context == "job_seeker"
    return context == "professional"


def prefix_or_plural(typed, word):
    return (
        word.startswith(typed)
        or typed.startswith(word)
        and len(word) >= rules.SHORTCUT_PREFIX_CHARS
        and len(typed) - len(word) <= rules.PLURAL_CHARS
    )


def match_shortcuts(query, context, limit=3):
    """Shortcuts named by the input: exact word, start of a word (typeahead), or a close spelling."""
    q = normalize(query)
    if len(q) < rules.SHORTCUT_MIN_CHARS:
        return []
    found = []
    for label, path, role, keywords in SHORTCUTS:
        if not allowed(role, context):
            continue
        phrases = [normalize(label), *[k.strip() for k in keywords.split(" ")], keywords]
        score = 0.0
        for phrase in phrases:
            if q == phrase:
                score = max(score, 1.0)
            elif len(q) >= rules.SHORTCUT_PREFIX_CHARS and phrase.startswith(q):
                score = max(score, rules.SHORTCUT_PREFIX_SCORE)
        words = set(" ".join(phrases).split())
        content = [w for w in q.split() if len(w) >= rules.SHORTCUT_MIN_CHARS and w not in SMALL_WORDS]
        # Why: the input may be the start of a word (typeahead), or a plural; a longer word is another word.
        if content and all(any(prefix_or_plural(w, x) for x in words) for w in content):
            score = max(score, rules.SHORTCUT_WORDS_SCORE)
        score = max(
            score,
            fuzz.token_set_ratio(q, normalize(label)) / 100 * rules.SHORTCUT_LABEL_WEIGHT,
            fuzz.token_set_ratio(q, keywords) / 100 * rules.SHORTCUT_KEYWORDS_WEIGHT,
        )
        if score >= rules.SHORTCUT_MIN_SCORE:
            found.append({"label": label, "path": path, "score": round(score, 2)})
    return sorted(found, key=lambda s: -s["score"])[:limit]
