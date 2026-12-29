"""The SHAPE a job's output must arrive in — declared once, checked against a real sample before the bulk run.

WHY THIS EXISTS. The test-first gate enforced that a small sample RAN. It did not enforce that the sample's
output was usable: `test_job`'s verifier was optional, and omitting it recorded `verified=1`. So a full batch
could be authorized by a test that proved only that the API returned something. That is the same failure shape
as counting base64 as tokens and as a leak check that only watched one direction — a check that records DONE
rather than CORRECT, and therefore reports success while the thing it guards is broken.

The failure it actually catches is not "item 1 didn't parse" — you'd notice that. It is: item 1 parses, item 400
comes back with a sentence before the JSON, and nothing says a word until the whole batch is paid for.

FORMAT, NOT MEANING. This module decides whether output PARSES INTO THE DECLARED SHAPE — a mechanical question,
fully determined by the bytes. Whether an answer is *right* is a judgement and belongs to the agentic quality
path (`call_io` sampling + judging), never here. Keeping the two apart is deliberate: a format check that
quietly opined about correctness would be a regex standing in for a model.

DECLARING A CONTRACT — four forms, cheapest first:

    contract = ["patient_id", "findings"]        # required keys on a JSON object
    contract = "json"                            # must parse as JSON, shape unconstrained
    contract = {"type": "object", "required": [...], "properties": {"n": {"type": "number"}}}
    contract = lambda item: item["score"] > 0    # a callable: False or a raise = failure

STRICT vs SALVAGED. A model that wraps its JSON in a code fence, or writes a sentence first, is a REAL problem
for a batch pipeline — the downstream parser may or may not cope, and you will find out at item 400. So output
that only parses after stripping a fence/preamble is reported separately as `salvaged`, never silently counted
as clean. The caller decides whether to accept it; the gate records what actually happened.
"""
import hashlib
import json
import re

# The only regexes here are FORMAT extraction on a known convention (a fenced block, a JSON object literal) —
# never a judgement about what the text means.
_FENCE = re.compile(r"```(?:json|JSON)?\s*(.+?)\s*```", re.S)
_BRACES = re.compile(r"[\[{].*[\]}]", re.S)


class Result:
    """What a sample actually did. Counts, not a verdict — the caller (and the ledger) decide what passes."""

    def __init__(self, n=0):
        self.n = n
        self.parsed = 0            # matched the contract from the raw bytes
        self.salvaged = 0          # matched only after stripping a fence/preamble — a real risk, counted apart
        self.failed = 0
        self.failures = []         # [{index, reason}] — the first few, for the operator

    @property
    def clean(self):
        """Every item matched with no salvaging. The only state that should authorize a bulk run unattended."""
        return self.n > 0 and self.failed == 0 and self.salvaged == 0

    @property
    def first_failure(self):
        return self.failures[0]["reason"] if self.failures else ""

    def summary(self):
        bits = [f"{self.parsed}/{self.n} parsed"]
        if self.salvaged:
            bits.append(f"{self.salvaged} salvaged (fence/preamble — downstream parser may not cope)")
        if self.failed:
            bits.append(f"{self.failed} FAILED: {self.first_failure}")
        return " · ".join(bits)

    def as_dict(self):
        return {"n": self.n, "parsed": self.parsed, "salvaged": self.salvaged, "failed": self.failed,
                "clean": self.clean, "first_failure": self.first_failure}


