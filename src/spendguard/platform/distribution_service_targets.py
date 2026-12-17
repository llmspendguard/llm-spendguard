"""Resolve versioned service targets from explicit launchd executable references."""
import plistlib
from pathlib import Path
from xml.parsers.expat import ExpatError


def distribution_service_version_family(venv):
    """Parse a hyphen-delimited numeric version suffix as a path convention."""
    family, delimiter, version = Path(venv).name.rpartition("-")
    if not delimiter or not family or not all(part.isdecimal() for part in version.split(".")):
        return None
    return Path(venv).parent, family


def classify_versioned_service_target(venv, declarations):
    """Classify only unambiguous sibling versions directly referenced by launchd.

    An unreadable declaration or multiple active versions makes the result unknown.
    References through wrapper scripts or configuration files are not inferred.
    """
    target = Path(venv).absolute()
    family = distribution_service_version_family(target)
    if family is None:
        return None, None
    referenced = {}
    for declaration in declarations:
        try:
            with Path(declaration).open("rb") as stream:
                document = plistlib.load(stream)
            if not isinstance(document, dict):
                return "service_reference_unknown", str(declaration)
            arguments = document.get("ProgramArguments", [])
            if not isinstance(arguments, list):
                return "service_reference_unknown", str(declaration)
            program = document.get("Program")
            for argument in ([program] if program else []) + arguments:
                if not isinstance(argument, str):
                    return "service_reference_unknown", str(declaration)
                path = Path(argument)
                if not path.is_absolute():
                    continue
                for ancestor in path.parents:
                    if distribution_service_version_family(ancestor) == family and (ancestor / "pyvenv.cfg").is_file():
                        referenced.setdefault(ancestor, str(declaration))
        except (OSError, ValueError, TypeError, ExpatError, plistlib.InvalidFileException):
            return "service_reference_unknown", str(declaration)
    if len(referenced) > 1:
        return "service_reference_unknown", ", ".join(sorted(referenced.values()))
    if not referenced:
        return None, None
    active, source = next(iter(referenced.items()))
    return ("active_service_venv" if active == target else "superseded_service_venv"), source
