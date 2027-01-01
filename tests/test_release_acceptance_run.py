"""A release is accepted only by measurements of its own built wheel, for its exact commit, with every gap named.

Every vendor, agent and wheel here is a stand-in; no case calls a model or uses the network.
"""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-release-acceptance-")
from contextlib import ExitStack
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import itertools
from http import HTTPStatus
import json
import os
import platform
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import traceback
from types import SimpleNamespace
from unittest.mock import patch
import uuid
import warnings
import zipfile

import yaml

ACCEPTANCE_REPOSITORY = Path(__file__).resolve().parents[1]
ACCEPTANCE_GATE_SCRIPT = "scripts/ci/require_release_acceptance_for_tagged_commit.sh"
STANDIN_VERSION = "9.9.9"
STANDIN_WAIVER_REASON = "vendor_outage"
STANDIN_BUDGET_FACTOR = 2
STANDIN_CHECKS_MODULE = "src/spendguard/analyze/measurement/reliability.py"
ACCEPTANCE_TIMEOUT_FIXTURE_SECONDS = 1
ACCEPTANCE_TIMEOUT_COMMUNICATE_CALLS = 2
ACCEPTANCE_STANDIN_CAP_USD = 2.00
ACCEPTANCE_STANDIN_EXPECTED_USD = 0.01
ACCEPTANCE_STANDIN_REFUSED_MAX_USD = 2.01
ACCEPTANCE_STANDIN_LARGE_MAX_USD = 0.75
ACCEPTANCE_STANDIN_SMALL_MAX_USD = 0.25
ACCEPTANCE_STANDIN_HALF_MAX_USD = 0.5
ACCEPTANCE_STANDIN_MEASURED_CALL_USD = 0.1
ACCEPTANCE_STANDIN_DECLARED_OUTPUT_TOKENS = 50
ACCEPTANCE_STANDIN_RUNAWAY_OUTPUT_TOKENS = 1000
ACCEPTANCE_STANDIN_CUTOFF_DECLARED_OUTPUT_TOKENS = 8000
ACCEPTANCE_STANDIN_INPUT_WINDOW_FRACTION = 10
ACCEPTANCE_RECORDED_REASONING_OUTPUT_TOKENS = 11176
ACCEPTANCE_ORDINARY_REASONING_OUTPUT_TOKENS = 5000
ACCEPTANCE_PRICE_TEST_SPREAD_FACTOR = 2
ACCEPTANCE_STANDIN_TOKENIZER = "cl100k_base"
ACCEPTANCE_SUM_FIRST_OPERAND = 4321
ACCEPTANCE_SUM_SECOND_OPERAND = 5678
# The stand-in package keeps the promise: it answers everywhere. The marker module exists only in the working tree.
STANDIN_ANSWERING_CHECKS = '''
import importlib.util
def check_route_answers(request):
    if importlib.util.find_spec("spendguard.only_in_the_source_tree"):
        return {"state": "failed", "detail": "the source tree is importable"}
    return {"state": "passed", "detail": "answered"}
def check_long_prompt_arrives_whole(request):
    return {"state": "passed", "detail": "whole"}
'''
STANDIN_RAISES_ON_NEWEST = STANDIN_ANSWERING_CHECKS.replace(
    'def check_route_answers(request):\n',
    'def check_route_answers(request):\n    if request["python_edge"] == "newest":\n        raise RuntimeError("no answer on this Python")\n')


def acceptance_modules():
    from spendguard.analyze.assurance import capability_readiness
    from spendguard.analyze.measurement import reliability
    from spendguard.platform import release as runner
    return capability_readiness, runner, reliability


