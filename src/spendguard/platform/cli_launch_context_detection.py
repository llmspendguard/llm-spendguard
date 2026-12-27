"""Detect CLI launches while the package initializer is executing."""

_CANONICAL_CLI_MODULE = "spendguard.interface.cli"
_LEGACY_CLI_MODULE = "spendguard.cli"


def package_import_is_cli_launch():
    """Detect importlib and runpy resolution of supported CLI entry points."""
    import sys
    frame = sys._getframe()
    while frame is not None:
        if frame.f_locals.get("name") in (_CANONICAL_CLI_MODULE,
                                           _LEGACY_CLI_MODULE, "spendguard.__main__"):
            return True
        if (frame.f_globals.get("__name__") == "runpy"
                and frame.f_code.co_name == "_get_module_details"
                and frame.f_locals.get("mod_name") in ("spendguard", _CANONICAL_CLI_MODULE)):
            return True
        frame = frame.f_back
    return False
