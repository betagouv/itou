import datetime

from django.core.management import call_command
from django.utils import timezone
from freezegun import freeze_time
from itoutils.django.testing import assertSnapshotQueries

from itou.insertion.enums import OrientationStatus
from itou.insertion.models import Orientation
from tests.insertion.factories import OrientationFactory


def test_expire_orientations(caplog, snapshot):
    now = timezone.now()

    recent_datetime = now - datetime.timedelta(days=6, hours=23, minutes=59)
    old_datetime = now - datetime.timedelta(days=Orientation.PENDING_EXPIRATION_PERIOD_DAYS, minutes=1)
    older_datetime = now - datetime.timedelta(days=Orientation.PENDING_EXPIRATION_PERIOD_DAYS * 2, minutes=1)

    with freeze_time(recent_datetime):
        recent_pending_orientation = OrientationFactory(status=OrientationStatus.PENDING)

    with freeze_time(old_datetime):
        old_pending_orientation = OrientationFactory(status=OrientationStatus.PENDING)

    with freeze_time(older_datetime):
        older_pending_orientation = OrientationFactory(status=OrientationStatus.PENDING)
        accepted_orientation = OrientationFactory()
        accepted_orientation.accept()
        refused_orientation = OrientationFactory(status=OrientationStatus.REFUSED)
        expired_orientation = OrientationFactory(status=OrientationStatus.EXPIRED)
        direct_contact_orientation = OrientationFactory(status=OrientationStatus.DIRECT_CONTACT)

    with freeze_time(now):
        with assertSnapshotQueries(snapshot(name="sql")):
            call_command("expire_orientations", wet_run=True)

    recent_pending_orientation.refresh_from_db()
    old_pending_orientation.refresh_from_db()
    older_pending_orientation.refresh_from_db()
    accepted_orientation.refresh_from_db()
    refused_orientation.refresh_from_db()
    expired_orientation.refresh_from_db()
    direct_contact_orientation.refresh_from_db()

    assert "Found 2 orientations to expire." in caplog.messages

    # Too recent to be expired
    assert recent_pending_orientation.status == OrientationStatus.PENDING
    assert recent_pending_orientation.updated_at != now

    # Expired
    assert old_pending_orientation.status == OrientationStatus.EXPIRED
    assert older_pending_orientation.status == OrientationStatus.EXPIRED
    for orientation in [
        old_pending_orientation,
        older_pending_orientation,
    ]:
        assert orientation.updated_at == now

    # Accepted, refused and expired orientations did not change
    assert accepted_orientation.status == OrientationStatus.ACCEPTED
    assert refused_orientation.status == OrientationStatus.REFUSED
    assert expired_orientation.status == OrientationStatus.EXPIRED
    assert direct_contact_orientation.status == OrientationStatus.DIRECT_CONTACT

    for orientation in [accepted_orientation, refused_orientation, expired_orientation]:
        assert orientation.updated_at != now


def test_expire_orientations_sequentially():
    now = timezone.now()
    old_datetime = now - datetime.timedelta(days=Orientation.PENDING_EXPIRATION_PERIOD_DAYS, minutes=1)
    older_datetime = now - datetime.timedelta(days=Orientation.PENDING_EXPIRATION_PERIOD_DAYS * 2, minutes=1)

    with freeze_time(old_datetime):
        old_pending_orientation = OrientationFactory(status=OrientationStatus.PENDING)

    with freeze_time(older_datetime):
        older_pending_orientation = OrientationFactory(status=OrientationStatus.PENDING)

    call_command("expire_orientations", wet_run=True, limit=1)
    assert set(Orientation.objects.filter(status=OrientationStatus.EXPIRED).values_list("pk", flat=True)) == {
        older_pending_orientation.pk
    }
    call_command("expire_orientations", wet_run=True, limit=1)
    assert set(Orientation.objects.filter(status=OrientationStatus.EXPIRED).values_list("pk", flat=True)) == {
        older_pending_orientation.pk,
        old_pending_orientation.pk,
    }