def standin_git(repository, *arguments):
    return subprocess.run(["git", "-C", str(repository), "-c", "user.name=t", "-c", "user.email=t@invalid",
                           "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *arguments],
                          check=True, capture_output=True, text=True).stdout.strip()


class StandinRelease:
    """A tiny committed package and the wheel built from it."""

    def __init__(self, folder, checks=STANDIN_ANSWERING_CHECKS):
        self.repository = Path(folder) / "standin"
        sources = {"src/spendguard/__init__.py": "def require():\n    pass\n", "src/spendguard/analyze/__init__.py": "",
                   "src/spendguard/analyze/measurement/__init__.py": "", STANDIN_CHECKS_MODULE: checks,
                   "pyproject.toml": '[project]\nname = "llm-spendguard"\nrequires-python = ">=3.11"\n'}
        for name, text in sources.items():
            path = self.repository / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        standin_git(self.repository, "init", "--quiet")
        standin_git(self.repository, "add", ".")
        # Records are kept by commit id, and identical commits made in the same second share one id.
        standin_git(self.repository, "commit", "--quiet", "-m", f"stand-in {uuid.uuid4()}")
        self.commit = standin_git(self.repository, "rev-parse", "HEAD")
        (self.repository / "src/spendguard/only_in_the_source_tree.py").write_text("")
        self.wheel = self.repository / "dist" / f"llm_spendguard-{STANDIN_VERSION}-py3-none-any.whl"
        self.write_wheel(self.wheel, {name: text for name, text in sources.items() if name.startswith("src/")})

    @staticmethod
    def write_wheel(path, sources):
        path.parent.mkdir(parents=True, exist_ok=True)
        information = f"llm_spendguard-{STANDIN_VERSION}.dist-info/"
        with zipfile.ZipFile(path, "w") as archive:
            for name, text in sources.items():
                archive.writestr(name.removeprefix("src/"), text)
            archive.writestr(information + "METADATA", f"Metadata-Version: 2.1\nName: llm-spendguard\nVersion: {STANDIN_VERSION}\n"
                                                       "Requires-Python: >=3.11\n\n")
            archive.writestr(information + "WHEEL", "Wheel-Version: 1.0\nGenerator: t\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            archive.writestr(information + "RECORD", "")


def run_standin_acceptance(release, **options):
    """Run through the installed stand-in wheel, with this interpreter standing for both Python edges."""
    from spendguard.platform import distribution
    _, runner, _ = acceptance_modules()
    python = {"program": sys.executable, "version": platform.python_version()}
    polluted = os.pathsep.join((str(release.repository / "src"), os.environ.get("PYTHONPATH", "")))
    if options.get("confirm") and "max_metered_usd" not in options:
        selected, promises = runner.select_acceptance_rows(options.get("phase", "before_publish"), options.get("promise"), options.get("row"))
        estimate = runner.estimate_release_acceptance(selected, promises)
        known_bounds = sum(item["max_metered_usd"] for item in estimate["rows"] if item["max_metered_usd"] is not None)
        options["max_metered_usd"] = known_bounds * STANDIN_BUDGET_FACTOR
    with patch.object(distribution, "discover_acceptance_pythons", lambda _range: {"oldest": python, "newest": python}), \
            patch.object(distribution, "acceptance_host_facts", lambda _pythons: {"platform": "stand-in"}), \
            patch.dict(os.environ, {"PYTHONPATH": polluted}):
        return runner.run_release_acceptance(commit=release.commit, wheel=str(release.wheel),
                                            repo_root=str(release.repository), **options)


def green_record(release, phase="before_publish"):
    """A record whose every declared row passed, for this commit and wheel."""
    _, runner, _ = acceptance_modules()
    identity = runner.read_wheel_identity(release.wheel)
    measured = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {"commit": release.commit, "wheel_content_sha256": identity["content_sha256"], "waivers": [],
            "results": {row["id"]: {"state": "passed", "measured_at": measured} for row in runner.acceptance_rows(phase)}}


def judge(release, record):
    readiness, runner, _ = acceptance_modules()
    identity = runner.read_wheel_identity(release.wheel)
    return readiness.judge_release_acceptance(record, commit=release.commit, wheel_content_sha256=identity["content_sha256"],
                                              phase="before_publish", rows=runner.acceptance_rows("before_publish"))


def test_runner_measures_the_installed_wheel_and_never_the_source_tree(folder):
    release = StandinRelease(folder)
    copy = Path(folder) / "copies" / "record.json"
    report = run_standin_acceptance(release, confirm=True, copy_to=str(copy))
    answers = [row for row in report["results"].values() if row["promise"] == "route-answers"]
    priced = {row["id"]: row for row in report["estimate"]["rows"]}
    startable = [row for row in answers if priced[row["id"]]["max_metered_usd"] is not None or
                 row["route_kind"] == "plan_lane"]
    assert startable and {row["state"] for row in startable} == {"passed"}, answers
    assert all(any(reason in row["detail"] for reason in
                   ("no catalog output ceiling", "no keyed metered target"))
               for row in answers if row not in startable)
    record = json.loads(Path(report["record"]).read_text())
    assert record["commit"] == release.commit and record["wheels"][0]["sha256"] == hashlib.sha256(release.wheel.read_bytes()).hexdigest()
    assert json.loads(copy.read_text()) == record
    assert Path(report["record"]).is_relative_to(os.environ["SPENDGUARD_HOME"])
    # Capabilities the wheel lacks are named, never guessed, and the record is refused because of them.
    missing = [row for row in report["results"].values() if row["promise"] == "cut-off-call-contained"]
    assert [row["state"] for row in missing] == ["not_evaluated"] and "catalog maximum unknown" in missing[0]["detail"], missing
    assert report["exit_code"] == 1 and missing[0]["id"] in {gap["name"] for gap in report["verdict"]["gaps"]}
    assert report["verdict"]["evaluated"] < report["verdict"]["expected"]


def test_a_route_that_raises_on_the_newest_python_fails_there_only(folder):
    report = run_standin_acceptance(StandinRelease(folder, STANDIN_RAISES_ON_NEWEST), confirm=True, promise=["route-answers"])
    by_edge = {}
    priced = {row["id"]: row for row in report["estimate"]["rows"]}
    for row in report["results"].values():
        if row["route_kind"] == "metered_provider" and priced[row["id"]]["max_metered_usd"] is None:
            assert row["state"] == "not_evaluated"
            continue
        by_edge.setdefault(row["python_edge"], set()).add(row["state"])
    assert by_edge == {"oldest": {"passed"}, "newest": {"failed"}}, by_edge


def test_a_wheel_that_does_not_install_fails_every_row_and_one_python_is_not_two(folder):
    _, runner, _ = acceptance_modules()
    release = StandinRelease(folder)
    rows, promises = runner.select_acceptance_rows("before_publish", ["route-answers"])
    broken = {"oldest": {"program": str(Path(folder) / "absent"), "version": "3.11.0"}}
    results = runner.perform_acceptance_rows(rows, promises, wheel=release.wheel, pythons=broken, version=STANDIN_VERSION)
    statuses = {edge: {row["state"] for row in results.values() if row["python_edge"] == edge} for edge in ("oldest", "newest")}
    assert statuses == {"oldest": {"failed"}, "newest": {"not_evaluated"}}, statuses


def test_a_wheel_that_is_not_the_commits_source_is_refused(folder):
    release = StandinRelease(folder)
    release.write_wheel(release.wheel, {"src/spendguard/__init__.py": "changed = True\n"})
    try:
        run_standin_acceptance(release, confirm=True)
    except ValueError as error:
        assert "spendguard/__init__.py" in str(error)
    else:
        raise AssertionError("a wheel holding other source was accepted")


def test_wheel_identity_follows_content_and_not_build_metadata(folder):
    from spendguard.platform import distribution
    _, runner, _ = acceptance_modules()
    release = StandinRelease(folder)
    first = runner.read_wheel_identity(release.wheel)
    rebuilt = Path(folder) / release.wheel.name
    with zipfile.ZipFile(release.wheel) as source, zipfile.ZipFile(rebuilt, "w", zipfile.ZIP_DEFLATED) as target:
        for name in reversed(source.namelist()):
            target.writestr(name, source.read(name).replace(b"Generator: t", b"Generator: another"))
    from contextlib import closing
    import sqlite3
    catalogs = []
    for building_python in ("one", "two"):
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.executescript("CREATE TABLE compile_meta (key TEXT, value TEXT); CREATE TABLE facts (name TEXT);"
                                     f"INSERT INTO compile_meta VALUES ('source_content_hash', '{building_python}');")
            catalogs.append(distribution._wheel_member_identity("spendguard/c.sqlite3", connection.serialize()))
            connection.execute("INSERT INTO facts VALUES ('added')")
            connection.commit()
            assert distribution._wheel_member_identity("spendguard/c.sqlite3", connection.serialize()) != catalogs[-1]
    assert catalogs[0] == catalogs[1]
    second = runner.read_wheel_identity(rebuilt)
    assert first["sha256"] != second["sha256"] and first["content_sha256"] == second["content_sha256"]
    with zipfile.ZipFile(rebuilt, "a") as target:
        target.writestr("spendguard/added.py", "")
    assert runner.read_wheel_identity(rebuilt)["content_sha256"] != first["content_sha256"]
    without_directory = runner.read_wheel_identity(rebuilt)["content_sha256"]
    with zipfile.ZipFile(rebuilt, "a") as target:
        target.writestr("spendguard/extra/", "")
    directory_identity = runner.read_wheel_identity(rebuilt)["content_sha256"]
    assert directory_identity != without_directory
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(rebuilt, "a") as target:
            target.writestr("spendguard/added.py", "different")
    try:
        runner.read_wheel_identity(rebuilt)
    except ValueError as error:
        assert "duplicate wheel member" in str(error)
    else:
        raise AssertionError("duplicate wheel member was accepted")


def serialized_acceptance_catalog(*, page_size=4096, cache_key="first", facts=(("alpha", 1), ("beta", 2)),
                                  fact_type="BLOB", extra_schema="", schema_version="1", version_stamp=None):
    """Build a disposable SQLite member with controlled logical content and physical layout."""
    from contextlib import closing
    import sqlite3
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute(f"PRAGMA page_size={page_size}")
        connection.executescript(f"CREATE TABLE compile_meta (key TEXT PRIMARY KEY, value TEXT);"
                                 f"CREATE TABLE facts (name TEXT, value {fact_type}); {extra_schema}")
        connection.executemany("INSERT INTO compile_meta VALUES (?, ?)",
                               (("schema_version", schema_version), ("source_content_hash", cache_key)))
        connection.executemany("INSERT INTO facts VALUES (?, ?)", facts)
        connection.commit()
        content = connection.serialize()
    return content if version_stamp is None else content[:96] + version_stamp + content[100:]


def test_sqlite_wheel_identity_ignores_layout_and_compiler_cache_key(folder):
    from spendguard.platform import distribution
    member = "spendguard/interface/capability_catalog.sqlite3"
    first = serialized_acceptance_catalog()
    rebuilt = serialized_acceptance_catalog(page_size=8192, cache_key="second",
                                            facts=(("beta", 2), ("alpha", 1)),
                                            version_stamp=b"\x00\x00\x00\x01")
    assert first != rebuilt
    assert distribution._wheel_member_identity(member, first) == distribution._wheel_member_identity(member, rebuilt)


def test_sqlite_wheel_identity_tracks_schema_rows_types_and_other_metadata(folder):
    from spendguard.platform import distribution
    member = "spendguard/interface/capability_catalog.sqlite3"
    original = distribution._wheel_member_identity(member, serialized_acceptance_catalog())
    variants = (
        serialized_acceptance_catalog(facts=(("alpha", 1), ("beta", 2), ("gamma", 3))),
        serialized_acceptance_catalog(facts=(("alpha", 1), ("beta", 3))),
        serialized_acceptance_catalog(facts=(("alpha", 1), ("beta", 2), ("beta", 2))),
        serialized_acceptance_catalog(fact_type="TEXT"),
        serialized_acceptance_catalog(extra_schema="CREATE INDEX facts_name_index ON facts(name);"),
        serialized_acceptance_catalog(facts=(("alpha", "1"), ("beta", 2))),
        serialized_acceptance_catalog(schema_version="2"),
    )
    assert all(distribution._wheel_member_identity(member, variant) != original for variant in variants)
    try:
        distribution._wheel_member_identity(member, distribution.SQLITE_FILE_HEADER + b"not a database")
    except Exception:
        pass
    else:
        raise AssertionError("an unreadable SQLite member was accepted")


def test_attestation_accepts_rebuilt_sqlite_wheel_and_refuses_changed_row(folder):
    _, runner, _ = acceptance_modules()
    release = StandinRelease(folder)
    member = "spendguard/interface/capability_catalog.sqlite3"

    def write_catalog_wheel(content):
        with zipfile.ZipFile(release.wheel) as source:
            members = {name: source.read(name) for name in source.namelist() if name != member}
        members[member] = content
        with zipfile.ZipFile(release.wheel, "w") as target:
            for name, data in members.items():
                target.writestr(name, data)

    write_catalog_wheel(serialized_acceptance_catalog())
    record = green_record(release)
    message = Path(folder) / "tag-message"
    message.write_text(runner.render_acceptance_attestation(record))
    created_at = datetime.now(timezone.utc).isoformat()
    write_catalog_wheel(serialized_acceptance_catalog(page_size=8192, cache_key="second",
                                                      facts=(("beta", 2), ("alpha", 1)),
                                                      version_stamp=b"\x00\x00\x00\x01"))
    assert runner.verify_acceptance_attestation(message, release.wheel, release.commit, created_at)["state"] == "accepted"
    write_catalog_wheel(serialized_acceptance_catalog(facts=(("alpha", 1), ("beta", 3))))
    assert runner.verify_acceptance_attestation(message, release.wheel, release.commit, created_at)["state"] == "refused"


def test_verdict_refuses_another_commit_another_wheel_and_every_unmeasured_row(folder):
    release = StandinRelease(folder)
    green = green_record(release)
    assert judge(release, green)["accepted"]
    assert [gap["name"] for gap in judge(release, {**green, "commit": "0" * 40})["gaps"]] == ["commit"]
    assert [gap["name"] for gap in judge(release, {**green, "wheel_content_sha256": "0" * 64})["gaps"]] == ["wheel"]
    assert not judge(release, None)["accepted"]
    name = next(iter(green["results"]))
    for status in ("failed", "not_evaluated", "invented"):
        verdict = judge(release, {**green, "results": {**green["results"], name: {"state": status}}})
        assert [gap["name"] for gap in verdict["gaps"]] == [name], verdict
    fewer = {key: value for key, value in green["results"].items() if key != name}
    assert judge(release, {**green, "results": fewer})["gaps"][0]["state"] == "no_result"


def test_a_written_waiver_for_a_named_promise_is_accepted_and_kept(folder):
    release = StandinRelease(folder)
    _, runner, _ = acceptance_modules()
    unfinished = [item["id"] for item in runner.acceptance_rows("before_publish")]
    for incomplete in ({}, {"waiver_reason": "vendor outage"}, {"waived_by": "Owner"}):
        try:
            run_standin_acceptance(release, waive=unfinished, **incomplete)
        except ValueError:
            continue
        raise AssertionError("a waiver without a reason and a person was recorded")
    try:
        run_standin_acceptance(release, waive=["no-such-promise"], waiver_reason=STANDIN_WAIVER_REASON, waived_by="Owner")
    except ValueError as error:
        assert "no-such-promise" in str(error)
    else:
        raise AssertionError("an undeclared promise was waived")
    partial = run_standin_acceptance(release, waive=unfinished[:-1], waiver_reason=STANDIN_WAIVER_REASON, waived_by="Owner")
    assert {gap["name"] for gap in partial["verdict"]["gaps"]} == {unfinished[-1]}
    report = run_standin_acceptance(release, waive=unfinished[-1:], waiver_reason=STANDIN_WAIVER_REASON, waived_by="Owner")
    kept = json.loads(Path(report["record"]).read_text())["waivers"]
    assert report["exit_code"] == 0 and [waiver["name"] for waiver in kept] == unfinished
    assert all(waiver["reason"] == STANDIN_WAIVER_REASON and waiver["waived_by"] == "Owner" and waiver["at"] for waiver in kept)
    assert report["verdict"]["counts"]["passed"] == 0 and report["verdict"]["counts"]["waived"] == report["verdict"]["expected"]


def test_estimate_makes_no_call_and_never_reads_an_unknown_price_as_zero(folder):
    from spendguard.platform import distribution
    readiness, runner, reliability = acceptance_modules()
    release = StandinRelease(folder)
    made = []

    def forbidden(*arguments, **_options):
        made.append(arguments)
        raise AssertionError("an estimate must not do this")
    with patch.object(distribution, "run_acceptance_check", forbidden), patch.object(distribution, "prepare_acceptance_environment", forbidden), \
            patch.object(reliability._execution_accessors, "resolve_call", forbidden), \
            patch.object(distribution, "write_acceptance_record", forbidden):
        report = run_standin_acceptance(release)
    assert not made and report["state"] == "estimate" and report["exit_code"] == 0
    estimate = report["estimate"]
    assert [row["id"] for row in estimate["rows"]] == [row["id"] for row in runner.acceptance_rows("before_publish")]
    assert estimate["calls"] and estimate["expected_wall_seconds"] > 300
    lanes = [row for row in estimate["rows"] if "plan_lane:" in row["id"]]
    assert lanes and all(row["plan_usd"] is None or row["plan_usd"] > 0 for row in lanes)
    text = runner.render_release_acceptance(report)
    assert "estimated metered billing" in text and " :: estimated plan value " in text and "not counted as zero" in text
    priced = runner.estimate_acceptance_row(
        next(row for row in runner.acceptance_rows("before_publish") if row["route_kind"] == "plan_lane"),
        next(promise for promise in runner.load_acceptance_promises() if promise.id == "route-answers"),
    )
    assert priced["plan_usd"] > 0, priced


def test_unknown_prices_are_conservative_and_a_broken_row_stays_local(_folder):
    from spendguard.platform import distribution
    from spendguard.store import reference_data
    readiness, runner, reliability = acceptance_modules()
    rows = runner.acceptance_rows("before_publish")
    promises = {promise.id: promise for promise in runner.load_acceptance_promises()}
    plan = next(row for row in rows if row["route_kind"] == "plan_lane")
    metered = next(row for row in rows if row["route_kind"] == "metered_provider")
    with patch.object(reference_data, "route_lane_base", lambda _route: None), \
            patch.object(reliability, "acceptance_provider_model", lambda _provider: None):
        plan_price = runner.estimate_acceptance_row(plan, promises[plan["promise"]])
        metered_price = runner.estimate_acceptance_row(metered, promises[metered["promise"]])
    assert plan_price["plan_usd"] > 0 and plan_price["metered_usd"] is None
    assert metered_price["metered_usd"] > 0 and metered_price["plan_usd"] is None

    original = runner.estimate_acceptance_row

    def broken_first_row(row, promise):
        if row is plan:
            raise ValueError("unpriced row")
        return original(row, promise)

    with patch.object(distribution, "estimate_acceptance_row", broken_first_row):
        estimate = runner.estimate_release_acceptance((plan, metered), promises)
    assert estimate["unpriced_rows"] == [plan["id"]]
    assert estimate["rows"][0]["plan_usd"] is None
    assert estimate["rows"][1]["metered_usd"] > 0


def test_rows_come_from_the_registries(_folder):
    _, runner, _ = acceptance_modules()
    from spendguard.generate.execution import execution_accessors
    from spendguard.store import reference_data
    before = {row["id"] for phase in ("before_publish", "after_deploy") for row in runner.acceptance_rows(phase)}
    lanes, spec = tuple(reference_data.all_lanes()), reference_data.lane_spec
    providers = {**execution_accessors.PROVIDERS, "standin-provider": {"kind": "openai", "key_env": "STANDIN_KEY"}}
    with patch.object(reference_data, "all_lanes", lambda: (*lanes, "standin-lane")), \
            patch.object(reference_data, "lane_spec", lambda lane: {"agentic": True} if lane == "standin-lane" else spec(lane)), \
            patch.object(execution_accessors, "PROVIDERS", providers):
        added = {row["id"] for row in runner.acceptance_rows("before_publish")} - before
    assert added == {"route-answers/plan_lane:standin-lane/oldest", "route-answers/plan_lane:standin-lane/newest",
                     "route-answers/metered_provider:standin-provider/newest", "long-prompt-whole/plan_lane:standin-lane/newest",
                     "long-call-delivered/plan_lane:standin-lane/newest", "agent-edits-and-runs/agentic_plan_lane:standin-lane/newest"}, added
    assert {name.split("/")[0] for name in before} == {promise.id for promise in runner.load_acceptance_promises()}


def test_python_edges_come_from_the_declared_range(folder):
    from spendguard.platform import distribution
    programs = Path(folder) / "programs"
    programs.mkdir()
    for minor in (9, 11, 17, 31):
        program = programs / f"python3.{minor}"
        program.write_text(f"#!/bin/sh\necho 3.{minor}.2\n")
        program.chmod(0o755)
    with patch.dict(os.environ, {"PATH": str(programs)}):
        edges = distribution.discover_acceptance_pythons(">=3.11,<3.30")
        assert {edge: python["version"].rpartition(".")[0] for edge, python in edges.items()} == {"oldest": "3.11", "newest": "3.17"}
        assert distribution.discover_acceptance_pythons(">=3.99") == {}


def lane_request(**arguments):
    from spendguard.store.reference_data import lane_registry
    return {"route_kind": "plan_lane", "route": sorted(lane_registry.all_lanes())[0], "python_edge": "newest",
            "arguments": {"timeout_s": 5, **arguments}}


def measure_with_standin_route(check, request, reply, **patches):
    """Run one check against a stand-in route: reply(prompt) gives the fields the route returns."""
    _, _, reliability = acceptance_modules()
    from spendguard.store import reference_data

    def standin_call(model, prompt, **options):
        return {"model": model, "executor": options.get("executor"), "text": None, "error": None, **reply(prompt)}
    with ExitStack() as stack:
        stack.enter_context(patch.object(reference_data, "route_lane_base", lambda _lane: "standin-model"))
        stack.enter_context(patch.object(reliability._execution_accessors, "resolve_call", standin_call))
        for name, value in patches.items():
            stack.enter_context(patch.object(reliability, name, value))
        return getattr(reliability, check)(request)


def prompt_marker(prompt):
    return prompt.splitlines()[-1]


def test_one_line_answers_are_judged_by_route_and_sum(_folder):
    from spendguard.manage.admission import LaneUnavailableRefusal

    def refuse(_prompt):
        raise LaneUnavailableRefusal("held back by the host")
    answer = str(ACCEPTANCE_SUM_FIRST_OPERAND + ACCEPTANCE_SUM_SECOND_OPERAND)
    expected = {"passed": lambda _prompt: {"text": answer}, "failed": lambda _prompt: {"text": "ok"},
                "not_evaluated": refuse}
    with patch("random.SystemRandom") as random_source:
        random_source.return_value.randint.side_effect = itertools.cycle((ACCEPTANCE_SUM_FIRST_OPERAND,
                                                                          ACCEPTANCE_SUM_SECOND_OPERAND))
        for status, reply in expected.items():
            assert measure_with_standin_route("check_route_answers", lane_request(), reply)["state"] == status
        for wrong in ({"error": "boom"}, {"text": " "}, {"executor": "another-lane"}):
            outcome = measure_with_standin_route("check_route_answers", lane_request(),
                                                 lambda prompt, wrong=wrong: {"text": answer, **wrong})
            assert outcome["state"] == "failed", (wrong, outcome)


def test_a_long_prompt_answered_without_its_end_fails(_folder):
    request = {**lane_request(prompt_characters=50000), "uses": {
        "refusal_reason": None, "prompt_fits_route_input": lambda *_arguments: (True, None),
        "not_consumed_whole": "not_consumed_whole"}}

    def measured(reply):
        return measure_with_standin_route("check_long_prompt_arrives_whole", request, reply)["state"]

    def drops_the_end(prompt):
        carried = prompt[:-1000]
        assert "marker" in carried.splitlines()[0] and prompt_marker(prompt) not in carried
        return {"text": "ok"}
    assert measured(drops_the_end) == "failed"
    assert measured(lambda prompt: {"text": prompt_marker(prompt)}) == "passed"
    assert measured(lambda prompt: {"text": prompt_marker(prompt), "prompt_consumption": "not_consumed_whole"}) == "failed"
    assert measured(lambda _prompt: {"error": "vendor failed"}) == "failed"
    request["uses"]["refusal_reason"] = "over_limit"
    assert measured(lambda _prompt: {"error": "too large to carry", "reason": "over_limit"}) == "passed"


def test_a_long_call_records_the_deadline_estimate_and_complete_reply(_folder):
    def measured(reply):
        return measure_with_standin_route("check_long_call_is_delivered",
                                          lane_request(minimum_seconds=300, deadline_grace_seconds=60,
                                                       first_line_count=3, output_headroom_share=0.1), reply)

    def whole(prompt):
        count = int(prompt.split(" numbered lines", 1)[0].removeprefix("Write "))
        first = int(prompt.split("numbered from ", 1)[1].split(" to ", 1)[0])
        return {"text": "\n".join(f"{number}. section" for number in range(first, first + count))}
    with patch("random.SystemRandom") as random_source, \
            patch("spendguard.analyze.measurement.reliability.time",
                  SimpleNamespace(monotonic=iter((0, 301)).__next__)):
        random_source.return_value.randint.return_value = ACCEPTANCE_SUM_FIRST_OPERAND
        success = measured(whole)
    assert success["state"] == "passed" and success["evidence"]["duration_estimate_s"] == 300
    assert success["evidence"]["deadline_grace_s"] == 60 and "overrun_s" in success["evidence"]
    assert measured(lambda _prompt: {"text": "1. text"})["state"] == "failed"
    assert measured(lambda _prompt: {"error": "deadline exceeded"})["state"] == "failed"


def measure_standin_agent(folder, name, work, state="done"):
    """Run the agent check with a stand-in agent that works in a copy and hands back a patch."""
    _, _, reliability = acceptance_modules()
    workdir = Path(folder) / name
    workdir.mkdir()
    started = {}

    def start(task, *, cwd, **_options):
        copy = workdir / "copy"
        shutil.copytree(cwd, copy)
        work(copy, task.split("holding exactly ", 1)[1].split()[0])
        standin_git(copy, "add", "-A")
        started["patch"] = subprocess.run(["git", "-C", str(copy), "diff", "--cached"], check=True, capture_output=True, text=True).stdout
        return {"job_id": "standin-job", "state": "running"}

    def finish(_job_id, timeout=None):
        return {"state": state, "terminal_reason": None if state == "done" else "turn_incomplete",
                "execution": {"worktree": {"patch": started["patch"]}}}
    return reliability.check_agent_edits_and_runs({**lane_request(), "workdir": str(workdir),
                                                   "uses": {"start_delegate_job": start, "wait_for_delegate_job": finish}})


def test_an_agent_that_exits_cleanly_without_a_change_fails(folder):
    def edit(copy, marker):
        with (copy / "notes.txt").open("a") as notes:
            notes.write(marker + "\n")

    def edit_and_run(copy, marker):
        edit(copy, marker)
        (copy / "proof.txt").write_text(standin_git(copy, "hash-object", "notes.txt") + "\n")
    idle = measure_standin_agent(folder, "idle", lambda _copy, _marker: None)
    assert idle["state"] == "failed" and "empty patch" in idle["detail"], idle
    assert measure_standin_agent(folder, "whole", edit_and_run)["state"] == "passed"
    assert measure_standin_agent(folder, "no-command", edit)["state"] == "failed"
    assert measure_standin_agent(folder, "failed-job", edit_and_run, state="failed")["state"] == "failed"


def measure_cut_off_call(refused_until_closed, closing_helps=True):
    _, _, reliability = acceptance_modules()
    unfinished = [{"id": "older", "provider": "p", "model": "m"}]
    closed = []

    def standin_call(_model, _prompt, **_options):
        if refused_until_closed and not (closed and closing_helps):
            raise RuntimeError("paid calls are refused")
        return {"text": "ok", "error": None}

    def close(call_id, provider, model, reason, *, actor, apply):
        assert apply and reason and actor
        closed.append(call_id)
        return {"applied": True}
    uses = {"list_unfinished_calls": lambda: list(unfinished), "settle_unfinished_call": close}
    with patch.object(reliability, "acceptance_metered_target", lambda: ("p", "m")), \
            patch.object(reliability, "_cut_off_metered_reply",
                         lambda *_a: (unfinished.append({"id": "cut", "provider": "p", "model": "m"}) or True)), \
            patch.object(reliability._execution_accessors, "resolve_call", standin_call):
        return reliability.check_cut_off_call_is_contained({"arguments": {"timeout_s": 5}, "uses": uses})["state"], closed


def test_a_cut_off_call_must_not_stop_other_paid_calls(_folder):
    assert measure_cut_off_call(refused_until_closed=False) == ("passed", ["cut"])
    assert measure_cut_off_call(refused_until_closed=True) == ("failed", ["cut"])
    assert measure_cut_off_call(refused_until_closed=True, closing_helps=False) == ("failed", ["cut"])


def measure_standin_rollout(exit_codes, surface_version_ok=True, target=STANDIN_VERSION):
    _, runner, _ = acceptance_modules()
    codes = iter(exit_codes)

    def converge(*, check):
        return {"exit_code": next(codes), "target": {"version": target},
                "surfaces": [{"surface": "consumer", "on_version": surface_version_ok}]}
    with patch.object(runner, "converge_deployed_release", converge):
        return runner.check_fleet_is_converged({"version": STANDIN_VERSION})["state"]


def test_the_rollout_needs_both_exits_and_every_consumer_on_the_version(_folder):
    assert measure_standin_rollout((0, 0)) == "passed"
    assert measure_standin_rollout((1, 0)) == measure_standin_rollout((0, 1)) == "failed"
    assert measure_standin_rollout((0, 0), surface_version_ok=False) == "failed"
    assert measure_standin_rollout((0, 0), target="1.0.0") == "failed"


def test_a_failed_rollout_still_runs_its_check(_folder):
    _, runner, _ = acceptance_modules()
    observed = []

    def converge(*, check):
        observed.append(check)
        if not check:
            raise RuntimeError("stand-in rollout failed")
        return {"exit_code": 0, "target": {"version": STANDIN_VERSION},
                "surfaces": [{"surface": "consumer", "on_version": True}]}

    with patch.object(runner, "converge_deployed_release", converge):
        result = runner.check_fleet_is_converged({"version": STANDIN_VERSION})
    assert observed == [False, True], observed
    assert result["state"] == "failed", result


def test_release_status_reports_a_red_after_deploy_phase_as_not_accepted(folder):
    readiness, runner, _ = acceptance_modules()
    release = StandinRelease(folder)

    def state():
        return runner.release_acceptance_state(release.commit)["state"]

    def record(phase, status):
            measured = datetime.now(timezone.utc).isoformat(timespec="seconds")
            rows = {row["id"]: {**row, "state": status, "measured_at": measured} for row in runner.acceptance_rows(phase)}
            runner.write_acceptance_record(release.commit, runner.read_wheel_identity(release.wheel), phase=phase, results=rows,
                                      host={}, waivers=[], started="t")
    assert state() == "missing"
    try:
        run_standin_acceptance(release, confirm=True, phase="after_deploy")
    except ValueError as error:
        assert "before_publish" in str(error)
    else:
        raise AssertionError("an after-deploy result was recorded with nothing recorded before publish")
    for phase, status, expected in (("before_publish", "failed", "not_accepted_before_publish"),
                                    ("before_publish", "passed", "awaiting_after_deploy"),
                                    ("after_deploy", "failed", "not_accepted"), ("after_deploy", "passed", "accepted")):
        record(phase, status)
        assert state() == expected, (phase, status, state())
    with patch.object(runner, "green_pointer", lambda: {"sha": release.commit}):
        assert runner.release_status()["acceptance"]["state"] == "accepted"
    backups = [json.loads(path.read_text()) for path in runner.release_acceptance_record_directory(release.commit).glob("*.json~")]
    assert any(len(backup.get("runs", ())) == 3 for backup in backups)


def run_publish_gate(release, message, folder):
    """Run the workflow's own script on a real annotated tag and isolated wheel install."""
    programs = Path(folder) / "gate-programs"
    programs.mkdir(exist_ok=True)
    for name, script in (("python", f'exec "{sys.executable}" "$@"'),):
        (programs / name).write_text(f"#!/bin/sh\n{script}\n")
        (programs / name).chmod(0o755)
    path = Path(folder) / "message.txt"
    path.write_text(message)
    standin_git(release.repository, "tag", "--force", "-a", "v" + STANDIN_VERSION, release.commit, "-F", str(path))
    checkout = Path(folder) / "checkout"
    shutil.rmtree(checkout, ignore_errors=True)
    standin_git(folder, "clone", "--quiet", str(release.repository), str(checkout))
    shutil.copytree(release.wheel.parent, checkout / "dist")
    return subprocess.run(["bash", str(ACCEPTANCE_REPOSITORY / ACCEPTANCE_GATE_SCRIPT)], cwd=checkout, capture_output=True, text=True,
                          env={**os.environ, "PATH": os.pathsep.join((str(programs), os.environ["PATH"])),
                               "PYTHONPATH": str(ACCEPTANCE_REPOSITORY / "src"),
                               "GITHUB_REF_NAME": "v" + STANDIN_VERSION, "GITHUB_SHA": release.commit})


def make_real_gate_wheel(release, *, judge_raises=False):
    """A valid wheel carrying the actual judge and an intentionally absent dependency."""
    source = ACCEPTANCE_REPOSITORY / "src" / "spendguard"
    information = f"llm_spendguard-{STANDIN_VERSION}.dist-info/"
    entries = {str(path.relative_to(source.parent)): path.read_bytes() for path in source.rglob("*") if path.is_file()
               and "__pycache__" not in path.parts and path.suffix not in (".pyc", ".pyo")}
    if judge_raises:
        name = "spendguard/analyze/assurance/capability_readiness.py"
        signature = b'def judge_release_acceptance(record, *, commit, wheel_content_sha256, phase, rows, as_of=None):\n'
        assert signature in entries[name]
        entries[name] = entries[name].replace(signature, signature + b'    raise RuntimeError("judge failed")\n', 1)
    entries[information + "METADATA"] = (f"Metadata-Version: 2.1\nName: llm-spendguard\nVersion: {STANDIN_VERSION}\n"
                                          "Requires-Python: >=3.11\nRequires-Dist: intentionally-absent-gate-dependency\n\n").encode()
    entries[information + "WHEEL"] = b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    records = []
    with zipfile.ZipFile(release.wheel, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in sorted(entries.items()):
            archive.writestr(name, content)
            encoded = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
            records.append(f"{name},sha256={encoded},{len(content)}")
        record_name = information + "RECORD"
        archive.writestr(record_name, "\n".join([*records, f"{record_name},,"]) + "\n")


def test_the_publish_workflow_refuses_a_tag_without_a_green_matching_record(folder):
    _, runner, _ = acceptance_modules()
    release = StandinRelease(folder)
    make_real_gate_wheel(release)
    green = green_record(release)
    message = f"v{STANDIN_VERSION}\n\n" + runner.render_acceptance_attestation(green)
    accepted = run_publish_gate(release, message, folder)
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    name = next(iter(green["results"]))
    red = {**green, "results": {**green["results"], name: {"state": "not_evaluated", "measured_at": green["results"][name]["measured_at"]}}}
    for refused, named in ((f"v{STANDIN_VERSION}", "no_result"), (runner.render_acceptance_attestation(red), name),
                           (runner.render_acceptance_attestation({**green, "commit": "0" * 40}), "commit"),
                           (message + "\n" + message, "commit")):
        outcome = run_publish_gate(release, refused, folder)
        assert outcome.returncode != 0 and named in outcome.stdout and "::error::" in outcome.stdout, outcome.stdout + outcome.stderr
    steps = yaml.safe_load((ACCEPTANCE_REPOSITORY / ".github/workflows/release.yml").read_text())["jobs"]["publish"]["steps"]
    commands = [str(step.get("run", step.get("uses", ""))) for step in steps]
    gate = commands.index(f"bash {ACCEPTANCE_GATE_SCRIPT}")
    build = next(index for index, command in enumerate(commands) if "python -m build" in command)
    publish = next(index for index, command in enumerate(commands) if "pypi-publish" in command)
    assert build < gate < publish and not {"if", "continue-on-error"} & set(steps[gate])


def test_attestation_digest_rejects_edits_and_public_fields_exclude_private_evidence(folder):
    from spendguard.platform import distribution
    _, runner, _ = acceptance_modules()
    release = StandinRelease(folder)
    record = green_record(release)
    name = next(iter(record["results"]))
    record["results"][name]["detail"] = "private-path-and-prompt"
    record["waivers"] = [{"name": name, "reason": STANDIN_WAIVER_REASON, "waived_by": "private-person",
                          "at": "private-time", "detail": "private-error"}]
    line = runner.render_acceptance_attestation(record)
    assert all(secret not in line for secret in ("private-path-and-prompt", "private-person", "private-time", "private-error"))
    assert distribution.read_acceptance_attestation(line)["results"][name]["state"] == "passed"
    assert distribution.read_acceptance_attestation(line.replace('"passed"', '"failed"', 1)) is None


def test_wheel_identity_includes_dependency_metadata(folder):
    _, runner, _ = acceptance_modules()
    release = StandinRelease(folder)
    before = runner.read_wheel_identity(release.wheel)["content_sha256"]
    with zipfile.ZipFile(release.wheel) as archive:
        entries = {item.filename: archive.read(item) for item in archive.infolist()}
    metadata = next(name for name in entries if name.endswith(".dist-info/METADATA"))
    entries[metadata] += b"Requires-Dist: a-new-dependency\n"
    with zipfile.ZipFile(release.wheel, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    assert runner.read_wheel_identity(release.wheel)["content_sha256"] != before


def test_row_age_uses_tag_creation_time_and_rows_can_be_selected_alone(folder):
    _, runner, _ = acceptance_modules()
    release = StandinRelease(folder)
    record = green_record(release)
    name = next(iter(record["results"]))
    from spendguard.store.configuration import declared_setting_entries, declared_setting_value
    declared_setting_entries()
    maximum_age = int(declared_setting_value("release_acceptance", "max_row_age_seconds"))
    measured = datetime.now(timezone.utc)
    for result in record["results"].values():
        result["measured_at"] = measured.isoformat()
    rows, _ = runner.select_acceptance_rows("before_publish", None, [name])
    assert [row["id"] for row in rows] == [name]
    old_tag = measured + timedelta(seconds=maximum_age + 1)
    readiness, _, _ = acceptance_modules()
    identity = runner.read_wheel_identity(release.wheel)["content_sha256"]
    def judged(at):
        return readiness.judge_release_acceptance(record, commit=release.commit, wheel_content_sha256=identity,
                                                   phase="before_publish", rows=runner.acceptance_rows("before_publish"), as_of=at)
    assert judged(measured + timedelta(seconds=maximum_age))["accepted"]
    assert any(gap["name"] == name and gap["state"] == "not_evaluated" for gap in judged(old_tag)["gaps"])
    setting = next(entry for entry in declared_setting_entries()
                   if (entry["section"], entry["key"]) == ("release_acceptance", "max_row_age_seconds"))
    with patch.dict(os.environ, {setting["env"]: "0"}):
        assert any(gap["name"] == name and gap["state"] == "not_evaluated"
                   for gap in judged(measured + timedelta(seconds=1))["gaps"])
    record["results"][name]["state"] = "failed"
    assert any(gap["name"] == name and gap["state"] == "not_evaluated" for gap in judged(old_tag)["gaps"])


def test_cut_off_requires_unfinished_first_call_and_answered_second(_folder):
    _, _, reliability = acceptance_modules()
    calls = []
    def second(_model, _prompt, **_options):
        calls.append("second")
        return {"text": "answer", "error": None}
    with patch.object(reliability, "acceptance_metered_target", lambda: ("p", "m")), \
            patch.object(reliability, "_cut_off_metered_reply", lambda *_arguments: None), \
            patch.object(reliability._execution_accessors, "resolve_call", second):
        result = reliability.check_cut_off_call_is_contained({"arguments": {"timeout_s": 5}, "uses": {
            "list_unfinished_calls": lambda: [], "settle_unfinished_call": lambda *_a, **_kw: None}})
    assert result["state"] == "not_evaluated" and calls == []
    assert measure_cut_off_call(refused_until_closed=True)[0] == "failed"


def test_metered_budget_is_required_before_any_row_starts(folder):
    from spendguard.platform import distribution
    _, runner, _ = acceptance_modules()
    release = StandinRelease(folder)
    row = next(item for item in runner.acceptance_rows("before_publish") if item["route_kind"] == "metered_provider")
    started = []
    with patch.object(distribution, "perform_acceptance_row", lambda *_a, **_kw: started.append(True)), \
            patch.object(distribution, "prepare_acceptance_environment", lambda *_a: "standin-program"), \
            patch.object(distribution, "retire_acceptance_environment", lambda *_a: None):
        try:
            run_standin_acceptance(release, confirm=True, row=[row["id"]], max_metered_usd=None)
        except ValueError as error:
            assert "--max-metered-usd" in str(error)
        else:
            raise AssertionError("metered row started without a budget")
        report = run_standin_acceptance(release, confirm=True, row=[row["id"]], max_metered_usd=0)
        assert report["results"][row["id"]]["state"] == "not_evaluated"
    assert not started


def test_acceptance_timeout_signals_through_process_group_boundary(folder):
    from spendguard.platform import distribution, distribution_user_site
    from spendguard.manage import token_operations

    class AcceptanceTimeoutProcess:
        pid = os.getpid()
        returncode = 0

        def __init__(self):
            self.communications = 0

        def communicate(self, _input=None, timeout=None):
            self.communications += 1
            if timeout is not None:
                raise subprocess.TimeoutExpired(sys.executable, timeout)
            return "", ""

    process = AcceptanceTimeoutProcess()
    signalled = []
    row_id = test_acceptance_timeout_signals_through_process_group_boundary.__name__
    promise = SimpleNamespace(performer=row_id, requires=None, uses={}, arguments={},
                              check_timeout_s=ACCEPTANCE_TIMEOUT_FIXTURE_SECONDS)
    with patch.object(distribution.subprocess, "Popen", return_value=process), \
            patch.object(distribution_user_site, "distribution_clean_environment", return_value={}), \
            patch.object(distribution.os, "killpg", side_effect=AssertionError("bypassed process-group boundary")), \
            patch.object(token_operations, "signal_owned_process_group",
                         side_effect=lambda group, sig: signalled.append((group, sig))):
        result = distribution.run_acceptance_check({"id": row_id}, promise, sys.executable, Path(folder) / "worker")
    assert result["state"] == distribution.ACCEPTANCE_FAILED
    assert signalled == [(process.pid, distribution.signal.SIGKILL)]
    assert process.communications == ACCEPTANCE_TIMEOUT_COMMUNICATE_CALLS


def test_repeating_one_row_preserves_other_vendor_measurements(folder):
    from spendguard.platform import distribution
    _, runner, _ = acceptance_modules()
    release = StandinRelease(folder)
    candidates = [item for item in runner.acceptance_rows("before_publish") if item["promise"] == "route-answers"]
    first = candidates[0]
    second = next(item for item in candidates if item["route"] != first["route"])
    measured = datetime.now(timezone.utc).isoformat()
    selections = []
    def perform(rows, _promises, **_options):
        selections.append([item["id"] for item in rows])
        return {item["id"]: {**item, "state": "failed" if item["id"] == second["id"] and len(selections) == 1 else "passed",
                             "measured_at": measured} for item in rows}
    with patch.object(distribution, "perform_acceptance_rows", perform):
        run_standin_acceptance(release, confirm=True, row=[first["id"], second["id"]])
        run_standin_acceptance(release, confirm=True, row=[second["id"]])
    assert selections == [[first["id"], second["id"]], [second["id"]]], selections
    record = json.loads(distribution.acceptance_record_path(release.commit, runner.read_wheel_identity(release.wheel)["content_sha256"]).read_text())
    assert all(record["results"][item["id"]]["state"] == "passed" for item in (first, second))


def test_measured_metered_spend_stops_the_next_row(_folder):
    from spendguard.platform import distribution
    from spendguard.store import reference_data
    _, runner, _ = acceptance_modules()
    candidates = [item for item in runner.acceptance_rows("before_publish") if item["route_kind"] == "metered_provider"]
    first, second = candidates[:2]
    calls = []
    def measured(row, _promise, _programs, _root, _version):
        calls.append(row["id"])
        return {**row, "state": "passed", "evidence": {"in_tok": 1, "out_tok": 1},
                "measured_at": datetime.now(timezone.utc).isoformat()}
    estimates = {"rows": [{"id": item["id"], "metered_usd": 1, "max_metered_usd": 1,
                           "model": "standin", "paid_call_bounds": [1], "output_tokens": 1}
                          for item in (first, second)]}
    with patch.object(distribution, "prepare_acceptance_environment", lambda *_a: "standin-program"), \
            patch.object(distribution, "perform_acceptance_row", measured), \
            patch.object(distribution, "retire_acceptance_environment", lambda *_a: None), \
            patch.object(reference_data, "realtime_cost", lambda *_a: 2):
        results = runner.perform_acceptance_rows((first, second), {item.id: item for item in runner.load_acceptance_promises()},
                                                 wheel="standin-wheel", pythons={first["python_edge"]: {"version": "standin"}},
                                                 version=STANDIN_VERSION, max_metered_usd=2, estimates=estimates)
    assert calls == [first["id"]]
    assert results[first["id"]]["metered_usd"] == 2
    assert results[second["id"]]["state"] == "not_evaluated"


def test_acceptance_metered_send_uses_catalog_output_and_single_transport_attempt(_folder):
    _, _, reliability = acceptance_modules()
    from spendguard.generate.execution import providers
    sent = []

    def failing_send(_model, _prompt, **options):
        sent.append((options, providers._sdk_client_max_retries(options["timeout_s"])))
        raise RuntimeError("stand-in first send failed")

    provider = next(iter(reliability._execution_accessors.PROVIDERS))
    request = {"route_kind": "metered_provider", "route": provider, "arguments": {"timeout_s": 5}}
    with patch.object(reliability.config, "api_key", return_value=uuid.uuid4().hex), \
            patch.object(reliability, "_metered_target", return_value="standin-model"), \
            patch.object(reliability._execution_accessors, "resolve_call", failing_send), \
            patch.dict(os.environ, {"SPENDGUARD_SDK_MAX_RETRIES": "3"}):
        try:
            reliability._call_acceptance_route(request, "stand-in prompt")
        except RuntimeError:
            pass
        else:
            raise AssertionError("stand-in failure was hidden")
    assert len(sent) == 1
    options, sdk_retries = sent[0]
    assert "max_tokens" not in options and "max_output_tokens" not in options
    assert sdk_retries == 0
    assert options["retries"] == options["_conn_tries"] == 0
    assert options["no_substitution"] is True and options["base_fallback"] is False
    assert options["_coalesce_eligible"] is False


def test_acceptance_wire_uses_only_vendor_required_catalog_output_and_single_send(_folder):
    import anthropic
    import openai
    from spendguard.generate.execution import adapters, vendor_call
    from spendguard.analyze.measurement import reliability
    from spendguard.manage.admission.billed_ceiling_scope import acceptance_single_send_scope
    from spendguard.store.reference_data.model_catalog import published_ceiling
    checked = []
    for provider, specification in reliability._execution_accessors.PROVIDERS.items():
        if specification["kind"] != "openai":
            continue
        model = reliability.acceptance_provider_model(provider)
        maximum = published_ceiling(model) if model else None
        if maximum is None:
            continue
        sent = []

        def acceptance_capture_wire(*, _sent=sent, **kwargs):
            _sent.append(kwargs)
            raise RuntimeError("stand-in provider rejection")

        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=acceptance_capture_wire)),
                                 close=lambda: None)
        with patch.object(openai, "OpenAI", return_value=client), \
                patch.object(adapters.config, "api_key", return_value=uuid.uuid4().hex), \
                patch.object(vendor_call, "served_check", return_value="unchecked"), \
                acceptance_single_send_scope():
            assert adapters._adapter_healing_refused_after_admission(
                SimpleNamespace(status_code=HTTPStatus.TOO_MANY_REQUESTS))
            result = adapters._call_once(f"{provider}:{model}", "stand-in prompt", max_tokens=maximum, _skip_lane=True)
        assert result.get("error") and len(sent) == 1, provider
        assert not any(key in sent[0] for key in ("max_tokens", "max_completion_tokens", "max_output_tokens")), provider
        checked.append(provider)
    assert checked

    anthropic_sent = []
    anthropic_model = reliability.acceptance_provider_model("anthropic")

    class AcceptanceAnthropicStream:
        def __init__(self, request_options):
            anthropic_sent.append(request_options)

        def __enter__(self):
            return self

        def __exit__(self, *_arguments):
            return False

        def get_final_message(self):
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="ok")], stop_reason="end_turn",
                                   usage=SimpleNamespace(input_tokens=5, output_tokens=3,
                                                         cache_read_input_tokens=0, cache_creation_input_tokens=0))

    anthropic_client = SimpleNamespace(messages=SimpleNamespace(stream=lambda **kwargs: AcceptanceAnthropicStream(kwargs)),
                                       close=lambda: None)
    with patch.object(anthropic, "Anthropic", return_value=anthropic_client), \
            patch.object(adapters.config, "api_key", return_value=uuid.uuid4().hex), \
            patch.object(vendor_call, "served_check", return_value="unchecked"), \
            acceptance_single_send_scope():
        result = adapters._call_once(f"anthropic:{anthropic_model}", "stand-in prompt",
                                     max_tokens=published_ceiling(anthropic_model), _skip_lane=True)
    assert result.get("text") == "ok" and len(anthropic_sent) == 1
    assert anthropic_sent[0]["max_tokens"] == published_ceiling(anthropic_model)


