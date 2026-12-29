"""Path containment for values a dashboard HTTP client controls.

Two inputs reach the filesystem: the `{file}` segment of the transcript routes and the
`config_path` field of `POST /api/live-runs` and `POST /api/tasks`. Each test names the
escape it closes. The `/api/tasks` cases failed before the fix: that route handed
`config_path` straight to `load_config`, which accepts any absolute path.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from freemad import RunEventKind, TaskEventKind, register_agent
from freemad.dashboard.app import (
    DashboardConfig,
    _resolve_within,
    _validate_config_path,
    _validate_transcript_filename,
    create_app,
)
from tests.pkg_mad.tasks.test_orchestrator import _QuorumMockAgent

SECRET_MARKER = "TOP-SECRET-MARKER-9f3a"
TRANSCRIPT_NAME = "transcript-20240101-000000.json"
# Mock agents only: if containment ever regresses, a test must not shell out to a real CLI.
VALID_CONFIG = (
    "agents:\n"
    "  - {id: researcher-a, type: quorum_mock, roles: [researcher]}\n"
    "  - {id: planner-a, type: quorum_mock, roles: [planner]}\n"
    "  - {id: reviewer-a, type: quorum_mock, roles: [reviewer]}\n"
    "  - {id: implementer-a, type: quorum_mock, roles: [implementer]}\n"
    "  - {id: verifier-a, type: quorum_mock, roles: [verifier]}\n"
    "  - {id: arbiter-a, type: quorum_mock, roles: [arbiter]}\n"
)


@pytest.fixture()
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A working directory with a sibling the server must never reach into."""
    work = tmp_path / "work"
    work.mkdir()
    outside = tmp_path / "work-evil"
    outside.mkdir()
    register_agent("quorum_mock", _QuorumMockAgent)
    # Not valid YAML, so a server that reads it echoes a fragment in its parse error.
    (outside / "secret.yaml").write_text(
        f"key: [unclosed, {SECRET_MARKER}\n", encoding="utf-8"
    )
    (outside / "valid.yaml").write_text(VALID_CONFIG, encoding="utf-8")
    monkeypatch.chdir(work)
    return tmp_path


def _client(root: Path) -> TestClient:
    work = root / "work"
    return TestClient(
        create_app(
            DashboardConfig(
                transcripts_dir=str(work / "transcripts"),
                task_store_path=work / "tasks.db",
                task_artifacts_dir=work / "artifacts",
                override_path=work / "override.yaml",
                override_base=work / "missing-base.yaml",
            )
        )
    )


def _escapes(root: Path) -> dict[str, str]:
    outside = root / "work-evil"
    link = root / "work" / "link.yaml"
    if not link.exists():
        os.symlink(outside / "secret.yaml", link)
    return {
        "absolute": str(outside / "secret.yaml"),
        "dotdot": "../work-evil/secret.yaml",
        "dotdot-valid-config": "../work-evil/valid.yaml",
        "nested-dotdot": "sub/../../work-evil/secret.yaml",
        "symlink": "link.yaml",
    }


ESCAPE_KINDS = ["absolute", "dotdot", "dotdot-valid-config", "nested-dotdot", "symlink"]


@pytest.mark.parametrize("kind", ESCAPE_KINDS)
def test_task_start_rejects_config_path_outside_working_dir(
    sandbox: Path, kind: str
) -> None:
    client = _client(sandbox)
    resp = client.post(
        "/api/tasks",
        json={"goal": "g", "task_type": "plan", "config_path": _escapes(sandbox)[kind]},
    )
    assert resp.status_code == 400
    assert "config_path must" in resp.json()["detail"]
    assert SECRET_MARKER not in resp.text
    assert client.get("/api/tasks").json() == []


@pytest.mark.parametrize("kind", ESCAPE_KINDS)
def test_live_run_rejects_config_path_outside_working_dir(
    sandbox: Path, kind: str
) -> None:
    client = _client(sandbox)
    resp = client.post(
        "/api/live-runs",
        json={"requirement": "r", "config_path": _escapes(sandbox)[kind]},
    )
    assert resp.status_code == 400
    assert "config_path must" in resp.json()["detail"]
    assert SECRET_MARKER not in resp.text


@pytest.mark.parametrize("route", ["/api/tasks", "/api/live-runs"])
def test_config_path_inside_working_dir_is_still_read(
    sandbox: Path, route: str
) -> None:
    """The legitimate case is unchanged: a relative path under cwd reaches the loader."""
    (sandbox / "work" / "conf").mkdir()
    (sandbox / "work" / "conf" / "broken.yaml").write_text(
        "key: [unclosed, INSIDE-MARKER\n", encoding="utf-8"
    )
    client = _client(sandbox)
    resp = client.post(
        route,
        json={
            "goal": "g",
            "requirement": "r",
            "task_type": "plan",
            "config_path": "conf/../conf/broken.yaml",
        },
    )
    assert resp.status_code == 400
    assert resp.json()["detail"].startswith("config error: could not parse YAML")


def _drain(client: TestClient, url: str, terminal: set[str]) -> list[str]:
    kinds: list[str] = []
    with client.websocket_connect(url) as ws:
        while True:
            kind = (ws.receive_json().get("event") or {}).get("kind")
            if kind:
                kinds.append(kind)
            if kind in terminal:
                return kinds


