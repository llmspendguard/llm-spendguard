"""All processes targeting one user site share its transaction lock."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-user-site-shared-lock-v9c-")
import multiprocessing
from pathlib import Path
import tempfile

from spendguard.platform.distribution_user_site import lock_distribution_user_site_processes

LOCK_WAIT_SECONDS = 0.5
PROCESS_JOIN_SECONDS = 10


def _exercise_shared_user_site_lock(site, home, entered, release):
    with lock_distribution_user_site_processes(site, home):
        hook = Path(site) / 'usercustomize.py'
        previous = hook.read_text() if hook.exists() else ''
        hook.write_text(previous + Path(home).name + '\n')
        entered.set()
        if release is not None:
            assert release.wait(PROCESS_JOIN_SECONDS)


def test_user_site_lock_is_shared_across_homes():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / 'site').mkdir()
        context = multiprocessing.get_context('spawn')
        entered_first, entered_second, release = (context.Event() for _ in range(3))
        first = context.Process(target=_exercise_shared_user_site_lock,
                                args=(root / 'site', root / 'home-a', entered_first, release))
        second = context.Process(target=_exercise_shared_user_site_lock,
                                 args=(root / 'site', root / 'home-b', entered_second, None))
        first.start()
        try:
            assert entered_first.wait(PROCESS_JOIN_SECONDS)
            second.start()
            assert not entered_second.wait(LOCK_WAIT_SECONDS), 'different homes bypassed the site lock'
            release.set()
            assert entered_second.wait(PROCESS_JOIN_SECONDS)
        finally:
            release.set()
            first.join(PROCESS_JOIN_SECONDS)
            if second.pid is not None:
                second.join(PROCESS_JOIN_SECONDS)
        assert first.exitcode == 0 and second.exitcode == 0
        assert (root / 'site' / 'usercustomize.py').read_text().splitlines() == ['home-a', 'home-b']


if __name__ == '__main__':
    failures = []
    for guard in (test_user_site_lock_is_shared_across_homes,):
        try:
            guard()
        except Exception as error:
            failures.append(guard.__name__)
            print(f'[FAIL] {guard.__name__}: {type(error).__name__}: {error}')
        else:
            print(f'[OK] {guard.__name__}')
    raise SystemExit(bool(failures))