def describe(contract):
    """A stable, human-readable identity for a contract — goes in the ledger so a CHANGED contract expires the
    test flag, exactly as a changed prompt already changes the sig. Callables are identified by qualname:
    we cannot hash a closure's behaviour, and pretending otherwise would be worse than admitting it."""
    if contract is None:
        return ""
    if callable(contract):
        # IDENTITY IS THE CODE, NOT THE NAME. Two rounds of this:
        #   1. `__qualname__` alone — two modules each defining `validate` shared one identity, so one
        #      contract's test flag satisfied the other's.
        #   2. module + qualname — better, and still wrong for the commonest case in this codebase: every
        #      module-level lambda is `<lambda>`, so two DIFFERENT lambdas in one module remained
        #      indistinguishable. Found by re-validating the first fix against the fixed source, which is
        #      the whole point of re-reviewing rather than trusting that a fix landed.
        #
        # The compiled body settles it, and settles the other half too: an EDITED contract gets a new
        # identity and expires its test flag, which is exactly what this value is for — "a changed contract
        # expires the flag, as a changed prompt already changes the sig". A name cannot do that.
        _n = getattr(contract, "__qualname__", None) or getattr(contract, "__name__", "fn")
        _mod = getattr(contract, "__module__", "") or ""
        _code = getattr(contract, "__code__", None)
        _body = ""
        if _code is not None:
            _body = ":" + hashlib.sha256(
                getattr(_code, "co_code", b"") + repr(getattr(_code, "co_consts", ())).encode()
            ).hexdigest()[:12]
        else:
            # A callable OBJECT (functools.partial, a class instance): its type is the closest stable
            # identity available, and it is at least different for different types.
            _body = ":" + type(contract).__name__
        return "callable:" + (f"{_mod}.{_n}" if _mod else _n) + _body
    if isinstance(contract, str):
        return "parse:" + contract.strip().lower()
    if isinstance(contract, (list, tuple, set)):
        return "keys:" + ",".join(sorted(str(k) for k in contract))
    if isinstance(contract, dict):
        return "schema:" + json.dumps(contract, sort_keys=True, default=str)
    return "unknown:" + type(contract).__name__


def contract_hash(contract):
    d = describe(contract)
    return hashlib.sha256(d.encode("utf-8")).hexdigest()[:16] if d else ""


def _as_obj(item):
    """(value, salvaged) — the item as a Python value. Strings are parsed as JSON: strictly first, then by
    stripping a code fence or taking the outermost brace span. Anything that needed stripping is flagged."""
    if isinstance(item, (bytes, bytearray)):
        # BYTES ARE A STRING THAT HASN'T BEEN DECODED, NOT AN OBJECT. `isinstance(item, str)` is False for
        # them, so a bytes payload was returned verbatim and every downstream contract check then compared
        # b'{"ok": true}' against a dict shape and reported the output as malformed. Providers and file
        # readers hand back bytes routinely, so this turned a perfectly valid response into a contract
        # failure — and a contract failure is what blocks a bulk run.
        try:
            item = item.decode("utf-8")
        except UnicodeDecodeError:
            return item, False        # genuinely not text: hand it back untouched rather than mangle it
    if not isinstance(item, str):
        return item, False
    s = item.strip()
    try:
        return json.loads(s), False
    except Exception:
        pass
    for pat in (_FENCE, _BRACES):
        m = pat.search(s)
        if m:
            try:
                return json.loads(m.group(1) if pat is _FENCE else m.group(0)), True
            except Exception:
                continue
    raise ValueError("not JSON (and no JSON found inside a fence or braces)")


def as_obj_lenient(item):
    """The non-raising twin of `_as_obj`: returns the SAME `(value, salvaged)` pair, but on unparseable text yields
    `(None, False)` instead of RAISING `ValueError`. For callers whose intended path is 'no usable object → fall back'
    (a judge/verdict parse), so a malformed model reply DEGRADES to their empty/fail branch instead of crashing the
    function. `_as_obj` still raises for check_item / check_envelope, which catch it to report a specific parse failure —
    this is the lenient variant, not a replacement. A `None` first element means to every caller what JSON `null` or a
    non-dict value already does: 'not the object I needed'."""
    try:
        return _as_obj(item)
    except ValueError:
        return None, False


_JSON_TYPES = {"object": dict, "array": (list, tuple), "string": str, "number": (int, float),
               "integer": int, "boolean": bool, "null": type(None)}

