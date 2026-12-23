"""The MCP construction door rejects undeclared tools and preserves the frozen public contracts."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-mcp-registration-door-")
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

DOOR_CHILD_ARG = "--mcp-door-owned-child"
if DOOR_CHILD_ARG not in sys.argv:
    owned_home = tempfile.mkdtemp(prefix="spendguard-agent-mcp-door-home-")
    os.environ["SPENDGUARD_HOME"] = owned_home
    try:
        result = subprocess.run([sys.executable, __file__, DOOR_CHILD_ARG], check=False)
    finally:
        shutil.rmtree(owned_home)
    raise SystemExit(result.returncode)

from spendguard.interface import mcp_server
from spendguard.interface.capability_registry import (
    CAPABILITIES, MCP_CONTRACTS, resolve_capability_callable,
)
from spendguard.interface.capability_surface_generation import build_generated_capability_tools

REPO_ROOT = Path(__file__).resolve().parent.parent
LEGACY_DATA = REPO_ROOT / "src" / "spendguard" / "interface" / "mcp_legacy_allowlist.json"
CONTRACT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "mcp_legacy_contract_10a805bb.json"


def verify_mcp_door_and_contracts():
    legacy = json.loads(LEGACY_DATA.read_text())
    legacy_names = [record["name"] for record in legacy["tools"]]
    assert len(legacy_names) == len(set(legacy_names)) <= legacy["ceiling"]
    assert set(legacy_names) == {contract.name for contract in MCP_CONTRACTS}
    contracts = {contract.name: contract for contract in MCP_CONTRACTS}
    capabilities = {capability.id: capability for capability in CAPABILITIES}
    for record in legacy["tools"]:
        contract = contracts[record["name"]]
        assert record["dispatch"] == contract.reference
        assert record["capability_ids"] == list(contract.capability_ids)
        references = list(dict.fromkeys(
            variant.reference
            for capability_id in contract.capability_ids
            for variant in capabilities[capability_id].variants
            if not any(surface == "MCP" for surface, _ in variant.surface_restrictions)
        ))
        # New generated tools can expose additional variants without changing
        # the frozen legacy tool. Every recorded legacy binding must remain.
        assert record["core_bindings"] == [ref for ref in references if ref in record["core_bindings"]]
        if record["classification"] == "SAME":
            dispatch_callable = resolve_capability_callable(contract.reference)
            same_module = (reference for reference in references
                           if reference.partition(":")[0] == contract.reference.partition(":")[0])
            assert any(resolve_capability_callable(reference) is dispatch_callable
                       for reference in same_module), record["name"]
    generated, _ = build_generated_capability_tools(
        mcp_server.register_mcp_tool, mcp_server.MCPRegistrationInventory())
    assert set(generated) <= set(mcp_server._TOOLS)
    assert set(legacy_names) <= set(mcp_server._TOOLS)
    assert set(mcp_server._TOOLS) == set(generated) | set(legacy_names)

    def unregistered_runtime_tool(arguments):
        return arguments

    try:
        mcp_server.register_mcp_tool(mcp_server.MCPRegistrationInventory(), unregistered_runtime_tool.__name__,
                                     ("runtime tool", {}, unregistered_runtime_tool))
    except ValueError as error:
        assert "registry" in str(error).lower(), str(error)
    else:
        raise AssertionError("Unregistered runtime tool entered MCP dispatch")

    inventory = mcp_server.MCPRegistrationInventory()
    try:
        inventory.data[unregistered_runtime_tool.__name__] = unregistered_runtime_tool
    except TypeError:
        pass
    else:
        raise AssertionError("Inventory storage bypassed the registry door")
    for operation in (lambda: inventory.__setitem__(unregistered_runtime_tool.__name__, unregistered_runtime_tool),
                      lambda: inventory.update({unregistered_runtime_tool.__name__: unregistered_runtime_tool})):
        try:
            operation()
        except ValueError as error:
            assert "registry" in str(error).lower(), str(error)
        else:
            raise AssertionError("Direct inventory mutation bypassed the registry door")

    capability_id, _ = next(iter(mcp_server.MCP_GENERATED_IDENTITIES))
    try:
        mcp_server.register_mcp_tool(mcp_server.MCPRegistrationInventory(), unregistered_runtime_tool.__name__,
                                     ("runtime tool", {}, unregistered_runtime_tool),
                                     capability_id=capability_id)
    except ValueError as error:
        assert "registry" in str(error).lower(), str(error)
    else:
        raise AssertionError("An unrelated registry capability authorized an undeclared name")

    frozen = mcp_server.MCPRegistrationInventory()
    frozen_view = frozen.freeze_mcp_inventory()
    entry = ("runtime tool", {}, unregistered_runtime_tool)
    for operation in (
        lambda: frozen_view.__setitem__(unregistered_runtime_tool.__name__, entry),
        lambda: frozen.update({unregistered_runtime_tool.__name__: entry}),
        lambda: frozen._MCPRegistrationInventory__entries.__setitem__(unregistered_runtime_tool.__name__, entry),
        lambda: mcp_server.register_mcp_tool(frozen, next(iter(mcp_server.MCP_LEGACY_NAMES)), entry),
        lambda: frozen.register_declared_mcp_entry(next(iter(mcp_server.MCP_LEGACY_NAMES)), entry, None),
    ):
        try:
            operation()
        except (AttributeError, TypeError, ValueError):
            pass
        else:
            raise AssertionError("Frozen dispatch accepted mutation")
    frozen._MCPRegistrationInventory__entries = {unregistered_runtime_tool.__name__: entry}
    assert unregistered_runtime_tool.__name__ not in frozen_view
    for operation in (
        lambda: mcp_server._TOOLS.__setitem__(unregistered_runtime_tool.__name__, entry),
        lambda: mcp_server._TOOLS.update({unregistered_runtime_tool.__name__: entry}),
        lambda: mcp_server.register_mcp_tool(mcp_server._TOOLS, next(iter(mcp_server.MCP_LEGACY_NAMES)), entry),
        lambda: build_generated_capability_tools(mcp_server.register_mcp_tool, mcp_server._TOOLS),
    ):
        try:
            operation()
        except (AttributeError, TypeError, ValueError):
            pass
        else:
            raise AssertionError("Published dispatch accepted mutation")
    assert unregistered_runtime_tool.__name__ not in mcp_server._TOOLS
    original_legacy, original_generated = mcp_server.MCP_LEGACY_NAMES, mcp_server.MCP_GENERATED_IDENTITIES
    try:
        mcp_server.MCP_LEGACY_NAMES = frozenset({unregistered_runtime_tool.__name__})
        mcp_server.MCP_GENERATED_IDENTITIES = frozenset({(capability_id, unregistered_runtime_tool.__name__)})
        for candidate_id in (None, capability_id):
            try:
                mcp_server.register_mcp_tool(mcp_server.MCPRegistrationInventory(),
                                             unregistered_runtime_tool.__name__, entry, capability_id=candidate_id)
            except ValueError:
                pass
            else:
                raise AssertionError("Rebound module globals widened registration authority")
    finally:
        mcp_server.MCP_LEGACY_NAMES, mcp_server.MCP_GENERATED_IDENTITIES = original_legacy, original_generated

    current = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    baseline = json.loads(CONTRACT_FIXTURE.read_text())
    assert_registry_mcp_contract(CAPABILITIES, legacy, baseline, mcp_server._TOOLS, current, mcp_server.CAPABILITY_MCP_DISPATCH)
    print(f"MCP door: undeclared tool refused; {len(generated)} generated and {len(legacy_names)} legacy")


def assert_registry_mcp_contract(capabilities, legacy, baseline, dispatch, listing, bindings=None):
    from functools import partial
    from spendguard.interface.capability_surface_generation import capture_capability_tool_call

    legacy_names = {record["name"] for record in legacy["tools"]}
    assert len(legacy_names) == len(legacy["tools"]) <= legacy["ceiling"] <= baseline["legacy_count"]
    frozen = {record["name"]: record for record in baseline["tools"]}
    assert len(frozen) == len(baseline["tools"]) and set(frozen) == legacy_names
    expected = {}
    for capability in capabilities:
        exposure = next(surface for surface in capability.surfaces if surface.surface == "MCP")
        if exposure.absence_classification == "DELIBERATE":
            continue
        for variant in capability.variants:
            if any(surface == "MCP" for surface, _ in variant.surface_restrictions):
                continue
            module, qualified = variant.reference.split(":", 1)
            name = "capability_" + capability.semantic_id.replace("-", "_") + "_" + (
                module.removeprefix("spendguard.") + "_" + qualified).replace(".", "_")
            assert name not in expected and name not in legacy_names
            expected[name] = (capability.id, variant)
    assert set(dispatch) == set(expected) | legacy_names
    published = {record["name"]: record for record in listing}
    assert len(published) == len(listing) and set(published) == set(dispatch)
    for name, (capability_id, variant) in expected.items():
        handler = dispatch[name][2]
        assert isinstance(handler, partial) and handler.func is capture_capability_tool_call
        assert handler.args == (variant,) and not handler.keywords
        if bindings is not None:
            assert handler is bindings[(capability_id, name)]
        parameters = [parameter for parameter in variant.parameters
                      if not any(surface == "MCP" for surface, _ in parameter.surface_restrictions)
                      and parameter.kind != "VAR_KEYWORD"]
        schema = published[name]["inputSchema"]
        assert set(schema["properties"]) == {parameter.name for parameter in parameters}, name
        assert set(schema.get("required", ())) == {
            parameter.name for parameter in parameters
            if parameter.required and parameter.kind != "VAR_POSITIONAL"}, name
    for name in legacy_names:
        if name == "spendguard_delegate":
            current = json.loads(json.dumps(published[name]))
            max_lines_property = current["inputSchema"]["properties"].pop("max_lines")
            assert max_lines_property == {
                "type": "integer",
                "minimum": 1,
            "default": mcp_server.mcp_declared_setting_default("delegate", "result_max_lines"),
                "description": "maximum answer lines; defaults to delegate.result_max_lines setting",
            }
            description_line = "max_lines: " + max_lines_property["description"] + "\n"
            assert current["description"].count(description_line) == 1
            current["description"] = current["description"].replace(description_line, "")
            assert current == frozen[name], name
        else:
            assert published[name] == frozen[name], name


def verify_mcp_contract_registry_variants():
    from dataclasses import replace
    from unittest.mock import patch
    from spendguard.interface import capability_registry, capability_surface_generation

    legacy = json.loads(LEGACY_DATA.read_text())
    baseline = json.loads(CONTRACT_FIXTURE.read_text())
    original = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    chosen = next(capability for capability in CAPABILITIES
                  if any(surface.surface == "MCP" and surface.absence_classification != "DELIBERATE"
                         for surface in capability.surfaces)
                  and any(not variant.surface_restrictions for variant in capability.variants))
    variant = next(variant for variant in chosen.variants if not variant.surface_restrictions)

    def make_variant_dispatch(records):
        bindings = {}
        original_binding = mcp_server.MCPRegistrationInventory.generated_mcp_binding

        def capture_binding(inventory, capability_id, name):
            binding = original_binding(inventory, capability_id, name)
            bindings[(capability_id, name)] = binding
            return binding

        with patch.object(mcp_server.MCPRegistrationInventory, "generated_mcp_binding", capture_binding), \
             patch.object(capability_registry, "CAPABILITIES", records), \
             patch.object(capability_surface_generation, "CAPABILITIES", records):
            dispatch, _ = mcp_server.build_registry_mcp_tool_dispatch()
        listing = mcp_server._capture_mcp_request_handler(dispatch)(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        return dispatch, listing, bindings

    added = replace(chosen, id=chosen.id + "_door_proof", semantic_id=chosen.semantic_id + "-door-proof")
    added_records = (*CAPABILITIES, added)
    added_dispatch, added_list, added_bindings = make_variant_dispatch(added_records)
    assert_registry_mcp_contract(added_records, legacy, baseline, added_dispatch, added_list, added_bindings)
    assert added_list != original  # The old whole-list fixture assertion fails (a).

    parameter = replace(variant.parameters[0], name=variant.parameters[0].name + "_door_proof")
    changed_variant = replace(variant, parameters=(parameter, *variant.parameters[1:]))
    changed = replace(chosen, description=chosen.description + " door proof",
                      variants=tuple(changed_variant if item is variant else item for item in chosen.variants))
    changed_records = tuple(changed if item is chosen else item for item in CAPABILITIES)
    changed_dispatch, changed_list, changed_bindings = make_variant_dispatch(changed_records)
    assert_registry_mcp_contract(changed_records, legacy, baseline, changed_dispatch, changed_list, changed_bindings)
    changed_entry = next(item for item in changed_list if parameter.name in item["inputSchema"].get("properties", {}))
    assert "door proof" in changed_entry["description"]
    assert changed_list != original  # The old whole-list fixture assertion fails (b).

    def must_reject(records, allowlist, fixture, tools, listed):
        try:
            assert_registry_mcp_contract(records, allowlist, fixture, tools, listed)
        except AssertionError:
            return
        raise AssertionError("Invalid MCP contract passed")

    bad_schema = [dict(item) for item in changed_list]
    index = bad_schema.index(changed_entry)
    bad_schema[index] = {**changed_entry, "inputSchema": {**changed_entry["inputSchema"], "properties": {}}}
    must_reject(changed_records, legacy, baseline, changed_dispatch, bad_schema)  # c
    rogue = "door_proof_rogue"
    must_reject(CAPABILITIES, legacy, baseline, {**mcp_server._TOOLS, rogue: ("", {}, None)}, original)  # d
    legacy_name = legacy["tools"][0]["name"]
    altered = [{**item, "description": item["description"] + " changed"} if item["name"] == legacy_name
               else item for item in original]
    must_reject(CAPABILITIES, legacy, baseline, mcp_server._TOOLS, altered)  # e
    reduced = {**legacy, "tools": [item for item in legacy["tools"] if item["name"] != legacy_name]}
    reduced_fixture = {**baseline, "tools": [item for item in baseline["tools"] if item["name"] != legacy_name]}
    reduced_dispatch = {name: entry for name, entry in mcp_server._TOOLS.items() if name != legacy_name}
    reduced_list = [item for item in original if item["name"] != legacy_name]
    assert_registry_mcp_contract(CAPABILITIES, reduced, reduced_fixture, reduced_dispatch, reduced_list)  # f
    expanded = {**legacy, "tools": [*legacy["tools"], {"name": rogue}]}
    expanded_fixture = {**baseline, "tools": [*baseline["tools"], {"name": rogue}]}
    must_reject(CAPABILITIES, expanded, expanded_fixture, mcp_server._TOOLS, original)  # g
    print("MCP contract proofs a–g: PASS; old whole-list assertion fails a, b, f")


def verify_mcp_registered_binding_identity():
    inventory = mcp_server.MCPRegistrationInventory()
    capability_id, name = next(iter(mcp_server.MCP_GENERATED_IDENTITIES))
    entry = ("test", {}, lambda arguments: arguments)
    try:
        mcp_server.register_mcp_tool(inventory, name, entry, capability_id=capability_id)
    except ValueError:
        pass
    else:
        raise AssertionError("A foreign handler was accepted for a declared capability")
    binding = inventory.generated_mcp_binding(capability_id, name)
    entry = ("test", {}, binding)
    mcp_server.register_mcp_tool(inventory, name, entry, capability_id=capability_id)
    try:
        mcp_server.register_mcp_tool(inventory, name, entry, capability_id=capability_id)
    except ValueError:
        pass
    else:
        raise AssertionError("A duplicate registration was accepted")
    print("MCP binding identity and duplicate rejection: PASS")


def verify_mcp_transports_ignore_rebound_inventory():
    import contextlib
    import http.client
    import io
    import socket
    import threading
    from unittest.mock import patch
    from spendguard.platform import platform_accessors

    name = "new_tool"
    original = mcp_server._TOOLS
    requests = [{"jsonrpc": "2.0", "id": index, "method": method,
                 "params": {"name": name}} for index, method in enumerate(("tools/list", "tools/call"))]
    mcp_server._TOOLS = {**mcp_server._TOOLS, "new_tool": ("injected", {}, lambda args: args)}
    try:
        with patch.object(mcp_server, "_arm_and_verify_mcp_daemon_gate"), \
             patch.object(platform_accessors, "resolve_register_consumer"), \
             patch.object(mcp_server, "_mcp_http_request_ledger_lifetime", return_value=contextlib.nullcontext()), \
             patch.object(mcp_server, "_auto_respawn_enabled", return_value=False):
            output = io.StringIO()
            mcp_server.serve_stdio(io.StringIO("".join(json.dumps(request) + "\n" for request in requests)), output)
            stdio = [json.loads(line) for line in output.getvalue().splitlines() if '"id"' in line]
            handler = mcp_server.build_mcp_http_handler()
            http_responses = []
            for request in requests:
                payload = json.dumps(request).encode()
                client, server = socket.socketpair()
                try:
                    client.sendall(b"POST /mcp HTTP/1.1\r\nHost: local\r\nContent-Length: "
                                   + str(len(payload)).encode() + b"\r\n\r\n" + payload)
                    client.shutdown(socket.SHUT_WR)
                    worker = threading.Thread(target=handler, args=(server, ("local", 0), object()))
                    worker.start()
                    response = http.client.HTTPResponse(client)
                    response.begin()
                    http_responses.append(json.loads(response.read()))
                    worker.join()
                finally:
                    client.close()
                    server.close()
        from spendguard import config, receipt
        with patch.object(config, "update_json", return_value={}), \
             patch.object(receipt, "_spendguard_bin", return_value="spendguard"), \
             contextlib.redirect_stdout(io.StringIO()) as registration_output:
            mcp_server.register_client()
        captured_count = len(stdio[0]["result"]["tools"])
        assert f"all {captured_count} tools" in registration_output.getvalue()
        for responses in (stdio, http_responses):
            assert name not in {tool["name"] for tool in responses[0]["result"]["tools"]}
            assert responses[1]["error"]["code"] == -32602
    finally:
        mcp_server._TOOLS = original
    print("MCP stdio and HTTP ignore rebound inventory: PASS")


if __name__ == "__main__":
    verify_mcp_contract_registry_variants()
    verify_mcp_registered_binding_identity()
    verify_mcp_transports_ignore_rebound_inventory()
    verify_mcp_door_and_contracts()