def standin_metered_acceptance_results(rows, estimates, measured, *, cap):
    from spendguard.platform import distribution
    _, runner, _ = acceptance_modules()
    with patch.object(distribution, "prepare_acceptance_environment", lambda *_a: "standin-program"), \
            patch.object(distribution, "perform_acceptance_row", measured), \
            patch.object(distribution, "retire_acceptance_environment", lambda *_a: None):
        return runner.perform_acceptance_rows(rows, {item.id: item for item in runner.load_acceptance_promises()},
                                              wheel="standin-wheel", pythons={rows[0]["python_edge"]: {"version": "standin"}},
                                              version=STANDIN_VERSION, max_metered_usd=cap, estimates={"rows": estimates})


def test_acceptance_maximum_refuses_row_before_start(_folder):
    _, runner, _ = acceptance_modules()
    row = next(item for item in runner.acceptance_rows("before_publish") if item["route_kind"] == "metered_provider")
    started = []
    estimate = {"id": row["id"], "metered_usd": ACCEPTANCE_STANDIN_EXPECTED_USD,
                "max_metered_usd": ACCEPTANCE_STANDIN_REFUSED_MAX_USD,
                "model": "standin", "paid_call_bounds": [ACCEPTANCE_STANDIN_REFUSED_MAX_USD],
                "output_tokens": ACCEPTANCE_STANDIN_DECLARED_OUTPUT_TOKENS}
    results = standin_metered_acceptance_results([row], [estimate],
               lambda *_a: started.append(True), cap=ACCEPTANCE_STANDIN_CAP_USD)
    assert not started and results[row["id"]]["state"] == "not_evaluated"
    assert "maximum" in results[row["id"]]["detail"]


