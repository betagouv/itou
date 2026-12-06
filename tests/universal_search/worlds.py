"""Data the database tests of the universal search share."""

from django.contrib.gis.geos import Point

from itou.insertion.models import GenericReferenceItemKind, Service
from tests.cities.factories import create_city_vannes
from tests.insertion.factories import (
    GenericReferenceItemFactory,
    InPersonReceptionFactory,
    OtherThematicFactory,
    RemoteReceptionFactory,
    ServiceFactory,
)


def services_around_vannes(vannes=None):
    """A service met in Vannes, one followed remotely from all over France, one met in Paris only."""
    vannes = vannes or create_city_vannes()
    near = ServiceFactory(
        name="Permis de conduire solidaire", coordinates=vannes.coords, city="Vannes", post_code="56000",
        eligibility_zones=["56"], fee=GenericReferenceItemFactory(kind=GenericReferenceItemKind.FEE, value="gratuit"),
        publics=[GenericReferenceItemFactory(kind=GenericReferenceItemKind.PUBLIC, value="jeunes")],
    )  # fmt: skip
    remote = ServiceFactory(
        name="Code de la route en ligne pour le permis", receptions=[RemoteReceptionFactory()],
        access_conditions_di="Être inscrit à France Travail", thematics=[OtherThematicFactory()],
        kind=GenericReferenceItemFactory(kind=GenericReferenceItemKind.SERVICE_KIND, value="formation"),
    )  # fmt: skip
    far = ServiceFactory(
        name="Permis de conduire à Paris", coordinates=Point(2.35, 48.86), city="Paris", eligibility_zones=["75"],
        receptions=[InPersonReceptionFactory()],
    )  # fmt: skip
    Service.objects.update_search_index()
    return vannes, near, remote, far
