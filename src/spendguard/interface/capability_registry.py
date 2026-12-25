"""Declarative, lazy capability inventory shared by user surfaces.

The baseline preserves audited exposure. ``contract_status`` deliberately distinguishes
reviewed parameter contracts from pending work; pending is never an empty-argument promise.
Importing this module loads data only and never imports a capability's implementation.
"""

from dataclasses import dataclass, field
from importlib.resources import files
from importlib import import_module
import json
from typing import Any, Literal

from .capability_cli_projection_models import (
    load_capability_cli_argument_projections,
    load_capability_cli_grammars,
    load_capability_cli_manual_projections,
)


CAPABILITY_REGISTRY_RESOURCE = "capability_registry_data.jsonl"
CAPABILITY_MCP_CONTRACT_RESOURCE = "capability_mcp_contracts.json"

CLI_ARGUMENT_PROJECTIONS = load_capability_cli_argument_projections()
CLI_MANUAL_OPTION_PROJECTIONS = load_capability_cli_manual_projections()
CLI_COMMAND_GRAMMARS = load_capability_cli_grammars()

# Dispatch bindings live in the compiled catalogue. Resolve them only when a
# caller requests the bindings so that importing the registry does not compile
# the catalogue, touch its cache, or load the compiler. The catalogue connection
# caches the immutable result for subsequent accesses in the same process.
def __getattr__(name):
    if name == "CLI_COMMAND_BINDINGS":
        from .capability_catalog_connection import load_capability_cli_dispatch_bindings
        return load_capability_cli_dispatch_bindings()
    raise AttributeError(name)

# Reviewed against adapters.call, output_budget, and vendor_call.call. These are
# contract declarations consumed by generated documentation, not routing policy.
CAPABILITY_ROUTING_GUIDANCE = (
    "For measured money-saving routing, call adapters.call(..., reasoning='best-value', intent=...). "
    "An explicit best-value request may select both model and reasoning effort using measured quality for the intent; "
    "without qualifying evidence it keeps the requested model.",
    "When best-value is inherited from advisor.default_reasoning rather than explicitly requested, a supplied model "
    "stays pinned and the advisor selects its reasoning effort. no_substitution also pins the model.",
    "intent labels adapters.call work for attribution, quality evidence and routing. vendor_call.call uses purpose "
    "for the corresponding intent context and accepts reasoning, rather than an intent keyword.",
    "no_metered_fallback=True is the explicit subscription-only contract: a lane failure returns an error instead "
    "of billing a metered fallback. metered_only on adapters.call explicitly selects paid API execution.",
    "Normal adapters.call and vendor_call.call output budgets come from adapters.output_budget and the model's "
    "published output ceiling; the catalog owns the wire parameter name. Callers MUST NOT pass max_tokens, "
    "max_completion_tokens, or max_output_tokens: these deprecated compatibility arguments are ignored with a "
    "one-time warning. Spendguard owns output-cap NAME and VALUE; billing remains based on actual generated "
    "tokens. Input context limits are checked separately.",
    "vendor_call.call requires a positive deadline_s covering the whole call and every retry; attempts and backoff_s "
    "govern retry handling. adapters.call timeout_s bounds execution, and retries governs retry handling. Each paid "
    "attempt can bill; a shorter output argument is not a money budget.",
    "adapters.call and call_complete results, including failure results, and typed lane refusals report "
    "applied_deadline_s (the whole-call deadline in seconds, or None when unknown), requested_deadline_s (the "
    "caller's own timeout_s, or None), deadline_basis, and deadline_attempts. Each attempt records lane or "
    "provider, timeout_s and elapsed_s; later attempts receive only the remaining deadline. deadline_basis is "
    "caller_timeout, measured_latency, lane_floor, reasoning_floor, lane_ceiling_clamped, lane_cap_clamped, "
    "provider_client_default, or provider_default_unknown; an ask or fan-out member without a stated or measured "
    "deadline reports fan_default. A lane_ceiling_clamped basis also reports "
    "deadline_ceiling_s — the declared per-route ceiling (advisor.lane_deadline_ceilings_s[lane], else "
    "advisor.bulk_deadline_ceiling_s) that reduced the requested deadline. A call that states no timeout "
    "waits at most the executor's own default (advisor.lane_default_timeouts_s); lane_cap_clamped means that "
    "default reduced a longer measured deadline, and deadline_ceiling_s names it. An unknown provider default is never invented.",
    "adapters.call measurement pins model attribution. temperature, top_p and seed are measurement controls that "
    "force paid execution and a pinned model; production calls reject these controls. Anthropic does not support seed.",
)


