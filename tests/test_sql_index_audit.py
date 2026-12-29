"""SQL index audit — every query the code makes must use an index on growth-prone tables.

Two guards, both un-regressable:
1) REQUIRED_INDEXES exist after the modules create a fresh schema. Populated ledgers
   receive ordered search indexes from the background maintenance owner.
2) Every SELECT/UPDATE/DELETE literal extracted from src/spendguard/**/*.py is EXPLAIN QUERY PLANned
   against that schema; a plan that SCANs a WATCHLIST table (the ones that grow with usage) fails
   unless the query is a whole-table aggregate registered in ALLOWED_SCANS. A future query on a big
   table without an index turns red HERE, not as a mystery slowdown in the daily report.
Offline, isolated, zero spend."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-sql-index-audit-")
import os
import sys
import tempfile

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-idx-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import re
import glob
import ast
import inspect
import sqlite3
import multiprocessing
import time
import datetime
from unittest import mock

fails = []
INDEX_AUDIT_WRITER_ROWS = 100
INDEX_AUDIT_WRITER_BUSY_TIMEOUT_SECONDS = 5.0
INDEX_AUDIT_OWNER_BUDGET_SECONDS = 30.0
INDEX_AUDIT_ORDER_PROBE_ROWS = 3
INDEX_AUDIT_ORDER_PROBE_INTENT = "audit"
INDEX_AUDIT_VISIT_PROBE_ROWS = 128
SQL_INDEX_AUDIT_CALL_ROWS = 100_000
SQL_INDEX_AUDIT_QUEUE_ROWS = 50_000
SQL_INDEX_AUDIT_QUEUE_BATCH_ROWS = 100
SQL_INDEX_AUDIT_DAY_SPAN = 180
SQL_INDEX_AUDIT_RARE_STRIDE = 1_000
SQL_INDEX_AUDIT_RESULT_CAP = 50
SQL_INDEX_AUDIT_START_DAY = "2026-01-01"
SQL_INDEX_AUDIT_SHORT_DAY = "2026-06-01"
SQL_INDEX_AUDIT_COMMON_TEXT = "common"
SQL_INDEX_AUDIT_RARE_TEXT = "rare"
SQL_INDEX_AUDIT_ABSENT_TEXT = "absent"
SQL_INDEX_AUDIT_COMMON_NUMBER = 1
SQL_INDEX_AUDIT_RARE_NUMBER = 2
SQL_INDEX_AUDIT_ABSENT_NUMBER = -1


def measure_sql_index_audit_rows_visited(connection, sql, parameters):
    """Count candidates before residual filters using Python's own SQLite connection."""
    marker = " WHERE "
    assert marker in sql, "a bounded audit query needs a WHERE clause"
    visited = 0

    def record_index_audit_candidate(_rowid):
        nonlocal visited
        visited += 1
        return True

    instrumented = sql.replace(marker, " WHERE index_audit_visit(rowid) AND ", 1)
    connection.create_function("index_audit_visit", 1, record_index_audit_candidate)
    try:
        original_plan = tuple(row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + sql, parameters))
        audited_plan = tuple(row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + instrumented, parameters))
        assert original_plan == audited_plan, (original_plan, audited_plan)
        assert connection.execute(instrumented, parameters).fetchall() == connection.execute(sql, parameters).fetchall()
    finally:
        connection.create_function("index_audit_visit", 1, None)
    return visited


def extract_index_audit_execute_sql(function, prefix):
    """Use the statement executed by the production function, not a test copy."""
    tree = ast.parse(inspect.getsource(function))
    candidates = [node.args[0].value for node in ast.walk(tree)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr == "execute" and node.args
                  and isinstance(node.args[0], ast.Constant)
                  and isinstance(node.args[0].value, str)
                  and node.args[0].value.startswith(prefix)]
    assert len(candidates) == 1, (function.__name__, prefix, candidates)
    return candidates[0]


def test_sql_index_audit_counts_scanned_and_discarded_rows():
    sample_rows = INDEX_AUDIT_VISIT_PROBE_ROWS
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE audit_visit_probe(id INTEGER PRIMARY KEY, indexed_value INTEGER, discarded_value INTEGER)")
        connection.execute("CREATE INDEX audit_visit_probe_index ON audit_visit_probe(indexed_value)")
        connection.executemany("INSERT INTO audit_visit_probe(indexed_value,discarded_value) VALUES(?,?)",
                               ((row, row) for row in range(sample_rows)))
        with mock.patch("shutil.which", return_value=None):
            assert measure_sql_index_audit_rows_visited(
                connection, "SELECT id FROM audit_visit_probe WHERE indexed_value=?", (sample_rows,)) == 0
            assert measure_sql_index_audit_rows_visited(
                connection, "SELECT id FROM audit_visit_probe WHERE 1", ()) == sample_rows
            assert measure_sql_index_audit_rows_visited(
                connection, "SELECT id FROM audit_visit_probe WHERE discarded_value=?", (sample_rows,)) == sample_rows


def test_optional_call_intent_hint_respects_snapshot_schema():
    from spendguard.store.spend_search import ledger_read

    statement = ("SELECT id FROM calls INDEXED BY " + ledger_read.LEDGER_CALL_INTENT_READ_INDEX_NAME
                 + " WHERE intent=? ORDER BY id")
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE calls(id TEXT PRIMARY KEY, intent TEXT, token_usage_complete INTEGER, out_tok INTEGER)")
        connection.execute("INSERT INTO calls(id,intent) VALUES(?,?)",
                           (SQL_INDEX_AUDIT_RARE_TEXT, SQL_INDEX_AUDIT_RARE_TEXT))
        absent_sql = ledger_read._optional_call_intent_index_sql(connection, statement)
        assert "INDEXED BY" not in absent_sql
        assert connection.execute(absent_sql, (SQL_INDEX_AUDIT_RARE_TEXT,)).fetchall() == [
            (SQL_INDEX_AUDIT_RARE_TEXT,)]
        connection.execute("CREATE INDEX " + ledger_read.LEDGER_CALL_INTENT_READ_INDEX_NAME + " ON calls(intent)")
        present_sql = ledger_read._optional_call_intent_index_sql(connection, statement)
        assert present_sql == statement
        plan = " | ".join(row[3] for row in connection.execute(
            "EXPLAIN QUERY PLAN " + present_sql, (SQL_INDEX_AUDIT_RARE_TEXT,)))
        assert ledger_read.LEDGER_CALL_INTENT_READ_INDEX_NAME in plan, plan
        ledger_read._shadow_evidence_tables(connection, False, ledger_read.LEDGER_CALL_INTENT_READ_INDEX_NAME)
        shadow_sql = ledger_read._optional_call_intent_index_sql(connection, statement)
        assert "INDEXED BY" not in shadow_sql
        shadow_plan = " | ".join(row[3] for row in connection.execute(
            "EXPLAIN QUERY PLAN " + shadow_sql, (SQL_INDEX_AUDIT_RARE_TEXT,)))
        assert ledger_read.LEDGER_CALL_INTENT_READ_INDEX_NAME in shadow_plan, shadow_plan
        assert connection.execute(shadow_sql, (SQL_INDEX_AUDIT_RARE_TEXT,)).fetchall() == [
            (SQL_INDEX_AUDIT_RARE_TEXT,)]