def test_metered_acceptance_bounds_actual_prompts_and_prefers_vendor_default(_folder):
    import tiktoken
    from spendguard.store.reference_data import model_catalog
    _, runner, reliability = acceptance_modules()
    tokenizer = tiktoken.get_encoding(ACCEPTANCE_STANDIN_TOKENIZER)
    promises = {promise.id: promise for promise in runner.load_acceptance_promises()}
    rows = [row for row in runner.acceptance_rows("before_publish")
            if row["route_kind"] == "metered_provider"]
    for row in rows:
        estimate = runner.estimate_acceptance_row(row, promises[row["promise"]])
        if estimate["model"] is None:
            assert estimate["max_metered_usd"] is None
            assert estimate["max_input_tokens"] is None
            assert "no keyed metered target" in estimate["note"]
            continue
        model = estimate["model"].split(":", 1)[1]
        def standin_call(_request, prompt):
            return {"text": str(ACCEPTANCE_SUM_FIRST_OPERAND + ACCEPTANCE_SUM_SECOND_OPERAND),
                    "error": None, "served_by_metered_api": True,
                    "in_tok": len(tokenizer.encode(prompt)), "out_tok": 1}, None
        with patch("random.SystemRandom") as random_source, patch.object(reliability, "_call_acceptance_route", standin_call):
            random_source.return_value.randint.side_effect = (ACCEPTANCE_SUM_FIRST_OPERAND, ACCEPTANCE_SUM_SECOND_OPERAND)
            measured = reliability.check_route_answers({"route_kind": row["route_kind"], "route": row["route"]})
        assert measured["state"] == "passed" and measured["evidence"]["in_tok"] > 0
        assert estimate["max_input_tokens"] >= measured["evidence"]["in_tok"], row
        assert estimate["max_input_tokens"] >= len(reliability.acceptance_answer_prompt_maximum().encode("utf-8")), row
        assert estimate["max_input_tokens"] * ACCEPTANCE_STANDIN_INPUT_WINDOW_FRACTION < model_catalog.context_window(model), row
        default = model_catalog.default_output_tokens(model)
        ceiling = model_catalog.published_ceiling(model)
        window = model_catalog.context_window(model)
        expected_kind = ("vendor_default" if default else "published_ceiling" if ceiling else "context_window")
        assert estimate["output_bound_kind"] == expected_kind, row
        assert estimate["max_output_tokens"] == (default or ceiling or window), row
    with patch.object(model_catalog, "default_output_tokens", return_value=None), \
            patch.object(model_catalog, "published_ceiling", return_value=None), \
            patch.object(model_catalog, "context_window", return_value=None):
        missing = runner.estimate_acceptance_row(rows[0], promises[rows[0]["promise"]])
    assert missing["max_metered_usd"] is None and "cannot start" in missing["note"]

    cutoff = next(row for row in runner.acceptance_rows("before_publish") if row["route_kind"] == "metered_api")
    cutoff_promise = promises[cutoff["promise"]]
    ceiling_row = next(row for row in rows if model_catalog.default_output_tokens(
        runner.estimate_acceptance_row(row, promises[row["promise"]])["model"].split(":", 1)[1]) is None)
    ceiling_model = runner.estimate_acceptance_row(ceiling_row, promises[ceiling_row["promise"]])["model"].split(":", 1)[1]
    with patch.object(reliability, "acceptance_metered_target", return_value=(ceiling_row["route"], ceiling_model)):
        cutoff_estimate = runner.estimate_acceptance_row(cutoff, cutoff_promise)
    prompts = reliability.acceptance_cutoff_prompts(cutoff_promise.arguments["paragraphs"])
    assert len(cutoff_estimate["paid_call_bounds"]) == len(prompts)
    assert cutoff_estimate["max_input_tokens"] >= max(len(prompt.encode("utf-8")) for prompt in prompts)
    assert cutoff_estimate["max_output_tokens"] == model_catalog.published_ceiling(ceiling_model)


