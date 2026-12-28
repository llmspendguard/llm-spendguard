"""Derive schema capabilities and generation support, enforce strict-schema expressibility (including the SchemaNotStrictExpressible failure), and parse structured replies."""
import json
import warnings

from .execution_accessors import SCHEMA_STRICT
from ...store.reference_data import anthropic_json_format_violation


class SchemaNotStrictExpressible(ValueError):
    """A JSON Schema OpenAI strict mode cannot express without SILENTLY emptying it — surfaced as a loud, typed
    error instead of the {} it would otherwise return. Carries `.path` (where the offending map is)."""

    def __init__(self, message, path=None):
        super().__init__(message)
        self.path = path


# OpenAI structured-outputs (strict) limit on the TOTAL number of enum values across one schema. Not a preference:
# it is the provider's own contract, quoted from its 400 — "Expected at most 1000 enum values in total within a
# single schema when using structured outputs". Named here because it is checked BEFORE a request is built (see
# json_schema_request): the realtime path can heal a rejected response_format by re-sending unenforced, but a BATCH
# cannot heal per row, so a schema over this limit fails EVERY row of every batch built from it — measured on a
# consumer: 12 of 12 batches, 0 completed, 100% `invalid_request_error`, for weeks, read downstream as "empty".
OPENAI_STRICT_MAX_ENUM_VALUES = 1000



def strict_enum_total(schema):
    """The number of enum values OpenAI strict mode counts for `schema` — every `enum` OCCURRENCE summed, because
    that is how the provider counts (four fields sharing one 256-value list were billed as 1024, not 256). A
    mechanical walk over a fixed structure (properties / items / anyOf / oneOf / allOf), never a judgement."""
    if not isinstance(schema, dict):
        return 0
    n = len(schema["enum"]) if isinstance(schema.get("enum"), list) else 0
    for v in (schema.get("properties") or {}).values():
        n += strict_enum_total(v)
    if isinstance(schema.get("items"), dict):
        n += strict_enum_total(schema["items"])
    for comb in ("anyOf", "oneOf", "allOf"):
        for v in (schema.get(comb) or []):
            n += strict_enum_total(v)
    return n


def strict_map_violation(schema, _path="$"):
    """The first path where an object uses a DYNAMIC-KEY MAP (`additionalProperties` set to a sub-SCHEMA, i.e. a
    dict) — or None if the schema is strict-expressible. OpenAI strict mode forces additionalProperties=false and
    `required`=every DECLARED property (_openai_strict); a map declares none, so strict collapses it to the only
    value left: {}. The model then 'correctly' returns an empty object and no error fires. This is PARSING the
    schema's SHAPE (additionalProperties being a dict is a fixed structural fact), never judging meaning — so a
    literal shape check is right here, not an LLM. `additionalProperties: false`/absent is fine (not a map)."""
    if not isinstance(schema, dict):
        return None
    if schema.get("type") == "object" and isinstance(schema.get("additionalProperties"), dict):
        return _path
    for k, v in (schema.get("properties") or {}).items():
        hit = strict_map_violation(v, "%s.%s" % (_path, k))
        if hit:
            return hit
    items = schema.get("items")
    if isinstance(items, dict):
        hit = strict_map_violation(items, "%s[]" % _path)
        if hit:
            return hit
    return None


