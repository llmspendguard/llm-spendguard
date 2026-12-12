"""The output CONTRACT — a bulk run must be authorized by a test that checked the output, on the real data.

WHAT WAS WRONG. `test_job`'s verifier was optional and `verify_fn=None` recorded `verified=1` ("None → trust
that it ran"). So a full paid batch could be authorized by a sample that proved only that the API returned
something. Same shape as every other bug this session: a check that records DONE rather than CORRECT.

The failure that actually costs money is not item 1 failing — you would see that. It is item 1 parsing, item
400 arriving with a sentence before the JSON, and nothing saying a word until the batch is paid for. So the
contract is checked against EVERY item of the sample, and output that only parses after stripping a fence is
counted separately as `salvaged` rather than waved through.

FORMAT, NOT MEANING — pinned here: this module decides whether output parses into the declared shape (mechanical,
determined by the bytes). Whether an answer is CORRECT stays with the agentic quality path.

Invariants:
  • no contract and no verifier → UNVERIFIED, never "verified";
  • every item is checked, not just the first;
  • salvaged ≠ clean;
  • a changed contract, or a test on different data, expires the authorization;
  • the block message says WHICH of those failed.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-output-contract-")
import os, sys, tempfile

# Set UNCONDITIONALLY, before any spendguard import: under test_runner.py the isolation flag is already set, so
# anything inside the self-isolation block below would silently not apply and the gate would run in `warn` mode
# — the tests would then pass for the wrong reason. (Same trap documented in tests/test_receipt.py.)
os.environ["SPENDGUARD_ENFORCE"] = "block"              # exercise the real gate, not the roll-out grace period
os.environ["SPENDGUARD_REQUIRE_EVAL"] = "0"             # this file tests the contract/data-signature freshness layer;
                                                        # the EVAL checkpoint has its own test_lifecycle_eval_gate.py

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-contract-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

import builtins, contextlib, inspect, io, socket, sqlite3, urllib.request
from unittest.mock import patch
from spendguard import output_contract as oc, bulkgate

failures = 0
def check(label, cond, extra=""):
    global failures
    ok = bool(cond)
    if not ok:
        failures += 1
    print(f"  [{'OK' if ok else 'FAIL'}] {label}{('  — ' + extra) if extra and not ok else ''}")


GOOD = '{"patient_id": "p1", "findings": ["a"]}'
FENCED = '```json\n{"patient_id": "p2", "findings": []}\n```'
PREAMBLE = 'Here is the JSON you asked for:\n{"patient_id": "p3", "findings": []}'
MISSING = '{"patient_id": "p4"}'
PROSE = 'I was unable to read this page.'
KEYS = ["patient_id", "findings"]

print("-- required keys: the cheapest useful contract --")
r = oc.check_items_against_contract([GOOD, GOOD], KEYS)
check("clean output is clean", r.clean and r.parsed == 2 and r.failed == 0)
r = oc.check_items_against_contract([GOOD, MISSING], KEYS)
check("a missing key FAILS, and names the key", r.failed == 1 and r.first_failure == "missing key(s): findings", r.first_failure)
r = oc.check_items_against_contract([GOOD, PROSE], KEYS)
check("prose instead of JSON fails with a readable reason", r.failed == 1 and r.first_failure == "ValueError: not JSON (and no JSON found inside a fence or braces)",
      r.first_failure)

print("-- salvaged output is NOT clean (this is the item-400 failure) --")
r = oc.check_items_against_contract([GOOD, FENCED], KEYS)
check("a code fence parses but is counted as salvaged", r.parsed == 2 and r.salvaged == 1)
check("…and salvaged is therefore NOT clean", r.clean is False)
r = oc.check_items_against_contract([GOOD, PREAMBLE], KEYS)
check("a prose preamble is salvaged too", r.salvaged == 1)
check("the summary tells the operator what to do about it", oc.check_items_against_contract([FENCED], KEYS).summary() ==
      "1/1 parsed · 1 salvaged (fence/preamble — downstream parser may not cope)")

print("-- EVERY item is checked, not just the first --")
big = [GOOD] * 399 + [MISSING]
r = oc.check_items_against_contract(big, KEYS)
check("a failure at item 400 of 400 is caught", r.failed == 1 and r.failures[0]["index"] == 399)
check("the counts add up", r.parsed + r.failed == 400)

print("-- the other contract forms --")
check("'json' accepts any parseable JSON", oc.check_items_against_contract([GOOD, '[]'], "json").clean)
check("'json' still rejects prose", oc.check_items_against_contract([PROSE], "json").failed == 1)
schema = {"type": "object", "required": ["n"], "properties": {"n": {"type": "number"}}}
check("schema: type mismatch fails and names the path",
      oc.check_items_against_contract(['{"n": "seven"}'], schema).first_failure == "ValueError: $.n: expected number, got str")
check("schema: a boolean is not a number (the classic JSON trap)",
      oc.check_items_against_contract(['{"n": true}'], schema).failed == 1)
check("schema: correct types pass", oc.check_items_against_contract(['{"n": 7}'], schema).clean)
check("callable: False means fail", oc.check_items_against_contract([{"score": 0}], lambda i: i["score"] > 0).failed == 1)
check("callable: a raise is a failure, not a crash",
      oc.check_items_against_contract([{}], lambda i: i["missing"]).failed == 1)

calls = []
oc.check_items_against_contract([1, 2, 3], lambda i: calls.append(i) or True)
check("a callable verifier runs ONCE per item (may be expensive/stateful)", len(calls) == 3, str(len(calls)))

print("-- a MALFORMED contract fails CLEAN, never an opaque hashing crash (a rare caller-authored bug) --")
# A `required`/`nonempty` entry must be a JSON object KEY, i.e. a string. A caller that passed a non-string (a nested
# list — required:[["patient_id"]]) made _check_schema hash it as a dict key and raised the opaque
# 'TypeError: cannot use list as a dict key', which check_item caught and filed as a schema_violation — discarding a
# COMPLETE, already-billed model answer. (This is a rare, separate trigger of that error message; the ACTUAL
# healiom-investor-score $0.10 loss was a valid UNION type — see the union block below, the real root.)
BADREQ = {"type": "object", "required": [["patient_id"]]}                 # a list where a key STRING belongs
BADNE = {"type": "object", "required": ["patient_id"], "nonempty": [["findings"]]}
rbad = oc.check_items_against_contract([GOOD], BADREQ)
check("a malformed 'required' fails as a CONTRACT error, named as such", rbad.failed == 1
      and rbad.first_failure == "ValueError: $: malformed contract — 'required' entry must be a string key, got list (['patient_id'])", rbad.first_failure)
check("…and the reason NEVER leaks the raw hashing TypeError (no 'unhashable' / 'dict key')",
      rbad.first_failure == "ValueError: $: malformed contract — 'required' entry must be a string key, got list (['patient_id'])", rbad.first_failure)
check("a malformed 'nonempty' is caught the same clean way",
      oc.check_items_against_contract([GOOD], BADNE).first_failure == "ValueError: $: malformed contract — 'nonempty' entry must be a string key, got list (['findings'])")
# wellformed_contract: the $0 pre-call detector the adapters preflight uses to refuse a bad schema BEFORE billing.
_nested = {"type": "object", "properties": {"issues": {"type": "array",
           "items": {"type": "object", "required": [["id"]]}}}}
check("wellformed_contract flags a non-string 'required' entry, with the path",
      oc.wellformed_contract(BADREQ) == "$: 'required' entry must be a string key, got list (['patient_id'])")
check("wellformed_contract flags it nested under properties/items", oc.wellformed_contract(_nested) == "$.issues[]: 'required' entry must be a string key, got list (['id'])")
check("wellformed_contract flags a non-LIST 'required' (a bare str, not a list of keys)",
      oc.wellformed_contract({"required": "patient_id"}) == "$: 'required' must be a list of string keys, got str")
check("a WELL-FORMED schema passes wellformed_contract (returns None)", oc.wellformed_contract(schema) is None)
check("non-dict contracts ('json' / key-list / callable) are well-formed by construction",
      oc.wellformed_contract("json") is None and oc.wellformed_contract(KEYS) is None
      and oc.wellformed_contract(lambda i: True) is None)

print("-- a UNION type ('type': [..]) is VALID JSON Schema and must VALIDATE, not crash (the real healiom-investor-score bug) --")
# The LIVE crash: a schema field `"type": ["number", "null"]` (an optional number — the commonest nullable idiom) made
# _check_schema do _JSON_TYPES.get(<list>), hashing a list as a dict key → 'TypeError: cannot use list as a dict key',
# so a COMPLETE, already-billed $0.10 model answer was discarded as a schema_violation. A union is well-formed and must
# be ACCEPTED when the value matches ANY member. (This is the actual root; the malformed-required case above is a
# separate, rarer trigger of the same error message — do not confuse them.)
UNION = {"type": "object", "properties": {"n": {"type": ["number", "null"]}}}
check("a null in a number|null union PASSES", oc.check_items_against_contract(['{"n": null}'], UNION).clean)
check("a number in a number|null union PASSES", oc.check_items_against_contract(['{"n": 7}'], UNION).clean)
runion = oc.check_items_against_contract(['{"n": "seven"}'], UNION)
check("a WRONG type in a union fails CLEAN (names the union), never a hashing crash",
      runion.failed == 1 and runion.first_failure == "ValueError: $.n: expected ['number', 'null'], got str", runion.first_failure)
check("bool is NOT a number even inside a numeric union (the bool-is-int gotcha holds)",
      oc.check_items_against_contract(['{"n": true}'], UNION).failed == 1)
check("a union that explicitly lists 'boolean' DOES accept true",
      oc.check_items_against_contract(['{"n": true}'],
          {"type": "object", "properties": {"n": {"type": ["boolean", "null"]}}}).clean)
check("an unknown type name INSIDE a union still raises a clear 'unknown type'",
      oc.check_items_against_contract(['{"n": 1}'],
          {"type": "object", "properties": {"n": {"type": ["number", "bogus"]}}}).first_failure == "ValueError: $.n: unknown type 'bogus' in contract")

print("-- VALUE CONSTRAINTS are enforced LOCALLY (a $0-lane reply held to the SAME declared limits its metered twin gets) --")
# The gap this closes: _check_schema validated type/required/nonempty but SILENTLY passed enum / range / extra-key
# violations — so a lane could return tier:"T9" or seed_fit:150 (a DECLARED violation) as "shape ok". Each check below
# is a mechanical FORMAT test (in the set / within the bound / no undeclared key), never a judgement about meaning.
ENUM = {"type": "string", "enum": ["T1", "T2", "T3", "T4"]}
check("enum: a valid value passes", oc.check_items_against_contract(['"T2"'], ENUM).clean)
check("enum: a value OUTSIDE the set now FAILS (was silently ok)",
      oc.check_items_against_contract(['"T9"'], ENUM).first_failure ==
      "ValueError: $: 'T9' is not one of the 4 allowed enum values")
BND = {"type": "object", "properties": {"n": {"type": "integer", "minimum": 0, "maximum": 100}}}
check("numeric: in-range passes", oc.check_items_against_contract(['{"n": 50}'], BND).clean)
check("numeric: above the maximum FAILS", oc.check_items_against_contract(['{"n": 150}'], BND).first_failure ==
      "ValueError: $.n: 150 is above maximum 100")
check("numeric: below the minimum FAILS", oc.check_items_against_contract(['{"n": -1}'], BND).first_failure ==
      "ValueError: $.n: -1 is below minimum 0")
AP = {"type": "object", "additionalProperties": False, "properties": {"a": {"type": "integer"}}}
check("additionalProperties:false: declared-only keys pass", oc.check_items_against_contract(['{"a": 1}'], AP).clean)
check("additionalProperties:false: an undeclared key now FAILS",
      oc.check_items_against_contract(['{"a": 1, "b": 2}'], AP).first_failure ==
      "ValueError: $: unexpected property ['b'] (additionalProperties is false)")
ARR = {"type": "object", "properties": {"m": {"type": "array", "items": {"type": "integer"}, "minItems": 2}}}
check("array minItems: too few items FAILS", oc.check_items_against_contract(['{"m": [1]}'], ARR).first_failure ==
      "ValueError: $.m: 1 items < minItems 2")
check("const: the wrong value FAILS and the right value passes",
      oc.check_items_against_contract(['"x"'], {"const": "y"}).first_failure ==
      "ValueError: $: expected the constant 'y', got 'x'"
      and oc.check_items_against_contract(['"y"'], {"const": "y"}).clean)
check("needs_enforcement routes a COMBINATOR (anyOf) the lane can't validate to the metered strict path",
      oc.needs_enforcement({"anyOf": [{"type": "string"}, {"type": "null"}]}))
check("needs_enforcement keeps a plain enum LENIENT (the lane CAN validate enum locally now)",
      not oc.needs_enforcement({"type": "string", "enum": ["a", "b"]}))

print("-- identity: a changed contract must expire the authorization --")
check("the same contract hashes the same", oc.contract_hash(KEYS) == oc.contract_hash(list(reversed(KEYS))))
check("a different contract hashes differently", oc.contract_hash(KEYS) != oc.contract_hash(KEYS + ["extra"]))
check("a contract is described legibly for the ledger", oc.describe(KEYS) == "keys:findings,patient_id")
check("no contract → empty identity, not a fake one", oc.contract_hash(None) == "")

print("-- data signature: the inputs are fingerprinted, never stored --")
a, b = oc.data_signature(["page1", "page2"]), oc.data_signature(["page1", "page3"])
check("different data → different signature", a != b)
check("same data → same signature", a == oc.data_signature(["page1", "page2"]))
check("no data → empty, not a hash of nothing", oc.data_signature([]) == "")
check("the raw data never appears in the signature", "page1" not in a)
with patch.object(builtins, "open", side_effect=AssertionError("output_contract attempted file I/O")) as file_io, \
     patch.object(socket, "socket", side_effect=AssertionError("output_contract attempted network I/O")) as network_io, \
     patch.object(sqlite3, "connect", side_effect=AssertionError("output_contract attempted database I/O")) as database_io, \
     patch.object(urllib.request, "urlopen", side_effect=AssertionError("output_contract attempted URL I/O")) as url_io:
    pure_result = oc.check_items_against_contract([GOOD], KEYS)
    oc.describe(KEYS)
    oc.contract_hash(KEYS)
    oc.as_obj_lenient(GOOD)
    oc.needs_enforcement(schema)
    oc.wellformed_contract(schema)
    oc.check_item(GOOD, schema)
    oc.check_envelope('{"results": [{"id": "p1"}]}', ["p1"])
    oc.data_signature([GOOD])
check("contract validation succeeds without I/O", pure_result.clean)
check("contract operations do not open files", not file_io.called)
check("contract operations do not open sockets", not network_io.called)
check("contract operations do not connect to databases", not database_io.called)
check("contract operations do not open URLs", not url_io.called)

print("-- THE FIX: no contract and no verifier is UNVERIFIED, not verified --")
SIG = "test-sig-1"
bulkgate.record_estimate(SIG, "test-model", 10.0, 500)
buf = io.StringIO()
with contextlib.redirect_stderr(buf):
    bulkgate.test_job(SIG, lambda n: [GOOD] * n, n=3)
st = bulkgate.gate_status(SIG)
check("a test with nothing checking it is recorded UNVERIFIED", st["verified"] is False)
check("…so it does NOT authorize a bulk run", st["fresh"] is False)
check("and it says so on stderr", buf.getvalue() ==
      "[bulkgate] test for test-sig-1 recorded UNVERIFIED — no contract and no verify_fn, so nothing checked "
      "the output. Pass contract=[...keys] / a schema / a callable to authorize a bulk run.\n")
check("the reason is legible", st["reason"] == "the sample output did NOT match the declared contract", st["reason"])

print("-- a contract-checked test DOES authorize, and records the evidence --")
bulkgate.test_job(SIG, lambda n: [GOOD] * n, n=3, contract=KEYS, items=["p1", "p2", "p3"])
st = bulkgate.gate_status(SIG, contract=KEYS, data_sig=oc.data_signature(["p1", "p2", "p3"]))
check("verified", st["verified"] is True)
check("fresh → authorized", st["fresh"] is True)
check("the ledger records what was checked", st["contract"] == "keys:findings,patient_id")
check("…and how the sample did", st["parsed"] == 3 and st["failed"] == 0)
check("check_bulk passes", bulkgate.check_bulk(SIG, "test-model", 500, 10.0,
                                               contract=KEYS, data_sig=oc.data_signature(["p1", "p2", "p3"])) == "pass")

print("-- a CHANGED contract expires it (tested v1, ran v2) --")
st2 = bulkgate.gate_status(SIG, contract=KEYS + ["diagnosis"])
check("a widened contract is no longer fresh", st2["fresh"] is False)
check("and the reason names the contract change", st2["contract_match"] is False and
      st2["reason"] == "the output contract CHANGED since the test", st2["reason"])
try:
    bulkgate.check_bulk(SIG, "test-model", 500, 10.0, contract=KEYS + ["diagnosis"])
    blocked = False
except bulkgate.GateBlocked as e:
    blocked, msg = True, str(e)
check("check_bulk BLOCKS on the changed contract", blocked)
check("the block message says which check failed", blocked and msg ==
      "BLOCKED test-sig-1 (test-model): scale run of 500 (~$10.00) needs estimate+test+eval FIRST — "
      "the output contract CHANGED since the test (estimated=True tested=True contract-verified=True eval=n/a). "
      "Run estimate_job(sig, model, worst_case_usd, count), a <=25-item test_job(sig, run_fn, contract=[...], "
      "items=[...]), then eval_job(sig, bar='what a passing output looks like', sample=test_outputs), then re-run. "
      "Override (logged): GATE_FORCE=1.")

print("-- a test on DIFFERENT data expires it (three toy rows ≠ the corpus) --")
st3 = bulkgate.gate_status(SIG, contract=KEYS, data_sig=oc.data_signature(["real1", "real2"]))
check("different data → not fresh", st3["fresh"] is False)
check("and the reason names the data", st3["data_match"] is False and
      st3["reason"] == "the test ran on DIFFERENT data", st3["reason"])

print("-- a sample that FAILS the contract cannot authorize anything --")
SIG2 = "test-sig-2"
bulkgate.record_estimate(SIG2, "test-model", 10.0, 500)
buf = io.StringIO()
with contextlib.redirect_stderr(buf):
    bulkgate.test_job(SIG2, lambda n: [GOOD] * (n - 1) + [MISSING], n=3, contract=KEYS, items=["a", "b", "c"])
st = bulkgate.gate_status(SIG2, contract=KEYS)
check("verified=False when the sample failed", st["verified"] is False)
check("the failure detail is kept for the operator", st["failed"] == 1 and st["failure"] == "missing key(s): findings")
check("and it was reported at test time, not silently", buf.getvalue() ==
      "[bulkgate] test for test-sig-2 did NOT satisfy the contract: "
      "2/3 parsed · 1 FAILED: missing key(s): findings\n")
try:
    bulkgate.check_bulk(SIG2, "test-model", 500, 10.0, contract=KEYS)
    blocked2, msg2 = False, ""
except bulkgate.GateBlocked as e:
    blocked2, msg2 = True, str(e)
check("the bulk run is blocked", blocked2)
check("the message quotes the actual failure so it is actionable", blocked2 and msg2 ==
      "BLOCKED test-sig-2 (test-model): scale run of 500 (~$10.00) needs estimate+test+eval FIRST — "
      "the sample output did NOT match the declared contract (estimated=True tested=True contract-verified=False "
      "eval=n/a). Run estimate_job(sig, model, worst_case_usd, count), a <=25-item test_job(sig, run_fn, "
      "contract=[...], items=[...]), then eval_job(sig, bar='what a passing output looks like', "
      "sample=test_outputs), then re-run. The last sample FAILED the contract: 1/3 items — "
      "missing key(s): findings. Override (logged): GATE_FORCE=1.", msg2[:200])

print("-- salvaged-only output does not authorize either --")
SIG3 = "test-sig-3"
bulkgate.record_estimate(SIG3, "test-model", 10.0, 500)
with contextlib.redirect_stderr(io.StringIO()):
    bulkgate.test_job(SIG3, lambda n: [FENCED] * n, n=3, contract=KEYS, items=["a"])
st = bulkgate.gate_status(SIG3, contract=KEYS)
check("fenced-only output is not verified", st["verified"] is False)
check("the salvage count is recorded", st["salvaged"] == 3)

print("-- gated_batch carries the same discipline --")
SIG4 = "test-sig-4"
with bulkgate.gated_batch(SIG4, "test-model") as job:
    job_test_signature = inspect.signature(job.test)
    check("its .test takes a contract", job_test_signature.parameters["contract"].default is None)
    job.note_estimate(10.0, 500)
    job.test(3, lambda n: [GOOD] * n, contract=KEYS, items=["a", "b", "c"])
    job._contract = KEYS + ["diagnosis"]
    try:
        job.gated_submit(500, 10.0, lambda: "submitted")
        changed_contract_blocked = False
    except bulkgate.GateBlocked:
        changed_contract_blocked = True
check("its .run asserts the SAME contract it was tested with", changed_contract_blocked)
verify_calls = []
bulkgate.test_job("verify-fn-sig", lambda n: [GOOD] * n, n=1,
                  verify_fn=lambda output: verify_calls.append(output) or True)
check("legacy verify_fn still works (no forced migration)", len(verify_calls) == 1 and verify_calls[0] == [GOOD])

print("-- REALTIME gets the same check (a loop cannot be gated: the money goes call by call) --")
from spendguard import calls
buf = io.StringIO()
with contextlib.redirect_stderr(buf):
    with calls.context(intent="rt-extract", contract=KEYS):
        calls.check_output(GOOD)
        calls.check_output(GOOD)
        t_mid = calls.contract_tally()
        calls.check_output(MISSING)              # call 3 stops matching — the item-400 failure, live
        t_end = calls.contract_tally()
        warning_during_loop = buf.getvalue()
err = buf.getvalue()
check("clean calls are counted", t_mid["parsed"] == 2 and t_mid["failed"] == 0)
check("a failing call is counted", t_end["failed"] == 1)
check("it WARNS while the loop is still running (not at the end)", warning_during_loop ==
      "[spend_gate] CONTRACT FAILED on realtime call #3: missing key(s): findings — the loop is still "
      "spending; stop it or widen the contract.\n")
check("the warning names the call number and the reason",
      t_end["n"] == 3 and t_end["first"] == "missing key(s): findings", err[:160])
check("it says the loop is still spending", warning_during_loop ==
      "[spend_gate] CONTRACT FAILED on realtime call #3: missing key(s): findings — the loop is still "
      "spending; stop it or widen the contract.\n")
check("the flow receipt reports the contract", err == warning_during_loop +
      "spendguard ▸ contract [rt-extract]: 2/3 parsed · 1 FAILED — first: missing key(s): findings\n", err[-200:])

print("-- and a realtime flow with NO contract is unaffected (opt-in, zero cost) --")
buf2 = io.StringIO()
with contextlib.redirect_stderr(buf2):
    with calls.context(intent="plain"):
        calls.check_output(PROSE)                # would fail any contract; none declared → nothing happens
check("no contract declared → no contract output at all", buf2.getvalue() == "")
check("check_output is a no-op without a contract", calls.contract_tally() == {})

print("-- a broken contract cannot break the caller's loop --")
with contextlib.redirect_stderr(io.StringIO()):
    with calls.context(intent="boom", contract=lambda item: 1 / 0):
        calls.check_output(GOOD)                 # raises inside the contract
check("a raising contract does not propagate", True)

print(f"\n{'[FAIL]' if failures else 'OK'} test_output_contract: {failures} failure(s)")
sys.exit(1 if failures else 0)
