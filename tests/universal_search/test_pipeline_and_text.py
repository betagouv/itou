import pytest

from itou.universal_search.pipeline import MemoryStore, pipe
from itou.universal_search.text import cap, normalize


def test_pipe_applies_each_step_in_order():
    assert pipe("a", lambda s: s + "b", lambda s: s + "c") == "abc"


def test_memory_store_computes_once_and_forgets_the_oldest():
    store, calls = MemoryStore(size=2), []
    compute = lambda key: lambda: calls.append(key) or key.upper()  # noqa: E731
    assert store.get_or_set("a", compute("a")) == "A"
    assert store.get_or_set("a", compute("a")) == "A"
    store.get_or_set("b", compute("b"))
    store.get_or_set("c", compute("c"))
    store.get_or_set("a", compute("a"))
    assert calls == ["a", "b", "c", "a"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [("Mâcon", "macon"), ("  l'Île-de-France ", "l ile de france"), ("CAP  Emploi", "cap emploi"), (None, "")],
)
def test_normalize(text, expected):
    assert normalize(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("cariste lyon", "cariste lyon"),
        (" ".join(f"w{i}" for i in range(20)), " ".join(f"w{i}" for i in range(15))),
        ("mot " * 30 + "fin", ("mot " * 15).strip()),
        ("a" * 100 + " " + "b" * 30, "a" * 100),
    ],
    ids=["short", "too-many-words", "many-words", "too-long"],
)
def test_cap_keeps_15_words_and_120_characters_cut_on_a_word(text, expected):
    assert cap(text) == expected
