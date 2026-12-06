"""The teams' vocabulary: an expression people type, and what it should lead to. Anyone allowed writes, nothing is
validated, every version is kept and can be brought back."""

from django.db import connection, transaction
from django.utils import timezone

from itou.universal_search.index import vocabulary_suggestion
from itou.universal_search.models import Suggestion, SuggestionForm, VocabularyHistory, VocabularyRule
from itou.universal_search.text import normalize


TARGET_KINDS = {
    "them": "Besoin",
    "cat": "Besoin",
    "ogr": "Métier",
    "type": "Type de structure",
    "text": "Chercher aussi",
}
TARGET_OPTIONS = """
SELECT id, kind, label, sublabel FROM (
    SELECT DISTINCT ON (s.id) s.id, s.kind, s.label, s.sublabel, s.history, f.form LIKE %(q)s || '%%' AS starts
    FROM universal_search_suggestionform f JOIN universal_search_suggestion s ON s.id = f.suggestion_id
    WHERE s.kind IN ('need', 'job', 'type') AND (f.form LIKE %(q)s || '%%' OR f.form LIKE '%% ' || %(q)s || '%%')
    ORDER BY s.id, starts DESC
) AS matching
ORDER BY kind = 'need' DESC, kind = 'type' DESC, starts DESC, history DESC, id
LIMIT 12
"""


def refresh_suggestion(term, rule):
    """The expression is suggested as soon as it is written, and no longer once it is removed."""
    Suggestion.objects.filter(id=f"voc:{term}").delete()
    if rule and rule.targets:
        suggestion_id, kind, label, sublabel, vertical, target, popularity, forms = vocabulary_suggestion(rule)
        Suggestion.objects.create(
            id=suggestion_id, kind=kind, label=label, sublabel=sublabel, vertical=vertical, target=target,
            popularity=popularity,
        )  # fmt: skip
        SuggestionForm.objects.bulk_create(SuggestionForm(suggestion_id=suggestion_id, form=form) for form in forms)


@transaction.atomic
def save(label, targets, note, author):
    """Write or rewrite a rule, and keep this version. An empty list of targets marks the term as out of scope."""
    term, label = normalize(label), label.strip()
    rule, _ = VocabularyRule.objects.update_or_create(
        term=term,
        defaults={
            "label": label,
            "targets": targets,
            "note": note,
            "author": author.get_full_name(),
            "updated_at": timezone.now(),
        },
    )
    VocabularyHistory.objects.create(term=term, label=label, targets=targets, note=note, author=author.get_full_name())
    refresh_suggestion(term, rule)
    return rule


@transaction.atomic
def remove(term, author):
    rule = VocabularyRule.objects.filter(term=term).first()
    if rule:
        rule.delete()
        VocabularyHistory.objects.create(term=term, label=rule.label, targets=None, author=author.get_full_name())
        refresh_suggestion(term, None)


@transaction.atomic
def restore(history, author):
    """Bring back an earlier version of a rule, as a new version."""
    if history.targets is None:
        remove(history.term, author)
    else:
        save(history.label, history.targets, history.note, author)


def target_options(text):
    """Needs, jobs and structure types whose name starts like what is typed, to pick a rule's targets."""
    q = normalize(text)
    if len(q) < 2:
        return []
    with connection.cursor() as cursor:
        cursor.execute(TARGET_OPTIONS, {"q": q})
        return [dict(zip(("id", "kind", "label", "sublabel"), row, strict=True)) for row in cursor.fetchall()]
