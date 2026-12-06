"""What flows through the search: who searches, and what is known of the input at each step."""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Profile:
    """Who searches: an anonymous visitor, a job seeker (maybe with a home commune), or a professional."""

    kind: str = "anonymous"
    organization_id: str | None = None
    home_commune: str | None = None


@dataclass(frozen=True)
class State:
    """The input and what the steps have learnt of it; each step returns a new state."""

    query: str
    profile: Profile
    bricks: tuple
    sources: object = field(compare=False, repr=False)
    store: object = field(compare=False, repr=False)
    versions: tuple = ()
    spotted: dict | None = None
    known_name: bool = False
    protected: tuple = ()
    intents: frozenset = frozenset()
    cleaned: str | None = None
    spotted_whole: dict | None = None
    analysis: dict | None = None
    place: dict | None = None
    home: dict | None = None
    service_category: bool = False
    plans: tuple = ()
    outcome: str | None = None
    facets: dict | None = None
    focus: str | None = None
    chosen_place: str | None = None
    filters: tuple = ()

    def filter(self, name):
        return dict(self.filters).get(name)

    def brick(self, name):
        return dict(self.bricks).get(name, False)
