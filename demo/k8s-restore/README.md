# k8s-restore (WEAVE demo repo)

Tiny stand-in for a Kubernetes backup/restore plugin. `FakeCluster` and `SnapshotCatalog` replace the real
cluster and backup repository so tests run anywhere in milliseconds.

    PYTHONPATH=src python -m pytest -q
