"""Load and validate the agents.toml registry.

The on-disk TOML is the source of truth. We parse, validate, and surface a
list[AgentConfig]. Mirroring into sqlite is a phase-B concern; for the thin
slice we keep everything in-memory.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .runtime import AgentRuntimeConfig

__all__ = ["AgentConfig", "load", "default_registry_path"]


@dataclass(frozen=True)
class AgentConfig:
    name: str
    bot_token_ref: str
    system_prompt_path: Path | None
    allowed_tools: tuple[str, ...]
    vault_subset_manifest: tuple[str, ...]
    chat_id_allowlist: frozenset[int]
    vault_dir: Path = field(default=Path())

    def runtime_config(self) -> AgentRuntimeConfig:
        return AgentRuntimeConfig(
            name=self.name,
            vault_dir=self.vault_dir,
            system_prompt_path=self.system_prompt_path,
            allowed_tools=self.allowed_tools,
        )


def default_registry_path() -> Path:
    return Path(os.environ.get("JAF_REGISTRY_PATH", "./agents.toml"))


def _agents_dir() -> Path:
    return Path(os.environ.get("JAF_AGENTS_DIR", "./data/agents"))


def _data_dir() -> Path:
    return Path(os.environ.get("JAF_DATA_DIR", "./state"))


def load(path: Path | None = None) -> list[AgentConfig]:
    """Parse and validate agents.toml. Raises ValueError on bad input."""
    path = path or default_registry_path()
    if not path.exists():
        raise FileNotFoundError(f"registry not found: {path}")
    raw = tomllib.loads(path.read_text())
    rows = raw.get("agent") or []
    if not isinstance(rows, list):
        raise ValueError("agents.toml: [[agent]] must be a list")

    agents: list[AgentConfig] = []
    seen_names: set[str] = set()
    for i, row in enumerate(rows):
        agents.append(_parse_row(i, row, seen_names))
    return agents


def _parse_row(idx: int, row: dict, seen_names: set[str]) -> AgentConfig:
    def _req(key: str, type_: type) -> object:
        if key not in row:
            raise ValueError(f"agents.toml: [[agent]] #{idx} missing required field '{key}'")
        v = row[key]
        if not isinstance(v, type_):
            raise ValueError(
                f"agents.toml: [[agent]] #{idx} '{key}' has wrong type: "
                f"expected {type_.__name__}, got {type(v).__name__}"
            )
        return v

    name = _req("name", str)
    if not isinstance(name, str) or not name:
        raise ValueError(f"agents.toml: [[agent]] #{idx} 'name' must be non-empty")
    if name in seen_names:
        raise ValueError(f"agents.toml: duplicate agent name '{name}'")
    seen_names.add(name)

    bot_token_ref = _req("bot_token_ref", str)
    if not isinstance(bot_token_ref, str) or not bot_token_ref.startswith("op://"):
        raise ValueError(
            f"agents.toml: [[agent]] '{name}' bot_token_ref must be an op:// URI"
        )

    system_prompt_path_str = row.get("system_prompt_path")
    system_prompt_path: Path | None = None
    if isinstance(system_prompt_path_str, str) and system_prompt_path_str:
        candidate = Path(system_prompt_path_str)
        if not candidate.is_absolute():
            candidate = _data_dir() / candidate
        system_prompt_path = candidate

    allowed_tools_raw = row.get("allowed_tools", [])
    if not isinstance(allowed_tools_raw, list) or not all(
        isinstance(x, str) for x in allowed_tools_raw
    ):
        raise ValueError(
            f"agents.toml: [[agent]] '{name}' allowed_tools must be a list[str]"
        )
    allowed_tools = tuple(allowed_tools_raw)

    manifest_raw = row.get("vault_subset_manifest", [])
    if not isinstance(manifest_raw, list) or not all(
        isinstance(x, str) for x in manifest_raw
    ):
        raise ValueError(
            f"agents.toml: [[agent]] '{name}' vault_subset_manifest must be a list[str]"
        )
    manifest = tuple(manifest_raw)

    allowlist_raw = row.get("chat_id_allowlist", [])
    if not isinstance(allowlist_raw, list) or not all(
        isinstance(x, int) for x in allowlist_raw
    ):
        raise ValueError(
            f"agents.toml: [[agent]] '{name}' chat_id_allowlist must be a list[int]"
        )
    allowlist = frozenset(allowlist_raw)

    vault_dir = _agents_dir() / name / "vault"

    return AgentConfig(
        name=name,
        bot_token_ref=bot_token_ref,
        system_prompt_path=system_prompt_path,
        allowed_tools=allowed_tools,
        vault_subset_manifest=manifest,
        chat_id_allowlist=allowlist,
        vault_dir=vault_dir,
    )
