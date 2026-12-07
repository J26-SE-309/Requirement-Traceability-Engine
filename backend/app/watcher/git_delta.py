"""Git Delta Extractor for Real-Time Save Events.

Executes `git diff -U0 <file>` to isolate modified line ranges,
filtering AST symbol extraction to ONLY dirty functions.
Preserves sub-350ms save latency budget on Ctrl+S.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Sequence

from app.parsers.python_ast import (
    ParsedFunction,
    ParsedSymbol,
    parse_python_file,
    parse_python_source,
    parse_python_symbols,
)

logger = logging.getLogger(__name__)

# Unified diff hunk regex
HUNK_PATTERN = re.compile(r"^@@\s+-(?:\d+)(?:,\d+)?\s+\+(\d+)(?:,(\d+))?\s+@@")


def get_delta_ranges_from_diff(diff_output: str) -> list[tuple[int, int]]:
    """Parse unified diff text (-U0) and extract (start_line, end_line) intervals in new file.
    """
    ranges: list[tuple[int, int]] = []
    for line in diff_output.splitlines():
        if not line.startswith("@@"):
            continue
        match = HUNK_PATTERN.match(line)
        if not match:
            continue
        new_start = int(match.group(1))
        count_str = match.group(2)
        new_count = int(count_str) if count_str is not None else 1

        if new_count == 0:
          
            ranges.append((max(1, new_start), max(1, new_start)))
        else:
            ranges.append((new_start, new_start + new_count - 1))

    return ranges


def get_dirty_lines_from_diff(diff_output: str) -> set[int]:
    """Parse unified diff text (-U0) and extract all modified line numbers in the new file."""
    ranges = get_delta_ranges_from_diff(diff_output)
    dirty_lines: set[int] = set()
    for start, end in ranges:
        for l in range(start, end + 1):
            dirty_lines.add(l)
    return dirty_lines


def get_git_delta_ranges(
    file_path: Path | str,
    repo_root: Path | str | None = None,
    timeout_sec: float = 0.25,
) -> list[tuple[int, int]]:
    """Checks both unstaged changes and staged changes.
    """
    path = Path(file_path).resolve()
    cwd = Path(repo_root).resolve() if repo_root else path.parent

    if not repo_root:
        cur = path.parent
        while cur != cur.parent:
            if (cur / ".git").exists():
                cwd = cur
                break
            cur = cur.parent

    all_ranges: list[tuple[int, int]] = []

    try:
        proc = subprocess.run(
            ["git", "diff", "-U0", "--", str(path)],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            all_ranges.extend(get_delta_ranges_from_diff(proc.stdout))
    except Exception as e:
        logger.debug("git diff failed for %s: %s", path, e)


    try:
        proc_cached = subprocess.run(
            ["git", "diff", "--cached", "-U0", "--", str(path)],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        if proc_cached.returncode == 0 and proc_cached.stdout:
            all_ranges.extend(get_delta_ranges_from_diff(proc_cached.stdout))
    except Exception as e:
        logger.debug("git diff --cached failed for %s: %s", path, e)

    return all_ranges


def get_git_diff_dirty_lines(
    file_path: Path | str,
    repo_root: Path | str | None = None,
    timeout_sec: float = 0.25,
) -> set[int]:
    """Execute git diff -U0 to determine modified lines set."""
    ranges = get_git_delta_ranges(file_path, repo_root=repo_root, timeout_sec=timeout_sec)
    dirty_lines: set[int] = set()
    for start, end in ranges:
        for l in range(start, end + 1):
            dirty_lines.add(l)
    return dirty_lines


def filter_symbols_by_delta(
    symbols: Sequence[ParsedSymbol],
    delta_ranges: list[tuple[int, int]],
) -> list[ParsedSymbol]:
    """Filter symbols returning only those intersecting the delta line intervals.
    """
    if not delta_ranges:
        return []

    modified: list[ParsedSymbol] = []
    for sym in symbols:
        expanded_start = max(1, sym.line_start - 3)
      
        intersects = any(
            max(expanded_start, d_start) <= min(sym.line_end, d_end)
            for d_start, d_end in delta_ranges
        )
        if intersects:
            modified.append(sym)

    return modified


def filter_functions_by_dirty_lines(
    functions: Sequence[ParsedFunction],
    dirty_lines: set[int],
) -> list[ParsedFunction]:

    if not dirty_lines:
        return []

    modified: list[ParsedFunction] = []
    for func in functions:
        expanded_start = max(1, func.start_line - 3)
        func_lines = range(expanded_start, func.end_line + 1)
        if any(line in dirty_lines for line in func_lines):
            modified.append(func)

    return modified


def get_modified_functions(
    file_path: Path | str,
    repo_root: Path | str | None = None,
    source_code: str | None = None,
) -> tuple[list[ParsedSymbol], float]:

    t0 = time.perf_counter()
    path = Path(file_path)

    symbols = parse_python_symbols(path, source_code=source_code)
    delta_ranges = get_git_delta_ranges(path, repo_root=repo_root)

    if not delta_ranges:
        modified = symbols
    else:
        modified = filter_symbols_by_delta(symbols, delta_ranges)

    elapsed_ms = (time.perf_counter() - t0) * 1000
    logger.debug("Git delta + AST for %s: %d modified functions in %.2fms", path.name, len(modified), elapsed_ms)
    return modified, elapsed_ms


SUPPORTED_STAGED_EXTENSIONS = {".py", ".ts", ".tsx", ".js", ".jsx"}
_SKIP_STAGED_DIRS = {".git", ".venv", "venv", "node_modules", ".pytest_cache", "__pycache__", "out", "dist"}


def get_staged_files(
    repo_root: Path | str,
    timeout_sec: float = 0.5,
) -> list[Path]:
    """Return workspace-resolved paths of staged Added/Copied/Modified supported source files."""
    root = Path(repo_root).resolve()
    try:
        proc = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
    except Exception as e:
        logger.debug("git diff --cached --name-only failed in %s: %s", root, e)
        return []

    if proc.returncode != 0 or not proc.stdout:
        return []

    staged_paths: list[Path] = []
    for raw_line in proc.stdout.splitlines():
        rel = raw_line.strip()
        if not rel:
            continue
        p = Path(rel)
        if p.suffix.lower() not in SUPPORTED_STAGED_EXTENSIONS:
            continue
        if any(part in _SKIP_STAGED_DIRS for part in p.parts):
            continue
        staged_paths.append((root / p).resolve())
    return staged_paths


def parse_staged_diff_hunks(diff_output: str) -> dict[str, list[tuple[int, int]]]:
    """Parse multi-file `git diff --cached -U0` output into {posix_rel_path: [(start, end), ...]}."""
    hunks_by_file: dict[str, list[tuple[int, int]]] = {}
    current_file: str | None = None

    for line in diff_output.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target == "/dev/null":
                current_file = None
                continue
            if target.startswith('"') and target.endswith('"'):
                target = target[1:-1]
            if target.startswith("b/"):
                target = target[2:]
            current_file = target.replace("\\", "/")
            hunks_by_file.setdefault(current_file, [])
        elif line.startswith("@@") and current_file is not None:
            match = HUNK_PATTERN.match(line)
            if not match:
                continue
            new_start = int(match.group(1))
            count_str = match.group(2)
            new_count = int(count_str) if count_str is not None else 1
            if new_count == 0:
                hunks_by_file[current_file].append((max(1, new_start), max(1, new_start)))
            else:
                hunks_by_file[current_file].append((new_start, new_start + new_count - 1))

    return hunks_by_file


def get_staged_hunk_ranges(
    repo_root: Path | str,
    file_paths: Sequence[Path | str] | None = None,
    timeout_sec: float = 0.5,
) -> dict[str, list[tuple[int, int]]]:
    """Execute `git diff --cached -U0` and return hunk intervals keyed by POSIX relative path."""
    root = Path(repo_root).resolve()
    cmd = ["git", "diff", "--cached", "-U0", "--diff-filter=ACM"]
    if file_paths:
        cmd.append("--")
        for fp in file_paths:
            cmd.append(str(fp))

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
    except Exception as e:
        logger.debug("git diff --cached -U0 failed in %s: %s", root, e)
        return {}

    if proc.returncode != 0 or not proc.stdout:
        return {}

    return parse_staged_diff_hunks(proc.stdout)


def _parse_symbols_for_staged_file(file_path: Path) -> list[ParsedSymbol]:
    """Parse AST symbols for a supported staged file (Python, and TS/JS when parser is available)."""
    suffix = file_path.suffix.lower()
    if suffix == ".py":
        return parse_python_symbols(file_path)

    if suffix in {".ts", ".tsx", ".js", ".jsx"}:
        try:
            from app.parsers.ts_ast import parse_ts_symbols  # type: ignore

            return parse_ts_symbols(file_path)
        except ImportError:
            logger.debug("TS/JS AST parser not yet installed; skipping %s", file_path.name)
            return []
        except Exception as e:
            logger.debug("TS/JS AST parse failed for %s: %s", file_path.name, e)
            return []

    return []


def get_staged_modified_symbols(
    repo_root: Path | str,
    timeout_sec: float = 0.5,
) -> tuple[list[ParsedSymbol], list[Path], float]:
    """Isolate ONLY AST symbols overlapping staged Git hunks across supported files."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    hunks_by_rel = get_staged_hunk_ranges(root, timeout_sec=timeout_sec)
    if not hunks_by_rel:
        return [], [], round((time.perf_counter() - t0) * 1000, 2)

    staged_files: list[Path] = []
    overlapping_symbols: list[ParsedSymbol] = []

    for rel_posix, ranges in hunks_by_rel.items():
        p = Path(rel_posix)
        if p.suffix.lower() not in SUPPORTED_STAGED_EXTENSIONS:
            continue
        if any(part in _SKIP_STAGED_DIRS for part in p.parts):
            continue

        abs_path = (root / p).resolve()
        if not abs_path.exists() or not abs_path.is_file():
            continue
        staged_files.append(abs_path)

        symbols = _parse_symbols_for_staged_file(abs_path)
        if symbols and ranges:
            overlapping_symbols.extend(filter_symbols_by_delta(symbols, ranges))

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    return overlapping_symbols, staged_files, elapsed_ms
