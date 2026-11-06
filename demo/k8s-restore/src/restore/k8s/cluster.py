"""In-memory stand-in for the Kubernetes API (only what the restore path needs)."""
from dataclasses import dataclass, field

from restore.errors import ClusterError


@dataclass
class Pvc:
    namespace: str
    name: str
    size_gib: int
    data_checksum: str


@dataclass
class FakeCluster:
    name: str
    pvcs: dict = field(default_factory=dict)  # (namespace, name) -> Pvc
    writes: int = 0                            # number of create/replace calls, used by tests

    def get_pvc(self, namespace: str, name: str) -> Pvc | None:
        return self.pvcs.get((namespace, name))

    def create_pvc(self, pvc: Pvc) -> None:
        if pvc.size_gib <= 0:
            raise ClusterError(f"invalid size for {pvc.namespace}/{pvc.name}")
        self.pvcs[(pvc.namespace, pvc.name)] = pvc
        self.writes += 1

    def delete_pvc(self, namespace: str, name: str) -> None:
        self.pvcs.pop((namespace, name), None)
