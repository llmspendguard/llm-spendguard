"""Shared enumeration boundary for reclaim tree walks."""
import os


def reclaim_walk_entries(root, *, onerror=None, directory_handle=False, with_metadata=False):
    """Enumerate a reclaim tree or one already-open directory without following links."""
    if directory_handle:
        if with_metadata:
            return os.scandir(root)
        return os.listdir(root)
    return os.walk(root, followlinks=False, onerror=onerror)
