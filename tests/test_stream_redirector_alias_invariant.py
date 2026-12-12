"""Unreviewed redirector aliases must be detected as stream mutations."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-stream-redirector-alias-invariant-")
import importlib.util
import tempfile
from pathlib import Path

INVARIANT_PATH = Path(__file__).with_name("test_process_global_stream_mutation_invariant.py")


def exercise_redirector_alias_cases():
    spec = importlib.util.spec_from_file_location("stream_mutation_invariant", INVARIANT_PATH)
    invariant = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(invariant)
    cases = {
        "import contextlib\nr = contextlib.redirect_stdout\ns = r\nwith s(buf): pass\n": ("redirect", "stdout"),
        "import contextlib as c\nd = c\nwith d.redirect_stderr(buf): pass\n": ("redirect", "stderr"),
        "import contextlib\nimport functools as f\nr = f.partial(contextlib.redirect_stdout, buf)\nwith r(): pass\n": ("redirect", "stdout"),
        "from contextlib import redirect_stderr as redirect\nfrom functools import partial as p\nr = p(redirect, buf)\ns = r\nwith s(): pass\n": ("redirect", "stderr"),
    }
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-redirect-alias-") as directory:
        fixture = Path(directory) / "fixture.py"
        for source, expected in cases.items():
            fixture.write_text(source)
            found = invariant.collect_process_stream_mutations(fixture)
            assert [(scope, operation) for scope, operation, _ in found] == [("<module>", expected)], (source, found)
            try:
                invariant.assert_stream_mutation_review({("fixture", scope): [(operation, line)] for scope, operation, line in found}, {})
            except AssertionError:
                pass
            else:
                raise AssertionError(f"unreviewed redirector accepted: {source}")


exercise_redirector_alias_cases()
print("stream redirector alias invariant passed")
