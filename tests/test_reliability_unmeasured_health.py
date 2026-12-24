"""Offline regressions for incomplete reliability measurements."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-unmeasured-health-")

import contextlib
import io
from unittest.mock import patch

from spendguard import reliability, lanes


def test_reliability_empty_sweep_is_unreviewed():
    empty = {"lanes": {}, "metered": {}, "partial": False}
    with patch.object(reliability, "sweep_estimate", return_value={"n_lanes": 0, "n_metered": 0, "metered_cost": 0, "rows": []}), \
         patch.object(reliability, "sweep", return_value=empty), \
         patch.object(reliability, "remediate", return_value=[]), \
         patch.object(reliability, "_persist_health"), \
         patch("spendguard.analyze.measurement.measurement_accessors.resolve_refresh_lane_servability"), \
         contextlib.redirect_stdout(io.StringIO()) as output:
        result = reliability.main(["--run", "--remediate"])
    assert result != 0
    assert "UNREVIEWED" in output.getvalue()
    assert "ALL HEALTHY" not in output.getvalue()


def test_reliability_requests_disabled_lanes():
    recorded = []
    def fake_probe(**kwargs):
        recorded.append(kwargs)
        return [{"lane": "fixture-lane", "ok": True}]
    with patch.object(reliability, "plan", return_value={"lanes": [("fixture-lane", None)], "metered": []}), \
         patch("spendguard.platform.platform_accessors.resolve_probe", side_effect=fake_probe):
        result = reliability.sweep(run=True)
    assert recorded and recorded[0]["include_disabled"] is True
    assert result["lanes"]["fixture-lane"]["reachable"]


def test_reliability_probes_disabled_registered_lane():
    lane = "fixture-lane"
    with patch.object(lanes, "_lane_mods", return_value={lane: object()}), \
         patch.object(lanes, "lanes_status", return_value={"lanes": [{"lane": lane, "enabled": False}]}), \
         patch.object(lanes, "_lane_probe_scheduling_facts", return_value={"workers": 1}), \
         patch.object(lanes, "_scheduled_lane_probe", return_value={"lane": lane, "ok": True}), \
         patch.object(lanes, "_record_probe"):
        result = lanes.probe(include_disabled=True)
    assert result == [{"lane": lane, "ok": True}]


def test_reliability_deadline_only_is_unreviewed():
    deadline = {"lanes": {"fixture-lane": {"reachable": False, "reason": "overall deadline exceeded", "causes": [{"kind": "unreviewed", "source": "fixture", "reason": "overall deadline exceeded"}]}}, "metered": {}, "partial": True}
    with patch.object(reliability, "sweep_estimate", return_value={"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}), \
         patch.object(reliability, "sweep", return_value=deadline), \
         patch.object(reliability, "remediate", return_value=[]), \
         patch.object(reliability, "_persist_health"), \
         patch("spendguard.analyze.measurement.measurement_accessors.resolve_refresh_lane_servability"), \
         contextlib.redirect_stdout(io.StringIO()) as output:
        result = reliability.main(["--run", "--remediate"])
    assert result != 0
    assert "UNREVIEWED" in output.getvalue()
    assert "ALL HEALTHY" not in output.getvalue()


def test_reliability_partial_sweep_fails_in_json_mode():
    import json
    partial = {"lanes": {"measured": {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}, "pending": {"reachable": False, "reason": "overall deadline exceeded", "causes": [{"kind": "unreviewed", "source": "fixture", "reason": "overall deadline exceeded"}]}}, "metered": {}, "partial": True}
    with patch.object(reliability, "sweep", return_value=partial), contextlib.redirect_stdout(io.StringIO()) as output:
        assert reliability.main(["--run", "--json"]) != 0
    assert json.loads(output.getvalue())["outcome"] == "UNREVIEWED"


def test_reliability_deadline_is_not_notified_as_down():
    deadline = {"lanes": {"fixture-lane": {"reachable": False, "reason": "overall deadline exceeded", "causes": [{"kind": "unreviewed", "source": "fixture", "reason": "overall deadline exceeded"}]}}, "metered": {}, "partial": True}
    with patch.object(reliability, "sweep_estimate", return_value={"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}), \
         patch.object(reliability, "sweep", return_value=deadline), \
         patch.object(reliability, "_persist_health"), \
         patch.object(reliability, "health_reds", return_value=[{"resource": "fixture-lane", "reason": "overall deadline exceeded"}]), \
         patch.object(reliability, "_notify_macos") as notify, \
         contextlib.redirect_stdout(io.StringIO()):
        reliability.main(["--run", "--notify"])
    notify.assert_not_called()


def test_sweep_deadline_and_stale_alert():
    import datetime
    deadline_row = {"resource": "fixture-lane", "kind": "lane", "reason": "overall deadline exceeded", "fix": None, "command": None,
                    "ts": (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=72)).isoformat(), "failure_kind": None}
    with patch.object(reliability, "health_reds", return_value=[deadline_row]):
        alert = reliability.health_alert()
    assert "not measured (deadline)" in alert
    assert "stale" in alert
    assert "unreachable" not in alert


def test_stale_healthy_snapshot_is_reported():
    from spendguard.analyze.measurement import health_read_only
    row = {"resource": "fixture-lane", "kind": "lane", "reason": None, "ts": "2020-01-01T00:00:00+00:00", "healthy_snapshot": True}
    with patch.object(reliability, "health_reds", return_value=[]), \
         patch.object(health_read_only, "_read_stale_healthy_snapshot", return_value=[row]):
        alert = reliability.health_alert()
    assert "fixture-lane" in alert
    assert "stale" in alert
    assert "unreachable" not in alert


def test_stale_healthy_snapshot_reads_only_old_successes():
    import sqlite3
    import tempfile
    from pathlib import Path
    from spendguard.analyze.measurement import health_read_only
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "health.sqlite"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE lane_health (resource TEXT PRIMARY KEY, kind TEXT, ts TEXT, reachable INTEGER)")
            db.executemany("INSERT INTO lane_health VALUES (?, ?, ?, ?)", [
                ("old-success", "lane", "2000-01-01T00:00:00+00:00", 1),
                ("old-failure", "lane", "2000-01-01T00:00:00+00:00", 0),
                ("new-success", "lane", "9999-01-01T00:00:00+00:00", 1),
            ])
        with patch("spendguard.store.configuration.db_path", return_value=path):
            rows = health_read_only._read_stale_healthy_snapshot(48)
    assert [row["resource"] for row in rows] == ["old-success"]


def test_stale_health_snapshot_uses_ledger_read_api():
    import tempfile
    from pathlib import Path
    from spendguard.analyze.measurement import health_read_only
    from spendguard.store import spend_search

    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "health.sqlite"
        path.touch()
        with patch("spendguard.store.configuration.db_path", return_value=path), \
             patch.object(spend_search, "ledger_read_table_exists", return_value=True) as exists, \
             patch.object(spend_search, "read_ledger_sql", return_value=()) as read:
            assert health_read_only._read_stale_healthy_snapshot(48) == []
        # The reader resolves the configured path before opening it, so the check sees the
        # resolved spelling however the temporary directory was spelled.
        exists.assert_called_once_with("lane_health", path.resolve())
        assert read.call_count == 1


def test_stale_health_snapshot_reads_the_same_db_through_an_unresolved_spelling():
    import tempfile
    from pathlib import Path
    from spendguard.analyze.measurement import health_read_only
    from spendguard.store import spend_search

    with tempfile.TemporaryDirectory() as temp:
        real_dir = Path(temp).resolve()
        link_dir = real_dir.parent / f"{real_dir.name}-link"
        link_dir.symlink_to(real_dir)
        try:
            rows_seen = []
            for spelling in (real_dir, link_dir):
                path = spelling / "health.sqlite"
                path.touch()
                with patch("spendguard.store.configuration.db_path", return_value=path), \
                     patch.object(spend_search, "ledger_read_table_exists", return_value=True) as exists, \
                     patch.object(spend_search, "read_ledger_sql", return_value=()) as read:
                    assert health_read_only._read_stale_healthy_snapshot(48) == []
                rows_seen.append(exists.call_args.args)
                assert read.call_count == 1
            # Both spellings address one database: the read API sees the same resolved path.
            assert rows_seen[0] == rows_seen[1] == ("lane_health", real_dir / "health.sqlite")
        finally:
            link_dir.unlink()


def test_health_read_failure_is_unreviewed_in_alert_and_sweep():
    import sqlite3
    from spendguard.analyze.measurement import health_read_only
    message = "health database unavailable"
    healthy = {"lanes": {"fixture-lane": {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}, "metered": {}, "partial": False}
    estimate = {"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}
    with patch.object(reliability, "health_reds", return_value=[]), \
         patch.object(health_read_only, "_route_health_reds_impl", side_effect=sqlite3.OperationalError(message)):
        alert = reliability.health_alert()
        assert "UNREVIEWED" in alert and message in alert
        with patch.object(reliability, "sweep_estimate", return_value=estimate), \
             patch.object(reliability, "sweep", return_value=healthy), \
             patch.object(reliability, "remediate", return_value=[]), \
             patch.object(reliability, "_persist_health"), \
             patch("spendguard.analyze.measurement.measurement_accessors.resolve_refresh_lane_servability"), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            result = reliability.main(["--run", "--remediate"])
        assert result != 0
        assert "UNREVIEWED" in output.getvalue() and message in output.getvalue()
        assert "ALL HEALTHY" not in output.getvalue()
        import json
        with patch.object(reliability, "sweep", return_value=healthy.copy()), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            assert reliability.main(["--run", "--json"]) != 0
        result = json.loads(output.getvalue())
        assert result["outcome"] == "UNREVIEWED" and message in result["health_read_error"]
    with patch.object(reliability, "health_reds", return_value=[]), \
         patch.object(health_read_only, "_route_health_reds_impl", return_value=[]), \
         patch.object(health_read_only, "_read_stale_healthy_snapshot", side_effect=sqlite3.OperationalError(message)):
        assert message in reliability.health_alert()


def test_reliability_empty_warmup_reports_actual_reason():
    import queue
    with patch("threading.Thread.start"), patch("queue.Queue.get", side_effect=queue.Empty):
        incomplete = reliability.sweep(run=True)
    assert incomplete["partial"] and not incomplete["lanes"] and not incomplete["metered"]
    estimate = {"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}
    with patch.object(reliability, "sweep_estimate", return_value=estimate), \
         patch.object(reliability, "sweep", return_value=incomplete), \
         patch.object(reliability, "_persist_health"), \
         contextlib.redirect_stdout(io.StringIO()) as output:
        result = reliability.main(["--run"])
    assert result != 0
    assert "UNREVIEWED" in output.getvalue()
    assert incomplete["partial_reason"] in output.getvalue()


if __name__ == "__main__":
    test_reliability_empty_sweep_is_unreviewed()
    test_reliability_requests_disabled_lanes()
    test_reliability_probes_disabled_registered_lane()
    test_reliability_deadline_only_is_unreviewed()
    test_reliability_partial_sweep_fails_in_json_mode()
    test_reliability_deadline_is_not_notified_as_down()
    test_sweep_deadline_and_stale_alert()
    test_stale_healthy_snapshot_is_reported()
    test_stale_healthy_snapshot_reads_only_old_successes()
    test_stale_health_snapshot_uses_ledger_read_api()
    test_stale_health_snapshot_reads_the_same_db_through_an_unresolved_spelling()
    test_health_read_failure_is_unreviewed_in_alert_and_sweep()
    test_reliability_empty_warmup_reports_actual_reason()


def test_keyed_provider_without_probe_target_is_unreviewed():
    import json
    provider, lane = "fixture-provider", "fixture-lane"
    with patch.object(reliability._execution_accessors, "PROVIDERS", {provider: {"key_env": "FIXTURE_KEY"}}), \
         patch.object(reliability._execution_accessors, "resolve__LANES", return_value={"fixture": (lane, None)}), \
         patch.object(reliability.config, "api_key", return_value=object()), \
         patch.object(reliability, "_metered_target", return_value=None), \
         patch("spendguard.platform.platform_accessors.resolve_probe", return_value=[{"lane": lane, "ok": True}]), \
         patch.object(reliability, "_probe_metered_one") as probe:
        result = reliability.sweep(run=True)
        assert provider in result["metered"]
        assert result["partial"] and result["metered"][provider]["model"] is None
        probe.assert_not_called()
        for json_mode in (False, True):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                assert reliability.main(["--run"] + (["--json"] if json_mode else [])) == 1
            assert "UNREVIEWED" in output.getvalue()
            if json_mode:
                assert json.loads(output.getvalue())["metered"][provider]["model"] is None


if __name__ == "__main__":
    test_keyed_provider_without_probe_target_is_unreviewed()


def test_missing_probe_target_persists_until_real_measurement():
    provider = "no-target-provider"
    healthy = {"lanes": {}, "metered": {provider: {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}}
    missing = {"lanes": {}, "metered": {provider: {"reachable": False, "reason": "no probe target", "causes": [{"kind": "unreviewed", "source": "fixture", "reason": "no probe target"}]}}}
    reliability._persist_health(healthy)
    db = reliability._health_db()
    before = db.execute("SELECT reachable, ts FROM lane_health WHERE resource=?", (provider,)).fetchone()
    db.execute("DROP TABLE lane_health_unmeasured_reason")
    db.commit()
    assert reliability.metered_key_ok(provider) is True
    reliability._persist_health(missing)
    db = reliability._health_db()
    assert db.execute("SELECT reachable, ts FROM lane_health WHERE resource=?", (provider,)).fetchone() == before
    assert reliability.metered_key_ok(provider) is None
    alert = reliability.health_alert()
    assert provider in alert and "not measured (no probe target)" in alert
    assert "last reported healthy" in alert
    reliability._persist_health({"lanes": {}, "metered": {provider: {"reachable": False, "reason": "overall deadline exceeded", "causes": [{"kind": "unreviewed", "source": "fixture", "reason": "overall deadline exceeded"}]}}})
    assert reliability.metered_key_ok(provider) is None
    from spendguard.analyze.measurement import health_read_only
    attempt = next(row for row in health_read_only._read_unmeasured_health_attempts() if row["resource"] == provider)
    assert attempt["ts"] == before[1]
    assert attempt["attempt_ts"] == reliability._health_db().execute(
        "SELECT ts FROM lane_health_unmeasured WHERE resource=? AND kind=?", (provider, "metered")).fetchone()[0]
    assert attempt["attempt_reason"] == "overall deadline exceeded"
    assert attempt["conservative_reason"] == "no probe target"
    alert = reliability.health_alert()
    assert "not measured (no probe target); last reported healthy" in alert
    assert "latest attempt: overall deadline exceeded at " in alert
    reliability._persist_health(healthy)
    assert reliability.metered_key_ok(provider) is True
    assert provider not in (reliability.health_alert() or "")


if __name__ == "__main__":
    test_missing_probe_target_persists_until_real_measurement()


def test_deadline_after_missing_target_without_measurement_reports_latest_attempt():
    from spendguard.analyze.measurement import health_read_only

    provider = "unmeasured-provider"
    for reason in ("no probe target", "overall deadline exceeded"):
        reliability._persist_health({"lanes": {}, "metered": {provider: {"reachable": False, "reason": reason, "causes": [{"kind": "unreviewed", "source": "fixture", "reason": reason}]}}})
    attempt = next(row for row in health_read_only._read_unmeasured_health_attempts() if row["resource"] == provider)
    assert attempt["last_reachable"] is None and attempt["ts"] is None
    assert attempt["conservative_reason"] == "no probe target"
    assert attempt["attempt_reason"] == "overall deadline exceeded"
    assert reliability.metered_key_ok(provider) is None
    assert f"latest attempt: {attempt['attempt_reason']} at {attempt['attempt_ts']}" in reliability.health_alert()


if __name__ == "__main__":
    test_deadline_after_missing_target_without_measurement_reports_latest_attempt()


def test_same_name_lane_success_preserves_unmeasured_provider():
    resource = "shared-lane-provider"
    reliability._persist_health({"lanes": {}, "metered": {resource: {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}})
    reliability._persist_health({"lanes": {resource: {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}},
                                 "metered": {resource: {"reachable": False, "reason": "no probe target", "causes": [{"kind": "unreviewed", "source": "fixture", "reason": "no probe target"}]}}})
    assert reliability.metered_key_ok(resource) is None
    assert f"{resource}: not measured (no probe target); last reported healthy" in reliability.health_alert()
    db = reliability._health_db()
    rows = db.execute("SELECT kind, reachable FROM lane_health WHERE resource=? ORDER BY kind", (resource,)).fetchall()
    assert rows == [("lane", 1), ("metered", 1)]


if __name__ == "__main__":
    test_same_name_lane_success_preserves_unmeasured_provider()


def test_legacy_health_overlay_respects_kind_and_qualified_precedence():
    import sqlite3
    import tempfile
    from pathlib import Path
    from spendguard.analyze.measurement import health_read_only

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "health.sqlite"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE lane_health (resource TEXT PRIMARY KEY, kind TEXT, reachable INTEGER, reason TEXT, "
                       "fix TEXT, command TEXT, ts TEXT, source TEXT, notified_ts TEXT, failure_kind TEXT)")
            db.execute("CREATE TABLE lane_health_v2 (resource TEXT, kind TEXT, reachable INTEGER, reason TEXT, "
                       "fix TEXT, command TEXT, ts TEXT, source TEXT, notified_ts TEXT, failure_kind TEXT, PRIMARY KEY(kind,resource))")
            db.execute("CREATE TABLE lane_health_unmeasured (resource TEXT PRIMARY KEY, kind TEXT, ts TEXT)")
            db.execute("CREATE TABLE lane_health_unmeasured_reason (resource TEXT PRIMARY KEY, reason TEXT)")
            db.execute("CREATE TABLE lane_health_unmeasured_v2 (resource TEXT, kind TEXT, ts TEXT, PRIMARY KEY(kind,resource))")
            db.execute("CREATE TABLE lane_health_unmeasured_reason_v2 (resource TEXT, kind TEXT, reason TEXT, PRIMARY KEY(kind,resource))")
            db.execute("INSERT INTO lane_health VALUES (?,?,?,?,?,?,?,?,?,?)", ("shared", "metered", 0, "old", None, None, "2020", "sweep", None, None))
            db.executemany("INSERT INTO lane_health_v2 VALUES (?,?,?,?,?,?,?,?,?,?)", [
                ("shared", "metered", 1, None, None, None, "2021", "sweep", None, None),
                ("shared", "lane", 0, "lane down", None, None, "2022", "sweep", None, None)])
            db.execute("INSERT INTO lane_health_unmeasured VALUES (?,?,?)", ("shared", "metered", "2023"))
            db.execute("INSERT INTO lane_health_unmeasured_reason VALUES (?,?)", ("shared", "no probe target"))
            db.execute("INSERT INTO lane_health_unmeasured_v2 VALUES (?,?,?)", ("shared", "lane", "2023"))
            db.execute("INSERT INTO lane_health_unmeasured_reason_v2 VALUES (?,?,?)", ("shared", "lane", "overall deadline exceeded"))
        with patch("spendguard.store.configuration.db_path", return_value=path):
            attempts = {row["kind"]: row for row in health_read_only._read_unmeasured_health_attempts()}
            assert attempts["metered"]["last_reachable"] == 1
            assert attempts["metered"]["attempt_reason"] == "no probe target"
            assert attempts["lane"]["last_reachable"] == 0
            assert attempts["lane"]["attempt_reason"] == "overall deadline exceeded"
            prior = health_read_only._read_deadline_prior_measurements([("metered", "shared"), ("lane", "shared")])
            assert prior[("metered", "shared")]["reachable"] is True
            assert prior[("lane", "shared")]["reachable"] is False
            with sqlite3.connect(path) as db:
                db.execute("UPDATE lane_health_v2 SET reachable=NULL WHERE kind=? AND resource=?", ("metered", "shared"))
            prior = health_read_only._read_deadline_prior_measurements([("metered", "shared"), ("lane", "shared")])
            assert ("metered", "shared") not in prior
            assert prior[("lane", "shared")]["reachable"] is False


if __name__ == "__main__":
    test_legacy_health_overlay_respects_kind_and_qualified_precedence()


def test_legacy_writer_keeps_same_name_provider_attempt_when_lane_succeeds():
    import sqlite3
    import tempfile
    from pathlib import Path
    from spendguard.analyze.measurement import health_read_only

    resource = "legacy-shared-resource"
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "health.sqlite"
        db = sqlite3.connect(path, check_same_thread=False)
        try:
            db.execute("CREATE TABLE lane_health (resource TEXT PRIMARY KEY, kind TEXT, reachable INTEGER, reason TEXT, "
                       "fix TEXT, command TEXT, ts TEXT, source TEXT, notified_ts TEXT, failure_kind TEXT)")
            db.execute("CREATE TABLE lane_health_unmeasured (resource TEXT PRIMARY KEY, kind TEXT, ts TEXT)")
            db.execute("CREATE TABLE lane_health_unmeasured_reason (resource TEXT PRIMARY KEY, reason TEXT)")
            db.execute("INSERT INTO lane_health VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (resource, "metered", 0, "provider down", None, None, "2020", "sweep", None, None))
            db.execute("INSERT INTO lane_health_unmeasured VALUES (?,?,?)", (resource, "metered", "2021"))
            db.execute("INSERT INTO lane_health_unmeasured_reason VALUES (?,?)", (resource, "no probe target"))
            db.commit()
            with patch.object(reliability, "current_ledger_writer_connection", return_value=db), \
                 patch("spendguard.manage.admission.resolve__ledger_db", return_value=db):
                reliability._health_db()
            with patch.object(reliability, "_health_db", return_value=db), \
                 patch("spendguard.store.configuration.db_path", return_value=path):
                assert reliability._persist_health({"lanes": {resource: {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}, "metered": {}})
                assert db.execute("SELECT kind FROM lane_health_unmeasured WHERE resource=?", (resource,)).fetchone() == ("metered",)
                assert reliability._persist_health({"lanes": {}, "metered": {
                    resource: {"reachable": False, "reason": "overall deadline exceeded", "causes": [{"kind": "unreviewed", "source": "fixture", "reason": "overall deadline exceeded"}]}}})
                attempts = health_read_only._read_unmeasured_health_attempts()
                assert [(row["kind"], row["attempt_reason"], row["last_reachable"]) for row in attempts] == [
                    ("metered", "overall deadline exceeded", 0)]
                reliability._prune_superseded_lane_health([resource], [], [resource])
                rows = health_read_only._read_unmeasured_health_attempts()
                assert rows[0]["kind"] == "metered" and rows[0]["last_reachable"] == 0
                assert db.execute("SELECT reachable FROM lane_health WHERE resource=?", (resource,)).fetchone() == (0,)
        finally:
            db.close()


if __name__ == "__main__":
    test_legacy_writer_keeps_same_name_provider_attempt_when_lane_succeeds()