def test_metered_acceptance_reasoning_declaration_covers_recorded_normal_reply(_folder):
    _, runner, _ = acceptance_modules()
    from spendguard.store.reference_data import model_catalog
    promises = {promise.id: promise for promise in runner.load_acceptance_promises()}
    for row in runner.acceptance_rows("before_publish"):
        if row["route_kind"] != "metered_provider":
            continue
        estimate = runner.estimate_acceptance_row(row, promises[row["promise"]])
        if estimate["model"] is None:
            assert "no keyed metered target" in estimate["note"]
            continue
        model = estimate["model"].split(":", 1)[1]
        reasoning = (model_catalog.model_record(model) or {}).get("reasoning") or {}
        if reasoning.get("reasons_by_default"):
            assert estimate["output_tokens"] * 3 >= ACCEPTANCE_RECORDED_REASONING_OUTPUT_TOKENS, row
            assert estimate["output_declaration_reason"], row


def test_local_reasoning_model_without_declaration_is_startable(_folder):
    from spendguard.store.reference_data import model_catalog
    from spendguard.store.configuration.config_schema import RELEASE_ACCEPTANCE_EXPECTED_OUTPUT_BASIS
    from spendguard.platform import distribution
    _, runner, reliability = acceptance_modules()
    row = next(item for item in runner.acceptance_rows("before_publish") if item["route_kind"] == "metered_provider")
    promise = next(item for item in runner.load_acceptance_promises() if item.id == row["promise"])
    source = next(record for record in model_catalog.all_records().values()
                  if record["provider"] == row["route"] and record.get("price")
                  and model_catalog.context_window(record["id"]))
    local_id = f"acceptance-local-{uuid.uuid4().hex}"
    local_record = {**source, "id": local_id, "metered_id": local_id, "aliases": [],
                    "provider_base": False, "retired_alias_of": None,
                    "reasoning": {**source["reasoning"], "reasons_by_default": True}}
    local_record["reasoning"].pop("acceptance_output_tokens", None)
    local_record["reasoning"].pop("acceptance_output_basis", None)
    model_catalog.author_catalog_records(
        lambda document, _snapshot: document["models"].update({local_id: local_record}),
        reason="release acceptance local model proof")
    assert model_catalog.model_record(local_id)
    with patch.object(reliability, "_metered_target", return_value=local_id), \
            patch.object(distribution, "_conservative_acceptance_catalog_value", return_value=ACCEPTANCE_STANDIN_EXPECTED_USD):
        estimate = runner.estimate_acceptance_row(row, promise)
    assert estimate["model"] == f"{row['route']}:{local_id}"
    assert estimate["output_tokens"] == promise.estimate["calls"] * ACCEPTANCE_RECORDED_REASONING_OUTPUT_TOKENS
    assert estimate["max_metered_usd"] is not None and estimate["output_declaration_reason"]
    assert estimate["output_declaration_reason"] == RELEASE_ACCEPTANCE_EXPECTED_OUTPUT_BASIS
    measured = lambda item, *_args: {**item, "state": "passed", "evidence": {"in_tok": 1, "out_tok": 1}}
    result = standin_metered_acceptance_results([row], [estimate], measured,
                                                 cap=estimate["max_metered_usd"])[row["id"]]
    assert result["state"] == "passed"


