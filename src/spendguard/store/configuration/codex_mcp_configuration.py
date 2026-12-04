"""Authoritative discovery and validation of Codex MCP configuration."""
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse

try:
    import tomllib
except ImportError:
    import tomli as tomllib

CODEX_CONFIG_FILENAME = "config.toml"
CODEX_DEFAULT_HOME = "~/.codex"
CODEX_HOME_ENV = "CODEX_HOME"


@dataclass(frozen=True)
class CodexConfiguredMcpServer:
    name: str
    transport: str
    argv: tuple[str, ...]
    enabled: bool
    url: str | None = None


def resolve_codex_configuration_home(env: Mapping[str, str] | None = None) -> Path:
    environment = os.environ if env is None else env
    return Path(environment.get(CODEX_HOME_ENV) or CODEX_DEFAULT_HOME).expanduser()


def parse_codex_mcp_entry(name: str, entry: object) -> CodexConfiguredMcpServer:
    def invalid(reason):
        raise ValueError(f"Codex MCP server {name!r}: {reason}")

    if not isinstance(entry, dict):
        invalid("must be a table")
    enabled = entry.get("enabled", True)
    if not isinstance(enabled, bool):
        invalid("enabled must be a boolean")
    command, url = entry.get("command"), entry.get("url")
    transport = entry.get("transport")
    if transport not in (None, "stdio", "http", "streamable_http"):
        invalid("unsupported transport")
    if command is not None and url is None and transport in (None, "stdio"):
        args = entry.get("args", [])
        if not isinstance(command, str) or not command:
            invalid("command must be a nonempty string")
        if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
            invalid("args must be a list of strings")
        return CodexConfiguredMcpServer(name, "stdio", (command, *args), enabled)
    if url is not None and command is None and transport in (None, "http", "streamable_http"):
        if not isinstance(url, str):
            invalid("url must be a string")
        try:
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                invalid("url must be an absolute HTTP(S) URL")
            _ = parsed.port
        except ValueError as exc:
            invalid(f"invalid URL: {exc}")
        return CodexConfiguredMcpServer(name, "http", (), enabled, url)
    invalid("expected exactly one compatible command or URL transport")


def read_codex_mcp_configuration(env: Mapping[str, str] | None = None):
    """Return validated server records and the complete configuration; errors fail closed."""
    path = resolve_codex_configuration_home(env) / CODEX_CONFIG_FILENAME
    try:
        with path.open("rb") as stream:
            settings = tomllib.load(stream)
    except (OSError, ValueError) as exc:
        raise type(exc)(f"Codex config {path}: {exc}") from exc
    servers = settings.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ValueError("Codex mcp_servers must be a table")
    return {name: parse_codex_mcp_entry(name, entry) for name, entry in servers.items()}, settings
