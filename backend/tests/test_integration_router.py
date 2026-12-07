"""Tests for atomic storage, race-safe integration router, CORS, and risk telemetry."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from storage import atomic_write_json, merge_and_save_stories


def test_atomic_write_and_non_destructive_concurrent_merge(tmp_path: Path):
    stories_path = tmp_path / ".rte" / "stories.json"
    initial = [
        {
            "story_id": "STORY-101",
            "title": "JWT Auth",
            "user_story": "Authenticate via JWT",
            "acceptance_criteria": ["Verify signature"],
            "priority": "CRITICAL",
            "pinned_tags": ["security", "auth-team"],
            "manual_overrides": {"skip_stub_check": False},
            "last_verified_at": "2026-12-01T10:00:00Z",
        }
    ]
    atomic_write_json(stories_path, initial)

    # Concurrent sync updates
    def _worker(idx: int) -> dict:
        return merge_and_save_stories(
            stories_path=stories_path,
            sprint_id="SPRINT-99",
            incoming_stories=[
                {
                    "story_id": "STORY-101",
                    "title": "JWT Auth",
                    "user_story": "Authenticate via JWT",
                    "acceptance_criteria": ["Verify signature", "Check expiration"],
                    "priority": "CRITICAL",
                },
                {
                    "story_id": f"STORY-2{idx:02d}",
                    "title": f"Feature {idx}",
                    "user_story": f"As a user I want feature {idx}",
                    "acceptance_criteria": ["Work cleanly"],
                    "priority": "HIGH",
                },
            ],
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_worker, range(4)))
    assert all(r["synced_count"] == 2 for r in results)

    saved = json.loads(stories_path.read_text(encoding="utf-8"))
    s101 = next(item for item in saved if item["story_id"] == "STORY-101")
    # Preserved local developer metadata + flagged ac_updated=True
    assert s101["pinned_tags"] == ["security", "auth-team"]
    assert s101["manual_overrides"] == {"skip_stub_check": False}
    assert s101["last_verified_at"] == "2026-12-01T10:00:00Z"
    assert s101["ac_updated"] is True
    assert s101["acceptance_criteria"] == ["Verify signature", "Check expiration"]


def test_integration_router_sync_telemetry_health_and_cors(tmp_path: Path):
    src_dir = tmp_path / "src"
    tests_dir = tmp_path / "tests"
    src_dir.mkdir()
    tests_dir.mkdir()

    (src_dir / "auth.py").write_text(
        "# Trace: STORY-101\n"
        "def authenticate_jwt(token: str) -> bool:\n"
        "    \"\"\"Verify JWT signature.\"\"\"\n"
        "    return len(token) > 10\n\n"
        "def orphan_helper_canvas() -> str:\n"
        "    \"\"\"Unrelated canvas helper.\"\"\"\n"
        "    return 'canvas'\n",
        encoding="utf-8",
    )
    (tests_dir / "test_auth.py").write_text(
        "# Trace: STORY-101\n"
        "def test_authenticate_jwt():\n"
        "    assert authenticate_jwt('valid_jwt_token') is True\n",
        encoding="utf-8",
    )
    (src_dir / "tax.py").write_text(
        "# Trace: STORY-102\n"
        "def calculate_tax(amount: float) -> float:\n"
        "    \"\"\"Calculate sales tax.\"\"\"\n"
        "    return round(amount * 0.1, 2)\n",
        encoding="utf-8",
    )

    client = TestClient(create_app())

    # 1. Strict Pydantic validation rejects unknown priority
    bad_res = client.post(
        "/api/v1/integration/sync-stories",
        json={
            "sprint_id": "SPRINT-1",
            "workspace_root": str(tmp_path),
            "stories": [
                {
                    "story_id": "STORY-101",
                    "title": "Bad",
                    "user_story": "Bad",
                    "acceptance_criteria": [],
                    "priority": "URGENT",
                }
            ],
        },
    )
    assert bad_res.status_code == 422

    # 2. Valid sync-stories with localhost CORS header
    sync_res = client.post(
        "/api/v1/integration/sync-stories",
        headers={"Origin": "http://localhost:5173"},
        json={
            "sprint_id": "SPRINT-42",
            "workspace_root": str(tmp_path),
            "stories": [
                {
                    "story_id": "STORY-101",
                    "title": "JWT Auth",
                    "user_story": "Authenticate users via JWT",
                    "acceptance_criteria": ["Verify JWT signature"],
                    "priority": "CRITICAL",
                },
                {
                    "story_id": "STORY-102",
                    "title": "Sales Tax",
                    "user_story": "Calculate sales tax",
                    "acceptance_criteria": ["Calculate sales tax"],
                    "priority": "CRITICAL",
                },
                {
                    "story_id": "STORY-103",
                    "title": "Audit Export",
                    "user_story": "Export compliance audit trail",
                    "acceptance_criteria": ["Serialize audit JSON"],
                    "priority": "MEDIUM",
                },
            ],
        },
    )
    assert sync_res.status_code == 200
    assert sync_res.headers.get("access-control-allow-origin") == "http://localhost:5173"
    sd = sync_res.json()
    assert sd["synced_count"] == 3
    assert sd["added"] == 3
    assert sd["updated"] == 0
    assert sd["cache_warm_ms"] >= 0.0

    # 3. Sprint telemetry checks counts & risk flags
    tel_res = client.get(f"/api/v1/integration/sprint-telemetry?workspace_root={tmp_path}")
    assert tel_res.status_code == 200
    td = tel_res.json()
    assert td["sprint_id"] == "SPRINT-42"
    assert td["total_stories"] == 3
    assert td["verified_stories"] == 1
    assert td["partial_stories"] == 1
    assert td["unimplemented_stories"] == 1
    assert td["orphan_function_count"] == 1
    assert td["missing_assertion_count"] == 1
    assert "HIGH_ORPHAN_RATE" in td["risk_flags"]
    assert "UNVERIFIED_CRITICAL_STORY" in td["risk_flags"]
    assert "ASSERTION_DEBT" in td["risk_flags"]

    # 4. Integration health
    h_res = client.get("/api/v1/integration/health")
    assert h_res.status_code == 200
    hd = h_res.json()
    assert hd["status"] == "ok"
    assert hd["model"] == "all-MiniLM-L6-v2-int8"
    assert hd["cached_stories"] >= 3
    assert hd["supported_languages"] == ["python", "typescript", "javascript"]