def json_schema_request(kind, schema, name="result", *, model=None, output_config=None):
    """Per-vendor kwargs that make the VENDOR enforce the shape, instead of a prompt asking politely.

      anthropic → a forced tool for models whose catalog fact permits it; otherwise JSON text output
      openai    → response_format json_schema with strict=True
      others (OpenAI-compatible: GLM, Kimi, DeepSeek…) → response_format json_object, which guarantees
                  parseable JSON but NOT the shape — so the local validator still has to run. Claiming
                  otherwise would be assuming a capability we have not measured on those endpoints.

    Enforcement guarantees the KEY exists. It does NOT guarantee the value means anything — `line_start: 0`
    satisfies every strict schema ever written. That is what `nonempty` in output_contract is for.

    TWO DIALECTS THAT LOOK IDENTICAL. output_contract's schema is OURS: it carries `nonempty`, which is not
    JSON Schema and which no provider has ever heard of. Handing it to a provider verbatim is the same class
    of error as reading a context window as an output ceiling — two things of the same shape, meaning
    different things. Measured: gpt-5.5 rejected the contract outright (400, "'additionalProperties' is
    required to be supplied and to be false"), while kimi-k3 and glm-5.2 accepted the request and invented a
    shape, because the compat path told them "return JSON" and never told them WHICH json."""
    if not isinstance(schema, dict):
        return {}
    if kind == "anthropic":
        return anthropic_schema_request_for_model(schema, name, model, output_config)
    if schema_capability(kind) == SCHEMA_STRICT and kind == "openai":
        _v = strict_map_violation(schema)
        if _v:
            raise SchemaNotStrictExpressible(
                "schema at %s is a dynamic-key MAP (additionalProperties: <schema>). OpenAI strict mode forces "
                "additionalProperties=false + required=every declared property, so a map has no allowed keys and "
                "the model returns {} with NO error. Restructure it as an ARRAY of {key,value} objects "
                "(e.g. results:[{id,label}], not labels:{<id>:<label>}) — reliable on every vendor." % _v, path=_v)
        # THE ENUM LIMIT IS CHECKED HERE, ONCE, FOR EVERY PATH. A map schema is refused above because strict mode
        # would silently EMPTY it; an over-limit enum is refused because strict mode REJECTS it outright — and on
        # a batch there is no per-row heal, so every request in the file 400s and the caller reads a file of
        # failures as a file of empties. Refusing at build costs nothing; the alternative cost a consumer weeks.
        _n_enum = strict_enum_total(schema)
        if _n_enum > OPENAI_STRICT_MAX_ENUM_VALUES:
            raise SchemaNotStrictExpressible(
                "schema declares %d enum values in total; OpenAI strict mode accepts at most %d per schema and "
                "returns 400 for the whole request otherwise (a batch cannot heal this per row — every line fails). "
                "Shrink the enum (an id space sized to what is actually shown), share one smaller list, or use a "
                "plain string validated after the call." % (_n_enum, OPENAI_STRICT_MAX_ENUM_VALUES))
        return {"response_format": {"type": "json_schema",
                                    "json_schema": {"name": name, "schema": _openai_strict(schema),
                                                    "strict": True}}}
    # OpenAI-COMPATIBLE, not OpenAI. json_object guarantees parseable JSON and nothing about the shape, so
    # the shape has to travel in the PROMPT — the caller gets it appended rather than being left to hope.
    return {"response_format": {"type": "json_object"},
            "_schema_prompt": "Return ONLY a JSON object conforming exactly to this JSON Schema. No prose, "
                              "no code fence, no explanation.\n" + json.dumps(_provider_schema(schema))}


def anthropic_schema_request_for_model(schema, name, model, output_config):
    """Select the Anthropic wire shape from catalog facts, preserving expressible rules."""
    from ...store.reference_data import model_default_effort_fact, model_record
    capabilities = ((model_record(model) or {}).get("capabilities") or {}) if model else {}
    forced_tool_allowed = ((capabilities.get("forced_tool_choice") or {}).get("value")
                           if model else True)
    format_fact = capabilities.get("response_schema")
    earlier_rules = (capabilities.get("structured_output_earlier_rules") or {}).get("value") is True
    config = dict(output_config or {})
    default_effort = model_default_effort_fact(model) if model else None
    if default_effort:
        config.setdefault("effort", default_effort["value"])
    if forced_tool_allowed is not False and format_fact is not True:
        return anthropic_forced_tool_request(schema, name, config)
    violation = (anthropic_json_format_violation(schema)
                 or _anthropic_reference_violation(schema))
    if not violation:
        try:
            format_schema = _anthropic_format_schema(schema, earlier_rules=earlier_rules)
        except SchemaNotStrictExpressible as exc:
            violation = str(exc)
    if violation:
        # Preserve the forced-tool guarantee on every model that accepts it.
        # Only a model that refuses forced tools needs the prompt fallback.
        reason = "%s cannot be expressed by Anthropic JSON output" % violation
        if forced_tool_allowed is not False:
            return anthropic_forced_tool_request(schema, name, config)
        warnings.warn("[spendguard] %s; asking in the prompt and validating locally" % reason,
                      UserWarning, stacklevel=2)
        result = {"_schema_prompt": "Return ONLY JSON conforming to this schema. No prose or code fence.\n"
                                    + json.dumps(_provider_schema(schema)),
                  "_schema_fallback_reason": reason}
        if config:
            result["output_config"] = config
        return result
    config["format"] = {"type": "json_schema", "schema": format_schema}
    return {"output_config": config}


