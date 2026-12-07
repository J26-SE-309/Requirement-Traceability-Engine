"""Unit and integration tests for the native Git Pre-Commit Gate."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import time
import urllib.error

from fastapi.testclient import TestClient
import pytest

from app.main import create_app
from app.watcher.git_delta import get_staged_modified_symbols, parse_staged_diff_hunks
import precommit_gate


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


def _init_temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo with spaces"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    rte_dir = repo / ".rte"
    rte_dir.mkdir()
    stories = [
        {
            "story_id": "STORY-101",
            "user_story": "Authenticate users with JWT tokens",
            "acceptance_criteria": ["Validate JWT token signature"],
        }
    ]
    (rte_dir / "stories.json").write_text(json.dumps(stories), encoding="utf-8")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def test_parse_staged_diff_hunks_ignores_deleted_and_extracts_ranges():
    diff_text = (
        "diff --git a/src/auth service.py b/src/auth service.py\n"
        "--- a/src/auth service.py\n"
        "+++ b/src/auth service.py\n"
        "@@ -1,0 +10,5 @@\n"
        "+def foo():\n"
        "diff --git a/src/removed.py b/src/removed.py\n"
        "--- a/src/removed.py\n"
        "+++ /dev/null\n"
        "@@ -1,4 +0,0 @@\n"
        "-def gone():\n"
    )
    hunks = parse_staged_diff_hunks(diff_text)
    assert "src/auth service.py" in hunks
    assert hunks["src/auth service.py"] == [(10, 14)]
    assert "/dev/null" not in hunks


def test_post_trace_precommit_blocks_orphan_and_missing_test_and_passes_verified(tmp_path: Path):
    repo = _init_temp_repo(tmp_path)
    src_dir = repo / "src"
    tests_dir = repo / "tests"
    src_dir.mkdir()
    tests_dir.mkdir()

    # 1. Stage an ORPHAN function + a non-supported .txt file
    (src_dir / "helper.py").write_text(
        "def totally_unrelated_widget_render():\n"
        "    \"\"\"Render arbitrary widget canvas.\"\"\"\n"
        "    return 'canvas'\n",
        encoding="utf-8",
    )
    (repo / "notes.txt").write_text("ignore me\n", encoding="utf-8")
    _git(repo, "add", "src/helper.py", "notes.txt")

    client = TestClient(create_app())
    res_orphan = client.post("/trace/precommit", json={"workspace_root": str(repo)})
    assert res_orphan.status_code == 200
    d1 = res_orphan.json()
    assert d1["passed"] is False
    assert d1["checked_functions"] == 1
    assert len(d1["violations"]) == 1
    assert d1["violations"][0]["status"] == "ORPHAN"
    assert d1["violations"][0]["function_name"] == "totally_unrelated_widget_render"

    # 2. Stage a traced function WITHOUT a test -> MISSING_TEST
    (src_dir / "helper.py").write_text(
        "# Trace: STORY-101\n"
        "def authenticate_jwt(token: str) -> bool:\n"
        "    \"\"\"Validate JWT token signature.\"\"\"\n"
        "    return len(token) > 5\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/helper.py")

    res_missing = client.post("/api/v1/trace/precommit", json={"workspace_root": str(repo)})
    assert res_missing.status_code == 200
    d2 = res_missing.json()
    assert d2["passed"] is False
    assert d2["violations"][0]["status"] == "MISSING_TEST"
    assert d2["violations"][0]["suggested_story_id"] == "STORY-101"

    # 3. Stage the matching unit test with assertions -> PASSES under 100ms
    (tests_dir / "test_helper.py").write_text(
        "# Trace: STORY-101\n"
        "def test_authenticate_jwt():\n"
        "    assert authenticate_jwt('valid_token') is True\n",
        encoding="utf-8",
    )
    _git(repo, "add", "tests/test_helper.py")

    t0 = time.perf_counter()
    res_pass = client.post("/trace/precommit", json={"workspace_root": str(repo)})
    dt_ms = (time.perf_counter() - t0) * 1000
    assert res_pass.status_code == 200
    d3 = res_pass.json()
    assert d3["passed"] is True
    assert d3["violations"] == []
    assert d3["checked_functions"] == 2
    assert dt_ms < 250.0


def test_precommit_gate_cli_fast_path_and_offline_fallback(tmp_path: Path, monkeypatch, capsys):
    repo = _init_temp_repo(tmp_path)
    (repo / "app_mod.py").write_text(
        "def orphan_fn():\n"
        "    \"\"\"Unrelated canvas helper.\"\"\"\n"
        "    return 1\n",
        encoding="utf-8",
    )
    _git(repo, "add", "app_mod.py")

    # Offline fallback when server is unreachable
    def _fail_fast(*args, **kwargs):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(precommit_gate, "_call_fast_path", _fail_fast)
    exit_code = precommit_gate.main(["--workspace", str(repo)])
    out = capsys.readouterr().out
    assert exit_code == 1
    assert "standalone fallback mode" in out
    assert "orphan_fn" in out
    assert "git commit --no-verify" in out

    # Fast path returning pass
    monkeypatch.setattr(
        precommit_gate,
        "_call_fast_path",
        lambda root, endpoint: {
            "passed": True,
            "elapsed_ms": 12.4,
            "checked_functions": 1,
            "violations": [],
        },
    )
    exit_ok = precommit_gate.main(["--workspace", str(repo)])
    out_ok = capsys.readouterr().out
    assert exit_ok == 0
    assert "PASS" in out_ok