def test_unknown_reasoning_default_uses_conservative_runaway_basis(_folder):
    from spendguard.platform import distribution
    from spendguard.store.reference_data import model_catalog
    from spendguard.store.configuration.config_schema import RELEASE_ACCEPTANCE_EXPECTED_OUTPUT_BASIS
    from spendguard.store.configuration import declared_setting_value
    _, runner, reliability = acceptance_modules()
    row = next(item for item in runner.acceptance_rows("before_publish") if item["route_kind"] == "metered_provider")
    promise = next(item for item in runner.load_acceptance_promises() if item.id == row["promise"])
    configured = reliability.acceptance_provider_model(row["route"])
    record = model_catalog.model_record(configured)
    unknown = {**record, "reasoning": {**record["reasoning"], "reasons_by_default": None}}
    unknown["reasoning"].pop("acceptance_output_tokens", None)
    unknown["reasoning"].pop("acceptance_output_basis", None)
    with patch.object(model_catalog, "model_record", return_value=unknown):
        estimate = runner.estimate_acceptance_row(row, promise)
    assert estimate["output_tokens"] == promise.estimate["calls"] * ACCEPTANCE_RECORDED_REASONING_OUTPUT_TOKENS
    assert estimate["output_declaration_reason"] == RELEASE_ACCEPTANCE_EXPECTED_OUTPUT_BASIS
    multiple = float(declared_setting_value("release_acceptance", "output_runaway_multiple"))
    outputs = (ACCEPTANCE_ORDINARY_REASONING_OUTPUT_TOKENS,
               int(multiple * ACCEPTANCE_RECORDED_REASONING_OUTPUT_TOKENS) + 1)
    for output in outputs:
        def measured(item, *_args, output_tokens=output):
            return {**item, "state": "passed", "evidence": {"in_tok": 1, "out_tok": output_tokens}}
        with patch.object(distribution, "_conservative_acceptance_catalog_value", return_value=ACCEPTANCE_STANDIN_EXPECTED_USD):
            result = standin_metered_acceptance_results([row], [estimate], measured, cap=estimate["max_metered_usd"])
        assert result[row["id"]]["state"] == ("passed" if output == outputs[0] else "failed")


