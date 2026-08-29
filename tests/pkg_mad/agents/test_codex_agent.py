from __future__ import annotations

import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from freemad.agents.codex_agent import OpenAICodexAgent
from freemad.config import (
    AgentConfig,
    AgentRuntimeConfig,
    BudgetConfig,
    Config,
    SecurityConfig,
)


def test_codex_timeout_terminates_detached_descendants(tmp_path: Path) -> None:
    marker = tmp_path / "orphan-survived"
    child_code = (
        "import pathlib,time; "
        "time.sleep(0.5); "
        f"pathlib.Path({str(marker)!r}).write_text('orphan', encoding='utf-8')"
    )
    launcher = tmp_path / "launcher.py"
    launcher.write_text(
        "import subprocess,sys,time\n"
        "subprocess.Popen(\n"
        f"    [sys.executable, '-c', {child_code!r}],\n"
        "    start_new_session=True,\n"
        "    close_fds=True,\n"
        ")\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    executable = sys.executable
    cfg = Config(
        agents=[],
        security=SecurityConfig(
            cli_allowed_commands=[executable],
            cli_timeout_ms=100,
        ),
        budget=BudgetConfig(max_agent_time_sec=0.1),
    )
    agent_cfg = AgentConfig(
        id="codex",
        type="openai_codex",
        cli_command=f"{shlex.quote(executable)} {shlex.quote(str(launcher))}",
        timeout=0.1,
        config=AgentRuntimeConfig(),
    )
    agent = OpenAICodexAgent(cfg, agent_cfg)

    started_at = time.perf_counter()
    with pytest.raises(subprocess.TimeoutExpired):
        agent.generate("work until timeout")
    elapsed = time.perf_counter() - started_at

    time.sleep(0.8)
    assert elapsed < 0.4, "cleanup waited on a detached descendant holding output pipes"
    assert not marker.exists(), "a timed-out Codex descendant escaped as an orphan"
