"""Choose catalogued format support, preserve whole-schema fallback, and parse structured replies."""
import json
import os
import subprocess
import warnings
from functools import lru_cache

from .execution_accessors import SCHEMA_STRICT
from ...store.reference_data import anthropic_json_format_violation


class SchemaNotStrictExpressible(ValueError):
    """Internal signal for a vendor schema transformation that cannot preserve meaning."""

    def __init__(self, message, path=None):
        super().__init__(message)
        self.path = path


_FORMAT_PROMPT = "Return ONLY a JSON object conforming exactly to this JSON Schema. No prose, no code fence, no explanation.\n"
CODEX_OUTPUT_SCHEMA_OPTION = "--output-schema"
PLAN_JSON_SCHEMA_OPTION = "--json-schema"
CODEX_WARM_OUTPUT_SCHEMA_FIELD = "outputSchema"
_SCHEMA_OPTION_DIAGNOSTICS = ("unknown option", "unrecognized option", "unrecognized arguments",
                              "unexpected argument", "unknown argument")
_rejected_schema_options = set()
_rejected_vendor_formats = set()
PLAN_SCHEMA_HELP_TIMEOUT_SECONDS = 2
_SCHEMA_ANNOTATIONS = frozenset(("$schema", "$id", "$comment", "title", "description", "default",
                                 "examples", "readOnly", "writeOnly", "deprecated"))
_LOCAL_SCHEMA_CONSTRAINTS = frozenset(("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "multipleOf", "minLength", "maxLength", "pattern", "minItems", "maxItems", "uniqueItems",
    "minProperties", "maxProperties", "format"))


def codex_warm_output_schema_fact(executable):
    """The app-server protocol field is documented; retain any rejection per installed binary."""
    try:
        modified = os.stat(executable).st_mtime_ns
    except (OSError, TypeError):
        modified = None
    return (executable, CODEX_WARM_OUTPUT_SCHEMA_FIELD, modified) not in _rejected_schema_options


def rejected_codex_warm_output_schema_diagnostic(executable, result):
    """Recognize only a protocol parameter rejection naming outputSchema."""
    diagnostic = str(result.get("provider_error") or result.get("error") or "").lower()
    if CODEX_WARM_OUTPUT_SCHEMA_FIELD.lower() not in diagnostic:
        return False
    if not any(phrase in diagnostic for phrase in ("unknown field", "unknown parameter", "unexpected field",
                                                    "invalid params")):
        return False
    try:
        modified = os.stat(executable).st_mtime_ns
    except (OSError, TypeError):
        modified = None
    _rejected_schema_options.add((executable, CODEX_WARM_OUTPUT_SCHEMA_FIELD, modified))
    return True


