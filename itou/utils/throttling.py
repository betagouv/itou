from itou.api import throttling


class FailSafeAnonRateThrottle(throttling.FailSafeAnonRateThrottle):
    rate = "30/minute"


class FailSafeUserRateThrottle(throttling.FailSafeUserRateThrottle):
    rate = "60/minute"


class FailSafeAnonSuggestionsThrottle(throttling.FailSafeAnonRateThrottle):
    """Suggestions come while typing: they have their own count, so that typing never uses up the pages' one."""

    scope = "anon-suggestions"
    rate = "120/minute"


class FailSafeUserSuggestionsThrottle(throttling.FailSafeUserRateThrottle):
    scope = "user-suggestions"
    rate = "240/minute"