# bool IS A SUBCLASS OF int IN PYTHON, so isinstance(True, int) is True and a field declared `integer` or
# `number` accepted True/False without complaint. A model answering `true` where a COUNT was required
# passed the contract and became 1 downstream — a validator that lets the wrong type through is worse than
# none, because the caller stops checking. JSON Schema treats them as distinct types and so does this.
_BOOL_EXCLUDED = ("integer", "number")
_EVALUATED_SCHEMA_KEYS = frozenset((
    "$schema", "$id", "$ref", "$defs", "definitions", "title", "description", "default", "examples",
    "readOnly", "writeOnly", "deprecated", "type", "required", "nonempty", "properties",
    "additionalProperties", "patternProperties", "propertyNames", "items", "prefixItems",
    "enum", "const", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minLength", "maxLength", "pattern", "minItems", "maxItems", "uniqueItems", "minProperties",
    "maxProperties", "allOf", "anyOf", "oneOf", "not", "if", "then", "else",
    "dependentRequired", "dependentSchemas", "contains", "minContains", "maxContains",
))


_EMPTY_VALUES = (0, 0.0, "", [], {}, None, False)


class SchemaEvaluationError(ValueError):
    """The declared schema cannot be evaluated completely by this local checker."""


def _is_empty(v):
    """A required field present as 0 / "" / [] / null is ABSENCE wearing a value. Strict schema enforcement
    guarantees the KEY exists — never that it means anything — which is how a reviewer returned
    `line_start: 0, line_end: 0` for every finding and passed every check. Same invariant as unpriced ≠ $0."""
    return any(v is e or v == e for e in _EMPTY_VALUES if type(v) is type(e) or v is e)


def _check_schema(obj, schema, path="$"):
    """JSON-Schema-lite validator: enforces type (incl. unions) / required / nonempty / enum / const / numeric bounds
    (minimum·maximum·exclusive·multipleOf) / string bounds (minLength·maxLength·pattern) / array bounds
    (minItems·maxItems·uniqueItems) / object bounds (minProperties·maxProperties·additionalProperties) / properties /
    items. It holds a $0-LANE reply to the SAME declared limits its metered twin gets from the provider's strict mode,
    so a DECLARED constraint (an enum, a range, a forbidden extra key) is never silently passed as 'shape ok'. It is
    also checks oneOf/anyOf/allOf and local references against the original root. Other schema features
    remain outside this local subset. Raises ValueError naming the path that failed."""
    _assert_schema_evaluable(schema, path, schema)
    return _check_schema_node(obj, schema, path, schema, frozenset())


def _assert_schema_evaluable(schema, path, root):
    """Reject unsupported assertions anywhere, including an unselected combinator branch."""
    if not isinstance(schema, dict):
        return
    unknown = set(schema) - _EVALUATED_SCHEMA_KEYS
    if unknown:
        raise SchemaEvaluationError(f"{path}: unevaluated schema keyword(s): {sorted(unknown)}")
    ref = schema.get("$ref")
    if ref is not None:
        if not isinstance(ref, str) or not ref.startswith("#/"):
            raise SchemaEvaluationError(f"{path}: external or root reference cannot be checked locally")
        target = root
        for part in ref[2:].split("/"):
            key = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(target, dict) or key not in target:
                raise SchemaEvaluationError(f"{path}: unresolved reference {ref!r}")
            target = target[key]
    for key in ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas"):
        for name, child in (schema.get(key) or {}).items():
            _assert_schema_evaluable(child, f"{path}.{key}.{name}", root)
    for key in ("items", "additionalProperties", "propertyNames", "contains", "not", "if", "then", "else"):
        if isinstance(schema.get(key), dict):
            _assert_schema_evaluable(schema[key], f"{path}.{key}", root)
    for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
        for index, child in enumerate(schema.get(key) or ()):
            _assert_schema_evaluable(child, f"{path}.{key}[{index}]", root)


