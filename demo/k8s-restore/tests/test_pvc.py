import pytest

from restore.api import restore_namespace
from restore.errors import SnapshotNotFound


def test_restore_all_restores_every_pvc(restorer, cluster):
    assert restorer.restore_all("snap-1") == ["db-data", "logs"]
    assert cluster.get_pvc("billing", "db-data").data_checksum == "c0ffee"


def test_unknown_snapshot_raises(restorer):
    with pytest.raises(SnapshotNotFound):
        restorer.restore_all("nope")


def test_api_reports_errors(restorer):
    assert restore_namespace(restorer, "nope")["status"] == "error"
