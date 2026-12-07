"""Versioned, race-safe FastAPI Integration Router (Component 2 -> RTE -> Component 4)."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import Path
import time
from typing import Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field

from app.api.trace import (
    EMBEDDER_AVAILABLE,
    REPO_ROOT,
    _STORY_EMBEDDINGS_CACHE,
    _collect_functions_for_analysis,
    _get_story_embedding,
    _load_stories_for_workspace,
    evaluate_acceptance_criteria,
    evaluate_function_against_stories,
    get_embedder,
    is_function_tested_by,
)
from app.schemas import StoryRef
from storage import merge_and_save_stories, read_json_safe, read_sprint_meta

logger = logging.getLogger(__name__)
router = APIRouter(tags=["integration"])


class StoryInput(BaseModel):
    """Strict Pydantic v2 contract for upstream Component 2 stories."""

    model_config = ConfigDict(extra="forbid")

    story_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    user_story: str = Field(min_length=1)
    acceptance_criteria: list[str] = Field(default_factory=list)
    priority: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"] = "MEDIUM"


class SyncStoriesRequest(BaseModel):
    """Upstream Component 2 story synchronization payload."""

    model_config = ConfigDict(extra="forbid")

    sprint_id: str = Field(min_length=1)
    stories: list[StoryInput] = Field(min_length=1)
    workspace_root: str | None = None


class SyncStoriesResponse(BaseModel):
    """Summary returned to Component 2 after atomic merge and cache warm-up."""

    synced_count: int = Field(ge=0)
    added: int = Field(ge=0)
    updated: int = Field(ge=0)
    cache_warm_ms: float = Field(ge=0.0)
    timestamp_utc: str


class SprintTelemetryResponse(BaseModel):
    """Downstream Component 4 sprint risk & traceability telemetry."""

    sprint_id: str
    total_stories: int = Field(ge=0)
    verified_stories: int = Field(ge=0)
    partial_stories: int = Field(ge=0)
    unimplemented_stories: int = Field(ge=0)
    overall_ac_coverage_pct: float = Field(ge=0.0, le=100.0)
    orphan_function_count: int = Field(ge=0)
    missing_assertion_count: int = Field(ge=0)
    avg_semantic_confidence: float = Field(ge=0.0, le=1.0)
    risk_flags: list[str] = Field(default_factory=list)
    generated_at_utc: str


class IntegrationHealthResponse(BaseModel):
    """Integration readiness probe."""

    status: str
    model: str
    cached_stories: int = Field(ge=0)
    supported_languages: list[str]


def _resolve_root(workspace_root: str | None) -> Path:
    return Path(workspace_root).resolve() if workspace_root else REPO_ROOT


@router.post("/sync-stories", response_model=SyncStoriesResponse)
def sync_stories(request: SyncStoriesRequest) -> SyncStoriesResponse:
    """Atomically merge Component 2 stories into .rte/stories.json and re-warm ONNX cache."""
    root = _resolve_root(request.workspace_root)
    stories_path = root / ".rte" / "stories.json"

    incoming_dicts = [st.model_dump() for st in request.stories]
    merge_result = merge_and_save_stories(
        stories_path=stories_path,
        sprint_id=request.sprint_id,
        incoming_stories=incoming_dicts,
    )

    t0 = time.perf_counter()
    for st in request.stories:
        _STORY_EMBEDDINGS_CACHE.pop(st.story_id, None)

    if EMBEDDER_AVAILABLE:
        try:
            embedder = get_embedder()
            for item in merge_result["stories"]:
                ref = StoryRef(
                    story_id=item["story_id"],
                    user_story=item["user_story"],
                    acceptance_criteria=item.get("acceptance_criteria") or [],
                )
                _get_story_embedding(embedder, ref)
        except Exception as e:
            logger.warning("Failed re-warming story embeddings cache: %s", e)

    cache_warm_ms = round((time.perf_counter() - t0) * 1000, 2)
    return SyncStoriesResponse(
        synced_count=merge_result["synced_count"],
        added=merge_result["added"],
        updated=merge_result["updated"],
        cache_warm_ms=cache_warm_ms,
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
    )


@router.get("/sprint-telemetry", response_model=SprintTelemetryResponse)
def get_sprint_telemetry(
    workspace_root: str | None = Query(default=None, description="Optional workspace root directory"),
) -> SprintTelemetryResponse:
    """Compute aggregated sprint coverage, confidence, and risk flags for Component 4."""
    root = _resolve_root(workspace_root)
    rte_dir = root / ".rte"
    stories_file = rte_dir / "stories.json"

    raw_stories = read_json_safe(stories_file, default=None)
    story_records: list[dict[str, Any]] = []
    if isinstance(raw_stories, list) and raw_stories:
        story_records = [r for r in raw_stories if isinstance(r, dict) and r.get("story_id")]

    if story_records:
        story_refs = [
            StoryRef(
                story_id=str(r["story_id"]),
                user_story=str(r.get("user_story", "")),
                acceptance_criteria=[str(a) for a in (r.get("acceptance_criteria") or [])],
            )
            for r in story_records
        ]
        priorities = {str(r["story_id"]): str(r.get("priority", "MEDIUM")).upper() for r in story_records}
    else:
        story_refs = _load_stories_for_workspace(root)
        priorities = {s.story_id: "MEDIUM" for s in story_refs}

    sprint_meta = read_sprint_meta(rte_dir)
    sprint_id = str(
        sprint_meta.get("sprint_id")
        or next((r.get("sprint_id") for r in story_records if r.get("sprint_id")), None)
        or "SPRINT-ACTIVE"
    )

    functions = _collect_functions_for_analysis(workspace_path=str(root))
    test_functions = [f for f in functions if f.kind == "test"]
    code_functions = [f for f in functions if f.kind == "code"]

    embedder = None
    story_embeddings: dict[str, Any] = {}
    if EMBEDDER_AVAILABLE and story_refs:
        try:
            embedder = get_embedder()
            for st in story_refs:
                story_embeddings[st.story_id] = _get_story_embedding(embedder, st)
        except Exception as e:
            logger.warning("Story embedding failed during telemetry: %s", e)

    story_code_funcs: dict[str, list[Any]] = {st.story_id: [] for st in story_refs}
    story_test_funcs: dict[str, list[Any]] = {st.story_id: [] for st in story_refs}
    code_statuses: dict[int, tuple[Any, StoryRef | None]] = {}

    orphan_function_count = 0
    missing_assertion_count = 0
    linked_similarities: list[float] = []

    for func in functions:
        trace_status, matched_story = evaluate_function_against_stories(
            func,
            story_refs,
            story_embeddings=story_embeddings,
            available_tests=test_functions,
            all_context_functions=functions,
            embedder=embedder,
            include_ac_statuses=False,
        )
        if func.kind == "code":
            code_statuses[id(func)] = (trace_status, matched_story)
            if trace_status.status == "ORPHAN":
                orphan_function_count += 1
            elif trace_status.status == "MISSING_TEST":
                missing_assertion_count += 1

            if matched_story and trace_status.status in ("VERIFIED", "MISSING_TEST", "CANDIDATE"):
                story_code_funcs[matched_story.story_id].append(func)
                linked_similarities.append(max(0.0, min(1.0, float(trace_status.similarity))))
        else:
            if not func.has_assertions:
                missing_assertion_count += 1
            if matched_story and trace_status.status in ("VERIFIED", "MISSING_TEST", "CANDIDATE"):
                story_test_funcs[matched_story.story_id].append(func)

    # Link tests connected via call-graph to each story's linked code functions
    for st in story_refs:
        for cf in story_code_funcs[st.story_id]:
            for tf in test_functions:
                if is_function_tested_by(tf, cf) and tf not in story_test_funcs[st.story_id]:
                    story_test_funcs[st.story_id].append(tf)

    verified_stories = 0
    partial_stories = 0
    unimplemented_stories = 0
    unverified_critical = False
    total_acs = 0
    satisfied_acs = 0

    for st in story_refs:
        c_funcs = story_code_funcs[st.story_id]
        t_funcs = story_test_funcs[st.story_id]
        has_asserted_test = any(getattr(t, "has_assertions", False) for t in t_funcs)

        if not c_funcs:
            unimplemented_stories += 1
            st_status = "UNIMPLEMENTED"
        elif has_asserted_test:
            verified_stories += 1
            st_status = "VERIFIED"
        else:
            partial_stories += 1
            st_status = "PARTIAL"

        if priorities.get(st.story_id) == "CRITICAL" and st_status != "VERIFIED":
            unverified_critical = True

        if st.acceptance_criteria:
            total_acs += len(st.acceptance_criteria)
            context_funcs = c_funcs + t_funcs
            if context_funcs:
                ac_res = evaluate_acceptance_criteria(st, context_funcs, embedder=embedder)
                satisfied_acs += sum(1 for item in ac_res if item.satisfied)

    total_stories = len(story_refs)
    overall_ac_coverage_pct = round((satisfied_acs / total_acs) * 100.0, 2) if total_acs > 0 else 0.0
    avg_semantic_confidence = (
        round(sum(linked_similarities) / len(linked_similarities), 4)
        if linked_similarities
        else 0.0
    )

    risk_flags: list[str] = []
    if code_functions and (orphan_function_count / len(code_functions)) > 0.15:
        risk_flags.append("HIGH_ORPHAN_RATE")
    if unverified_critical:
        risk_flags.append("UNVERIFIED_CRITICAL_STORY")
    if missing_assertion_count > 0:
        risk_flags.append("ASSERTION_DEBT")
    if total_stories > 0 and overall_ac_coverage_pct < 50.0:
        risk_flags.append("LOW_AC_COVERAGE")

    return SprintTelemetryResponse(
        sprint_id=sprint_id,
        total_stories=total_stories,
        verified_stories=verified_stories,
        partial_stories=partial_stories,
        unimplemented_stories=unimplemented_stories,
        overall_ac_coverage_pct=overall_ac_coverage_pct,
        orphan_function_count=orphan_function_count,
        missing_assertion_count=missing_assertion_count,
        avg_semantic_confidence=avg_semantic_confidence,
        risk_flags=risk_flags,
        generated_at_utc=datetime.now(timezone.utc).isoformat(),
    )


@router.get("/health", response_model=IntegrationHealthResponse)
def integration_health() -> IntegrationHealthResponse:
    """Return integration health, ONNX model version, and cached story count."""
    return IntegrationHealthResponse(
        status="ok",
        model="all-MiniLM-L6-v2-int8",
        cached_stories=len(_STORY_EMBEDDINGS_CACHE),
        supported_languages=["python", "typescript", "javascript"],
    )