@dataclass(frozen=True)
class CapabilityMcpContract:
    """Canonical existing tool contract; argument omissions remain omissions."""

    name: str
    description: str
    schema: dict[str, Any]
    reference: str
    capability_ids: tuple[str, ...]


MCP_CONTRACTS = tuple(
    CapabilityMcpContract(**{**declaration, "capability_ids": tuple(declaration["capability_ids"])})
    for declaration in json.loads(
        files(__package__).joinpath(CAPABILITY_MCP_CONTRACT_RESOURCE).read_text(encoding="utf-8")
    )
)


@dataclass(frozen=True)
class CapabilitySchemaNode:
    type: str
    properties: tuple[tuple[str, "CapabilitySchemaNode"], ...] = ()
    items: "CapabilitySchemaNode | None" = None
    enum: tuple[Any, ...] = ()
    python_annotation: str | None = None
    alternatives: tuple["CapabilitySchemaNode", ...] = ()


@dataclass(frozen=True)
class CapabilityParameter:
    name: str
    schema: CapabilitySchemaNode
    required: bool
    default: Any
    default_declared: bool
    default_source: str | None
    help: str
    kind: str = "POSITIONAL_OR_KEYWORD"
    cli_projection_id: str | None = None
    surface_restrictions: tuple[tuple[str, str], ...] = ()
    json_conversion: str | None = None


def capability_schema_from_declaration(declaration: dict[str, Any]) -> CapabilitySchemaNode:
    """Decode a recursive declarative schema without importing runtime callables."""
    # Schema children are decoded recursively so consumers can traverse one
    # immutable representation regardless of nesting. An absent items schema
    # differs from a declared child; an empty list of alternatives is valid.
    return CapabilitySchemaNode(
        type=declaration["type"],
        properties=tuple((key, capability_schema_from_declaration(value))
                         for key, value in declaration.get("properties", {}).items()),
        items=capability_schema_from_declaration(declaration["items"]) if declaration.get("items") else None,
        enum=tuple(declaration.get("enum", ())),
        python_annotation=declaration.get("python_annotation"),
        alternatives=tuple(capability_schema_from_declaration(value)
                           for value in declaration.get("alternatives", ())),
    )


def capability_parameter_from_declaration(parameter: dict[str, Any]) -> CapabilityParameter:
    """Preserve declaration defaults as data; omission never evaluates or injects them."""
    # A default value and its provenance are separate: None can itself be an
    # explicit default, so default_declared cannot be inferred from the value.
    return CapabilityParameter(
        name=parameter["name"], schema=capability_schema_from_declaration(parameter["schema"]),
        required=parameter["required"], default=parameter.get("default"),
        default_declared=parameter.get("default_declared", False),
        default_source=parameter.get("default_source"), help=parameter["help"],
        kind=parameter.get("kind", "POSITIONAL_OR_KEYWORD"),
        cli_projection_id=parameter.get("cli_projection_id"),
        surface_restrictions=tuple(parameter.get("surface_restrictions", {}).items()),
        json_conversion=parameter.get("json_conversion"),
    )


@dataclass(frozen=True)
class CapabilityCallableVariant:
    reference: str
    parameters: tuple[CapabilityParameter, ...]
    returns: str
    documentation: str
    source: str
    constants: dict[str, Any] = field(default_factory=dict)
    parameter_renames: dict[str, str] = field(default_factory=dict)
    argument_mapping: bool = False
    surface_restrictions: tuple[tuple[str, str], ...] = ()
    result_serializer: str | None = None
    result_contract: str | None = None
    cli_names: tuple[str, ...] = ()
    cli_result_is_exit_code: bool = False


@dataclass(frozen=True)
class CapabilityCoreBinding:
    reference: str
    kind: Literal["public_core", "existing_handler", "composition_evidence"]
    anchors: tuple[str, ...]
    extraction_required: bool = False


@dataclass(frozen=True)
class CapabilitySurfaceExposure:
    surface: Literal["CLI", "API", "MCP"]
    present: bool
    names: tuple[str, ...]
    absence_classification: Literal["GAP", "DELIBERATE"] | None
    reason: str
    documentation: str | None
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class Capability:
    id: str
    semantic_id: str
    description: str
    parameters: tuple[CapabilityParameter, ...]
    contract_status: Literal["reviewed_extraction", "source_declared", "pending"]
    contract_notes: str
    core_bindings: tuple[CapabilityCoreBinding, ...]
    surfaces: tuple[CapabilitySurfaceExposure, ...]
    variants: tuple[CapabilityCallableVariant, ...] = ()


