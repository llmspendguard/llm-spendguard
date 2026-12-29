"""The retired-catalog observation cases share one worker pool across their groups."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import ast
from pathlib import Path


OBSERVATION_TEST_PATH = Path(__file__).with_name("test_retired_catalog_call_observation_table.py")
OBSERVATION_VERIFIER = "verify_retired_catalog_call_observation_table"


def test_retired_observation_groups_share_one_worker_pool():
    tree = ast.parse(OBSERVATION_TEST_PATH.read_text())
    verifier = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                    and node.name == OBSERVATION_VERIFIER)
    pools = [node for node in ast.walk(verifier) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "ThreadPoolExecutor"]
    assert len(pools) == 1, f"observation groups open {len(pools)} worker pools"


if __name__ == "__main__":
    test_retired_observation_groups_share_one_worker_pool()
