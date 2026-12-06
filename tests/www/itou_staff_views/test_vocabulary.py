import json

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse
from pytest_django.asserts import assertContains, assertRedirects

from itou.universal_search.models import Suggestion, VocabularyHistory, VocabularyRule
from itou.universal_search.sources import DatabaseSources
from itou.universal_search.vocabulary import reading
from tests.users.factories import EmployerFactory, ItouStaffFactory, PrescriberFactory


MOBILITY = {"kind": "entity", "id": "cat:mobilite", "label": "Mobilité"}


def itou_admin(client):
    call_command("sync_group_and_perms")
    user = ItouStaffFactory()
    user.groups.add(Group.objects.get(name="itou-admin"))
    client.force_login(user)
    return user


def post_rule(client, action, label="Permis B", targets=(), **fields):
    data = {"label": label, "targets": json.dumps(list(targets)), "note": "", "action": action} | fields
    return client.post(reverse("itou_staff_views:vocabulary_rule"), data)


@pytest.mark.parametrize("factory", [EmployerFactory, PrescriberFactory])
def test_only_staff_can_open_the_vocabulary(client, factory):
    client.force_login(factory())
    assert client.get(reverse("itou_staff_views:vocabulary")).status_code == 403


def test_staff_need_the_permission_that_itou_admin_has(client, settings):
    client.force_login(ItouStaffFactory())
    url = reverse("itou_staff_views:vocabulary")
    assertRedirects(client.get(url), f"{settings.LOGIN_URL}?next={url}", fetch_redirect_response=False)
    itou_admin(client)
    assert client.get(url).status_code == 200


def test_a_saved_rule_is_read_by_the_search_and_suggested(client):
    author = itou_admin(client)
    response = post_rule(client, "save", targets=[MOBILITY])
    assertRedirects(response, reverse("itou_staff_views:vocabulary"), fetch_redirect_response=False)
    rule = VocabularyRule.objects.get(term="permis b")
    assert (rule.targets, rule.author) == ([MOBILITY], author.get_full_name())
    assert reading(DatabaseSources(), "permis b pau")["themes"] == ["mobilite"]
    assert Suggestion.objects.filter(id="voc:permis b", kind="vocabulary").exists()


def test_targets_are_added_and_dropped_one_submit_at_a_time(client):
    itou_admin(client)
    response = post_rule(client, "", target="entity|cat:mobilite|Mobilité")
    assert json.loads(response.context["targets_json"]) == [MOBILITY]
    response = post_rule(client, "add_text", targets=[MOBILITY], text="Permis de conduire")
    assert [t["kind"] for t in json.loads(response.context["targets_json"])] == ["entity", "text"]
    response = post_rule(client, "drop:0", targets=[MOBILITY])
    assert json.loads(response.context["targets_json"]) == []


def test_every_version_is_kept_and_an_earlier_one_can_be_restored(client):
    itou_admin(client)
    post_rule(client, "save", targets=[MOBILITY])
    post_rule(client, "delete")
    assert not VocabularyRule.objects.exists()
    assert not Suggestion.objects.filter(id="voc:permis b").exists()
    first = VocabularyHistory.objects.filter(term="permis b").order_by("at", "pk").first()
    post_rule(client, f"restore:{first.pk}")
    assert VocabularyRule.objects.get(term="permis b").targets == [MOBILITY]
    response = client.get(reverse("itou_staff_views:vocabulary_rule"), {"term": "Permis B"})
    assertContains(response, "Restaurer", count=2)