def _check_schema_node(obj, schema, path, root, active_refs):
    """Validate a schema node while retaining the caller's original reference root."""
    if not isinstance(schema, dict):
        if schema is False:
            raise ValueError(f"{path}: false schema rejects every value")
        return
    unknown = set(schema) - _EVALUATED_SCHEMA_KEYS
    if unknown:
        raise SchemaEvaluationError(f"{path}: unevaluated schema keyword(s): {sorted(unknown)}")
    ref = schema.get("$ref")
    if ref is not None:
        if not isinstance(ref, str) or not ref.startswith("#/"):
            raise SchemaEvaluationError(f"{path}: external or root reference cannot be checked locally")
        if (ref, id(obj)) in active_refs:
            raise SchemaEvaluationError(f"{path}: recursive reference cannot be checked locally")
        target = root
        for part in ref[2:].split("/"):
            key = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(target, dict) or key not in target:
                raise SchemaEvaluationError(f"{path}: unresolved reference {ref!r}")
            target = target[key]
        _check_schema_node(obj, target, path, root, active_refs | {(ref, id(obj))})
    for keyword in ("allOf", "anyOf", "oneOf"):
        if keyword not in schema:
            continue
        branches = schema[keyword]
        if not isinstance(branches, list):
            raise ValueError(f"{path}: malformed {keyword} in contract")
        passed = 0
        for branch in branches:
            try:
                _check_schema_node(obj, branch, path, root, active_refs)
            except SchemaEvaluationError:
                raise
            except ValueError:
                continue
            passed += 1
        if keyword == "allOf" and passed != len(branches):
            raise ValueError(f"{path}: failed allOf")
        if keyword == "anyOf" and passed == 0:
            raise ValueError(f"{path}: failed anyOf")
        if keyword == "oneOf" and passed != 1:
            raise ValueError(f"{path}: matched {passed} oneOf branches")
    if "not" in schema:
        try:
            _check_schema_node(obj, schema["not"], path, root, active_refs)
        except SchemaEvaluationError:
            raise
        except ValueError:
            pass
        else:
            raise ValueError(f"{path}: matched forbidden not branch")
    if "if" in schema:
        try:
            _check_schema_node(obj, schema["if"], path, root, active_refs)
        except SchemaEvaluationError:
            raise
        except ValueError:
            conditional = schema.get("else")
        else:
            conditional = schema.get("then")
        if conditional is not None:
            _check_schema_node(obj, conditional, path, root, active_refs)
    t = schema.get("type")
    if t:
        # `type` is EITHER a single JSON type name OR a UNION — a LIST of names, the value matching ANY of them
        # (e.g. ["number","null"] is an optional number, the commonest JSON-Schema idiom for a nullable field). The
        # single-name path did `_JSON_TYPES.get(t)`, which HASHES t as a dict key — so a union (a list) raised the
        # opaque `TypeError: cannot use 'list' as a dict key` and check_item filed a COMPLETE, already-billed answer
        # as a schema_violation (measured live on healiom-investor-score: a $0.10 gpt-5.5 reply discarded, whose
        # schema had `"type": ["number","null"]`). Normalise to the tuple of names and accept a value matching ANY.
        names = tuple(t) if isinstance(t, (list, tuple)) else (t,)
        want = []
        for _n in names:
            _w = _JSON_TYPES.get(_n)
            if _w is None:
                raise ValueError(f"{path}: unknown type {_n!r} in contract")
            want.extend(_w if isinstance(_w, tuple) else (_w,))
        # BOTH numeric types, not just one (bool IS an int subclass in Python). Exclude bool only when the type
        # allows a number/integer AND does NOT also allow boolean — a union that explicitly lists 'boolean' accepts it.
        if "boolean" not in names and any(_n in _BOOL_EXCLUDED for _n in names) and isinstance(obj, bool):
            raise ValueError(f"{path}: expected {t}, got boolean")
        if not isinstance(obj, tuple(want)):
            raise ValueError(f"{path}: expected {t}, got {type(obj).__name__}")
    # VALUE CONSTRAINTS — the declared LIMITS a prompt-only lane cannot GUARANTEE and the metered provider enforces via
    # strict mode. output_contract validates the SAME limits locally so a $0-lane reply is held to the SAME contract as
    # its metered twin — otherwise a lane could return tier:"T9" or seed_fit:150 (a DECLARED enum/range violation) and
    # pass as "shape ok" (the silent under-validation the union-type crash was one face of). All are mechanical FORMAT
    # checks (a value IS or is not in the set / within the bound), never a judgement about meaning. Safe on BOTH paths:
    # a valid (provider-enforced) metered reply satisfies them, so re-validation never rejects a good answer.
    if "enum" in schema and isinstance(schema["enum"], (list, tuple)) and obj not in schema["enum"]:
        raise ValueError(f"{path}: {obj!r} is not one of the {len(schema['enum'])} allowed enum values")
    if "const" in schema and obj != schema["const"]:
        raise ValueError(f"{path}: expected the constant {schema['const']!r}, got {obj!r}")
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):      # numeric bounds (bool is NOT a number here)
        if "minimum" in schema and obj < schema["minimum"]:
            raise ValueError(f"{path}: {obj} is below minimum {schema['minimum']}")
        if "maximum" in schema and obj > schema["maximum"]:
            raise ValueError(f"{path}: {obj} is above maximum {schema['maximum']}")
        if "exclusiveMinimum" in schema and obj <= schema["exclusiveMinimum"]:
            raise ValueError(f"{path}: {obj} is not > exclusiveMinimum {schema['exclusiveMinimum']}")
        if "exclusiveMaximum" in schema and obj >= schema["exclusiveMaximum"]:
            raise ValueError(f"{path}: {obj} is not < exclusiveMaximum {schema['exclusiveMaximum']}")
        if schema.get("multipleOf") and (obj % schema["multipleOf"]) != 0:
            raise ValueError(f"{path}: {obj} is not a multiple of {schema['multipleOf']}")
    if isinstance(obj, str):                                             # string bounds
        if "minLength" in schema and len(obj) < schema["minLength"]:
            raise ValueError(f"{path}: string length {len(obj)} < minLength {schema['minLength']}")
        if "maxLength" in schema and len(obj) > schema["maxLength"]:
            raise ValueError(f"{path}: string length {len(obj)} > maxLength {schema['maxLength']}")
        if schema.get("pattern") and re.search(schema["pattern"], obj) is None:   # a FIXED regex from the contract → PARSING, not a meaning call
            raise ValueError(f"{path}: does not match pattern {schema['pattern']!r}")
    if isinstance(obj, (list, tuple)):                                   # array bounds
        if "minItems" in schema and len(obj) < schema["minItems"]:
            raise ValueError(f"{path}: {len(obj)} items < minItems {schema['minItems']}")
        if "maxItems" in schema and len(obj) > schema["maxItems"]:
            raise ValueError(f"{path}: {len(obj)} items > maxItems {schema['maxItems']}")
        if schema.get("uniqueItems") and len(obj) != len({json.dumps(x, sort_keys=True, default=str) for x in obj}):
            raise ValueError(f"{path}: items are not unique (uniqueItems)")
        if "contains" in schema:
            matches = 0
            for index, item in enumerate(obj):
                try:
                    _check_schema_node(item, schema["contains"], f"{path}[{index}]", root, active_refs)
                except SchemaEvaluationError:
                    raise
                except ValueError:
                    continue
                matches += 1
            if matches < schema.get("minContains", 1) or matches > schema.get("maxContains", float("inf")):
                raise ValueError(f"{path}: contains matched {matches} items")
        for index, item_schema in enumerate(schema.get("prefixItems") or ()):
            if index < len(obj):
                _check_schema_node(obj[index], item_schema, f"{path}[{index}]", root, active_refs)
    if isinstance(obj, dict):                                            # object bounds + additionalProperties
        if "minProperties" in schema and len(obj) < schema["minProperties"]:
            raise ValueError(f"{path}: {len(obj)} properties < minProperties {schema['minProperties']}")
        if "maxProperties" in schema and len(obj) > schema["maxProperties"]:
            raise ValueError(f"{path}: {len(obj)} properties > maxProperties {schema['maxProperties']}")
        for dependency, names in (schema.get("dependentRequired") or {}).items():
            if dependency in obj:
                for name in names:
                    if name not in obj:
                        raise ValueError(f"{path}: property {dependency!r} requires {name!r}")
        for dependency, dependent_schema in (schema.get("dependentSchemas") or {}).items():
            if dependency in obj:
                _check_schema_node(obj, dependent_schema, path, root, active_refs)
        for name in obj:
            if "propertyNames" in schema:
                _check_schema_node(name, schema["propertyNames"], f"{path}.{name}", root, active_refs)
        pattern_properties = schema.get("patternProperties") or {}
        matched_patterns = set()
        for pattern, child_schema in pattern_properties.items():
            for name, value in obj.items():
                if re.search(pattern, name):
                    _check_schema_node(value, child_schema, f"{path}.{name}", root, active_refs)
                    matched_patterns.add(name)
        _ap = schema.get("additionalProperties", True)                   # absent/True = allow; False = forbid; dict = validate each extra
        if _ap is not True:
            _extra = [k for k in obj if k not in (schema.get("properties") or {}) and k not in matched_patterns]
            if _ap is False and _extra:
                raise ValueError(f"{path}: unexpected propert{'y' if len(_extra) == 1 else 'ies'} "
                                 f"{sorted(_extra)} (additionalProperties is false)")
            if isinstance(_ap, dict):
                for k in _extra:
                    _check_schema_node(obj[k], _ap, f"{path}.{k}", root, active_refs)
    for k in schema.get("required") or ():
        # A required/nonempty ENTRY is a JSON object KEY, so it must be a string. A caller that passed a non-string
        # (e.g. a nested list — `required: [["a"]]`) would make `k in obj` / `obj.get(k)` below try to HASH that value
        # and raise an opaque `TypeError: cannot use 'list' as a dict key`, which check_item catches and files as a
        # schema_violation — throwing away a complete, already-billed model answer because OUR contract was malformed,
        # not because the model missed. Name the real fault (a bad contract) with a clear ValueError instead of a
        # cryptic hashing crash. FORMAT check (an entry IS or is not a str), never a judgement about meaning.
        if not isinstance(k, str):
            raise ValueError(f"{path}: malformed contract — 'required' entry must be a string key, got "
                             f"{type(k).__name__} ({k!r})")
        if not isinstance(obj, dict) or k not in obj:
            raise ValueError(f"{path}: missing required key {k!r}")
    # `nonempty` is the answer to required-and-present-but-meaningless. Declared per field, checked mechanically
    # (a value IS or is not 0/""/[]), never a judgement about whether the content is any good.
    for k in schema.get("nonempty") or ():
        if not isinstance(k, str):                       # same malformed-contract guard as `required` above
            raise ValueError(f"{path}: malformed contract — 'nonempty' entry must be a string key, got "
                             f"{type(k).__name__} ({k!r})")
        if isinstance(obj, dict) and _is_empty(obj.get(k)):
            raise ValueError(f"{path}.{k}: present but EMPTY ({obj.get(k)!r}) — a required field returned as "
                             f"0/\"\"/[] is absence, not an answer")
    for k, sub in (schema.get("properties") or {}).items():
        if isinstance(obj, dict) and k in obj:
            _check_schema_node(obj[k], sub, f"{path}.{k}", root, active_refs)
    if "items" in schema and isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            if i < len(schema.get("prefixItems") or ()):
                continue
            _check_schema_node(v, schema["items"], f"{path}[{i}]", root, active_refs)


