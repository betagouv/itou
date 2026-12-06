"""Universal search: one input understood, routed to the searches that answer it, ranked as sections."""

from itou.universal_search.api import search
from itou.universal_search.state import Profile


__all__ = ["Profile", "search"]
