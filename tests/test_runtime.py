"""Tests for runtime.run_turn against a fake `claude` binary.

We point JAF_CLAUDE_BIN at a small Python stub that emits the JSON shape
`claude -p --output-format json` actually returns. This lets us cover argv
construction, JSON parsing, error paths, and resume behavior without
touching the real subprocess.
"""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

from jarvis_agent_factory import runtime as runtime_mod
from jarvis_agent_factory.runtime import (
    AgentRuntimeConfig,
    ClaudeFailure,
    ClaudeTimeout,
)


def _install_fake(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-claude"
    script.write_text(f"#!{sys.executable}\n{body}")
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return script


@pytest.fixture(autouse=True)
def _restore_claude_bin(monkeypatch):
    # Each test installs a fake binary; restore the original on teardown.
    yield
    # monkeypatch handles undo automatically


def _activate(bin_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(runtime_mod, "CLAUDE_BIN", str(bin_path))


@pytest.fixture
def agent(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    return AgentRuntimeConfig(
        name="scheduler",
        vault_dir=vault,
        system_prompt_path=None,
        allowed_tools=(),
    )


@pytest.mark.asyncio
async def test_first_turn_returns_session_id(tmp_path, agent, monkeypatch):
    body = (
        'import json, sys\n'
        'sys.stdout.write(json.dumps({'
        '"type":"result","session_id":"sess-FIRST","result":"hello back",'
        '"duration_ms":42,"total_cost_usd":0.001}))\n'
    )
    _activate(_install_fake(tmp_path, body), monkeypatch)
    result = await runtime_mod.run_turn(agent, "hi", session_id=None)
    assert result.session_id == "sess-FIRST"
    assert result.reply == "hello back"
    assert result.duration_ms == 42


@pytest.mark.asyncio
async def test_resume_passes_session_id_arg(tmp_path, agent, monkeypatch):
    # The fake writes its argv to a file we then inspect.
    log = tmp_path / "argv.log"
    body = (
        'import json, sys, pathlib\n'
        f'pathlib.Path({str(log)!r}).write_text("\\0".join(sys.argv))\n'
        'sys.stdout.write(json.dumps({'
        '"type":"result","session_id":"sess-RESUMED","result":"ok"}))\n'
    )
    _activate(_install_fake(tmp_path, body), monkeypatch)
    result = await runtime_mod.run_turn(agent, "follow-up", session_id="sess-PRIOR")
    assert result.session_id == "sess-RESUMED"

    argv = log.read_text().split("\0")
    assert "--resume" in argv
    assert argv[argv.index("--resume") + 1] == "sess-PRIOR"


@pytest.mark.asyncio
async def test_nonzero_exit_raises_failure(tmp_path, agent, monkeypatch):
    body = 'import sys\nsys.stderr.write("boom")\nsys.exit(2)\n'
    _activate(_install_fake(tmp_path, body), monkeypatch)
    with pytest.raises(ClaudeFailure):
        await runtime_mod.run_turn(agent, "hi", session_id=None)


@pytest.mark.asyncio
async def test_timeout_kills_subprocess(tmp_path, agent, monkeypatch):
    body = "import time\ntime.sleep(30)\n"
    _activate(_install_fake(tmp_path, body), monkeypatch)
    with pytest.raises(ClaudeTimeout):
        await runtime_mod.run_turn(agent, "hi", session_id=None, timeout=1)