def needs_enforcement(contract):
    """True iff `contract` DECLARES a constraint a prompt-only path cannot GUARANTEE — a `required` list or a `nonempty`
    marker, anywhere in the tree (recursing through `properties` and `items`). This reads the contract's OWN declared
    constraints (a structural fact of the dict the caller wrote), never interprets meaning: a caller who wrote
    `required`/`nonempty` is asking for the shape to be ENFORCED, not merely requested, so such a call belongs on a
    schema-enforcing path (see adapters.schema_capability). A plain-JSON contract ('json'), a bare key list, a callable
    verifier, or a schema with neither marker is LENIENT — a lane's prompt+validate can serve it — so this returns
    False and routing is unchanged. The capability-aware auto-route reads this to decide lane-vs-enforce."""
    if not isinstance(contract, dict):
        return False                                   # 'json' / key-list / callable → lenient, prompt+validate is fine
    if contract.get("required") or contract.get("nonempty"):
        return True
    # Structural combinators still prefer the metered strict path when it is available.
    if any(k in contract for k in ("oneOf", "anyOf", "allOf", "not", "if", "$ref")):
        return True
    for sub in (contract.get("properties") or {}).values():
        if needs_enforcement(sub):
            return True
    if isinstance(contract.get("items"), dict) and needs_enforcement(contract["items"]):
        return True
    return False