def anthropic_forced_tool_request(schema, name, output_config=None):
    """Build the forced-tool shape shared by ordinary requests and compilation fallbacks."""
    request = {"tools": [{"name": name, "description": "Return the result in this exact shape.",
                          "input_schema": _provider_schema(schema)}],
               "tool_choice": {"type": "tool", "name": name}}
    if output_config:
        request["output_config"] = output_config
    return request


def anthropic_compilation_retry_request(request, schema, model):
    """Preserve the strongest available schema enforcement after a grammar compilation 400."""
    from ...store.reference_data import model_record
    retry = dict(request)
    output_config = dict(retry["output_config"])
    output_config.pop("format")
    if output_config:
        retry["output_config"] = output_config
    else:
        retry.pop("output_config")
    forced_allowed = (((model_record(model) or {}).get("capabilities") or {}).get(
        "forced_tool_choice") or {}).get("value") is not False
    if forced_allowed:
        retry.update(anthropic_forced_tool_request(schema, "result"))
        retry.pop("thinking", None)
        return retry, "Anthropic schema too complex for compilation; forced tool used"
    retry["messages"] = [dict(message) for message in request["messages"]]
    body = retry["messages"][-1]["content"]
    instruction = ("Return ONLY JSON conforming to this schema. No prose or code fence.\n"
                   + json.dumps(schema, ensure_ascii=False))
    if isinstance(body, list):
        body = [dict(block) for block in body]
        body[0]["text"] += "\n" + instruction
    else:
        body += "\n" + instruction
    retry["messages"][-1]["content"] = body
    warnings.warn("[spendguard] Anthropic schema too complex for compilation; "
                  "retrying once with the whole schema in the prompt and checking locally",
                  UserWarning, stacklevel=2)
    return retry, "Anthropic schema too complex for compilation (HTTP 400)"


ANTHROPIC_FORMAT_ENFORCED_KEYS = frozenset((
    "type", "properties", "required", "additionalProperties", "items", "enum", "const",
    "anyOf", "allOf", "$ref", "$defs", "definitions", "default", "description", "title",
    "pattern", "minLength", "maxLength", "minItems", "format",
))
ANTHROPIC_FORMAT_STRING_FORMATS = frozenset((
    "date-time", "time", "date", "duration", "email", "hostname", "uri",
    "ipv4", "ipv6", "uuid",
))
_JSON_SCHEMA_TYPE_VALUES = {
    "integer": frozenset(("integer",)), "number": frozenset(("integer", "number")),
    "string": frozenset(("string",)), "object": frozenset(("object",)),
    "array": frozenset(("array",)), "boolean": frozenset(("boolean",)),
    "null": frozenset(("null",)),
}


def _anthropic_one_of_disjoint(branches):
    """Prove oneOf and anyOf equivalent from disjoint declared JSON types."""
    used = set()
    for branch in branches:
        if not isinstance(branch, dict) or "type" not in branch:
            return False
        names = branch["type"] if isinstance(branch["type"], list) else [branch["type"]]
        types = set().union(*(_JSON_SCHEMA_TYPE_VALUES.get(name, frozenset()) for name in names))
        if not types or used.intersection(types):
            return False
        used.update(types)
    return bool(branches)


