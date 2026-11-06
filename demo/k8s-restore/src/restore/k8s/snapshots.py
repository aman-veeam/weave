"""Backup catalog: which PVCs a snapshot contains."""
from dataclasses import dataclass, field

from restore.errors import SnapshotNotFound


@dataclass(frozen=True)
class PvcBackup:
    name: str
    size_gib: int
    data_checksum: str


@dataclass
class Snapshot:
    id: str
    cluster: str
    namespace: str
    pvcs: list = field(default_factory=list)  # list[PvcBackup]


class SnapshotCatalog:
    def __init__(self):
        self._snapshots = {}

    def add(self, snap: Snapshot) -> None:
        self._snapshots[snap.id] = snap

    def find(self, snapshot_id: str) -> Snapshot:
        try:
            return self._snapshots[snapshot_id]
        except KeyError:
            raise SnapshotNotFound(f"snapshot {snapshot_id} not found") from None
