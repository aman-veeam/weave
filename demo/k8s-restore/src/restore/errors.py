class RestoreError(Exception):
    """Base class for restore failures that are safe to show to an operator."""


class SnapshotNotFound(RestoreError):
    pass


class ClusterError(RestoreError):
    pass