def resolve_capability_callable(reference: str):
    """Resolve an explicitly declared module:qualname only when a surface invokes it."""
    module_name, qualified_name = reference.split(":", 1)
    bound_callable = import_module(module_name)
    for component in qualified_name.split("."):
        bound_callable = getattr(bound_callable, component)
    if not callable(bound_callable):
        raise TypeError(f"Capability reference is not callable: {reference}")
    return bound_callable


def validate_capability_result_contract_declarations(declaration, allowed_contract):
    """Reject variant result contracts that have no shared projection."""
    # Fail while loading the inventory rather than allowing an unsupported
    # contract to silently omit evidence when a surface later invokes it.
    for variant in declaration.get("variants", ()):
        if variant.get("result_contract") not in (None, allowed_contract):
            raise ValueError(f"Unknown result contract: {variant['result_contract']}")


def load_capability_registry() -> tuple[Capability, ...]:
    """Read the packaged baseline; pending contracts remain explicit and fail closed."""
    # Keep loading data-only: resolving implementation references here would
    # turn an inventory import into eager imports across the application.
    resource = files(__package__).joinpath(CAPABILITY_REGISTRY_RESOURCE)
    capabilities = []
    from spendguard.domain_context_surface import CALL_TIME_DISCLOSURE_RULE
    registry_lines = resource.read_text(encoding="utf-8").split("\n")
    if registry_lines[-1] == "":
        registry_lines.pop()
    for line in registry_lines:
        declaration = json.loads(line)
        validate_capability_result_contract_declarations(declaration, CALL_TIME_DISCLOSURE_RULE)
        capabilities.append(Capability(
            id=declaration["id"], semantic_id=declaration["semantic_id"],
            description=declaration["description"],
            parameters=tuple(capability_parameter_from_declaration(parameter)
                             for parameter in declaration["parameters"]),
            contract_status=declaration["contract_status"], contract_notes=declaration["contract_notes"],
            core_bindings=tuple(CapabilityCoreBinding(
                reference=binding["reference"], kind=binding["kind"],
                anchors=tuple(binding["anchors"]), extraction_required=binding.get("extraction_required", False),
            ) for binding in declaration["core_bindings"]),
            surfaces=tuple(CapabilitySurfaceExposure(
                surface=surface["surface"], present=surface["present"], names=tuple(surface["names"]),
                absence_classification=surface["absence_classification"], reason=surface["reason"],
                documentation=surface["documentation"], evidence=tuple(surface["evidence"]),
            ) for surface in declaration["surfaces"]),
            variants=tuple(CapabilityCallableVariant(
                reference=variant["reference"],
                parameters=tuple(capability_parameter_from_declaration(parameter)
                                 for parameter in variant["parameters"]),
                returns=variant["returns"], documentation=variant["documentation"], source=variant["source"],
                constants=variant.get("constants", {}),
                parameter_renames=variant.get("parameter_renames", {}),
                argument_mapping=variant.get("argument_mapping", False),
                surface_restrictions=tuple(variant.get("surface_restrictions", {}).items()),
                result_serializer=variant.get("result_serializer"),
                result_contract=variant.get("result_contract"),
                cli_names=tuple(variant.get("cli_names", ())),
                cli_result_is_exit_code=variant.get("cli_result_is_exit_code", False),
            ) for variant in declaration.get("variants", [])),
        ))
    return tuple(capabilities)


CAPABILITIES = load_capability_registry()
# The queue option's help is projected from the capability description after the
# declarations load. This keeps the CLI, API and generated MCP contracts on the
# same wording while preserving every other manually declared option attribute.
# The queue counters remain numeric; their retention and lower-bound semantics
# belong in the description rather than in the values returned to callers.
CLI_MANUAL_OPTION_PROJECTIONS = {
    **CLI_MANUAL_OPTION_PROJECTIONS,
    "lanes/--queue": {**CLI_MANUAL_OPTION_PROJECTIONS["lanes/--queue"],
                      "help": next(cap.description for cap in CAPABILITIES if cap.semantic_id == "lanes__23")},
}
