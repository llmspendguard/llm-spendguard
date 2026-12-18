"""Synthetic probe can reproduce a heavy-tailed project population."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-synthetic-project-skew-")

import importlib.util
from collections import Counter
from pathlib import Path
import random

PROJECT_COUNT = 100
SAMPLE_COUNT = 1000
PROJECT_SKEW = 2.0
RANDOM_SEED = 7


def test_synthetic_project_skew_covers_population_and_concentrates_work():
    path = Path(__file__).resolve().parents[1] / "scripts" / "probe" / "generate_synthetic_ledger.py"
    spec = importlib.util.spec_from_file_location("synthetic_ledger_probe_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    projects = tuple(f"project-{index}" for index in range(PROJECT_COUNT))
    schedule = module.synthetic_project_schedule(random.Random(RANDOM_SEED), projects, skew=PROJECT_SKEW)
    counts = Counter(next(schedule) for _ in range(SAMPLE_COUNT))
    assert len(counts) == len(projects)
    assert counts[projects[0]] > sum(counts[project] for project in projects[PROJECT_COUNT // 2:])


if __name__ == "__main__":
    test_synthetic_project_skew_covers_population_and_concentrates_work()