def test_advisor_evidence_order_survives_scan_direction():
    from spendguard.store.spend_search import ledger_read

    captured = []
    with mock.patch.object(ledger_read, "_read_call_rows_with_disclosure",
                           side_effect=lambda request, *_args, **_kwargs: captured.append(request)):
        ledger_read.read_advisor_evidence(intent=INDEX_AUDIT_ORDER_PROBE_INTENT)
    request = captured.pop()
    sql = ledger_read._ledger_request_sql(request)
    columns = tuple(dict.fromkeys(("id", "ts", *ledger_read.ADVISOR_EVIDENCE_COLUMNS)))
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE calls(" + ",".join(column + " TEXT" for column in columns) + ")")
        for number in range(INDEX_AUDIT_ORDER_PROBE_ROWS):
            row = {column: None for column in columns}
            row.update(id=str(number), ts=(datetime.date.min + datetime.timedelta(days=number)).isoformat(),
                       provider=str(number), intent=INDEX_AUDIT_ORDER_PROBE_INTENT)
            connection.execute("INSERT INTO calls(" + ",".join(columns) + ") VALUES(" +
                               ",".join("?" for _column in columns) + ")", tuple(row[column] for column in columns))
        connection.execute("PRAGMA reverse_unordered_selects=OFF")
        forward = connection.execute(sql, request.parameters).fetchall()
        connection.execute("PRAGMA reverse_unordered_selects=ON")
        reversed_scan = connection.execute(sql, request.parameters).fetchall()
    assert forward == reversed_scan


def test_calibration_actual_order_survives_scan_direction():
    from spendguard.store.spend_search import ledger_read

    captured = []
    with mock.patch.object(ledger_read, "_read_call_rows_with_disclosure",
                           side_effect=lambda request, *_args, **_kwargs: captured.append(request)):
        ledger_read.read_calibration_actuals(chain=INDEX_AUDIT_ORDER_PROBE_INTENT)
    request = captured.pop()
    sql = ledger_read._ledger_request_sql(request)
    columns = tuple(dict.fromkeys(("id", "chain", *ledger_read.CALIBRATION_ACTUAL_COLUMNS)))
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE calls(" + ",".join(column + " TEXT" for column in columns) + ")")
        for number in range(INDEX_AUDIT_ORDER_PROBE_ROWS):
            row = {column: None for column in columns}
            row.update(id=str(number), chain=INDEX_AUDIT_ORDER_PROBE_INTENT, model=str(number),
                       ts=(datetime.date.min + datetime.timedelta(days=number)).isoformat())
            connection.execute("INSERT INTO calls(" + ",".join(columns) + ") VALUES(" +
                               ",".join("?" for _column in columns) + ")", tuple(row[column] for column in columns))
        connection.execute("PRAGMA reverse_unordered_selects=OFF")
        forward = connection.execute(sql, request.parameters).fetchall()
        connection.execute("PRAGMA reverse_unordered_selects=ON")
        reversed_scan = connection.execute(sql, request.parameters).fetchall()
    assert forward == reversed_scan


def test_calibration_call_order_avoids_full_corpus_sort():
    from spendguard.store.spend_search import ledger_read

    captured = []
    with mock.patch.object(ledger_read, "_read_call_rows_with_disclosure",
                           side_effect=lambda request, *_args, **_kwargs: captured.append(request)):
        ledger_read.read_calibration_calls(meta_pattern=INDEX_AUDIT_ORDER_PROBE_INTENT)
    request = captured.pop()
    sql = ledger_read._ledger_request_sql(request)
    columns = tuple(dict.fromkeys(("id", *ledger_read.CALIBRATION_CALL_COLUMNS, "intent", "cost", "in_tok", "out_tok", "model")))
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE calls(" + ",".join(column + " TEXT" for column in columns) + ")")
        connection.execute("CREATE INDEX calibration_call_order_probe ON calls(ts DESC,id)")
        for number in range(INDEX_AUDIT_ORDER_PROBE_ROWS):
            row = {column: None for column in columns}
            row.update(id=str(number), model=str(number), intent=str(number), cost="1", in_tok="1", out_tok="1",
                       ts=(datetime.date.min + datetime.timedelta(days=number)).isoformat())
            connection.execute("INSERT INTO calls(" + ",".join(columns) + ") VALUES(" +
                               ",".join("?" for _column in columns) + ")", tuple(row[column] for column in columns))
        plan = [detail for *_prefix, detail in connection.execute("EXPLAIN QUERY PLAN " + sql, request.parameters)]
        connection.execute("PRAGMA reverse_unordered_selects=OFF")
        forward = connection.execute(sql, request.parameters).fetchall()
        connection.execute("PRAGMA reverse_unordered_selects=ON")
        reversed_scan = connection.execute(sql, request.parameters).fetchall()
    assert forward == reversed_scan
    assert not any("TEMP B-TREE FOR ORDER BY" in detail for detail in plan), plan



# ── create the full schema exactly as production code does ──
from _script_checks import record_script_check
import spendguard as spendguard_package  # noqa: E402
from spendguard import calls, bulkgate, learn, budget, calibrate, guard, config  # noqa: E402
from spendguard.ledger import SpendLedger  # noqa: E402

calls._calls_db()
bulkgate._gate_calls_db()
learn._insights_db()
budget._ledger_db()
guard._savings_db()
calibrate._con().close()
SpendLedger()          # creates spend_events + spend_audit (+ its 10-column index set)
try:
    from spendguard import callio
    callio._callio_db()
