"""Subprocess wrapper around `claude -p --output-format json`.

One call to `run_turn` = one user message processed end-to-end:
  - if a prior session_id is supplied, the subprocess uses --resume <id>;
  - otherwise a fresh session is started and the new session_id is parsed
    out of the JSON result and returned to the caller.

The caller (the dispatcher) is responsible for persisting that session_id
into the SessionStore before sending the reply.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path

from .logging_setup import get_logger

log = get_logger(__name__)

DEFAULT_TIMEOUT_SECONDS = 300
CLAUDE_BIN = os.environ.get("JAF_CLAUDE_BIN", "claude")


class RuntimeError_(Exception):
    """Raised when the claude subprocess fails or times out."""


class ClaudeTimeout(RuntimeError_):
    pass


class ClaudeFailure(RuntimeError_):
    def __init__(self, returncode: int, stderr: str) -> None:
        super().__init__(f"claude -p exited {returncode}: {stderr[:500]}")
        self.returncode = returncode
        self.stderr = stderr


class ClaudeParseError(RuntimeError_):
    pass


@dataclass(frozen=True)
class TurnResult:
    reply: str
    session_id: str
    duration_ms: int | None = None
    total_cost_usd: float | None = None


@dataclass(frozen=True)
class AgentRuntimeConfig:
    """Subset of AgentConfig that runtime.py actually needs."""

    name: str
    vault_dir: Path
    system_prompt_path: Path | None
    allowed_tools: tuple[str, ...]


async def run_turn(
    agent: AgentRuntimeConfig,
    text: str,
    session_id: str | None,
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    oauth_token: str | None = None,
) -> TurnResult:
    """Run one turn against `claude -p`. Returns (reply, new_session_id).

    Args:
        agent: which agent this turn is for. Subprocess cwd is set to vault_dir.
        text: the user's message text.
        session_id: prior session id to resume, or None for a fresh session.
        timeout: per-turn wall-clock cap in seconds.
        oauth_token: overrides CLAUDE_CODE_OAUTH_TOKEN from the env.

    Raises:
        ClaudeTimeout, ClaudeFailure, ClaudeParseError on subprocess problems.
    """
    argv: list[str] = [CLAUDE_BIN, "-p", "--output-format", "json"]
    if session_id:
        argv += ["--resume", session_id]
    if agent.system_prompt_path and not session_id:
        # System prompt only seeds the first turn; subsequent turns inherit it
        # via --resume.
        argv += ["--append-system-prompt", agent.system_prompt_path.read_text()]
    if agent.allowed_tools:
        argv += ["--allowedTools", ",".join(agent.allowed_tools)]
    argv += [text]

    env = os.environ.copy()
    if oauth_token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = oauth_token
    # We never want claude -p to read an Anthropic API key by accident; force
    # OAuth-only auth.
    env.pop("ANTHROPIC_API_KEY", None)

    log.info(
        "claude.spawn",
        agent=agent.name,
        cwd=str(agent.vault_dir),
        resume=bool(session_id),
        timeout=timeout,
    )

    agent.vault_dir.mkdir(parents=True, exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(agent.vault_dir),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        proc.kill()
        await proc.wait()
        log.error("claude.timeout", agent=agent.name, timeout=timeout)
        raise ClaudeTimeout(f"claude -p exceeded {timeout}s for agent {agent.name}") from exc

    stdout = stdout_b.decode("utf-8", errors="replace")
    stderr = stderr_b.decode("utf-8", errors="replace")

    if proc.returncode != 0:
        log.error(
            "claude.failure",
            agent=agent.name,
            returncode=proc.returncode,
            stderr_head=stderr[:500],
        )
        raise ClaudeFailure(proc.returncode or -1, stderr)

    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        log.error("claude.parse_error", agent=agent.name, stdout_head=stdout[:500])
        raise ClaudeParseError(f"could not parse claude -p output: {exc}") from exc

    reply = payload.get("result")
    new_session_id = payload.get("session_id")
    if not isinstance(reply, str) or not isinstance(new_session_id, str):
        raise ClaudeParseError(
            f"unexpected claude -p payload shape: keys={list(payload)[:8]}"
        )

    log.info(
        "claude.success",
        agent=agent.name,
        session_id=new_session_id,
        duration_ms=payload.get("duration_ms"),
        cost_usd=payload.get("total_cost_usd"),
    )

    return TurnResult(
        reply=reply,
        session_id=new_session_id,
        duration_ms=payload.get("duration_ms"),
        total_cost_usd=payload.get("total_cost_usd"),
    )
