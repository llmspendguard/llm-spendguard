"""Shared path containment and protection checks for home reclamation."""
from pathlib import Path
import re
from typing import Any

RECLAIM_LEDGER_RESTORE_POINTS_DIRECTORY = "true-down-restore-points"


class HomeReclaimRefusal(RuntimeError):
    """A candidate could not be proven safe; deletion is deliberately refused."""


class HomeReclaimLockContention(HomeReclaimRefusal):
    """Another reclaim writer currently holds the run lock."""


def _assert_reclaim_path_safe(
    path: Path,
    home: Path,
    protection: dict[str, Any],
    *,
    allowed_live_state_pattern: str | None = None,
) -> Path:
    home_real = home.resolve(strict=True)
    candidate_real = path.resolve(strict=True)
    try:
        relative = candidate_real.relative_to(home_real)
    except ValueError as error:
        raise HomeReclaimRefusal(f"outside configured home: {path}") from error
    if not relative.parts:
        raise HomeReclaimRefusal("configured home itself is protected")
    if relative.parts[0] in {RECLAIM_LEDGER_RESTORE_POINTS_DIRECTORY, *protection["protected_directories"]}:
        raise HomeReclaimRefusal(f"protected directory: {path}")
    if len(relative.parts) == 1 and path.name in set(protection["exact_names"]):
        raise HomeReclaimRefusal(f"protected live file: {path}")
    is_explicit_snapshot = (
        allowed_live_state_pattern is not None
        and re.fullmatch(allowed_live_state_pattern, path.name) is not None
    )
    if (len(relative.parts) == 1 and re.fullmatch(str(protection["live_state_pattern"]), path.name)
            and not is_explicit_snapshot):
        raise HomeReclaimRefusal(f"live JSON state is protected: {path}")
    return candidate_real