except Exception:
    pass
try:
    from spendguard import semcache as _sc
    _sc._semcache_db()
except Exception:
    pass

con = sqlite3.connect(config.db_path())
from spendguard.store.call_corpus import maintain_reasoning_identity_index_batch  # noqa: E402
maintain_reasoning_identity_index_batch(con)
tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


def indexed_cols(table):
    out = set()
    for _seq, iname, *_rest in con.execute(f"PRAGMA index_list({table})").fetchall():
        for _rank, _cid, col in con.execute(f"PRAGMA index_info({iname})").fetchall():
            if col:
                out.add(col)
    # a PRIMARY KEY is an index too (rowid-alias INTEGER pks don't show in index_list)
    for _cid, name, _t, _nn, _dflt, pk in con.execute(f"PRAGMA table_info({table})").fetchall():
        if pk:
            out.add(name)
    return out


# ── guard 1: the required index inventory (drift-proof) ──
REQUIRED = {
    "calls": {"chain", "intent", "ts"},
    "gate_calls": {"sig", "model", "truncated"},
    "reasoning_identity_counts": {"call_id"},
    "graph_edges": {"rel", "src"},
    "cost_predictions": {"paired_ts", "job_id"},
    "savings": {"day"},
    "insights": {"intent"},
    "graph_nodes": {"type"},
    "semcache": {"model"},
    "call_io": {"intent", "batch"},
    "spend_audit": {"event_id"},
    "spend_events": {"org", "day", "source", "batch_id", "dedup_key", "conv_id"},
    "seg_attribution": {"source"},
}
for table, cols in sorted(REQUIRED.items()):
    if table not in tables:
        record_script_check(fails, f"{table}: table exists", False)
        continue
    missing = cols - indexed_cols(table)
    record_script_check(fails, f"{table}: indexed on {sorted(cols)}", not missing or print(f"      missing: {missing}"))

# ── guard 2: EXPLAIN QUERY PLAN every extractable query in the codebase ──
WATCHLIST = {"calls", "gate_calls", "reasoning_identity_counts", "spend_events", "call_io", "semcache", "graph_edges", "lane_queue"}
# whole-corpus reads are scans BY DESIGN (aggregate everything): register them explicitly.
ALLOWED_SCAN_SNIPPETS = (
    "CAST(out_tok AS REAL)/max_tokens FROM gate_calls",   # fill obs: the GLOBAL level pools everything by design
    "AVG(CAST(out_tok AS REAL)/max_tokens)",              # summary_lines whole-table fill rollup (reads all rows by design)
    "FROM charges",              # by_day month aggregates
    "UPDATE charges SET project=",   # one-shot meta-project backfill (maintenance, not a hot path)
    "UPDATE call_io SET truncated=1",  # one-shot legacy-body truncation backfill must inspect every stored body
    "UPDATE spend_events SET project_primary=",  # one-shot primary-project attribution backfill
    "FROM call_io",              # corpus-wide lint/backfill passes
    "FROM semcache",             # cache stats
    "FROM graph_edges GROUP BY rel",
)
ALLOWED_CALL_EVENT_SCAN_REASONS = {
    "SELECT * FROM spend_events ORDER BY id": "Whole event export walks every event in stable id order",
    "SELECT 1 FROM calls LIMIT 1": "Existence probe stops after its first index entry",
    "SELECT COALESCE(SUM(CASE WHEN source=": "Whole event source rollup consumes every event",
    "SELECT COUNT(*) FROM spend_events WHERE id LIKE": "Legacy id-pattern diagnostic count has no range bound",
    "SELECT id FROM spend_events WHERE adjusts_id=": "Adjustment link lookup lacks a dedicated index",
    "SELECT id FROM spend_events WHERE cost_basis=": "Historical cost-basis repair lacks a dedicated index",
    "SELECT id FROM spend_events WHERE intent=": "Historical latest-intent event lookup lacks a matching index",
    "SELECT id FROM spend_events WHERE provider=": "Historical latest-provider/model event lookup lacks a matching index",
    "SELECT id, period FROM spend_events WHERE 1=1": "Whole event period migration",
    "SELECT id, period, locked FROM spend_events WHERE 1=1": "Whole event lock-state migration",
    "SELECT occurred_at,provider,model,intent,in_tok,out_tok FROM spend_events ORDER BY occurred_at":
        "Whole historical event calibration export",
    "SELECT rowid FROM spend_events WHERE 1=1": "Whole event reconciliation migration",
    "SELECT source,provider,substr(occurred_at,1,7) AS month,intent,SUM(realtime_usd)":
        "Whole event month/source aggregation",
    "SELECT ts,provider,model,intent,in_tok,out_tok,latency FROM calls ORDER BY ts":
        "Whole historical call calibration export",
}
# This migration inspects every legacy request shape once, only when its eligibility column
# is added. Register the complete statement: a future hot-path variation must still fail.
ALLOWED_EXACT_SCAN_QUERIES = {
    "UPDATE call_io SET shape_complete=1 WHERE COALESCE(system,'')='' AND COALESCE(req_schema,'')=''",
}


def sql_index_scan_is_registered(query):
    return (query in ALLOWED_EXACT_SCAN_QUERIES or any(snippet in query for snippet in ALLOWED_SCAN_SNIPPETS)
            or any(query.startswith(prefix) for prefix in ALLOWED_CALL_EVENT_SCAN_REASONS))


for migration_query in ALLOWED_EXACT_SCAN_QUERIES:
    record_script_check(fails, "legacy shape migration scan has an exact exemption", sql_index_scan_is_registered(migration_query))
    record_script_check(fails, "shape migration exemption does not cover a hot-path variation",
       not sql_index_scan_is_registered(migration_query + " AND intent=1"))