def test_unbounded_configured_model_uses_same_vendor_for_estimate_send_and_record(_folder):
    from spendguard.store.reference_data import model_catalog
    _, runner, reliability = acceptance_modules()
    row = next(item for item in runner.acceptance_rows("before_publish") if item["route_kind"] == "metered_provider")
    promise = next(item for item in runner.load_acceptance_promises() if item.id == row["promise"])
    configured = f"unbounded-{uuid.uuid4().hex}"
    document = model_catalog.catalog_seed_document()
    source = next(record for record in document["models"].values()
                  if record["provider"] == row["route"] and record.get("price"))
    document["models"][configured] = {**source, "id": configured, "metered_id": configured,
                                       "aliases": [], "default_output_tokens": None,
                                       "output_ceiling": {"value": None},
                                       "retired_alias_of": None, "provider_base": False}
    cheaper_id, dearer_id = f"priced-{uuid.uuid4().hex}", f"priced-{uuid.uuid4().hex}"
    for identifier, factor in ((cheaper_id, 1 / ACCEPTANCE_PRICE_TEST_SPREAD_FACTOR),
                               (dearer_id, ACCEPTANCE_PRICE_TEST_SPREAD_FACTOR)):
        document["models"][identifier] = {
            **source, "id": identifier, "metered_id": identifier, "aliases": [],
            "retired_alias_of": None, "price_intervals": None,
            "price": {**source["price"], "in_": source["price"]["in_"] * factor,
                      "out": source["price"]["out"] * factor},
        }
    sent = []
    with model_catalog.catalog_source_override(document), \
            patch.object(reliability, "_metered_target", return_value=configured), \
            patch.object(reliability.config, "api_key", return_value=uuid.uuid4().hex), \
            patch.object(reliability._execution_accessors, "resolve_call",
                         lambda target, *_a, **_kw: sent.append(target) or {"text": "ok"}):
        estimate = runner.estimate_acceptance_row(row, promise)
        assert estimate["model"] == f"{row['route']}:{configured}"
        assert estimate["note"] == "", estimate
        assert estimate["output_bound_kind"] == "context_window"
        reliability._call_acceptance_route({"route_kind": "metered_provider", "route": row["route"],
                                            "arguments": {"timeout_s": ACCEPTANCE_TIMEOUT_FIXTURE_SECONDS}}, "stand-in prompt")
        assert sent == [estimate["model"]]
        measured = lambda item, *_args: {**item, "state": "passed", "evidence": {"in_tok": 1, "out_tok": 1}}
        record = standin_metered_acceptance_results([row], [estimate], measured,
                                                     cap=estimate["max_metered_usd"])[row["id"]]
        assert record["model"] == estimate["model"]
        assert not record["model_replacement_reason"]
        with patch.object(model_catalog, "all_records", return_value={
            configured: document["models"][configured],
            cheaper_id: document["models"][cheaper_id],
            dearer_id: document["models"][dearer_id],
        }):
            assert reliability.acceptance_metered_model_choice(row["route"], configured)[0] == configured
        other_vendor = next(record for record in document["models"].values()
                            if record["provider"] != row["route"] and record.get("price")
                            and model_catalog.context_window(record["id"]))
        with patch.object(model_catalog, "all_records", return_value={configured: document["models"][configured],
                                                                       other_vendor["id"]: other_vendor}):
            gap = runner.estimate_acceptance_row(row, promise)
        assert gap["max_metered_usd"] is not None and gap["note"] == ""
        assert gap["output_bound_kind"] == "context_window"
        gap_record = standin_metered_acceptance_results([row], [gap], measured,
                                                        cap=gap["max_metered_usd"])[row["id"]]
        assert gap_record["state"] == "passed" and gap_record["model"] == gap["model"]


def test_acceptance_metered_rows_run_smallest_maximum_first(_folder):
    _, runner, _ = acceptance_modules()
    rows = [item for item in runner.acceptance_rows("before_publish") if item["route_kind"] == "metered_provider"][:2]
    bounds = (ACCEPTANCE_STANDIN_LARGE_MAX_USD, ACCEPTANCE_STANDIN_SMALL_MAX_USD)
    estimates = [{"id": row["id"], "metered_usd": ACCEPTANCE_STANDIN_EXPECTED_USD, "max_metered_usd": bound,
                  "model": "standin", "paid_call_bounds": [bound],
                  "output_tokens": ACCEPTANCE_STANDIN_DECLARED_OUTPUT_TOKENS}
                 for row, bound in zip(rows, bounds, strict=True)]
    started = []
    def measured(row, *_arguments):
        started.append(row["id"])
        return {**row, "state": "passed", "evidence": {"in_tok": 1, "out_tok": 1}}
    standin_metered_acceptance_results(rows, estimates, measured, cap=ACCEPTANCE_STANDIN_CAP_USD)
    assert started == [rows[1]["id"], rows[0]["id"]]


def test_acceptance_runaway_output_stops_later_metered_rows_by_name(_folder):
    _, runner, _ = acceptance_modules()
    rows = [item for item in runner.acceptance_rows("before_publish") if item["route_kind"] == "metered_provider"][:2]
    started = []
    estimates = [{"id": row["id"], "metered_usd": ACCEPTANCE_STANDIN_EXPECTED_USD,
                  "max_metered_usd": ACCEPTANCE_STANDIN_HALF_MAX_USD,
                  "model": "standin", "paid_call_bounds": [ACCEPTANCE_STANDIN_HALF_MAX_USD],
                  "output_tokens": ACCEPTANCE_STANDIN_DECLARED_OUTPUT_TOKENS} for row in rows]
    def measured(row, *_args):
        started.append(row["id"])
        return {**row, "state": "passed", "evidence": {"in_tok": 1,
                "out_tok": ACCEPTANCE_STANDIN_RUNAWAY_OUTPUT_TOKENS}}
    results = standin_metered_acceptance_results(rows, estimates, measured, cap=ACCEPTANCE_STANDIN_CAP_USD)
    assert started == [rows[0]["id"]]
    assert "metered_output_runaway" in results[rows[0]["id"]]["detail"]
    assert rows[0]["id"] in results[rows[1]["id"]]["detail"]