def test_task_start_accepts_relative_config_path_and_runs(sandbox: Path) -> None:
    work = sandbox / "work"
    (work / "conf").mkdir()
    (work / "conf" / "team.yaml").write_text(VALID_CONFIG, encoding="utf-8")
    (work / "ws").mkdir()
    client = _client(sandbox)
    resp = client.post(
        "/api/tasks",
        json={
            "goal": "Plan it.",
            "task_type": "plan",
            "workspace_root": str(work / "ws"),
            "config_path": "conf/team.yaml",
        },
    )
    assert resp.status_code == 200
    kinds = _drain(
        client,
        f"/ws/tasks/{resp.json()['task_id']}",
        {
            TaskEventKind.TASK_COMPLETED.value,
            TaskEventKind.TASK_FAILED.value,
            TaskEventKind.TASK_PAUSED.value,
        },
    )
    assert TaskEventKind.TASK_COMPLETED.value in kinds


def test_live_run_accepts_relative_config_path_and_runs(sandbox: Path) -> None:
    work = sandbox / "work"
    (work / "team.yaml").write_text(VALID_CONFIG, encoding="utf-8")
    client = _client(sandbox)
    resp = client.post(
        "/api/live-runs",
        json={"requirement": "r", "max_rounds": 1, "config_path": "./team.yaml"},
    )
    assert resp.status_code == 200
    terminal = {
        RunEventKind.RUN_COMPLETED.value,
        RunEventKind.RUN_FAILED.value,
        RunEventKind.RUN_BUDGET_EXCEEDED.value,
    }
    kinds = _drain(client, f"/ws/live-runs/{resp.json()['run_id']}", terminal)
    assert RunEventKind.RUN_STARTED.value in kinds


def test_config_path_must_be_a_string(sandbox: Path) -> None:
    client = _client(sandbox)
    resp = client.post(
        "/api/tasks", json={"goal": "g", "task_type": "plan", "config_path": 7}
    )
    assert resp.status_code == 400


def test_validate_config_path_returns_resolved_path_for_legitimate_input(
    sandbox: Path,
) -> None:
    work = sandbox / "work"
    (work / "ok.yaml").write_text(VALID_CONFIG, encoding="utf-8")
    assert _validate_config_path(None, work) is None
    assert _validate_config_path("ok.yaml", work) == str((work / "ok.yaml").resolve())
    assert _validate_config_path("./a/../ok.yaml", work) == str(
        (work / "ok.yaml").resolve()
    )


def test_resolve_within_rejects_prefix_sibling_and_nul(sandbox: Path) -> None:
    work = sandbox / "work"
    assert _resolve_within(work, "../work-evil/secret.yaml") is None
    assert _resolve_within(work, str(sandbox / "work-evil")) is None
    assert _resolve_within(work, "..") is None
    assert _resolve_within(work, "a\x00b") is None
    (sandbox / "work-evil" / "dir").mkdir()
    os.symlink(sandbox / "work-evil" / "dir", work / "linkdir")
    assert _resolve_within(work, "linkdir/x.yaml") is None
    # A root that is itself a symlink is still the root.
    os.symlink(work, sandbox / "work-link")
    assert _resolve_within(sandbox / "work-link", "a.yaml") == work.resolve() / "a.yaml"
    assert (
        _resolve_within(Path(os.sep), "etc/x.yaml")
        == Path(os.path.realpath(os.sep + "etc")) / "x.yaml"
    )
    assert _resolve_within(work, ".") == work.resolve()
    assert _resolve_within(work, "a/b.yaml") == work.resolve() / "a" / "b.yaml"


def test_transcript_symlink_pointing_outside_is_not_served_or_deleted(
    sandbox: Path,
) -> None:
    client = _client(sandbox)
    target = sandbox / "work-evil" / "private.json"
    target.write_text(json.dumps({"secret": SECRET_MARKER}), encoding="utf-8")
    os.symlink(target, sandbox / "work" / "transcripts" / TRANSCRIPT_NAME)

    for method, url in (
        ("GET", f"/api/runs/{TRANSCRIPT_NAME}"),
        ("GET", f"/runs/{TRANSCRIPT_NAME}"),
        ("DELETE", f"/api/runs/{TRANSCRIPT_NAME}"),
    ):
        resp = client.request(method, url)
        assert resp.status_code == 400, (method, url)
        assert SECRET_MARKER not in resp.text
    assert target.exists()


@pytest.mark.parametrize(
    "name",
    [
        "..%2Fwork-evil%2Fsecret.yaml",
        "%2e%2e%2ftranscript-20240101-000000.json",
        "..%5Ctranscript-20240101-000000.json",
        "transcript-20240101-000000.json%0A",
        "%252e%252e%252ftranscript-20240101-000000.json",
        "transcript-20240101-000000.json%00",
        "transcript-20240101-000000.json%2F..%2F..%2Fwork-evil%2Fprivate.json",
    ],
)
def test_transcript_routes_reject_encoded_traversal(sandbox: Path, name: str) -> None:
    client = _client(sandbox)
    for method, url in (
        ("GET", f"/api/runs/{name}"),
        ("GET", f"/runs/{name}"),
        ("DELETE", f"/api/runs/{name}"),
    ):
        resp = client.request(method, url)
        assert resp.status_code in (400, 404), (method, url, resp.status_code)
        assert SECRET_MARKER not in resp.text


def test_transcript_filename_must_match_exactly(sandbox: Path) -> None:
    root = sandbox / "work"
    assert (
        _validate_transcript_filename(TRANSCRIPT_NAME, root)
        == root.resolve() / TRANSCRIPT_NAME
    )
    for bad in (TRANSCRIPT_NAME + "\n", "../" + TRANSCRIPT_NAME, "/" + TRANSCRIPT_NAME):
        with pytest.raises(HTTPException) as excinfo:
            _validate_transcript_filename(bad, root)
        assert excinfo.value.status_code == 400