def wellformed_contract(contract, path="$"):
    """None if the contract is well-formed, else a STRING naming the first malformation — so a caller can be refused
    BEFORE a paid call instead of after (a genuinely-malformed contract bills the model, then discards its complete
    answer as a schema_violation). The one malformation this catches is the one that would CRASH the validator: a
    `required`/`nonempty` entry that is not a string, so `_check_schema` would try to use it as a dict key. (This is a
    RARE, caller-authored bug; it is NOT the healiom-investor-score $0.10 loss — that was a WELL-FORMED union type
    `["number","null"]` the validator failed to support, now fixed in _check_schema. A union type is valid, so this
    returns None for it — it must validate, not be refused.) Recurses `properties`/`items`, mirroring needs_enforcement.
    A structural FORMAT check on the dict the caller wrote (is each entry a str), never a judgement about meaning.
    Non-dict contracts ('json' / key-list / callable) have no such list to malform → well-formed."""
    if not isinstance(contract, dict):
        return None
    for marker in ("required", "nonempty"):
        entries = contract.get(marker)
        if entries is None:
            continue
        if not isinstance(entries, (list, tuple)):
            return f"{path}: '{marker}' must be a list of string keys, got {type(entries).__name__}"
        for k in entries:
            if not isinstance(k, str):
                return f"{path}: '{marker}' entry must be a string key, got {type(k).__name__} ({k!r})"
    for name, sub in (contract.get("properties") or {}).items():
        if isinstance(sub, dict):
            why = wellformed_contract(sub, f"{path}.{name}")
            if why:
                return why
    if isinstance(contract.get("items"), dict):
        why = wellformed_contract(contract["items"], f"{path}[]")
        if why:
            return why
    return None