def _anthropic_reference_violation(schema):
    """Resolve local references and detect cycles before submitting a grammar."""
    root = schema
    def _walk_anthropic_schema_references(node, active, seen):
        if not isinstance(node, dict):
            return None
        ref = node.get("$ref")
        if ref is not None:
            if not isinstance(ref, str) or not ref.startswith("#/"):
                return "external or root $ref cannot be compiled"
            target = root
            for part in ref[2:].split("/"):
                key = part.replace("~1", "/").replace("~0", "~")
                if not isinstance(target, dict) or key not in target:
                    return "unresolved $ref %s" % ref
                target = target[key]
            if ref in active:
                return "recursive $ref %s" % ref
            if ref not in seen:
                why = _walk_anthropic_schema_references(target, active | {ref}, seen | {ref})
                if why:
                    return why
        for key in ("properties", "$defs", "definitions"):
            for child in (node.get(key) or {}).values():
                why = _walk_anthropic_schema_references(child, active, seen)
                if why:
                    return why
        for key in ("items", "additionalProperties"):
            if isinstance(node.get(key), dict):
                why = _walk_anthropic_schema_references(node[key], active, seen)
                if why:
                    return why
        for key in ("anyOf", "oneOf", "allOf"):
            for child in node.get(key) or ():
                why = _walk_anthropic_schema_references(child, active, seen)
                if why:
                    return why
        return None
    return _walk_anthropic_schema_references(root, frozenset(), frozenset())


def _anthropic_format_schema(schema, *, earlier_rules=False):
    """Keep vendor-enforced rules and describe locally enforced rules at their node."""
    if not isinstance(schema, dict):
        return schema
    if ("anyOf" in schema or "oneOf" in schema) and any(
            key in schema for key in ("type", "properties", "items", "$ref")):
        raise SchemaNotStrictExpressible("anyOf shares a node with structural keywords")
    if "oneOf" in schema and not _anthropic_one_of_disjoint(schema["oneOf"]):
        raise SchemaNotStrictExpressible("oneOf branches are not proven disjoint")
    if "allOf" in schema and len(schema["allOf"]) >= 2 and any(
            isinstance(branch, dict) and any(key in branch for key in ("$ref", "anyOf", "allOf"))
            for branch in schema["allOf"]):
        raise SchemaNotStrictExpressible("allOf has a direct reference or combinator branch")
    out = {}
    local_rules = {}
    for key, value in schema.items():
        if key == "oneOf":
            out["anyOf"] = [_anthropic_format_schema(branch, earlier_rules=earlier_rules) for branch in value]
        elif key == "minItems" and value not in (0, 1):
            local_rules[key] = value
        elif key == "format" and value not in ANTHROPIC_FORMAT_STRING_FORMATS:
            local_rules[key] = value
        elif key == "enum" and any(isinstance(item, (dict, list)) for item in value):
            local_rules[key] = value
        elif key not in ANTHROPIC_FORMAT_ENFORCED_KEYS:
            local_rules[key] = value
        elif key in ("properties", "$defs", "definitions") and isinstance(value, dict):
            names = list(value)
            if key == "properties" and earlier_rules:
                required = set(schema.get("required") or ())
                names.sort(key=lambda name: name not in required)
            out[key] = {name: _anthropic_format_schema(value[name], earlier_rules=earlier_rules)
                        for name in names}
        elif key in ("anyOf", "allOf") and isinstance(value, list):
            out[key] = [_anthropic_format_schema(child, earlier_rules=earlier_rules) for child in value]
        elif key == "items" and isinstance(value, dict):
            out[key] = _anthropic_format_schema(value, earlier_rules=earlier_rules)
        else:
            out[key] = value
    if (schema.get("type") == "object" or "properties" in schema) and schema.get("properties") \
            and "additionalProperties" not in schema:
        out["additionalProperties"] = False
    if local_rules:
        instruction = "Locally checked original schema rules: " + json.dumps(local_rules, ensure_ascii=False, sort_keys=True)
        out["description"] = (out.get("description", "") + "\n" + instruction).strip()
    return out


