import pytest

from restore.k8s.cluster import FakeCluster
from restore.k8s.pvc import PvcRestorer
from restore.k8s.snapshots import PvcBackup, Snapshot, SnapshotCatalog


@pytest.fixture
def cluster():
    return FakeCluster("prod-east")


@pytest.fixture
def catalog():
    c = SnapshotCatalog()
    c.add(Snapshot("snap-1", "prod-east", "billing", [PvcBackup("db-data", 20, "c0ffee"), PvcBackup("logs", 5, "beef01")]))
    return c


@pytest.fixture
def restorer(cluster, catalog):
    return PvcRestorer(cluster, catalog)