def check_item(item, contract):
    """(ok, salvaged, reason) for ONE item. Never raises — a contract that explodes on real data is itself the
    finding, and losing it inside a traceback would defeat the purpose."""
    try:
        if callable(contract):
            ok = bool(contract(item))              # called ONCE — a verifier may be expensive or stateful
            return ok, False, ("" if ok else "verifier returned False")
        obj, salvaged = _as_obj(item)
        if isinstance(contract, str):
            if contract.strip().lower() != "json":
                return False, salvaged, f"unknown contract {contract!r} (use 'json', keys, a schema, or a callable)"
            return True, salvaged, ""
        if isinstance(contract, (list, tuple, set)):
            if not isinstance(obj, dict):
                return False, salvaged, f"expected an object with keys, got {type(obj).__name__}"
            missing = [k for k in contract if k not in obj]
            return (not missing), salvaged, (f"missing key(s): {', '.join(map(str, missing))}" if missing else "")
        if isinstance(contract, dict):
            _check_schema(obj, contract)
            return True, salvaged, ""
        return False, salvaged, f"unsupported contract type {type(contract).__name__}"
    except Exception as e:
        return False, False, f"{type(e).__name__}: {e}"


def check_items_against_contract(items, contract, max_failures=5):
    """Validate EVERY item of a sample against the contract. Checking only the first would miss precisely the
    failure this is for — the one that appears at item 400."""
    items = list(items or [])
    r = Result(len(items))
    if contract is None or not items:
        return r
    for i, it in enumerate(items):
        ok, salvaged, why = check_item(it, contract)
        if ok and salvaged:
            r.salvaged += 1
            r.parsed += 1
        elif ok:
            r.parsed += 1
        else:
            r.failed += 1
            if len(r.failures) < max_failures:
                r.failures.append({"index": i, "reason": why})
    return r


