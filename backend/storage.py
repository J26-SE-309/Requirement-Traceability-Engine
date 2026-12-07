"""Atomic, race-safe local JSON persistence and non-destructive story merging."""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
from typing import Any

_STORAGE_LOCK = threading.RLock()

# Core fields managed by upstream Component 2; all other keys on an existing
# story record (e.g. pinned_tags, manual_overrides, last_verified_at) are preserved.
_COMPONENT2_CORE_KEYS = frozenset({
    "story_id",
    "title",
    "user_story",
    "acceptance_criteria",
    "priority",
    "sprint_id",
    "ac_updated",
})


def atomic_write_json(path: Path | str, data: Any) -> None:
    """Write JSON atomically via same-directory .tmp + os.fsync + os.replace under lock."""
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"

    with _STORAGE_LOCK:
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass


def read_json_safe(path: Path | str, default: Any = None) -> Any:
    """Thread-safely read JSON from disk, returning `default` if absent or invalid."""
    target = Path(path)
    with _STORAGE_LOCK:
        if not target.exists() or not target.is_file():
            return default
        try:
            return json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            return default


def merge_and_save_stories(
    stories_path: Path | str,
    sprint_id: str,
    incoming_stories: list[dict[str, Any]],
) -> dict[str, Any]:
    """Non-destructively merge upstream stories into .rte/stories.json.

    Preserves existing local developer metadata (pinned_tags, manual_overrides,
    last_verified_at, etc.), updates changed titles/user_story/ACs, and flags
    modified stories with `ac_updated: True`.
    """
    target = Path(stories_path).resolve()
    meta_path = target.parent / "sprint_meta.json"

    with _STORAGE_LOCK:
        raw_existing = read_json_safe(target, default=[])
        existing_list: list[dict[str, Any]] = (
            [item for item in raw_existing if isinstance(item, dict) and item.get("story_id")]
            if isinstance(raw_existing, list)
            else []
        )

        existing_by_id: dict[str, dict[str, Any]] = {
            str(item["story_id"]): dict(item) for item in existing_list
        }
        ordered_ids: list[str] = [str(item["story_id"]) for item in existing_list]

        added = 0
        updated = 0

        for inc in incoming_stories:
            sid = str(inc["story_id"])
            new_title = str(inc.get("title", "")).strip()
            new_user_story = str(inc.get("user_story", "")).strip()
            new_acs = [str(ac) for ac in (inc.get("acceptance_criteria") or [])]
            new_priority = str(inc.get("priority", "MEDIUM"))

            prev = existing_by_id.get(sid)
            if prev is None:
                added += 1
                merged_record: dict[str, Any] = {
                    "story_id": sid,
                    "title": new_title,
                    "user_story": new_user_story,
                    "acceptance_criteria": new_acs,
                    "priority": new_priority,
                    "sprint_id": sprint_id,
                    "ac_updated": False,
                }
                existing_by_id[sid] = merged_record
                ordered_ids.append(sid)
            else:
                prev_title = str(prev.get("title", "")).strip()
                prev_user_story = str(prev.get("user_story", "")).strip()
                prev_acs = [str(ac) for ac in (prev.get("acceptance_criteria") or [])]

                content_changed = (
                    (bool(new_title) and prev_title != new_title)
                    or prev_user_story != new_user_story
                    or prev_acs != new_acs
                )
                if content_changed:
                    updated += 1

                # Preserve all local developer metadata fields outside Component 2 core keys
                preserved = {
                    k: v for k, v in prev.items() if k not in _COMPONENT2_CORE_KEYS
                }
                merged_record = {
                    **preserved,
                    "story_id": sid,
                    "title": new_title or prev_title,
                    "user_story": new_user_story,
                    "acceptance_criteria": new_acs,
                    "priority": new_priority,
                    "sprint_id": sprint_id,
                    "ac_updated": True if content_changed else bool(prev.get("ac_updated", False)),
                }
                existing_by_id[sid] = merged_record

        merged_list = [existing_by_id[sid] for sid in ordered_ids]
        atomic_write_json(target, merged_list)
        atomic_write_json(meta_path, {"sprint_id": sprint_id, "story_count": len(merged_list)})

        return {
            "synced_count": len(incoming_stories),
            "added": added,
            "updated": updated,
            "stories": merged_list,
        }


def read_sprint_meta(rte_dir: Path | str) -> dict[str, Any]:
    """Read sprint metadata saved by merge_and_save_stories."""
    meta = read_json_safe(Path(rte_dir) / "sprint_meta.json", default={})
    return meta if isinstance(meta, dict) else {}
