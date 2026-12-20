"""Structural guard for the enumerated served ledger connection and scope graph."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-request-ledger-read-bounds-")
import ast
import copy
import pathlib
import unittest

REQUEST_LEDGER_SOURCE_ROOT = pathlib.Path(__file__).resolve().parents[1] / "src" / "spendguard"
REQUEST_LEDGER_READER_MODULES = (
    "mcp_server", "receipt", "receipt_tally", "budget", "ledger", "guard", "lane_quota_cost",
    "lane_bandit", "intent_model_prior", "provider_tokens", "reliability", "bulkgate",
    "callio", "learn", "models", "best_value", "calibrate", "semcache", "batch_tracker",
)
REQUEST_LEDGER_OFFLINE_CONNECTION_FUNCTIONS = {("budget", "snapshot")}
REQUEST_LEDGER_MOVED_MODULE_PATHS = {
    "mcp_server": ("interface", "mcp_server.py"),
    "budget": ("manage", "admission", "budget.py"),
    "bulkgate": ("manage", "admission", "bulkgate.py"),
    "lane_bandit": ("analyze", "learning", "lane_bandit.py"),
    "intent_model_prior": ("analyze", "learning", "intent_model_prior.py"),
    "learn": ("analyze", "learning", "learn.py"),
    "best_value": ("manage", "routing", "best_value.py"),
    "lane_quota_cost": ("analyze", "treasury", "lane_quota_cost.py"),
    "calibrate": ("analyze", "cost_estimation", "calibrate.py"),
    "batch_tracker": ("generate", "execution", "batch_tracker.py"),
    "callio": ("store", "call_corpus", "callio.py"),
    "codex_daemon": ("manage", "token_operations", "codex_daemon.py"),
    "codex_daemon_broker": ("manage", "token_operations", "codex_daemon_broker.py"),
    "config": ("store", "configuration", "config.py"),
    "ledger_connection": ("store", "configuration", "ledger_connection.py"),
    "ledger": ("store", "money_ledger", "ledger.py"),
    "ledger_read": ("store", "spend_search", "ledger_read.py"),
    "ledger_request_cursor": ("store", "spend_search", "ledger_request_cursor.py"),
    "models": ("store", "reference_data", "models.py"),
    "provider_tokens": ("analyze", "cost_estimation", "provider_tokens.py"),
    "receipt": ("analyze", "spend_reporting", "receipt.py"),
    "receipt_tally": ("analyze", "spend_reporting", "receipt_tally.py"),
    "semcache": ("manage", "admission", "semcache.py"),
    "guard": ("analyze", "measurement", "guard.py"),
    "reliability": ("analyze", "measurement", "reliability.py"),
}
REQUEST_LEDGER_REQUIRED_EDGES = {
    "ledger_read": {
        "_ledger_bounded_read_handle": ("open_ledger_connection", "closing", "set_progress_handler", "rollback", "__exit__"),
        "ledger_request_scope": ("cancel_ledger_request",),
    },
    "ledger_connection": {
        "open_ledger_connection": ("connect",),
        "managed_ledger_read_connection": ("open_ledger_connection", "closing", "notify"),
        "_dispatch_home_aligned_cursor_operation": ("dispatch_managed_request_cursor_step",),
        "_dispatch_home_aligned_cursor_shortcut": ("_dispatch_home_aligned_cursor_operation",),
        "set_authorizer": ("replace_managed_user_authorizer",),
    },
    "ledger_request_cursor": {
        "dispatch_managed_request_cursor_step": (
            "current_ledger_request_scope", "prepare_managed_statement_facts",
            "finish_managed_statement_facts", "set_progress_handler",
            "register_request_read_connection", "register_request_read_cursor",
            "dispose_managed_request_cursor"),
        "prepare_managed_statement_facts": ("set_authorizer",),
        "replace_managed_user_authorizer": ("set_authorizer", "clear"),
        "authorize_managed_statement_facts": ("user_authorizer",),
    },
    "mcp_server": {
        "handle": ("ledger_request_scope",),
        "_mcp_http_request_ledger_lifetime": ("ledger_request_scope", "cancel_ledger_request"),
    },
    "codex_daemon_broker": {
        "_serve_one": ("_run_broker_request_with_socket_owner",),
        "_run_broker_request_with_socket_owner": ("_broker_request_ledger_lifetime", "cancel_ledger_request"),
        "_broker_request_ledger_lifetime": ("ledger_request_scope",),
    },
    "codex_daemon": {"pool_run_warm": ("ledger_request_scope", "copy_context", "cancel_ledger_request")},
}


def _request_ledger_ast_callee(node):
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else None


def _assert_request_ledger_connection_graph(trees):
    """Check actual AST call edges and managed factory, never source substrings."""
    for module in REQUEST_LEDGER_READER_MODULES:
        tree = trees[module]
        sqlite_modules = {alias.asname or alias.name for node in ast.walk(tree)
                          if isinstance(node, ast.Import) for alias in node.names if alias.name == "sqlite3"}
        sqlite_connects = {alias.asname or alias.name for node in ast.walk(tree)
                           if isinstance(node, ast.ImportFrom) and node.module == "sqlite3"
                           for alias in node.names if alias.name == "connect"}
        excluded = {id(child) for definition in ast.walk(tree)
                    if isinstance(definition, ast.FunctionDef)
                    and (module, definition.name) in REQUEST_LEDGER_OFFLINE_CONNECTION_FUNCTIONS
                    for child in ast.walk(definition)}
        for node in ast.walk(tree):
            if id(node) in excluded:
                continue
            if not isinstance(node, ast.Call):
                continue
            direct_connect = isinstance(node.func, ast.Name) and node.func.id in sqlite_connects
            module_connect = (isinstance(node.func, ast.Attribute) and node.func.attr == "connect"
                              and isinstance(node.func.value, ast.Name) and node.func.value.id in sqlite_modules)
            assert not (direct_connect or module_connect), (module, node.lineno, "unmanaged request ledger read")
    for module, required_functions in REQUEST_LEDGER_REQUIRED_EDGES.items():
        definitions = {node.name: node for node in ast.walk(trees[module])
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for function, required_callees in required_functions.items():
            calls = {_request_ledger_ast_callee(node.func) for node in ast.walk(definitions[function])
                     if isinstance(node, ast.Call)}
            assert set(required_callees) <= calls, (module, function, set(required_callees) - calls)
    config_open = next(node for node in ast.walk(trees["ledger_connection"])
                       if isinstance(node, ast.FunctionDef) and node.name == "open_ledger_connection")
    connections = [node for node in ast.walk(config_open) if isinstance(node, ast.Call)
                   and _request_ledger_ast_callee(node.func) == "connect"]
    assert connections
    for call in connections:
        assert any(keyword.arg == "factory" and isinstance(keyword.value, ast.Name)
                   and keyword.value.id == "_CountedLedgerConnection" for keyword in call.keywords), "unguarded factory"


class RequestLedgerReadBoundsGraphGuards(unittest.TestCase):
    def test_request_ledger_read_graph_and_unbounded_mutation(self):
        modules = set(REQUEST_LEDGER_READER_MODULES) | set(REQUEST_LEDGER_REQUIRED_EDGES)
        trees = {
            module: ast.parse(
                (
                    REQUEST_LEDGER_SOURCE_ROOT.joinpath(*REQUEST_LEDGER_MOVED_MODULE_PATHS[module])
                    if module in REQUEST_LEDGER_MOVED_MODULE_PATHS
                    else REQUEST_LEDGER_SOURCE_ROOT / (module + ".py")
                ).read_text()
            )
            for module in modules
        }
        _assert_request_ledger_connection_graph(trees)
        # A missing coordinator or native reset must be rejected even when the
        # remaining managed-reader graph is unchanged.
        parser_edges = (
            ("ledger_request_cursor", "dispatch_managed_request_cursor_step", "prepare_managed_statement_facts"),
            ("ledger_request_cursor", "prepare_managed_statement_facts", "set_authorizer"),
            ("ledger_connection", "set_authorizer", "replace_managed_user_authorizer"),
        )
        for module, function, callee in parser_edges:
            altered_trees = copy.deepcopy(trees)
            definition = next(node for node in ast.walk(altered_trees[module])
                              if isinstance(node, ast.FunctionDef) and node.name == function)
            for node in ast.walk(definition):
                if isinstance(node, ast.Call) and _request_ledger_ast_callee(node.func) == callee:
                    node.func = ast.Name(id="missing_managed_parser_edge", ctx=ast.Load())
            with self.subTest(module=module, function=function, callee=callee):
                with self.assertRaises(AssertionError):
                    _assert_request_ledger_connection_graph(altered_trees)
        # Reintroduce the exact historical bypass as an AST mutation in a served
        # reader; the same production-graph assertion must reject it. The ledger
        # read now lives in receipt_tally (receipt is a pure re-export facade with
        # no sqlite3 import), so the bypass is injected where it would actually land.
        mutation = ast.parse("sqlite3.connect(ledger_path)").body[0]
        trees["receipt_tally"].body.append(mutation)
        with self.assertRaises(AssertionError):
            _assert_request_ledger_connection_graph(trees)


if __name__ == "__main__":
    unittest.main()