@lru_cache(maxsize=None)
def _installed_schema_option_fact(executable, option, executable_mtime_ns):
    """Read the installed CLI's declared options without starting a model turn."""
    del executable_mtime_ns
    try:
        completed = subprocess.run([executable, "--help"], capture_output=True, text=True,
                                   check=False, timeout=PLAN_SCHEMA_HELP_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return False
    return any(line.strip().split(" ")[0] == option
               for line in completed.stdout.splitlines() if line.strip())


def installed_schema_option_fact(executable, option):
    """Cache a CLI's option support until its executable changes on disk."""
    try:
        modified = os.stat(executable).st_mtime_ns
    except OSError:
        return False
    key = (executable, option, modified)
    return key not in _rejected_schema_options and _installed_schema_option_fact(*key)


def rejected_schema_option_diagnostic(executable, option, completed):
    """Parse a CLI's fixed option-error diagnostic and remember the fact for this installation."""
    diagnostic = str(getattr(completed, "stderr", "") or "").lower()
    if not getattr(completed, "returncode", 0) or option not in diagnostic:
        return False
    if not any(phrase in diagnostic for phrase in _SCHEMA_OPTION_DIAGNOSTICS):
        return False
    try:
        _rejected_schema_options.add((executable, option, os.stat(executable).st_mtime_ns))
    except OSError:
        pass
    return True


def plan_cli_schema_text(schema):
    """Serialize the whole caller contract, omitting only our private local-check keyword."""
    return json.dumps(_provider_schema(schema), ensure_ascii=False)


def plan_cli_prompt_with_schema(prompt, schema):
    """Carry the caller's complete contract when a CLI ignores or rejects its schema option."""
    if not isinstance(schema, dict):
        return prompt
    shape = _FORMAT_PROMPT + json.dumps(schema, ensure_ascii=False)
    return prompt if shape in prompt else prompt + "\n\n" + shape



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


def schema_request_choice(kind, schema, name="result", *, model=None, route=None, output_config=None):
    """Choose the wire request and the enforcement actually available for this exact route."""
    route = route or ("messages" if kind == "anthropic" else "chat")
    from ...store.reference_data import catalog_seed_document
    format_catalog = (catalog_seed_document(read_only=True) or {}).get("structured_formats") or {}
    facts = (format_catalog.get("routes") or {}).get(model) or {}
    fact = facts.get(route) or {}
    method = fact.get("method")
    endpoint = fact.get("endpoint", route)
    if not isinstance(schema, dict):
        return {"fields": {}, "enforcement": "checked_here", "reason": "no JSON Schema supplied",
                "endpoint": endpoint}
    if (kind, model, route) in _rejected_vendor_formats or fact.get("status") == "not_supported":
        return _rejected_catalogued_schema_choice(kind, model, route, schema, endpoint, output_config)
    assumed = not fact
    if assumed:
        method = {"anthropic": "anthropic_json_schema", "openai": "chat_json_schema"}.get(kind)
    if kind == "anthropic" and method == "anthropic_json_schema" and route in ("messages", "batch_messages"):
        return _anthropic_catalogued_schema_choice(schema, name, model, output_config, endpoint, assumed)
    if kind == "openai" and method == "chat_json_schema" and route in ("chat", "batch_chat"):
        return _openai_catalogued_schema_choice(schema, name, endpoint, assumed, format_catalog)
    if kind == "compat" and route in ("chat", "batch_chat") and method in ("chat_json_schema", "chat_json_object"):
        return compat_catalogued_schema_choice(schema, name, model, route, method, endpoint, format_catalog)
    reason = ("unknown format fact for exact model and route" if not fact else
              "vendor does not state format support for this route" if fact.get("status") == "not_stated" else
              "format method %s is unavailable on this route" % method)
    fields = {"_schema_prompt": _FORMAT_PROMPT + json.dumps(schema, ensure_ascii=False)}
    return {"fields": fields, "enforcement": "checked_here", "reason": reason, "endpoint": endpoint}


def _rejected_catalogued_schema_choice(kind, model, route, schema, endpoint, output_config):
    rejected = (kind, model, route) in _rejected_vendor_formats
    reason = ("vendor rejected format for model and route" if rejected else
              "vendor documents format as unsupported")
    fields = (rejected_schema_retry_fields(kind, model, route, schema) if rejected else {
        "_schema_prompt": _FORMAT_PROMPT + json.dumps(schema, ensure_ascii=False),
        "_schema_fallback_reason": reason})
    if kind == "anthropic" and output_config:
        fields["output_config"] = dict(output_config)
    return {"fields": fields, "enforcement": "checked_here", "reason": reason, "endpoint": endpoint}


def _anthropic_catalogued_schema_choice(schema, name, model, output_config, endpoint, assumed):
    fields = anthropic_schema_request_for_model(schema, name, model, output_config)
    reason = fields.get("_schema_fallback_reason")
    has_vendor = bool((fields.get("output_config") or {}).get("format") or fields.get("tool_choice"))
    enforcement = ("vendor_and_checked_here" if has_vendor and fields.get("_schema_prompt") else
                   "assumed" if has_vendor and assumed else "vendor" if has_vendor else "checked_here")
    return {"fields": fields, "enforcement": enforcement,
            "reason": reason or ("missing vendor model and route fact; using vendor format" if assumed else None),
            "endpoint": endpoint}


def _openai_catalogued_schema_choice(schema, name, endpoint, assumed, format_catalog):
    limits = format_catalog.get("openai_chat_limits") or {}
    removed = []
    projected = _vendor_schema_projection(schema, frozenset(limits.get("documented_keywords") or ()),
                                          frozenset(limits.get("unsupported_keywords") or ()), removed)
    why = _openai_strict_violation(projected, limits)
    if why:
        return {"fields": {"_schema_prompt": _FORMAT_PROMPT + json.dumps(schema, ensure_ascii=False)},
                "enforcement": "checked_here", "reason": why, "endpoint": endpoint}
    fields = {"response_format": {"type": "json_schema",
              "json_schema": {"name": name, "schema": _openai_strict(projected), "strict": True}}}
    if removed:
        fields["_schema_prompt"] = _local_schema_rules_prompt(removed)
    return {"fields": fields,
            "enforcement": "vendor_and_checked_here" if removed else "assumed" if assumed else "vendor",
            "reason": ", ".join(removed) if removed else
                      "missing vendor model and route fact; using vendor format" if assumed else None,
            "endpoint": endpoint}


def compat_catalogued_schema_choice(schema, name, model, route, method, endpoint, format_catalog):
    """Apply a compatible endpoint's recorded schema dialect or JSON-object mode."""
    if method == "chat_json_object":
        return {"fields": {"response_format": {"type": "json_object"},
                "_schema_prompt": _FORMAT_PROMPT + json.dumps(schema, ensure_ascii=False)},
                "enforcement": "checked_here", "reason": "vendor guarantees JSON; schema checked here",
                "endpoint": endpoint}
    from ...store.reference_data import model_record
    provider = (model_record(model) or {}).get("provider")
    limits = (format_catalog.get("vendor_schema_words") or {}).get(provider) or {}
    documented = frozenset(limits.get("documented_keywords") or ())
    unsupported = frozenset(limits.get("unsupported_keywords") or ())
    removed = []
    projected = _vendor_schema_projection(schema, documented, unsupported, removed)
    why = _compat_schema_violation(projected, limits)
    if why:
        return {"fields": rejected_schema_retry_fields("compat", model, route, schema),
                "enforcement": "checked_here", "reason": why, "endpoint": endpoint}
    fields = {"response_format": {"type": "json_schema", "json_schema": {
        "name": name, "schema": projected, "strict": True}}}
    if removed:
        fields["_schema_prompt"] = _local_schema_rules_prompt(removed)
    return {"fields": fields, "enforcement": "vendor_and_checked_here" if removed else "vendor",
            "reason": ", ".join(removed) if removed else None, "endpoint": endpoint}


def remember_rejected_vendor_format(kind, model, route):
    """Cache a format rejection after the prompt-only retry succeeds."""
    _rejected_vendor_formats.add((kind, model, route))


def rejected_schema_retry_fields(kind, model, route, schema):
    """The single lower-format retry declared for this route, with the whole schema in its prompt."""
    from ...store.reference_data import catalog_seed_document
    formats = (catalog_seed_document(read_only=True) or {}).get("structured_formats") or {}
    fact = ((formats.get("routes") or {}).get(model) or {}).get(route) or {}
    fields = {"_schema_prompt": _FORMAT_PROMPT + json.dumps(schema, ensure_ascii=False),
              "_schema_fallback_reason": "vendor format rejected or schema not expressible"}
    if kind == "compat" and fact.get("method") == "chat_json_schema" and fact.get("fallback_method") == "chat_json_object":
        fields["response_format"] = {"type": "json_object"}
    return fields


def _compat_schema_violation(schema, limits, path="$"):
    """Reject shapes whose meaning the documented vendor subset cannot guarantee."""
    if not isinstance(schema, dict):
        return None
    documented = frozenset(limits.get("documented_keywords") or ())
    unsupported = frozenset(limits.get("unsupported_keywords") or ())
    for left, right in limits.get("incompatible_keyword_pairs") or ():
        if left in schema and right in schema:
            return "%s combines %s and %s" % (path, left, right)
    for key, value in schema.items():
        if key in unsupported or key not in documented:
            return "%s %s is not vendor-enforced" % (path, key)
        if key in limits.get("root_only_keywords", ()) and path != "$":
            return "%s %s must be at schema root" % (path, key)
        if key == "$ref" and (not isinstance(value, str) or not value.startswith("#/")):
            return "%s external or root $ref is not vendor-enforced" % path
        if key in ("properties", "$defs", "definitions", "patternProperties") and isinstance(value, dict):
            for name, child in value.items():
                why = _compat_schema_violation(child, limits, "%s.%s" % (path, name))
                if why:
                    return why
        elif key in ("items", "additionalProperties", "propertyNames", "unevaluatedProperties",
                     "unevaluatedItems") and isinstance(value, dict):
            why = _compat_schema_violation(value, limits, path + "[]")
            if why:
                return why
        elif key in ("anyOf", "oneOf", "allOf", "prefixItems") and isinstance(value, list):
            for child in value:
                why = _compat_schema_violation(child, limits, path)
                if why:
                    return why
    return None


def _local_schema_rules_prompt(removed):
    return "Also satisfy these caller schema rules, checked locally: " + "; ".join(removed)


def _vendor_schema_projection(schema, documented, unsupported, removed, path="$"):
    """Remove annotations and locally checked limits while retaining every expressible shape."""
    if not isinstance(schema, dict):
        return schema
    result = {}
    for key, value in schema.items():
        if key == "nonempty":
            continue
        if key in _SCHEMA_ANNOTATIONS:
            continue
        if key in _LOCAL_SCHEMA_CONSTRAINTS and (key in unsupported or key not in documented):
            removed.append("%s %s=%s" % (path, key, json.dumps(value, ensure_ascii=False)))
            continue
        if key in ("properties", "$defs", "definitions", "patternProperties") and isinstance(value, dict):
            result[key] = {name: _vendor_schema_projection(child, documented, unsupported, removed,
                            "%s.%s" % (path, name)) for name, child in value.items()}
        elif key in ("items", "additionalProperties", "propertyNames", "unevaluatedProperties",
                     "unevaluatedItems") and isinstance(value, dict):
            result[key] = _vendor_schema_projection(value, documented, unsupported, removed, path + "[]")
        elif key in ("anyOf", "oneOf", "allOf", "prefixItems") and isinstance(value, list):
            result[key] = [_vendor_schema_projection(child, documented, unsupported, removed, path)
                           for child in value]
        else:
            result[key] = value
    if (schema.get("type") == "object" or "properties" in schema) and schema.get("properties") \
            and "additionalProperties" not in schema:
        result["additionalProperties"] = False
    return result


def unserved_endpoint_reason(model, route="chat"):
    """Explain an exact catalogued endpoint mismatch before transport or admission."""
    from ...store.reference_data import catalog_seed_document
    formats = (catalog_seed_document(read_only=True) or {}).get("structured_formats") or {}
    fact = ((formats.get("routes") or {}).get(model) or {}).get(route) or {}
    endpoint = fact.get("endpoint")
    if endpoint == "responses":
        alternative = fact.get("closest_chat_model")
        return ("%s requires the Responses API; this repository has no Responses path. "
                "Closest served Chat model: %s." % (model, alternative))
    return None


def json_schema_request(kind, schema, name="result", *, model=None, output_config=None, route=None):
    """Per-vendor kwargs that make the VENDOR enforce the shape, instead of a prompt asking politely.

      anthropic → a forced tool for models whose catalog fact permits it; otherwise JSON text output
      openai    → response_format json_schema with strict=True
      compat    → catalogued json_schema or json_object where the exact route supports it;
                  local validation remains mandatory.

    Enforcement guarantees the KEY exists. It does NOT guarantee the value means anything — `line_start: 0`
    satisfies every strict schema ever written. That is what `nonempty` in output_contract is for.

    TWO DIALECTS THAT LOOK IDENTICAL. output_contract's schema is OURS: it carries `nonempty`, which is not
    JSON Schema and which no provider has ever heard of. Handing it to a provider verbatim is the same class
    of error as reading a context window as an output ceiling — two things of the same shape, meaning
    different things. Measured: gpt-5.5 rejected the contract outright (400, "'additionalProperties' is
    required to be supplied and to be false"), while kimi-k3 and glm-5.2 accepted the request and invented a
    shape, because the compat path told them "return JSON" and never told them WHICH json."""
    return schema_request_choice(kind, schema, name, model=model, route=route,
                                 output_config=output_config)["fields"]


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
    if forced_tool_allowed is not False and format_fact is not True and not model:
        return anthropic_forced_tool_request(schema, name, config)
    violation = (anthropic_json_format_violation(schema)
                 or _anthropic_reference_violation(schema))
    if not violation:
        try:
            removed = []
            format_schema = _anthropic_format_schema(schema, earlier_rules=earlier_rules, removed=removed)
        except SchemaNotStrictExpressible as exc:
            violation = str(exc)
    if violation:
        reason = "%s cannot be expressed by Anthropic JSON output" % violation
        warnings.warn("[spendguard] %s; asking in the prompt and validating locally" % reason,
                      UserWarning, stacklevel=2)
        result = {"_schema_prompt": "Return ONLY JSON conforming to this schema. No prose or code fence.\n"
                                    + json.dumps(schema, ensure_ascii=False),
                  "_schema_fallback_reason": reason}
        if config:
            result["output_config"] = config
        return result
    config["format"] = {"type": "json_schema", "schema": format_schema}
    result = {"output_config": config}
    if removed:
        result["_schema_prompt"] = _local_schema_rules_prompt(removed)
        result["_schema_fallback_reason"] = "locally checked rules: " + ", ".join(removed)
    return result


def anthropic_forced_tool_request(schema, name, output_config=None):
    """Build the forced-tool shape shared by ordinary requests and compilation fallbacks."""
    request = {"tools": [{"name": name, "description": "Return the result in this exact shape.",
                          "input_schema": _provider_schema(schema)}],
               "tool_choice": {"type": "tool", "name": name}}
    if output_config:
        request["output_config"] = output_config
    return request


def anthropic_compilation_retry_request(request, schema, model):
    """Retry a rejected vendor format once with the whole schema in the prompt."""
    del model
    retry = dict(request)
    output_config = dict(retry["output_config"])
    output_config.pop("format")
    if output_config:
        retry["output_config"] = output_config
    else:
        retry.pop("output_config")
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


def _check_anthropic_format_combinators(schema):
    """Reject combinator shapes that cannot retain their caller meaning."""
    if ("anyOf" in schema or "oneOf" in schema) and any(
            key in schema for key in ("type", "properties", "items", "$ref")):
        raise SchemaNotStrictExpressible("anyOf shares a node with structural keywords")
    if "oneOf" in schema and not _anthropic_one_of_disjoint(schema["oneOf"]):
        raise SchemaNotStrictExpressible("oneOf branches are not proven disjoint")
    if "allOf" in schema and len(schema["allOf"]) >= 2 and any(
            isinstance(branch, dict) and any(key in branch for key in ("$ref", "anyOf", "allOf"))
            for branch in schema["allOf"]):
        raise SchemaNotStrictExpressible("allOf has a direct reference or combinator branch")


def _shape_anthropic_format_field(key, value, schema, out, local_rules, removed, path, earlier_rules):
    """Shape one declared vendor keyword, retaining local-only constraints separately."""
    if key == "oneOf":
        out["anyOf"] = [_anthropic_format_schema(branch, earlier_rules=earlier_rules,
                        removed=removed, path=path) for branch in value]
    elif key == "minItems" and value not in (0, 1):
        local_rules[key] = value
    elif key == "format" and value not in ANTHROPIC_FORMAT_STRING_FORMATS:
        local_rules[key] = value
    elif key == "enum" and any(isinstance(item, (dict, list)) for item in value):
        local_rules[key] = value
    elif key in ("minLength", "maxLength") or key in _LOCAL_SCHEMA_CONSTRAINTS:
        local_rules[key] = value
    elif key not in ANTHROPIC_FORMAT_ENFORCED_KEYS:
        raise SchemaNotStrictExpressible("unknown Anthropic JSON output keyword %s" % key)
    elif key in ("properties", "$defs", "definitions") and isinstance(value, dict):
        names = list(value)
        if key == "properties" and earlier_rules:
            required = set(schema.get("required") or ())
            names.sort(key=lambda name: name not in required)
        out[key] = {name: _anthropic_format_schema(value[name], earlier_rules=earlier_rules,
                    removed=removed, path="%s.%s" % (path, name)) for name in names}
    elif key in ("anyOf", "allOf") and isinstance(value, list):
        out[key] = [_anthropic_format_schema(child, earlier_rules=earlier_rules,
                    removed=removed, path=path) for child in value]
    elif key == "items" and isinstance(value, dict):
        out[key] = _anthropic_format_schema(value, earlier_rules=earlier_rules,
                                            removed=removed, path=path + "[]")
    else:
        out[key] = value


def _anthropic_format_schema(schema, *, earlier_rules=False, removed=None, path="$"):
    """Keep vendor-enforced rules and describe locally enforced rules at their node."""
    if not isinstance(schema, dict):
        return schema
    _check_anthropic_format_combinators(schema)
    if removed is None:
        removed = []
    out = {}
    local_rules = {}
    for key, value in schema.items():
        if key == "nonempty":
            continue
        if key in _SCHEMA_ANNOTATIONS:
            continue
        _shape_anthropic_format_field(key, value, schema, out, local_rules, removed, path, earlier_rules)
    if (schema.get("type") == "object" or "properties" in schema) and schema.get("properties") \
            and "additionalProperties" not in schema:
        out["additionalProperties"] = False
    for key, value in local_rules.items():
        removed.append("%s %s=%s" % (path, key, json.dumps(value, ensure_ascii=False)))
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


def _openai_strict_violation(schema, limits):
    """Name the first published strict-schema limit that would change or reject the contract."""
    unsupported = frozenset(limits.get("unsupported_keywords") or ())
    documented = frozenset(limits.get("documented_keywords") or ())
    maximums = limits.get("maximums") or {}
    counts = {"properties": 0, "enum_values": 0, "string_characters": 0}

    def inspect_openai_strict_node(node, depth):
        if not isinstance(node, dict):
            return None
        for keyword in node:
            if keyword in unsupported:
                return "unsupported strict keyword %s" % keyword
            if documented and keyword not in documented and keyword != "nonempty":
                return "unknown strict keyword %s" % keyword
        if depth > maximums.get("depth", float("inf")):
            return "strict schema exceeds published depth limit"
        props = node.get("properties") or {}
        counts["properties"] += len(props)
        counts["string_characters"] += sum(len(key) for key in props)
        values = node.get("enum") or ()
        counts["enum_values"] += len(values)
        counts["string_characters"] += sum(len(value) for value in values if isinstance(value, str))
        if "const" in node and isinstance(node["const"], str):
            counts["string_characters"] += len(node["const"])
        threshold = maximums.get("large_string_enum_threshold")
        if threshold is not None and len(values) > threshold:
            size = sum(len(value) for value in values if isinstance(value, str))
            if size > maximums.get("large_string_enum_characters", float("inf")):
                return "strict schema exceeds published large string enum limit"
        if node.get("type") == "object" or "properties" in node or "additionalProperties" in node:
            if isinstance(node.get("additionalProperties"), dict):
                return "dynamic-key map cannot be represented by strict schema"
            if "additionalProperties" in node and node.get("additionalProperties") is not False:
                return "open object cannot be represented by strict schema"
        for child in props.values():
            reason = inspect_openai_strict_node(child, depth + 1)
            if reason:
                return reason
        for key in ("items", "additionalProperties"):
            if isinstance(node.get(key), dict):
                reason = inspect_openai_strict_node(node[key], depth + 1)
                if reason:
                    return reason
        for key in ("$defs", "definitions"):
            for child in (node.get(key) or {}).values():
                reason = inspect_openai_strict_node(child, depth + 1)
                if reason:
                    return reason
        for key in ("anyOf", "oneOf", "allOf"):
            for child in node.get(key) or ():
                reason = inspect_openai_strict_node(child, depth + 1)
                if reason:
                    return reason
        return None

    reason = inspect_openai_strict_node(schema, 1)
    if reason:
        return reason
    for count_name, value in counts.items():
        limit = maximums.get(count_name)
        if limit is not None and value > limit:
            return "strict schema %s count %s exceeds published limit %s" % (count_name, value, limit)
    return None


def _openai_strict(schema):
    """OpenAI strict mode has two rules beyond JSON Schema, and violating either is a 400, not a soft failure:
    every object must set additionalProperties=false, and `required` must list EVERY property (optionality is
    expressed with a null type, not by omission). Applied recursively so nested items comply too."""
    s = _provider_schema(schema)
    if not isinstance(s, dict):
        return s
    if s.get("type") == "object":
        props = s.get("properties") or {}
        originally_required = set(s.get("required") or ())
        transformed = {}
        for key, value in props.items():
            child = _openai_strict(value)
            if key not in originally_required:
                child = _nullable_openai_optional(child)
            transformed[key] = child
        s = dict(s, additionalProperties=False,
                 properties=transformed,
                 required=list(props.keys()))
    elif s.get("type") == "array" and isinstance(s.get("items"), dict):
        s = dict(s, items=_openai_strict(s["items"]))
    if "$defs" in s:
        s = dict(s, **{"$defs": {key: _openai_strict(value)
                                  for key, value in s["$defs"].items()}})
    if "anyOf" in s:
        s = dict(s, anyOf=[_openai_strict(value) for value in s["anyOf"]])
    return s


def _nullable_openai_optional(schema):
    """Make a formerly optional property nullable without loosening its non-null branch."""
    if schema is True:
        return schema
    if not isinstance(schema, dict):
        return {"anyOf": [schema, {"type": "null"}]}
    if "enum" in schema or "const" in schema:
        return {"anyOf": [schema, {"type": "null"}]}
    names = schema.get("type")
    if names is not None:
        names = names if isinstance(names, list) else [names]
        if "null" in names:
            return schema
        return {**schema, "type": [*names, "null"]}
    return {"anyOf": [schema, {"type": "null"}]}


def drop_openai_optional_nulls(value, schema, root_schema=None):
    """Restore omission for properties that the caller did not declare nullable."""
    if not isinstance(schema, dict):
        return value
    root_schema = schema if root_schema is None else root_schema
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        return [drop_openai_optional_nulls(item, schema["items"], root_schema) for item in value]
    if not isinstance(value, dict):
        return value
    required = set(schema.get("required") or ())
    properties = schema.get("properties") or {}
    result = dict(value)
    for key, child in properties.items():
        if key not in result:
            continue
        declared_nullable = False
        if result[key] is None and isinstance(child, dict):
            from ..work_integrity.output_contract import SchemaEvaluationError, _check_schema_node
            try:
                _check_schema_node(None, child, "$." + key, root_schema, frozenset())
                declared_nullable = True
            except SchemaEvaluationError:
                declared_nullable = True
            except ValueError:
                pass
        if result[key] is None and key not in required and not declared_nullable:
            result.pop(key)
        else:
            result[key] = drop_openai_optional_nulls(result[key], child, root_schema)
    return result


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
