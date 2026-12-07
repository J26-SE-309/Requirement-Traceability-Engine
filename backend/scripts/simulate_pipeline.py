#!/usr/bin/env python3
"""Cross-Component Integration Simulator & Backup Live Demo Runner.

Simulates Component 2 (Story Generator) syncing sprint stories to Component 3 (RTE)
via POST /api/v1/integration/sync-stories, and queries Component 4's telemetry feed
via GET /api/v1/integration/sprint-telemetry.

Automatically falls back to in-process FastAPI TestClient if 127.0.0.1:8000 is offline.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_BASE_URL = "http://127.0.0.1:8000"


def _seed_demo_workspace(root: Path) -> None:
    (root / ".rte").mkdir(parents=True, exist_ok=True)
    src_dir = root / "src"
    tests_dir = root / "tests"
    src_dir.mkdir(exist_ok=True)
    tests_dir.mkdir(exist_ok=True)

    (src_dir / "auth_service.py").write_text(
        "# Trace: STORY-201\n"
        "def validate_jwt_bearer(token: str) -> bool:\n"
        "    \"\"\"Verify JWT bearer token signature and expiration.\"\"\"\n"
        "    return len(token) > 12\n\n"
        "def render_debug_banner() -> str:\n"
        "    \"\"\"Totally unrelated UI banner helper.\"\"\"\n"
        "    return 'banner'\n",
        encoding="utf-8",
    )
    (tests_dir / "test_auth_service.py").write_text(
        "# Trace: STORY-201\n"
        "def test_validate_jwt_bearer():\n"
        "    assert validate_jwt_bearer('valid_jwt_token_123') is True\n",
        encoding="utf-8",
    )
    (src_dir / "tax_service.py").write_text(
        "# Trace: STORY-202\n"
        "def compute_sales_tax(amount: float) -> float:\n"
        "    \"\"\"Calculate jurisdiction sales tax rounded to two decimals.\"\"\"\n"
        "    return round(amount * 0.0825, 2)\n",
        encoding="utf-8",
    )


def _sample_sync_payload(workspace_root: Path) -> dict:
    return {
        "sprint_id": "SPRINT-2026-12",
        "workspace_root": str(workspace_root),
        "stories": [
            {
                "story_id": "STORY-201",
                "title": "JWT Bearer Authentication",
                "user_story": "As an API client, I want JWT bearer tokens validated so protected endpoints stay secure.",
                "acceptance_criteria": [
                    "Verify JWT bearer token signature and expiration",
                    "Reject malformed bearer tokens",
                ],
                "priority": "CRITICAL",
            },
            {
                "story_id": "STORY-202",
                "title": "State Sales Tax Calculation",
                "user_story": "As a billing system, I want sales tax calculated and rounded to two decimal places.",
                "acceptance_criteria": [
                    "Calculate jurisdiction sales tax rounded to two decimals",
                ],
                "priority": "HIGH",
            },
            {
                "story_id": "STORY-203",
                "title": "Immutable Compliance Audit Export",
                "user_story": "As an auditor, I want sensitive account actions exported to an immutable JSON audit log.",
                "acceptance_criteria": [
                    "Serialize audit events with actor and timestamp",
                ],
                "priority": "CRITICAL",
            },
        ],
    }


def _http_json(method: str, url: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=3.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_simulation(base_url: str, workspace_root: Path) -> dict:
    base = base_url.rstrip("/")
    payload = _sample_sync_payload(workspace_root)
    query = urllib.parse.urlencode({"workspace_root": str(workspace_root)})

    try:
        health = _http_json("GET", f"{base}/api/v1/integration/health")
        sync_res = _http_json("POST", f"{base}/api/v1/integration/sync-stories", payload)
        telemetry = _http_json("GET", f"{base}/api/v1/integration/sprint-telemetry?{query}")
        mode = "live-http"
    except (urllib.error.URLError, TimeoutError, OSError):
        print("[Simulator] Local server offline — switching to in-process TestClient fallback mode.")
        backend_dir = Path(__file__).resolve().parents[1]
        ml_engine_dir = backend_dir.parent / "ml-engine" / "src"
        for p in (str(backend_dir), str(ml_engine_dir)):
            if p not in sys.path:
                sys.path.insert(0, p)

        from fastapi.testclient import TestClient
        from app.main import create_app

        client = TestClient(create_app())
        health = client.get("/api/v1/integration/health").json()
        sync_res = client.post("/api/v1/integration/sync-stories", json=payload).json()
        telemetry = client.get(f"/api/v1/integration/sprint-telemetry?{query}").json()
        mode = "in-process-fallback"

    return {
        "mode": mode,
        "health": health,
        "sync_stories_response": sync_res,
        "sprint_telemetry_response": telemetry,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Simulate Component 2 -> RTE -> Component 4 pipeline")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="RTE FastAPI base URL")
    parser.add_argument("--workspace", default=None, help="Optional workspace directory")
    args = parser.parse_args()

    if args.workspace:
        ws = Path(args.workspace).resolve()
        ws.mkdir(parents=True, exist_ok=True)
        if not (ws / "src").exists():
            _seed_demo_workspace(ws)
        output = run_simulation(args.base_url, ws)
    else:
        with tempfile.TemporaryDirectory(prefix="rte_pipeline_demo_") as tmp_dir:
            ws = Path(tmp_dir)
            _seed_demo_workspace(ws)
            output = run_simulation(args.base_url, ws)

    print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