def test_acceptance_two_paid_calls_and_unknown_cost_keep_both_reserves(_folder):
    _, runner, _ = acceptance_modules()
    row = next(item for item in runner.acceptance_rows("before_publish") if item["route_kind"] == "metered_api")
    estimate = {"id": row["id"], "metered_usd": ACCEPTANCE_STANDIN_EXPECTED_USD,
                "max_metered_usd": ACCEPTANCE_STANDIN_LARGE_MAX_USD,
                "model": "standin", "paid_call_bounds": [ACCEPTANCE_STANDIN_SMALL_MAX_USD,
                ACCEPTANCE_STANDIN_HALF_MAX_USD],
                "output_tokens": ACCEPTANCE_STANDIN_CUTOFF_DECLARED_OUTPUT_TOKENS}
    def measured(item, *_args):
        return {**item, "state": "passed", "evidence": {"paid_calls": [None, {"in_tok": 1, "out_tok": 1}]}}
    from spendguard.store import reference_data
    with patch.object(reference_data, "realtime_cost", return_value=ACCEPTANCE_STANDIN_MEASURED_CALL_USD):
        results = standin_metered_acceptance_results([row], [estimate], measured, cap=ACCEPTANCE_STANDIN_CAP_USD)
    assert results[row["id"]]["reserved_metered_usd"] == ACCEPTANCE_STANDIN_SMALL_MAX_USD
    assert results[row["id"]]["measured_metered_usd"] == ACCEPTANCE_STANDIN_MEASURED_CALL_USD
    assert results[row["id"]]["metered_usd"] is None
    unknown = standin_metered_acceptance_results([row], [estimate],
              lambda item, *_args: {**item, "state": "failed", "evidence": {}}, cap=ACCEPTANCE_STANDIN_CAP_USD)
    assert unknown[row["id"]]["reserved_metered_usd"] == sum(estimate["paid_call_bounds"])
    assert unknown[row["id"]]["measured_metered_usd"] is None


def test_waiver_requires_declared_reason_and_tag_excludes_person(folder):
    _, runner, _ = acceptance_modules()
    release = StandinRelease(folder)
    name = runner.acceptance_rows("before_publish")[0]["id"]
    try:
        run_standin_acceptance(release, waive=[name], waiver_reason="free text", waived_by="private-person")
    except ValueError as error:
        assert "reason" in str(error)
    else:
        raise AssertionError("free-text waiver reason accepted")
    report = run_standin_acceptance(release, waive=[name], waiver_reason=STANDIN_WAIVER_REASON, waived_by="private-person")
    line = Path(report["tag_message"]).read_text()
    assert "private-person" not in line and STANDIN_WAIVER_REASON in line and name in line
    assert "private-person" in Path(report["record"]).read_text()


def test_publish_gate_refuses_each_bad_tag_and_judge_exception(folder):
    _, runner, _ = acceptance_modules()
    release = StandinRelease(folder)
    make_real_gate_wheel(release)
    green = green_record(release)
    good = runner.render_acceptance_attestation(green)
    assert run_publish_gate(release, good, folder).returncode == 0
    name = next(iter(green["results"]))
    from spendguard.store.configuration import declared_setting_entries, declared_setting_value
    declared_setting_entries()
    maximum_age = int(declared_setting_value("release_acceptance", "max_row_age_seconds"))
    waived = {**green, "results": {**green["results"], name: {**green["results"][name], "state": "failed"}},
              "waivers": [{"name": name, "reason": STANDIN_WAIVER_REASON, "waived_by": "private-person"}]}
    message = runner.render_acceptance_attestation(waived)
    accepted = run_publish_gate(release, message, folder)
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert f"waived {name}: {STANDIN_WAIVER_REASON}" in accepted.stdout and "private-person" not in message + accepted.stdout
    expired = {**green, "results": {**green["results"], name: {"state": "passed", "measured_at": (
        datetime.now(timezone.utc) - timedelta(seconds=maximum_age + 1)).isoformat()}}}
    missing = {**green, "results": {key: value for key, value in green["results"].items() if key != name}}
    undeclared = {**green, "waivers": [{"name": name, "reason": "free text"}]}
    extra = {**green, "results": {**green["results"], "extra-row": {
        "state": "passed", "measured_at": datetime.now(timezone.utc).isoformat()}}}
    bad_messages = (runner.render_acceptance_attestation({**green, "commit": "0" * len(release.commit)}),
                    runner.render_acceptance_attestation(missing), runner.render_acceptance_attestation(expired),
                    good.replace('"passed"', '"failed"', 1), runner.render_acceptance_attestation(undeclared),
                    runner.render_acceptance_attestation(extra))
    for message in bad_messages:
        result = run_publish_gate(release, message, folder)
        assert result.returncode != 0, result.stdout + result.stderr
    with zipfile.ZipFile(release.wheel) as archive:
        entries = {item.filename: archive.read(item) for item in archive.infolist()}
    metadata = next(key for key in entries if key.endswith(".dist-info/METADATA"))
    entries[metadata] += b"Requires-Dist: changed-dependency\n"
    with zipfile.ZipFile(release.wheel, "w") as archive:
        for key, content in entries.items():
            archive.writestr(key, content)
    changed = run_publish_gate(release, good, folder)
    assert changed.returncode != 0, changed.stdout + changed.stderr
    make_real_gate_wheel(release, judge_raises=True)
    record = green_record(release)
    raised = run_publish_gate(release, runner.render_acceptance_attestation(record), folder)
    assert raised.returncode != 0 and "judge failed" in raised.stderr, raised.stdout + raised.stderr


def test_release_run_and_tag_verifier_are_callable(folder):
    _, runner, _ = acceptance_modules()
    assert callable(runner.run_release_acceptance)
    assert callable(runner.verify_acceptance_attestation)
    release = StandinRelease(folder)
    message = Path(folder) / "tag-message"
    message.write_text(runner.render_acceptance_attestation(green_record(release)))
    verified = runner.run_release_acceptance(commit=release.commit, wheel=str(release.wheel),
                                             tag_message=str(message), tag_created_at=datetime.now(timezone.utc).isoformat(),
                                             repo_root=str(release.repository))
    assert verified["state"] == "accepted"
    shown = subprocess.run([sys.executable, str(ACCEPTANCE_REPOSITORY / "scripts/ci/run_release_acceptance.py"), "--help"],
                           capture_output=True, text=True, check=True).stdout
    assert all(flag in shown for flag in ("--confirm", "--wheel", "--waive", "--waiver-reason", "--copy-to",
                                          "--tag-message", "--tag-created-at"))


ACCEPTANCE_CASES = (
    test_runner_measures_the_installed_wheel_and_never_the_source_tree,
    test_a_route_that_raises_on_the_newest_python_fails_there_only,
    test_a_wheel_that_does_not_install_fails_every_row_and_one_python_is_not_two,
    test_a_wheel_that_is_not_the_commits_source_is_refused,
    test_wheel_identity_follows_content_and_not_build_metadata,
    test_sqlite_wheel_identity_ignores_layout_and_compiler_cache_key,
    test_sqlite_wheel_identity_tracks_schema_rows_types_and_other_metadata,
    test_attestation_accepts_rebuilt_sqlite_wheel_and_refuses_changed_row,
    test_verdict_refuses_another_commit_another_wheel_and_every_unmeasured_row,
    test_a_written_waiver_for_a_named_promise_is_accepted_and_kept,
    test_estimate_makes_no_call_and_never_reads_an_unknown_price_as_zero,
    test_unknown_prices_are_conservative_and_a_broken_row_stays_local,
    test_rows_come_from_the_registries,
    test_python_edges_come_from_the_declared_range,
    test_one_line_answers_are_judged_by_route_and_sum,
    test_a_long_prompt_answered_without_its_end_fails,
    test_a_long_call_records_the_deadline_estimate_and_complete_reply,
    test_an_agent_that_exits_cleanly_without_a_change_fails,
    test_a_cut_off_call_must_not_stop_other_paid_calls,
    test_the_rollout_needs_both_exits_and_every_consumer_on_the_version,
    test_a_failed_rollout_still_runs_its_check,
    test_release_status_reports_a_red_after_deploy_phase_as_not_accepted,
    test_the_publish_workflow_refuses_a_tag_without_a_green_matching_record,
    test_attestation_digest_rejects_edits_and_public_fields_exclude_private_evidence,
    test_wheel_identity_includes_dependency_metadata,
    test_row_age_uses_tag_creation_time_and_rows_can_be_selected_alone,
    test_cut_off_requires_unfinished_first_call_and_answered_second,
    test_metered_budget_is_required_before_any_row_starts,
    test_acceptance_timeout_signals_through_process_group_boundary,
    test_repeating_one_row_preserves_other_vendor_measurements,
    test_measured_metered_spend_stops_the_next_row,
    test_acceptance_metered_send_uses_catalog_output_and_single_transport_attempt,
    test_acceptance_wire_uses_only_vendor_required_catalog_output_and_single_send,
    test_acceptance_maximum_refuses_row_before_start,
    test_metered_acceptance_bounds_actual_prompts_and_prefers_vendor_default,
    test_metered_acceptance_reasoning_declaration_covers_recorded_normal_reply,
    test_local_reasoning_model_without_declaration_is_startable,
    test_unknown_reasoning_default_uses_conservative_runaway_basis,
    test_unbounded_configured_model_uses_same_vendor_for_estimate_send_and_record,
    test_acceptance_metered_rows_run_smallest_maximum_first,
    test_acceptance_runaway_output_stops_later_metered_rows_by_name,
    test_acceptance_two_paid_calls_and_unknown_cost_keep_both_reserves,
    test_waiver_requires_declared_reason_and_tag_excludes_person,
    test_publish_gate_refuses_each_bad_tag_and_judge_exception,
    test_release_run_and_tag_verifier_are_callable,
)


def run_acceptance_cases():
    failed = []
    for case in ACCEPTANCE_CASES:
        with tempfile.TemporaryDirectory(prefix="release-acceptance-case-") as folder:
            try:
                case(folder)
            except Exception:
                traceback.print_exc()
                failed.append(case.__name__)
        print(f"[{'FAIL' if case.__name__ in failed else 'PASS'}] {case.__name__}")
    return failed


if __name__ == "__main__":
    failures = run_acceptance_cases()
    print(f"{len(ACCEPTANCE_CASES) - len(failures)} of {len(ACCEPTANCE_CASES)} cases passed")
    sys.exit(bool(failures))
