"""Vision is a DISCOVERABLE, fail-loud entry; a keyed-map schema is refused, never silently emptied.

Two failures compounded in a real image labeler (7thsense): (1) the vision request was not sent via `images=`, so
it rode a text-only lane and cold-400'd — `no_substitution=True` did NOT help because it does not skip the lane,
only `images` does; (2) the schema was a DYNAMIC-KEY MAP (labels:{<id>:<label>}), which OpenAI strict mode
collapses to {} with no error, so the model 'correctly' returned {"labels": {}}.

This guards both fixes: adapters.vision (an explicit entry that REQUIRES a non-empty image and routes to the API),
and strict_map_violation / json_schema_request refusing a map schema on the OpenAI strict path with a typed
SchemaNotStrictExpressible instead of returning the empty object. Offline: no network, no LLM.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-vision-entry-and-strict-map-")
import json
import os
import sys
import tempfile

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-vision-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from _script_checks import record_script_check
from spendguard import adapters
from spendguard.adapters import strict_map_violation, json_schema_request
from spendguard.store.reference_data import model_catalog

_format_routes = model_catalog.catalog_pricing_metadata("structured_formats")["routes"]
DOCUMENTED_CHAT_MODEL = next(model for model, facts in _format_routes.items()
                             if facts.get("chat", {}).get("method") == "chat_json_schema")

fails = []



# schemas
MAP = {"type": "object", "required": ["labels"],
       "properties": {"labels": {"type": "object", "additionalProperties": {"type": "string"}}}}
LIST = {"type": "object", "required": ["results"],
        "properties": {"results": {"type": "array", "items": {
            "type": "object", "required": ["id", "label"],
            "properties": {"id": {"type": "string"}, "label": {"type": "string"}}}}}}
CLOSED = {"type": "object", "additionalProperties": False,
          "properties": {"x": {"type": "string"}}, "required": ["x"]}
NESTED_MAP = {"type": "object", "properties": {"results": {"type": "array", "items": {
    "type": "object", "properties": {"tags": {"type": "object", "additionalProperties": {"type": "number"}}}}}}}

# ── strict_map_violation: STRUCTURAL detection of a dynamic-key map ──
print("-- strict_map_violation --")
record_script_check(fails, "a dynamic-key map is detected, path named", strict_map_violation(MAP) == "$.labels")
record_script_check(fails, "a list-of-objects schema is clean (None)", strict_map_violation(LIST) is None)
record_script_check(fails, "additionalProperties:false is NOT a map (clean)", strict_map_violation(CLOSED) is None)
record_script_check(fails, "a map nested inside an array item is found", strict_map_violation(NESTED_MAP) == "$.results[].tags")

# ── json_schema_request: route the map to a whole-schema prompt ──
print("\n-- json_schema_request (vendor-aware) --")
map_request = json_schema_request("openai", MAP, model=DOCUMENTED_CHAT_MODEL)
record_script_check(fails, "openai + map → whole-schema prompt", "_schema_prompt" in map_request)
record_script_check(fails, "...the prompt carries the dynamic map unchanged",
                    json.loads(map_request["_schema_prompt"].splitlines()[-1]) == MAP)
record_script_check(fails, "openai + list schema → no raise (strict-expressible)", isinstance(json_schema_request("openai", LIST), dict))
# anthropic (forced tool, not strict) and compat (json_object + prompt) do NOT collapse a map → not refused here
record_script_check(fails, "anthropic + map → NOT refused (tool schema allows maps)", isinstance(json_schema_request("anthropic", MAP), dict))
record_script_check(fails, "compat + map → NOT refused (json_object; shape rides the prompt)", isinstance(json_schema_request("compat", MAP), dict))

# ── the collapse the guard PREVENTS: _openai_strict would empty the map to {}-only ──
print("\n-- the silent collapse the guard prevents --")
collapsed = adapters._openai_strict(MAP)["properties"]["labels"]
record_script_check(fails, "_openai_strict turns the map into additionalProperties:false + required:[] (only {} valid)",
   collapsed.get("additionalProperties") is False and collapsed.get("required") == [])

# ── adapters.vision: an explicit entry that REFUSES a no-image call and forwards images= ──
print("\n-- adapters.vision entry --")
raised2 = None
try:
    adapters.vision("openai:gpt-5-nano", "label this", [])
except ValueError as e:
    raised2 = e
record_script_check(fails, "vision(images=[]) raises (a no-image vision call is a bug, not a text call)", raised2 is not None and "at least one image" in str(raised2))

_seen = {}
_orig = adapters.call
adapters.call = lambda model, prompt, **kw: (_seen.update(kw, model=model), {"text": "ok", "cost": 0.001, "executor": "api"})[1]
try:
    r = adapters.vision("openai:gpt-5-nano", "label", ["/tmp/x.png"], schema=LIST, sig="label")
finally:
    adapters.call = _orig
record_script_check(fails, "vision forwards images= to call (non-empty)", _seen.get("images") == ["/tmp/x.png"])
record_script_check(fails, "vision forwards the schema and sig through", _seen.get("schema") == LIST and _seen.get("sig") == "label")
record_script_check(fails, "vision returns call's result dict", r.get("text") == "ok" and r.get("executor") == "api")

# ── the TOTAL-ENUM limit: counted the way the provider counts (every occurrence), refused before any request ──
print("-- strict enum total --")
_E = lambda n: {"type": "string", "enum": ["v%d" % j for j in range(n)]}   # noqa: E731
FOUR_SHARED = {"type": "object", "additionalProperties": False,
               "properties": {"a": _E(256), "b": _E(256), "c": _E(256), "d": _E(256)},
               "required": ["a", "b", "c", "d"]}                                  # the real consumer case: 4 × 256
record_script_check(fails, "four fields sharing a 256-value enum count as 1024, not 256 (each occurrence counts — that is what the 400 said)",
   adapters.strict_enum_total(FOUR_SHARED) == 1024)
NESTED = {"type": "object", "properties": {"results": {"type": "array", "items": {"type": "object", "properties": {
    "k": _E(10), "opt": {"anyOf": [_E(5), {"type": "null"}]}}, "required": ["k", "opt"]}}}, "required": ["results"]}
record_script_check(fails, "enums nested in items / anyOf are counted", adapters.strict_enum_total(NESTED) == 15)
record_script_check(fails, "a schema with no enum counts 0", adapters.strict_enum_total(LIST) == 0)
_over_choice = adapters.schema_request_choice("openai", FOUR_SHARED, model=DOCUMENTED_CHAT_MODEL)
record_script_check(fails, "openai + over-limit enum → whole-schema prompt naming the count and limit",
   "_schema_prompt" in _over_choice["fields"] and "1024" in _over_choice["reason"])
AT_LIMIT = {"type": "object", "properties": {"a": _E(250), "b": _E(250), "c": _E(250), "d": _E(250)},
            "required": ["a", "b", "c", "d"], "additionalProperties": False}
record_script_check(fails, "exactly AT the limit is accepted ('at most' is inclusive)",
   "response_format" in json_schema_request("openai", AT_LIMIT, model=DOCUMENTED_CHAT_MODEL))
record_script_check(fails, "the limit is OpenAI's — the anthropic binding of the same schema is not refused",
   "output_config" in json_schema_request("anthropic", FOUR_SHARED, model="claude-opus-5-6"))

print(("[OK]" if not fails else "[FAIL]") + " vision entry + strict-map guard: %d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
