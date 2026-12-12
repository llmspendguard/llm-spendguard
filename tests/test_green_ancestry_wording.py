"""The green warning distinguishes ancestry from a mere SHA mismatch."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-green-ancestry-wording-")
from types import SimpleNamespace
from unittest.mock import patch
import contextlib
import io

from spendguard.interface import cli
from spendguard.platform import release


for relation, expected, results in (
    ("behind", "STALE", (0, 1)),
    ("ahead", "undeployed / ahead of green", (1, 0)),
    ("diverged", "diverged from green", (1, 1)),
):
    calls = iter(results)
    output = io.StringIO()
    with (patch.object(release, "served_sha", return_value={"sha": "served", "describe": "test"}),
          patch.object(release, "green_pointer", return_value={"sha": "green", "short": "green"}),
          patch.object(release.subprocess, "run", side_effect=lambda *a, _calls=calls, **k: SimpleNamespace(
              returncode=next(_calls))),
          contextlib.redirect_stdout(output)):
        assert cli.cli_core_version([], "version", []) == 0
    assert expected in output.getvalue(), (relation, output.getvalue())
print("OK test_green_ancestry_wording")