queries = set()
# Recurse: SQL-bearing modules now live in kind/context subpackages (the Phase-3 domain reorg),
# not only the flat root — a non-recursive *.py glob would silently drop their queries from the audit.
SQL_INDEX_AUDIT_SOURCE_DIRECTORIES = {
    os.path.dirname(spendguard_package.__file__),
    os.path.dirname(calls.__file__),
}
for source_directory in SQL_INDEX_AUDIT_SOURCE_DIRECTORIES:
    for path in glob.glob(os.path.join(source_directory, "**", "*.py"), recursive=True):
        tree = ast.parse(open(path).read(), filename=path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            literal = node.value.strip()
            if not re.match(r"(?:SELECT|DELETE FROM|UPDATE)\s", literal, re.I):
                continue
            q = re.sub(r"\{[^}]*\}", "1", literal).strip()          # f-string holes → harmless literal
            q = re.sub(r"\s+", " ", q)
            q = q.replace("?", "1")                                  # bind slots → harmless EXPLAIN literals
            if " FROM " in q.upper() or q.upper().startswith(("DELETE", "UPDATE")):
                queries.add(q)

planned, skipped, offenders = 0, 0, []
for q in sorted(queries):
    try:
        plan = " | ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + q))
        planned += 1
    except Exception:
        skipped += 1                                            # composed/multi-line SQL — not extractable
        continue
    for t in WATCHLIST:
        if re.search(rf"SCAN {t}\b", plan) and not sql_index_scan_is_registered(q):
            offenders.append((t, q[:100], plan[:80]))
print(f"  audited {planned} extractable queries ({skipped} skipped as non-literal SQL)")
for t, q, p in offenders:
    print(f"      UNINDEXED SCAN on {t}: {q}  →  {p}")
record_script_check(fails, "no unindexed scans on growth-prone tables (or the scan is a registered whole-corpus aggregate)",
   not offenders)
record_script_check(fails, "audit actually exercised a meaningful query set", planned >= 40)

con.close()
def test_indexed_runtime_call_and_queue_queries():
    """Audit the actual assembled call SQL and the queue's operational searches."""
    from spendguard.store.spend_search import ledger_read
    from spendguard.manage.token_operations import lane_queue
    from spendguard.store.money_ledger.schema_indexes import (table_index_coverages,
        install_search_index_if_needed)

    audit_call_rows = SQL_INDEX_AUDIT_CALL_ROWS
    audit_queue_rows = SQL_INDEX_AUDIT_QUEUE_ROWS
    audit_day_span = SQL_INDEX_AUDIT_DAY_SPAN
    audit_rare_stride = SQL_INDEX_AUDIT_RARE_STRIDE
    audit_result_cap = SQL_INDEX_AUDIT_RESULT_CAP
    audit_start_day = SQL_INDEX_AUDIT_START_DAY
    audit_short_day = SQL_INDEX_AUDIT_SHORT_DAY
    audit_long_day = audit_start_day
    audit_common_text, audit_rare_text, audit_absent_text = (SQL_INDEX_AUDIT_COMMON_TEXT,
                                                           SQL_INDEX_AUDIT_RARE_TEXT,
                                                           SQL_INDEX_AUDIT_ABSENT_TEXT)
    audit_common_number, audit_rare_number, audit_absent_number = (SQL_INDEX_AUDIT_COMMON_NUMBER,
                                                                   SQL_INDEX_AUDIT_RARE_NUMBER,
                                                                   SQL_INDEX_AUDIT_ABSENT_NUMBER)
    indexed_filter_names = {"model": "idx_calls_model_recent", "provider": "idx_calls_provider_recent",
                            "intent": "idx_calls_intent_recent", "project": "idx_calls_project_recent",
                            "id": "sqlite_autoindex_calls_1", "ts": "idx_calls_ts"}
    # Every other allowed field is enumerated, but has no dedicated bounded-list index.
    # These are diagnostic/low-selectivity fields; a bounded time walk remains correct.
    unindexed_filter_reason = {name: "No dedicated bounded-list index for this diagnostic field"
                               for name in ledger_read.RECENT_CALL_READ_COLUMNS
                               if name not in indexed_filter_names}
    assert set(indexed_filter_names) | set(unindexed_filter_reason) == set(ledger_read.RECENT_CALL_READ_COLUMNS)

    with sqlite3.connect(config.db_path()) as audit_connection:
        column_types = {row[1]: row[2].upper() for row in audit_connection.execute("PRAGMA table_info(calls)")}
        insert_columns = tuple(ledger_read.RECENT_CALL_READ_COLUMNS)
        expressions = []
        for column in insert_columns:
            if column == "id":
                expressions.append("printf('audit-%08d', i)")
            elif column == "ts":
                expressions.append("date(?, printf('+%d days', i % ?)) || 'T12:00:00+00:00'")
            elif column_types[column] in {"INTEGER", "REAL", "NUMERIC", "FLOAT"}:
                expressions.append(f"CASE WHEN i % {audit_rare_stride}=0 THEN {audit_rare_number} ELSE {audit_common_number} END")
            else:
                expressions.append(f"CASE WHEN i % {audit_rare_stride}=0 THEN '{audit_rare_text}' ELSE '{audit_common_text}' END")
        audit_connection.execute("WITH RECURSIVE numbers(i) AS (SELECT 0 UNION ALL SELECT i+1 FROM numbers WHERE i+1 < ?) "
                                 + "INSERT INTO calls(" + ",".join(insert_columns) + ") SELECT "
                                 + ",".join(expressions) + " FROM numbers",
                                 (audit_call_rows, audit_start_day, audit_day_span))
        assert audit_connection.execute("SELECT count(*) FROM calls").fetchone()[0] == audit_call_rows
        audit_connection.execute("ANALYZE")
        existing_coverages = table_index_coverages(audit_connection, "calls")
        rollup_searches = (
            (("kind", "ts"),
             "SELECT model,date(ts),kind,COUNT(*) FROM calls WHERE ts>=? AND kind IN (?,?) "
             "AND cost IS NOT NULL AND suspect IS NULL GROUP BY model,date(ts),kind",
             (audit_short_day, audit_common_text, audit_rare_text)),
            (("finish", "ts"),
             "SELECT model,COUNT(*) FROM calls WHERE finish IN (?,?) AND ts>=? GROUP BY model",
             (audit_common_text, audit_rare_text, audit_short_day)),
        )
        for indexed_columns, query, arguments in rollup_searches:
            expected = next(name for columns, _unique, name in existing_coverages if columns == indexed_columns)
            plan = " | ".join(row[3] for row in audit_connection.execute("EXPLAIN QUERY PLAN " + query, arguments))
            assert "SEARCH calls USING INDEX " + expected in plan, (indexed_columns, plan)
        existing = {row[1] for row in audit_connection.execute("PRAGMA index_list(calls)")}
        assert set(indexed_filter_names.values()) | {"idx_calls_ts", "idx_calls_intent_model_usage"} <= existing

        intent_model_query = ("SELECT model,COUNT(*) AS n FROM calls WHERE intent=? AND model IS NOT NULL "
                              "GROUP BY model ORDER BY n DESC,model")
        intent_model_arguments = (audit_rare_text,)
        intent_model_plan = " | ".join(row[3] for row in audit_connection.execute(
            "EXPLAIN QUERY PLAN " + intent_model_query, intent_model_arguments))
        intent_model_rows = audit_connection.execute(intent_model_query, intent_model_arguments).fetchall()
        intent_model_visits = measure_sql_index_audit_rows_visited(
            audit_connection, intent_model_query, intent_model_arguments)
        assert "idx_calls_intent_model_usage" in intent_model_plan, intent_model_plan
        assert intent_model_visits <= audit_call_rows // audit_rare_stride, intent_model_visits
        assert intent_model_rows

        with mock.patch.object(ledger_read, "read_ledger_rows", side_effect=lambda request, *_args: request) as means_reader:
            ledger_read.read_call_output_means(audit_rare_text)
        means_request = means_reader.call_args.args[0]
        means_sql = ledger_read._ledger_request_sql(means_request)
        means_plan = " | ".join(row[3] for row in audit_connection.execute(
            "EXPLAIN QUERY PLAN " + means_sql, means_request.parameters))
        assert "USING INDEX " + ledger_read.LEDGER_CALL_INTENT_READ_INDEX_NAME in means_plan, means_plan
        assert measure_sql_index_audit_rows_visited(
            audit_connection, means_sql, means_request.parameters) == audit_call_rows // audit_rare_stride

        routing_reads = []
        def capture_index_audit_routing_read(sql, arguments, _bounds=None):
            routing_reads.append((sql, arguments))
            return audit_connection.execute(sql, arguments).fetchall()
        from spendguard.store.spend_search.call_time_disclosure import CallTimeDisclosureMissing
        with mock.patch.object(ledger_read, "_fetch_route_realized_rows", side_effect=capture_index_audit_routing_read):
            try:
                ledger_read.read_routing_history_report(audit_rare_text, limit=audit_result_cap)
            except CallTimeDisclosureMissing:
                pass  # Captured SQL rows cannot carry the production disclosure wrapper.
        routing_sample_sql, routing_sample_arguments = routing_reads[-1]
        assert "ORDER BY ts DESC,rowid DESC" in routing_sample_sql
        routing_sample_plan = " | ".join(row[3] for row in audit_connection.execute(
            "EXPLAIN QUERY PLAN " + routing_sample_sql, routing_sample_arguments))
        assert "USING INDEX " + ledger_read.LEDGER_CALL_INTENT_READ_INDEX_NAME in routing_sample_plan, routing_sample_plan
        assert measure_sql_index_audit_rows_visited(
            audit_connection, routing_sample_sql, routing_sample_arguments) == audit_call_rows // audit_rare_stride

        captured = []
        def capture_index_audit_request(request, *_args, **_kwargs):
            captured.append(request)
            return ()

        for column in ledger_read.RECENT_CALL_READ_COLUMNS:
            if column == "id":
                value_cases = ("audit-00000000", "audit-00000001", "audit-99999999")
            elif column == "ts":
                value_cases = (audit_start_day + "T12:00:00+00:00", audit_short_day + "T12:00:00+00:00",
                               "2099-01-01T12:00:00+00:00")
            elif column_types[column] in {"INTEGER", "REAL", "NUMERIC", "FLOAT"}:
                value_cases = (audit_common_number, audit_rare_number, audit_absent_number)
            else:
                value_cases = (audit_common_text, audit_rare_text, audit_absent_text)
            for since in (audit_short_day, audit_long_day):
                for value in value_cases:
                    with mock.patch.object(ledger_read, "_read_call_rows_with_disclosure", side_effect=capture_index_audit_request):
                        ledger_read.read_recent_calls(since=since, where={column: value}, limit=audit_result_cap)
                    request = captured.pop()
                    sql = ledger_read._ledger_request_sql(request) + " LIMIT ?"
                    arguments = (*request.parameters, audit_result_cap)
                    plan = " | ".join(row[3] for row in audit_connection.execute("EXPLAIN QUERY PLAN " + sql, arguments))
                    rows = audit_connection.execute(sql, arguments).fetchall()
                    visited = measure_sql_index_audit_rows_visited(audit_connection, sql, arguments)
                    assert len(rows) <= audit_result_cap
                    if column in indexed_filter_names:
                        allowed_indexes = {indexed_filter_names[column]}
                        if value in {audit_common_text, audit_common_number}:
                            allowed_indexes.add(indexed_filter_names["ts"])
                        assert any(index in plan for index in allowed_indexes) and "USE TEMP B-TREE" not in plan, (column, since, value, plan)
                        assert visited <= max(len(rows), 1), (column, since, value, visited, len(rows), plan)
                        if value in {audit_absent_text, audit_absent_number}:
                            assert visited == len(rows) == 0
                    elif column in unindexed_filter_reason:
                        assert unindexed_filter_reason[column]
                        assert visited >= len(rows)

        for since in (audit_short_day, audit_long_day):
            with mock.patch.object(ledger_read, "_read_call_rows_with_disclosure", side_effect=capture_index_audit_request):
                ledger_read.read_recent_calls(since=since, limit=audit_result_cap)
            request = captured.pop()
            sql = ledger_read._ledger_request_sql(request) + " LIMIT ?"
            arguments = (*request.parameters, audit_result_cap)
            plan = " | ".join(row[3] for row in audit_connection.execute("EXPLAIN QUERY PLAN " + sql, arguments))
            returned = len(audit_connection.execute(sql, arguments).fetchall())
            visited = measure_sql_index_audit_rows_visited(audit_connection, sql, arguments)
            assert "idx_calls_ts" in plan and "USE TEMP B-TREE" not in plan, plan
            assert visited <= max(returned, 1), (since, visited, returned)

    with sqlite3.connect(config.lane_queue_db_path()) as queue_connection:
        lane_queue._ensure_queue_schema(queue_connection)
        queue_connection.execute("WITH RECURSIVE numbers(i) AS (SELECT 0 UNION ALL SELECT i+1 FROM numbers WHERE i+1 < ?) "
                                 "INSERT INTO lane_queue(intent,priority,state,sla_class,deadline_ts,lease_until,created_ts,updated_ts) "
                                 "SELECT CASE WHEN i % ?=0 THEN 'rare' ELSE 'common' END, i % 10, "
                                 "CASE WHEN i % 4=0 THEN 'pending' WHEN i % 4=1 THEN 'leased' ELSE 'done' END, "
                                 "CASE WHEN i % 3=0 THEN 'realtime' ELSE 'batch' END, "
                                 "date(?, printf('+%d days', i % ?)), date(?, printf('+%d days', i % ?)), ?, ? FROM numbers",
                                 (audit_queue_rows, audit_rare_stride, audit_start_day, audit_day_span,
                                  audit_start_day, audit_day_span, audit_start_day, audit_start_day))
        order = lane_queue.QUEUE_LEASE_ORDER_SQL
        searches = (
            ("lane_queue_pick_sla", "SELECT intent FROM lane_queue WHERE state='pending' AND (defer_until IS NULL OR defer_until<=?) ORDER BY " + order + " LIMIT 1", (audit_short_day,)),
            ("lane_queue_intent_pick", "SELECT id FROM lane_queue WHERE state='pending' AND intent=? AND (defer_until IS NULL OR defer_until<=?) ORDER BY " + order + " LIMIT ?", (audit_common_text, audit_short_day, audit_result_cap)),
            ("lane_queue_state_deadline", "SELECT id FROM lane_queue WHERE state IN ('leased','pending') AND deadline_ts IS NOT NULL AND deadline_ts<=?", (audit_short_day,)),
            ("lane_queue_state_lease_until", "SELECT id FROM lane_queue WHERE state='leased' AND lease_until<=?", (audit_short_day,)),
        )
        for expected_index, sql, arguments in searches:
            plan = " | ".join(row[3] for row in queue_connection.execute("EXPLAIN QUERY PLAN " + sql, arguments))
            visited = measure_sql_index_audit_rows_visited(queue_connection, sql, arguments)
            returned = len(queue_connection.execute(sql, arguments).fetchall())
            assert expected_index in plan, (expected_index, plan)
            if expected_index in {"lane_queue_pick_sla", "lane_queue_intent_pick"}:
                assert "USE TEMP B-TREE" not in plan, plan
                assert visited <= max(returned, 1), (expected_index, visited, returned)
            else:
                assert visited <= max(returned, 1), (expected_index, visited, returned)
        legacy_status_reads = (
            ("SCAN lane_queue", "SELECT intent,gate_sig,state,COUNT(*),MIN(created_ts),defer_until FROM lane_queue "
             + lane_queue.QUEUE_STATUS_SCAN_HINT_SQL + " WHERE state IN ('pending','leased','gate_blocked') "
             "GROUP BY intent,gate_sig,state,defer_until ORDER BY intent,gate_sig,state,defer_until", ()),
            (lane_queue.QUEUE_TERMINAL_RETENTION_INDEX_NAME,
             "SELECT intent,COUNT(*) FROM lane_queue INDEXED BY " + lane_queue.QUEUE_TERMINAL_RETENTION_INDEX_NAME
             + " WHERE state='pending' GROUP BY intent", ()),
            (lane_queue.QUEUE_TERMINAL_RETENTION_INDEX_NAME,
             "SELECT intent,COUNT(*) FROM lane_queue INDEXED BY " + lane_queue.QUEUE_TERMINAL_RETENTION_INDEX_NAME
             + " WHERE state='pending' AND COALESCE(sla_class,'realtime')!='batch' GROUP BY intent", ()),
            (lane_queue.QUEUE_TERMINAL_RETENTION_INDEX_NAME,
             "SELECT COUNT(*) FROM lane_queue INDEXED BY " + lane_queue.QUEUE_TERMINAL_RETENTION_INDEX_NAME
             + " WHERE state='pending' AND (defer_until IS NULL OR defer_until<=?)", (audit_short_day,)),
            (lane_queue.QUEUE_BLOCKED_EXPIRY_INDEX_NAME,
             "SELECT state,intent,COUNT(*),MIN(created_ts),MAX(created_ts) FROM lane_queue INDEXED BY "
             + lane_queue.QUEUE_BLOCKED_EXPIRY_INDEX_NAME
             + " WHERE state IN ('pending','leased') AND (state='pending' OR lease_until<?) "
             "AND ((deadline_ts IS NOT NULL AND deadline_ts<?) OR created_ts<?) "
             "GROUP BY state,intent ORDER BY state,intent", (audit_short_day,) * 3),
            (lane_queue.QUEUE_BLOCKED_EXPIRY_INDEX_NAME,
             "SELECT state,intent,COUNT(*),MIN(COALESCE(terminal_ts,created_ts)),"
             "MAX(COALESCE(terminal_ts,created_ts)) FROM lane_queue INDEXED BY "
             + lane_queue.QUEUE_BLOCKED_EXPIRY_INDEX_NAME
             + " WHERE state IN ('done','failed','retired') AND COALESCE(terminal_ts,created_ts)<? "
             "GROUP BY state,intent ORDER BY state,intent", (audit_short_day,)),
            ("SCAN lane_queue", "SELECT COUNT(*) FROM lane_queue " + lane_queue.QUEUE_STATUS_SCAN_HINT_SQL
             + " WHERE state IN ('done','failed','retired') AND COALESCE(terminal_ts,created_ts)<?",
             (audit_short_day,)),
        )
        for expected_plan, status_sql, status_arguments in legacy_status_reads:
            status_plan = " | ".join(row[3] for row in queue_connection.execute(
                "EXPLAIN QUERY PLAN " + status_sql, status_arguments))
            assert expected_plan in status_plan, (expected_plan, status_plan)
            status_visits = measure_sql_index_audit_rows_visited(queue_connection, status_sql, status_arguments)
            assert status_visits <= audit_queue_rows, (expected_plan, status_visits)
        audit_queued_batch_sql = ("SELECT id FROM lane_queue WHERE state='queued_batch' ORDER BY "
                     + lane_queue.QUEUE_BATCH_ORDER_SQL + " LIMIT ?")
        audit_queued_batch_plan = " | ".join(row[3] for row in queue_connection.execute(
            "EXPLAIN QUERY PLAN " + audit_queued_batch_sql, (audit_result_cap,)))
        assert "lane_queue_pick" in audit_queued_batch_plan and "USE TEMP B-TREE" not in audit_queued_batch_plan, audit_queued_batch_plan
        queue_connection.execute(
            "UPDATE lane_queue SET state='queued_batch' WHERE id IN "
            "(SELECT id FROM lane_queue ORDER BY id LIMIT ?)",
            (SQL_INDEX_AUDIT_QUEUE_BATCH_ROWS,))
        queued_batch_rows = queue_connection.execute(
            "SELECT id,priority FROM lane_queue WHERE state='queued_batch' ORDER BY "
            + lane_queue.QUEUE_BATCH_ORDER_SQL + " LIMIT ?", (audit_result_cap,)).fetchall()
        all_batch_rows = queue_connection.execute(
            "SELECT id,priority FROM lane_queue WHERE state='queued_batch'").fetchall()
        assert queued_batch_rows == sorted(all_batch_rows, key=lambda row: (-row[1], row[0]))[:audit_result_cap]
        deadline_where = " WHERE state IN ('leased','pending') AND deadline_ts IS NOT NULL AND deadline_ts<=?"
        deadline_arguments = (audit_short_day,)
        deadline_hint = lane_queue.queue_deadline_expiration_index_hint(queue_connection)
        deadline_select = "SELECT id FROM lane_queue " + deadline_hint + deadline_where
        deadline_plan = " | ".join(row[3] for row in queue_connection.execute(
            "EXPLAIN QUERY PLAN " + deadline_select, deadline_arguments))
        assert "lane_queue_state_deadline" in deadline_plan, deadline_plan
        deadline_update = "UPDATE lane_queue " + deadline_hint + " SET state='failed'" + deadline_where
        update_plan = " | ".join(row[3] for row in queue_connection.execute(
            "EXPLAIN QUERY PLAN " + deadline_update, deadline_arguments))
        assert "lane_queue_state_deadline" in update_plan, update_plan
        assert measure_sql_index_audit_rows_visited(queue_connection, deadline_select, deadline_arguments) == len(
            queue_connection.execute(deadline_select, deadline_arguments).fetchall())
        deadline_index_name, deadline_index_sql = lane_queue.QUEUE_DEADLINE_SEARCH_INDEX_DEFINITION
        queue_connection.execute("DROP INDEX " + deadline_index_name)
        missing_hint = lane_queue.queue_deadline_expiration_index_hint(queue_connection)
        assert missing_hint == "NOT INDEXED", missing_hint
        missing_select = "SELECT id FROM lane_queue " + missing_hint + deadline_where
        missing_plan = " | ".join(row[3] for row in queue_connection.execute(
            "EXPLAIN QUERY PLAN " + missing_select, deadline_arguments))
        assert "SCAN lane_queue" in missing_plan, missing_plan
        missing_update = "UPDATE lane_queue " + missing_hint + " SET state='failed'" + deadline_where
        missing_update_plan = " | ".join(row[3] for row in queue_connection.execute(
            "EXPLAIN QUERY PLAN " + missing_update, deadline_arguments))
        assert "SCAN lane_queue" in missing_update_plan, missing_update_plan
        assert measure_sql_index_audit_rows_visited(queue_connection, missing_select,
                                                    deadline_arguments) == audit_queue_rows
        install_search_index_if_needed(queue_connection, deadline_index_name, deadline_index_sql)
        queue_connection.execute("UPDATE lane_queue SET fingerprint=?,gate_sig=? WHERE id=?",
                                 (audit_rare_text, audit_rare_text, audit_queue_rows))
        enqueue_sql = extract_index_audit_execute_sql(
            lane_queue.enqueue_queue_claims, "SELECT id,state,claim_tokens,has_plain_submitter")
        enqueue_arguments = (audit_rare_text, audit_rare_text)
        enqueue_plan = " | ".join(row[3] for row in queue_connection.execute(
            "EXPLAIN QUERY PLAN " + enqueue_sql, enqueue_arguments))
        assert "USING INDEX lane_queue_fingerprint (fingerprint=?)" in enqueue_plan, enqueue_plan
        assert measure_sql_index_audit_rows_visited(queue_connection, enqueue_sql,
                                                    enqueue_arguments) == 1
        dedup_sql = extract_index_audit_execute_sql(
            lane_queue.dedup_pending_against_done, "UPDATE lane_queue SET ")
        dedup_plan = " | ".join(row[3] for row in queue_connection.execute(
            "EXPLAIN QUERY PLAN " + dedup_sql, (audit_start_day, audit_start_day)))
        assert dedup_plan.count("USING INDEX lane_queue_fingerprint (fingerprint=?)") == 2, dedup_plan


def write_calls_while_index_audit_runs(path, start, outcome):
    """A separate process exercises ordinary committed ledger writes during DDL."""
    start.wait()
    written = 0
    try:
        with sqlite3.connect(path, timeout=INDEX_AUDIT_WRITER_BUSY_TIMEOUT_SECONDS) as writer:
            for number in range(INDEX_AUDIT_WRITER_ROWS):
                writer.execute("INSERT INTO calls(id,ts,model,intent,provider,project) VALUES(?,?,?,?,?,?)",
                               (f"writer-{number}", "2026-06-01T12:00:00+00:00", "writer", "writer", "writer", "writer"))
                writer.commit()
                written += 1
        outcome.put((written, None))
    except Exception as error:
        outcome.put((written, str(error)))


def test_existing_ledger_search_indexes_recover_under_background_owner():
    from spendguard.manage.token_operations import lane_queue
    from spendguard.store.money_ledger import schema_indexes

    expected = {"idx_calls_ts", "idx_calls_ts_recent", "idx_calls_model_recent", "idx_calls_provider_recent",
                "idx_calls_intent", "idx_calls_intent_recent", "idx_calls_intent_model_usage",
                "idx_calls_project_recent"}
    queue_expected = {"lane_queue_pick", "lane_queue_pick_sla", "lane_queue_intent_pick", "lane_queue_state_deadline",
                      "lane_queue_state_lease_until"}
    with sqlite3.connect(config.db_path()) as migration_connection:
        fresh_index_sql = {row[0]: row[1] for row in migration_connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='index' AND tbl_name='calls'")}
        for name in expected:
            migration_connection.execute(f"DROP INDEX IF EXISTS {name}")
        migration_connection.execute("CREATE INDEX idx_calls_ts_recent ON calls(ts)")
        migration_connection.execute("CREATE INDEX idx_calls_intent ON calls(intent)")
        migration_connection.set_progress_handler(lambda: 1, 1_000)
        try:
            definition = next(definition for name, definition in schema_indexes.CALL_SEARCH_INDEX_DEFINITIONS
                              if name == "idx_calls_ts_recent")
            try:
                schema_indexes.install_search_index_if_needed(migration_connection, "idx_calls_ts_recent", definition)
            except sqlite3.OperationalError as error:
                assert error.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT
            else:
                raise AssertionError("interrupted index build unexpectedly completed")
        finally:
            migration_connection.set_progress_handler(None, 0)
        assert migration_connection.execute("SELECT sql FROM sqlite_master WHERE name='idx_calls_ts_recent'").fetchone()[0].endswith("ON calls(ts)")
    with sqlite3.connect(config.lane_queue_db_path()) as queue_migration_connection:
        fresh_queue_index_sql = {row[0]: row[1] for row in queue_migration_connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='index' AND tbl_name='lane_queue'")}
        for name in queue_expected:
            queue_migration_connection.execute(f"DROP INDEX IF EXISTS {name}")
        queue_migration_connection.execute("CREATE INDEX lane_queue_pick ON lane_queue(state, priority DESC, id)")
    process_context = multiprocessing.get_context("fork")
    start, outcome = process_context.Event(), process_context.Queue()
    writer = process_context.Process(target=write_calls_while_index_audit_runs,
                                     args=(config.db_path(), start, outcome))
    writer.start()
    installer = schema_indexes.install_search_index_if_needed

    def signal_then_install(connection, name, definition):
        start.set()
        return installer(connection, name, definition)

    try:
        with mock.patch.object(schema_indexes, "install_search_index_if_needed", side_effect=signal_then_install):
            for _pass in range(len(expected) + len(queue_expected)):
                lane_queue.run_queue_background_maintenance(deadline_at=time.monotonic() + INDEX_AUDIT_OWNER_BUDGET_SECONDS)
                with sqlite3.connect(config.db_path()) as check_connection:
                    names = {row[1] for row in check_connection.execute("PRAGMA index_list(calls)")}
                with sqlite3.connect(config.lane_queue_db_path()) as check_queue_connection:
                    queue_names = {row[1] for row in check_queue_connection.execute("PRAGMA index_list(lane_queue)")}
                if expected <= names and queue_expected <= queue_names:
                    break
    finally:
        start.set()
        writer.join(timeout=INDEX_AUDIT_OWNER_BUDGET_SECONDS)
    assert writer.exitcode == 0, writer.exitcode
    written, error = outcome.get_nowait()
    assert error is None and written == INDEX_AUDIT_WRITER_ROWS, (written, error)
    with sqlite3.connect(config.db_path()) as final_connection:
        assert fresh_index_sql == {row[0]: row[1] for row in final_connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='index' AND tbl_name='calls'")}
        assert final_connection.execute("SELECT count(*) FROM calls WHERE id LIKE 'writer-%'").fetchone()[0] == written
    with sqlite3.connect(config.lane_queue_db_path()) as final_queue_connection:
        assert fresh_queue_index_sql == {row[0]: row[1] for row in final_queue_connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='index' AND tbl_name='lane_queue'")}


def test_recent_call_seek_preserves_generated_timestamp_order():
    from spendguard.store.spend_search import ledger_read
    from spendguard.store.spend_search.call_time_boundary import ledger_nullable_call_time_predicate

    start_day = datetime.date(2026, 1, 1)
    spellings = ("{day}", "{day}T00:00:00", "{day}T00:00:00Z", "{day}T00:00:00+00:00",
                 "{day}T12:00:00", "{day}T12:00:00+00:00", "{day}T12:00:00-07:00")
    with sqlite3.connect(":memory:") as mixed_connection:
        mixed_connection.execute("CREATE TABLE mixed_calls(id TEXT PRIMARY KEY, ts TEXT)")
        for day_offset in range(6):
            day = (start_day + datetime.timedelta(days=day_offset)).isoformat()
            for shape in spellings:
                timestamp = shape.format(day=day)
                for tie in range(2):
                    mixed_connection.execute("INSERT INTO mixed_calls(id,ts) VALUES(?,?)",
                                             (f"{day_offset}-{shape}-{tie}", timestamp))
        captured = []
        def capture_timestamp_audit_request(request, *_args, **_kwargs):
            captured.append(request)
            return ()
        for day_offset in range(6):
            day = (start_day + datetime.timedelta(days=day_offset)).isoformat()
            for bound in (day, day + "T00:00:00", day + "T00:00:00Z", day + "T00:00:00+00:00",
                          day + "T12:00:00"):
                normalized = ledger_read.normalize_ledger_time_bound(bound, "since")
                old_fragment, old_parameters = ledger_nullable_call_time_predicate("ts", normalized, ">=")
                for limit in (1, 3, 100):
                    with mock.patch.object(ledger_read, "_read_call_rows_with_disclosure", side_effect=capture_timestamp_audit_request):
                        ledger_read.read_recent_calls(since=bound, limit=limit)
                    request = captured.pop()
                    order = " ORDER BY ts DESC,id LIMIT ?"
                    old_rows = mixed_connection.execute("SELECT id,ts FROM mixed_calls WHERE " + old_fragment + order,
                                                        (*old_parameters, limit)).fetchall()
                    new_rows = mixed_connection.execute("SELECT id,ts FROM mixed_calls WHERE " + request.where_sql + order,
                                                        (*request.parameters, limit)).fetchall()
                    assert new_rows == old_rows, (bound, limit, new_rows, old_rows)

if __name__ == "__main__":
    test_sql_index_audit_counts_scanned_and_discarded_rows()
    test_optional_call_intent_hint_respects_snapshot_schema()
    test_advisor_evidence_order_survives_scan_direction()
    test_calibration_actual_order_survives_scan_direction()
    test_calibration_call_order_avoids_full_corpus_sort()
    test_indexed_runtime_call_and_queue_queries()
    test_existing_ledger_search_indexes_recover_under_background_owner()
    test_recent_call_seek_preserves_generated_timestamp_order()
    print(("[OK]" if not fails else "[FAIL]") + " sql index audit: %d failure(s)" % len(fails))
    sys.exit(1 if fails else 0)
