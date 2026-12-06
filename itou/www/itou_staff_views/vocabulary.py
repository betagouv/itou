"""The universal search's vocabulary, written by the teams: a list of rules, and one page per rule."""

import json

from django.contrib import messages
from django.contrib.auth.decorators import permission_required
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.http import urlencode

from itou.universal_search import vocabulary_rules
from itou.universal_search.models import VocabularyHistory, VocabularyRule
from itou.universal_search.text import normalize
from itou.utils.auth import check_user
from itou.utils.readonly import http_methods, readonly_view


CAN_EDIT = "universal_search.change_vocabularyrule"


def with_kind_labels(targets):
    return [t | {"kind_label": vocabulary_rules.TARGET_KINDS.get(t["id"].split(":", 1)[0], "")} for t in targets]


@readonly_view
@check_user(lambda user: user.is_staff)
@permission_required(CAN_EDIT)
def vocabulary(request):
    rules = VocabularyRule.objects.order_by("term")
    return render(request, "itou_staff_views/vocabulary.html", {"rules": rules})


@http_methods(db_readonly=["GET", "HEAD"], db_write=["POST"])
@check_user(lambda user: user.is_staff)
@permission_required(CAN_EDIT)
def vocabulary_rule(request):
    """A rule's form: targets are added and removed one submit at a time, saving keeps a new version."""
    source = request.POST if request.method == "POST" else request.GET
    action = request.POST.get("action", "")
    if request.method == "POST":
        label, note = request.POST.get("label", "").strip(), request.POST.get("note", "")
        targets = json.loads(request.POST.get("targets") or "[]")
        if "target" in request.POST:
            kind, target_id, target_label = request.POST["target"].split("|", 2)
            if target_id not in {t["id"] for t in targets}:
                targets.append({"kind": kind, "id": target_id, "label": target_label})
        elif action == "add_text" and (text := request.POST.get("text", "").strip()):
            targets.append({"kind": "text", "id": f"text:{normalize(text)}", "label": text})
        elif action.startswith("drop:"):
            targets = [t for i, t in enumerate(targets) if str(i) != action.removeprefix("drop:")]
        elif action == "save" and normalize(label):
            vocabulary_rules.save(label, targets, note, request.user)
            messages.success(request, f"La règle « {label} » est enregistrée.", extra_tags="toast")
            return HttpResponseRedirect(reverse("itou_staff_views:vocabulary"))
        elif action == "delete":
            vocabulary_rules.remove(normalize(label), request.user)
            messages.success(request, f"La règle « {label} » est retirée.", extra_tags="toast")
            return HttpResponseRedirect(reverse("itou_staff_views:vocabulary"))
        elif action.startswith("restore:"):
            history = get_object_or_404(VocabularyHistory, pk=action.removeprefix("restore:"))
            vocabulary_rules.restore(history, request.user)
            url = reverse("itou_staff_views:vocabulary_rule") + "?" + urlencode({"term": history.label})
            return HttpResponseRedirect(url)
    else:
        rule = VocabularyRule.objects.filter(term=normalize(request.GET.get("term", ""))).first()
        label, targets, note = (rule.label, rule.targets, rule.note) if rule else (request.GET.get("term", ""), [], "")
    context = {
        "label": label,
        "note": note,
        "targets": with_kind_labels(targets),
        "targets_json": json.dumps(targets),
        "lookup": source.get("lookup", ""),
        "options": vocabulary_rules.target_options(source.get("lookup", "")) if action == "lookup" else [],
        "history": VocabularyHistory.objects.filter(term=normalize(label))[:20],
    }
    return render(request, "itou_staff_views/vocabulary_rule.html", context)
