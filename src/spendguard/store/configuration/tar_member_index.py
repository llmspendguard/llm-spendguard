"""Shared one-pass validation of archive membership."""


def iter_unique_tar_members(archive, archive_path, *, allow_directories=False, allow_symlinks=True):
    """Yield validated members once, rejecting ambiguous names and invalid types."""
    names = set()
    for member in archive:
        if member.name in names:
            raise ValueError(f"duplicate archive member: {archive_path}: {member.name}")
        if not (member.isfile() or (allow_symlinks and member.issym())
                or (allow_directories and member.isdir())):
            raise ValueError(f"invalid archive member: {archive_path}: {member.name}")
        names.add(member.name)
        yield member
