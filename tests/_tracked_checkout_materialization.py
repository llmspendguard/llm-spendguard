"""Materialize tracked working-tree files without traversing checkout artifacts."""

import os
from pathlib import Path
import shutil
import subprocess

TRACKED_CHECKOUT_SOURCE_OVERRIDE = "SPENDGUARD_TEST_TRACKED_CHECKOUT_SOURCE"


def materialize_tracked_checkout(source_root, destination):
    """Copy the current contents of tracked paths, excluding deleted and untracked files."""
    source_root = Path(os.environ.get(TRACKED_CHECKOUT_SOURCE_OVERRIDE, source_root))
    paths = subprocess.run(
        ["git", "-C", os.fspath(source_root), "ls-files", "-z", "--cached"],
        check=True, stdout=subprocess.PIPE,
    ).stdout.split(b"\0")
    destination.mkdir(parents=True)
    for encoded_path in filter(None, paths):
        relative_path = Path(os.fsdecode(encoded_path))
        source = source_root / relative_path
        if not source.exists() and not source.is_symlink():
            continue
        target = destination / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            target.symlink_to(os.readlink(source))
        else:
            shutil.copy2(source, target)
