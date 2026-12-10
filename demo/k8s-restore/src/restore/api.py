"""REST v1 handlers (public API: signatures and response shapes must stay backward compatible)."""
from restore.errors import RestoreError
from restore.k8s.pvc import PvcRestorer


def restore_namespace(restorer: PvcRestorer, snapshot_id: str) -> dict:
    """POST /v1/restores {snapshot_id} -> {"status": "ok", "restored": [...]} or {"status": "error", ...}"""
    try:
        return {"status": "ok", "restored": restorer.restore_all(snapshot_id)}
    except RestoreError as e:
        return {"status": "error", "error": str(e)}
