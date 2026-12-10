# Incremental restore of a single PVC

Owner: Kubernetes workload team. Workload: Kubernetes. Platform: Linux agent.

## Problem

Today an operator can only restore a whole namespace snapshot. Restoring one broken volume overwrites every
other PVC in the namespace, which is slow and risky.

## What we need

Operators must be able to restore a single PVC from a snapshot by giving the snapshot ID and the PVC name.
If the PVC already exists in the cluster with the same data checksum as the backup, the restore must skip it
and report it as unchanged, so the restore is incremental and does not rewrite identical volumes.
If the PVC exists with a different checksum, it is replaced with the backup copy.
Asking for a PVC that is not in the snapshot must fail with a clear error that names the PVC and the snapshot.
An unknown snapshot ID must keep failing with SnapshotNotFound, as it does today.

## Constraints

No breaking change to REST v1: restore_namespace keeps its signature and response shape.
Restore must not touch any other PVC in the namespace.

## Out of scope

Cross-cluster restore. Changing the size of a PVC during restore.
