"""Resolve archived delegate member symlinks without extracting files."""
import os
from pathlib import Path, PurePosixPath


def _resolve_indexed_delegate_member(directory, name, links):
    visited = set()
    while name not in visited:
        visited.add(name)
        parts = PurePosixPath(name).parts
        for position in range(len(parts)):
            prefix = "/".join(parts[:position + 1])
            if prefix not in links:
                continue
            target = Path(os.path.abspath(directory / PurePosixPath(prefix).parent / links[prefix]))
            target = target.joinpath(*parts[position + 1:])
            try:
                name = target.relative_to(Path(os.path.abspath(directory))).as_posix()
            except ValueError:
                return None, target
            break
        else:
            return name, None
    raise OSError(f"delegate record symlink cycle: {name}")