def check_envelope(text, expected_ids, results_key="results", id_key="id"):
    """ARITY / completeness for an id-keyed batch envelope — the check `check_item` CANNOT do. A PACKED request
    sends N items and expects ONE envelope {results:[{id,…},…]} carrying EVERY id back exactly once. check_item
    validates each PRESENT item's shape; it is blind to an item that never came back — the model silently OMITS
    ids from results[] (measured ~7% on packed batches), and an envelope of N−1 shape-perfect items passes every
    per-item check. So the fallback decision (adapters `_shape_ok`) made on check_item alone cannot see the loss.

    This checks the ID SET, which is FORMAT (counting ids is mechanical, fully determined by the bytes), never
    meaning. Returns (ok, detail) where detail = {reason, missing, extra, dupes, n_expected, n_got}. `text` may be a
    JSON string/bytes or an already-parsed dict/list; a top-level list is accepted as the results array directly."""
    exp = [str(i) for i in (expected_ids or [])]
    try:
        obj, _sal = _as_obj(text) if isinstance(text, (str, bytes, bytearray)) else (text, False)
    except Exception as e:
        return False, {"reason": f"envelope did not parse: {type(e).__name__}: {e}",
                       "missing": exp, "extra": [], "dupes": [], "n_expected": len(exp), "n_got": 0}
    rows = obj.get(results_key) if isinstance(obj, dict) else obj      # a bare top-level list is the results array
    if not isinstance(rows, (list, tuple)):
        return False, {"reason": f"no '{results_key}' array in the envelope (got {type(rows).__name__})",
                       "missing": exp, "extra": [], "dupes": [], "n_expected": len(exp), "n_got": 0}
    from collections import Counter
    cnt = Counter(str(r.get(id_key)) for r in rows if isinstance(r, dict) and r.get(id_key) is not None)
    exp_set = set(exp)
    missing = [i for i in exp if i not in cnt]                        # sent but never came back
    extra = [g for g in cnt if g not in exp_set]                     # came back but never sent (hallucinated id)
    dupes = [g for g, c in cnt.items() if c > 1]                     # same id answered twice
    ok = not missing and not extra and not dupes
    reason = "" if ok else "; ".join(p for p in (
        (f"missing {len(missing)}: {missing[:5]}" if missing else ""),
        (f"extra {len(extra)}: {extra[:5]}" if extra else ""),
        (f"duplicated {len(dupes)}: {dupes[:5]}" if dupes else "")) if p)
    return ok, {"reason": reason, "missing": missing, "extra": extra, "dupes": dupes,
                "n_expected": len(exp), "n_got": len(cnt)}


def data_signature(items):
    """A stable fingerprint of the INPUTS a test ran on — so a sig tested on three toy rows cannot authorize a
    run over the real corpus. Hashes only; the data itself never leaves the caller (this file stores nothing)."""
    h = hashlib.sha256()
    for it in (items or []):
        try:
            blob = it if isinstance(it, (str, bytes)) else json.dumps(it, sort_keys=True, default=str)
        except Exception:
            blob = repr(it)
        h.update((blob if isinstance(blob, bytes) else blob.encode("utf-8", "ignore")))
        h.update(b"\x1e")
    return h.hexdigest()[:16] if items else ""
