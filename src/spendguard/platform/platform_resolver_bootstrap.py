"""Eagerly import lazy platform homes so their accessor resolvers register, and wire the
configuration-declared exit grace into the leaf package-exit coordinator."""


def wire_platform_accessor_resolvers() -> None:
    from . import distribution, distribution_daemon, release, setup  # noqa: F401


def register_configured_package_exit_stop(name, phase, stop, *, persistent=False):
    """Register a package-exit stop with the declared configuration grace installed.

    The exit coordinator is a leaf and never imports configuration, and
    configuration is layered below platform so it cannot reach the coordinator:
    registering through this platform-side seam installs the
    configuration-published grace reader before the stop is registered, so every
    configured stop shares the declared exit deadline.
    """
    from spendguard.store.configuration import (
        PACKAGE_EXIT_GRACE_DEFAULT_S, read_declared_package_exit_grace_s,
    )
    from .package_process_lifecycle_hooks import (
        register_package_exit_grace_reader, register_package_exit_stop,
    )
    register_package_exit_grace_reader(read_declared_package_exit_grace_s, PACKAGE_EXIT_GRACE_DEFAULT_S)
    return register_package_exit_stop(name, phase, stop, persistent=persistent)


def new_package_exit_bounded_executor(max_workers=None, *, thread_name_prefix=None,
                                      initializer=None, initargs=()):
    """Create the package's one kind of executor pool, with the declared exit grace installed.

    Same layering argument as register_configured_package_exit_stop: the factory
    lives in the leaf coordinator, and reaching it through this seam installs the
    configuration-published grace reader first, so a pool cut off at exit shares
    the declared exit deadline even when no configured stop has registered yet.
    """
    from spendguard.store.configuration import (
        PACKAGE_EXIT_GRACE_DEFAULT_S, read_declared_package_exit_grace_s,
    )
    from .package_process_lifecycle_hooks import (
        new_exit_unjoined_thread_pool_executor, register_package_exit_grace_reader,
    )
    register_package_exit_grace_reader(read_declared_package_exit_grace_s, PACKAGE_EXIT_GRACE_DEFAULT_S)
    return new_exit_unjoined_thread_pool_executor(
        max_workers, thread_name_prefix=thread_name_prefix,
        initializer=initializer, initargs=initargs)
