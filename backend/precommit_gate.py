#!/usr/bin/env python3
"""Lightweight Native Git Pre-Commit Gate Runner for Requirement Traceability Engine.

Primary Fast Path (<30ms):
  Uses only Python stdlib (`urllib.request`) to POST staged workspace info to
  the warm local FastAPI server at http://127.0.0.1:8000/trace/precommit (0.5s timeout).

Offline Fallback Path:
  If the local server is unreachable, invokes `run_precommit_verification`
  in-process so commits are still verified even when the IDE backend is stopped.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request

DEFAULT_ENDPOINT = "http://127.0.0.1:8000/trace/precommit"
HTTP_TIMEOUT_SEC = 0.5


def _use_color() -> bool:
    return os.environ.get("NO_COLOR") is None


def _color(text: str, code: str) -> str:
    if not _use_color():
        return text
    return f"\033[{code}m{text}\033[0m"


def _resolve_workspace_root(explicit_root: str | None) -> Path:
    if explicit_root:
        return Path(explicit_root).resolve()
    cwd = Path.cwd().resolve()
    cur = cwd
    while True:
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            return cwd
        cur = cur.parent


def _call_fast_path(workspace_root: Path, endpoint: str = DEFAULT_ENDPOINT) -> dict:
    payload = json.dumps({"workspace_root": str(workspace_root)}).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
        body = resp.read().decode("utf-8")
        return json.loads(body)


def _run_offline_fallback(workspace_root: Path) -> dict:
    backend_dir = Path(__file__).resolve().parent
    if str(backend_dir) not in sys.path:
        sys.path.insert(0, str(backend_dir))

    from app.api.trace import run_precommit_verification

    result = run_precommit_verification(workspace_root=workspace_root)
    return result.model_dump()


def _format_fix_hint(violation: dict) -> str:
    status = str(violation.get("status", ""))
    suggested = violation.get("suggested_story_id")
    if status == "ORPHAN":
        if suggested:
            return f"Add '# Trace: {suggested}' & unit test"
        return "Add '# Trace: STORY-XXX' directive"
    if status == "MISSING_TEST":
        if suggested:
            return f"Add unit test assertions ({suggested})"
        return "Add unit test with assert statement"
    return str(violation.get("reason", "Resolve traceability gap"))


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max(0, max_len - 3)] + "..."


def _print_summary(result: dict, total_ms: float) -> None:
    passed = bool(result.get("passed", False))
    checked = int(result.get("checked_functions", 0))
    server_ms = float(result.get("elapsed_ms", total_ms))
    violations = result.get("violations", []) or []

    if passed:
        badge = _color("PASS", "1;32")
        print(
            f"[RTE Gate] {badge} — Verified {checked} staged function(s) "
            f"(engine: {server_ms:.1f}ms, total: {total_ms:.1f}ms)"
        )
        return

    badge = _color("BLOCKED", "1;31")
    print(
        f"\n[RTE Gate] {badge} — {len(violations)} traceability violation(s) "
        f"across {checked} staged function(s) ({server_ms:.1f}ms)"
    )

    rows = []
    for v in violations:
        loc = f"{v.get('file_path', 'unknown')}:{v.get('start_line', 1)}"
        fn = f"{v.get('function_name', 'unknown')}()"
        st = str(v.get("status", "ORPHAN"))
        hint = _format_fix_hint(v)
        rows.append((_truncate(loc, 36), _truncate(fn, 24), st, _truncate(hint, 42)))

    headers = ("File:Line", "Function", "Status", "Fix Hint")
    col_widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows))
        for i in range(4)
    ]

    sep = "+-" + "-+-".join("-" * w for w in col_widths) + "-+"
    header_line = "| " + " | ".join(headers[i].ljust(col_widths[i]) for i in range(4)) + " |"

    print(sep)
    print(_color(header_line, "1;37"))
    print(sep)
    for loc, fn, st, hint in rows:
        st_padded = st.ljust(col_widths[2])
        st_colored = _color(st_padded, "1;31" if st == "ORPHAN" else "1;33")
        print(
            f"| {loc.ljust(col_widths[0])} | {fn.ljust(col_widths[1])} | "
            f"{st_colored} | {hint.ljust(col_widths[3])} |"
        )
    print(sep)
    print(
        _color("Tip:", "1;36")
        + " Fix the missing trace tags/tests above, or use "
        + _color("git commit --no-verify", "1;33")
        + " for emergency bypass.\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RTE Native Git Pre-Commit Gate")
    parser.add_argument("--workspace", default=None, help="Path to git repository root")
    parser.add_argument("--endpoint", default=os.environ.get("RTE_PRECOMMIT_URL", DEFAULT_ENDPOINT))
    args = parser.parse_args(argv)

    t0 = time.perf_counter()
    workspace_root = _resolve_workspace_root(args.workspace)

    try:
        result = _call_fast_path(workspace_root, endpoint=args.endpoint)
    except (urllib.error.URLError, TimeoutError, OSError):
        print(_color("(running in standalone fallback mode)", "2"))
        result = _run_offline_fallback(workspace_root)

    total_ms = (time.perf_counter() - t0) * 1000
    _print_summary(result, total_ms)
    return 0 if result.get("passed", False) else 1


if __name__ == "__main__":
    sys.exit(main())