# THE provider → JSON-schema DIALECT, in ONE place. json_schema_request TAKES the dialect; this DECIDES it from the
# provider, so the realtime call sites (anthropic @ _call_once and the openai/compat one) and the capability router
# below can never disagree about which vendor enforces a shape. Anthropic chooses a per-model forced tool or
# JSON output where expressible; OpenAI uses strict response_format. Other OpenAI-compatible vendors =
# json_object (parseable JSON only — the shape is validated locally by output_contract, not enforced by the vendor).
def _schema_kind(provider):
    if provider == "anthropic":
        return "anthropic"
    if provider == "openai":
        return "openai"
    return "compat"


SCHEMA_JSON_OBJECT = "json_object"    # JSON is guaranteed, the SHAPE is not — output_contract validates it


def schema_capability(provider):
    """How strongly `provider`'s METERED path can hold output to a JSON schema: SCHEMA_STRICT (anthropic/openai — the
    vendor enforces the exact shape) or SCHEMA_JSON_OBJECT (every other OpenAI-compatible vendor — JSON guaranteed, the
    shape is not). Derived from _schema_kind so it cannot disagree with the request json_schema_request actually builds.
    A LANE is prompt-only regardless (a CLI completion carries no response_format/tool param), so a lane NEVER has
    strict capability even for a strict-capable vendor — which is exactly why a strict schema on a prompt-only lane
    must route to that vendor's metered path (the capability-aware auto-route)."""
    return SCHEMA_STRICT if _schema_kind(provider) in ("anthropic", "openai") else SCHEMA_JSON_OBJECT


def _provider_schema(schema):
    """Our contract, stripped to what a provider can actually parse. `nonempty` is a spendguard concept and
    stays local — it is checked against the RESPONSE, never sent as if it were JSON Schema."""
    if not isinstance(schema, dict):
        return schema
    out = {}
    for k, v in schema.items():
        if k == "nonempty":
            continue
        if isinstance(v, dict):
            out[k] = _provider_schema(v)
        elif isinstance(v, list):
            out[k] = [_provider_schema(x) if isinstance(x, dict) else x for x in v]
        else:
            out[k] = v
    return out


def _openai_strict(schema):
    """OpenAI strict mode has two rules beyond JSON Schema, and violating either is a 400, not a soft failure:
    every object must set additionalProperties=false, and `required` must list EVERY property (optionality is
    expressed with a null type, not by omission). Applied recursively so nested items comply too."""
    s = _provider_schema(schema)
    if not isinstance(s, dict):
        return s
    if s.get("type") == "object":
        props = s.get("properties") or {}
        s = dict(s, additionalProperties=False,
                 properties={k: _openai_strict(v) for k, v in props.items()},
                 required=list(props.keys()))
    elif s.get("type") == "array" and isinstance(s.get("items"), dict):
        s = dict(s, items=_openai_strict(s["items"]))
    return s


def structured_reply(r):
    """The decoded structured object from a call result `r`, as a dict, or None — the ONE way a consumer reads a
    schema/structured reply. `call()` already decodes the reply FENCE-TOLERANTLY (via output_contract._as_obj) and
    surfaces it as r['parsed']; a consumer must read THAT, not re-json.loads the raw text. Nine judge/parse sites
    used to read a NONEXISTENT r['json'] (the adapter never sets that key → always None) and fall back to a
    fence-BLIND json.loads(text), so a $0 lane whose reply is wrapped in a ```json … ``` fence never parsed and the
    judge SILENTLY LABELED NOTHING (the absence-as-success failure this repo exists to prevent). Reading the
    adapter's own decode fixes every one. The _as_obj branch is a belt-and-suspenders fallback for a result that
    reached a non-schema path (no 'parsed'); it is still fence-tolerant, never a bare json.loads."""
    obj = r.get("parsed")
    if isinstance(obj, dict):
        return obj
    if obj is None and r.get("text"):
        try:
            from ... import output_contract as _oc
            obj, _ = _oc._as_obj(r["text"])
        except Exception:
            obj = None
    return obj if isinstance(obj, dict) else None
