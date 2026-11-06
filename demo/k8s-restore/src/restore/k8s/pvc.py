"""Restores PersistentVolumeClaims from a namespace snapshot."""
from restore.k8s.cluster import FakeCluster, Pvc
from restore.k8s.snapshots import SnapshotCatalog


class PvcRestorer:
    def __init__(self, cluster: FakeCluster, catalog: SnapshotCatalog):
        self.cluster = cluster
        self.catalog = catalog

    def restore_all(self, snapshot_id: str) -> list[str]:
        """Restore every PVC in the snapshot into its original namespace. Existing PVCs are replaced."""
        snap = self.catalog.find(snapshot_id)
        restored = []
        for b in snap.pvcs:
            self.cluster.delete_pvc(snap.namespace, b.name)
            self.cluster.create_pvc(Pvc(snap.namespace, b.name, b.size_gib, b.data_checksum))
            restored.append(b.name)
        return restored
