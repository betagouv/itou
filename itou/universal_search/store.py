"""Keeping what the search computed from reference data, in the cache every web process shares."""

import hashlib

from django.core.cache import caches


class RedisStore:
    """The failsafe Redis cache: a Redis outage only means computing again. Keys carry the data versions."""

    def __init__(self, timeout=24 * 3600):
        self.timeout = timeout

    def get_or_set(self, key, compute):
        digest = hashlib.sha256(repr(key).encode()).hexdigest()
        return caches["failsafe"].get_or_set(f"universal-search:{digest}", compute, timeout=self.timeout)
