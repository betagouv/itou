"""Chaining steps and keeping results: the plumbing every part of the search shares."""

from collections import OrderedDict
from functools import reduce


def pipe(value, *steps):
    """`value |> step_1 |> step_2 …`: each step takes the state and returns a new one."""
    return reduce(lambda state, step: step(state), steps, value)


class MemoryStore:
    """A bounded in-process cache; les-emplois would use its Redis "failsafe" cache instead."""

    def __init__(self, size=4096):
        self.size, self.entries = size, OrderedDict()

    def get_or_set(self, key, compute):
        if key in self.entries:
            self.entries.move_to_end(key)
            return self.entries[key]
        value = self.entries[key] = compute()
        if len(self.entries) > self.size:
            self.entries.popitem(last=False)
        return value


class NoStore:
    """No cache: every search computes everything, for benches that time the work itself."""

    def get_or_set(self, key, compute):
        return compute()
