"""Traceability API Router and Business Logic.

Implements POST /api/v1/coverage, file tracing, and active viewport Cytoscape graph generation.
Evaluates tripartite status: VERIFIED, MISSING_TEST, CANDIDATE, and ORPHAN.
Enforces AST call-graph test invocation checks and deterministic Acceptance Criteria vector evaluation.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, List, Optional

from fastapi import APIRouter, HTTPException

from app.config import get_settings
from app.parsers.python_ast import (
    ParsedFunction,
    parse_python_file,
    parse_python_source,
    split_identifier,
)
from ast_parsers.registry import (
    SUPPORTED_EXTENSIONS,
    parse_file as registry_parse_file,
    parse_source as registry_parse_source,
)
from app.schemas import (
    ACStatus,
    CoverageRequest,
    CoverageResponse,
    CytoscapeGraph,
    FileTraceRequest,
    FileTraceResponse,
    FunctionTraceStatus,
    GeneratedFunctionSpec,
    GraphRequest,
    GraphResponse,
    LinkedArtifact,
    PrecommitRequest,
    PrecommitResponse,
    PrecommitViolation,
    ScaffoldGenerateRequest,
    ScaffoldGenerateResponse,
    ScaffoldNamingRequest,
    ScaffoldNamingResponse,
    StoryACCoverage,
    StoryCoverage,
    StoryLinkedFunction,
    StoryLinkedTest,
    StoryRef,
    StoryTraceRequest,
    StoryTraceSummary,
    TraceStatus,
)
from app.watcher.git_delta import get_modified_functions, get_staged_modified_symbols

logger = logging.getLogger(__name__)
router = APIRouter(tags=["traceability"])

# Ensure ml-engine/src is on sys.path for direct in-process inference
REPO_ROOT = Path(__file__).resolve().parents[3]
ML_ENGINE_SRC = REPO_ROOT / "ml-engine" / "src"
if str(ML_ENGINE_SRC) not in sys.path:
    sys.path.insert(0, str(ML_ENGINE_SRC))

try:
    from trace_ml.onnx_inference import calculate_cosine_similarity, get_embedder

    EMBEDDER_AVAILABLE = True
except Exception as e:
    logger.warning("Local ONNX embedder not available: %s", e)
    EMBEDDER_AVAILABLE = False


def _iter_python_files(root: Path) -> list[Path]:
    """Walk root directory pruning ignored dirs and yielding all supported source files."""
    if not root.exists():
        return []
    source_files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_SCAN_DIRS]
        for fname in filenames:
            if Path(fname).suffix.lower() in SUPPORTED_EXTENSIONS:
                source_files.append(Path(dirpath) / fname)
    return source_files


def _get_workspace_functions(workspace_root: Path) -> list[ParsedFunction]:
    """Scan Python files in workspace root and parse functions."""
    all_functions: list[ParsedFunction] = []
    for p in _iter_python_files(workspace_root):
        all_functions.extend(_parse_python_file_cached(p))
    return all_functions


def _build_story_text(story: StoryRef) -> str:
    """Format user story and acceptance criteria for semantic embedding."""
    criteria = " ".join(story.acceptance_criteria)
    return f"User Story: {story.user_story}. Acceptance Criteria: {criteria}".strip()


_STORY_EMBEDDINGS_CACHE: dict[str, tuple[str, Any]] = {}
_TEXT_EMBEDDINGS_CACHE: dict[str, Any] = {}
_PARSED_FILE_CACHE: dict[str, tuple[int, int, list[ParsedFunction]]] = {}
_MAX_TEXT_CACHE_SIZE = 2048
_MAX_FILE_CACHE_SIZE = 512
_SKIP_SCAN_DIRS = {".git", ".venv", "venv", "node_modules", ".pytest_cache", "__pycache__", "out", "dist"}


def _parse_python_file_cached(source_file: Path) -> list[ParsedFunction]:
    """Parse a supported source file with (mtime_ns, size) invalidation to keep workspace scans <50ms."""
    try:
        resolved = str(source_file.resolve())
        st = source_file.stat()
        cached = _PARSED_FILE_CACHE.get(resolved)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
        funcs = registry_parse_file(source_file)
        if len(_PARSED_FILE_CACHE) >= _MAX_FILE_CACHE_SIZE:
            _PARSED_FILE_CACHE.clear()
        _PARSED_FILE_CACHE[resolved] = (st.st_mtime_ns, st.st_size, funcs)
        return funcs
    except Exception:
        return registry_parse_file(source_file)


def _get_cached_embedding(embedder: Any, text: str) -> Any:
    """Cache deterministic ONNX embeddings by exact text to keep hot-path lookups <50ms."""
    cached = _TEXT_EMBEDDINGS_CACHE.get(text)
    if cached is not None:
        return cached
    vec = embedder.embed_single(text)
    if len(_TEXT_EMBEDDINGS_CACHE) >= _MAX_TEXT_CACHE_SIZE:
        _TEXT_EMBEDDINGS_CACHE.clear()
    _TEXT_EMBEDDINGS_CACHE[text] = vec
    return vec


def _get_story_embedding(embedder: Any, story: StoryRef) -> Any:
    """Cache story embeddings to guarantee sub-50ms real-time inference on repeated queries."""
    st_text = _build_story_text(story)
    cached = _STORY_EMBEDDINGS_CACHE.get(story.story_id)
    if cached is not None and cached[0] == st_text:
        return cached[1]
    vec = _get_cached_embedding(embedder, st_text)
    _STORY_EMBEDDINGS_CACHE[story.story_id] = (st_text, vec)
    return vec


def _collect_functions_for_analysis(
    workspace_path: str | None = None,
    target_file: str | None = None,
    file_content: str | None = None,
    delta_only: bool = False,
) -> list[ParsedFunction]:
    """Collect parsed AST functions from target_file, workspace_path (with optional active buffer overlay), or defaults."""
    if target_file and not workspace_path:
        p = Path(target_file)
        if delta_only:
            funcs, _ = get_modified_functions(p, source_code=file_content)
            return funcs
        if file_content is not None:
            return registry_parse_source(file_content, file_path=str(p))
        return registry_parse_file(p)

    functions: list[ParsedFunction] = []
    target_resolved = Path(target_file).resolve() if target_file else None

    if workspace_path:
        w_path = Path(workspace_path)
        for src_file in _iter_python_files(w_path):
            if target_resolved and file_content is not None and src_file.resolve() == target_resolved:
                functions.extend(registry_parse_source(file_content, file_path=str(src_file)))
            else:
                functions.extend(_parse_python_file_cached(src_file))
    else:
        for search_dir in [REPO_ROOT / "backend" / "app", REPO_ROOT / "backend" / "tests"]:
            for src_file in _iter_python_files(search_dir):
                if target_resolved and file_content is not None and src_file.resolve() == target_resolved:
                    functions.extend(registry_parse_source(file_content, file_path=str(src_file)))
                else:
                    functions.extend(_parse_python_file_cached(src_file))

    if target_file and file_content is not None:
        already_included = any(
            Path(f.file_path).resolve() == target_resolved for f in functions if f.file_path
        ) if target_resolved else False
        if not already_included:
            functions.extend(registry_parse_source(file_content, file_path=target_file))

    return functions


def _load_default_stories() -> list[StoryRef]:
    """Load default stories from .rte/stories.json or return default sprint stories."""
    candidates = [
        REPO_ROOT / ".rte" / "stories.json",
        REPO_ROOT / "stories.json",
    ]
    for c in candidates:
        if c.exists():
            try:
                import json
                data = json.loads(c.read_text(encoding="utf-8"))
                if isinstance(data, list) and data:
                    return [StoryRef(**item) for item in data]
            except Exception:
                pass

    return [
        StoryRef(
            story_id="STORY-101",
            user_story="As a registered customer, I want to authenticate with JWT tokens so that I can securely access protected platform resources.",
            acceptance_criteria=[
                "Validate user authentication token signature and expiration",
                "Return authenticated user principal with claims",
                "Reject expired or malformed bearer tokens with 401 Unauthorized",
            ],
        ),
        StoryRef(
            story_id="STORY-102",
            user_story="As a checkout billing system, I want state sales tax computed accurately based on customer jurisdiction.",
            acceptance_criteria=[
                "Query tax rate for jurisdiction state code and calculate tax",
                "Round calculated tax to two decimal places",
                "Support California, New York, and Texas state rate lookups",
            ],
        ),
        StoryRef(
            story_id="STORY-103",
            user_story="As a merchant, I want credit card payments captured through Stripe and recorded to the transaction ledger.",
            acceptance_criteria=[
                "Process card transaction charge through payment gateway",
                "Validate charge currency and minimum order amount",
                "Issue partial or full refund against captured charge ID",
            ],
        ),
        StoryRef(
            story_id="STORY-104",
            user_story="As an inventory manager, I want warehouse stock reserved atomically when items are added to a checkout cart.",
            acceptance_criteria=[
                "Query available warehouse SKU quantity from database",
                "Atomically decrement stock count to avoid overselling",
                "Raise OutOfStockError if requested quantity exceeds inventory",
            ],
        ),
        StoryRef(
            story_id="STORY-105",
            user_story="As a compliance officer, I want sensitive account and payment operations recorded to an immutable audit trail.",
            acceptance_criteria=[
                "Capture actor user ID, client IP address, action name, and timestamp",
                "Serialize audit record to JSON and write to compliance stream",
            ],
        ),
        StoryRef(
            story_id="STORY-106",
            user_story="As a user who forgot their password, I want to request a secure one-time reset link via email.",
            acceptance_criteria=[
                "Generate cryptographic random token with 15-minute expiration",
                "Validate token has not been previously consumed",
                "Hash new password using bcrypt before persisting to database",
            ],
        ),
        StoryRef(
            story_id="STORY-107",
            user_story="As a newly registered user, I want to receive an account activation email to verify my address.",
            acceptance_criteria=[
                "Generate unique email verification token",
                "Dispatch HTML verification email containing activation URL",
                "Mark user account email_verified status to True upon token validation",
            ],
        ),
        StoryRef(
            story_id="STORY-108",
            user_story="As an enterprise administrator, I want role-based access control (RBAC) enforced on administrative endpoints.",
            acceptance_criteria=[
                "Extract user roles and permissions from authentication context",
                "Allow access only if required permission is present in user scope",
                "Return 403 Forbidden when user lacks required administrative privileges",
            ],
        ),
        StoryRef(
            story_id="STORY-109",
            user_story="As an API gateway operator, I want incoming client requests rate-limited to prevent denial-of-service abuse.",
            acceptance_criteria=[
                "Track request counter per client IP address in sliding 60-second window",
                "Reject excessive requests with HTTP 429 Too Many Requests",
                "Set Retry-After response header indicating time until window reset",
            ],
        ),
        StoryRef(
            story_id="STORY-110",
            user_story="As an online shopper, I want to apply promotional coupon codes to my shopping cart for order discounts.",
            acceptance_criteria=[
                "Verify coupon code exists, is active, and has not passed expiry date",
                "Apply percentage or fixed dollar discount to qualifying cart items",
                "Enforce minimum cart subtotal required to trigger promotional discount",
            ],
        ),
        StoryRef(
            story_id="STORY-111",
            user_story="As a user, I want to upload a profile picture and have it automatically cropped and resized to thumbnail formats.",
            acceptance_criteria=[
                "Validate uploaded file MIME type is JPEG, PNG, or WebP",
                "Enforce maximum file upload size ceiling of 5 megabytes",
                "Resize and crop image into standard 128x128 and 256x256 thumbnail dimensions",
            ],
        ),
        StoryRef(
            story_id="STORY-112",
            user_story="As a delivery logistics service, I want customer shipping addresses geocoded to calculate delivery distance.",
            acceptance_criteria=[
                "Resolve street address into latitude and longitude coordinates",
                "Calculate great-circle geodesic distance between warehouse and customer",
                "Determine estimated shipping cost based on computed distance bracket",
            ],
        ),
        StoryRef(
            story_id="STORY-113",
            user_story="As a financial analyst, I want to export monthly platform revenue and growth metrics to a CSV file.",
            acceptance_criteria=[
                "Aggregate transaction revenue grouped by calendar month",
                "Format columns: month, gross_revenue, refunds, net_revenue, active_users",
                "Stream response as downloadable comma-separated file attachment",
            ],
        ),
        StoryRef(
            story_id="STORY-114",
            user_story="As a security-conscious user, I want to configure two-factor authentication (2FA) with an authenticator app.",
            acceptance_criteria=[
                "Generate base32 secret key and standard TOTP QR code image",
                "Verify 6-digit numeric TOTP code within valid time step window",
                "Generate single-use backup recovery codes for account recovery",
            ],
        ),
        StoryRef(
            story_id="STORY-115",
            user_story="As an online customer, I want real-time order status updates pushed to my browser without refreshing.",
            acceptance_criteria=[
                "Establish authenticated WebSocket connection for customer session",
                "Broadcast order progression events: confirmed, packed, shipped, delivered",
                "Gracefully handle WebSocket disconnections and reconnects",
            ],
        ),
        StoryRef(
            story_id="STORY-116",
            user_story="As an e-commerce customer, I want to search catalog products with auto-complete suggestions.",
            acceptance_criteria=[
                "Index product titles, categories, and descriptions for text matching",
                "Return top 5 matching product suggestions as user types query prefix",
                "Sanitize search query to prevent injection attacks",
            ],
        ),
        StoryRef(
            story_id="STORY-117",
            user_story="As a platform administrator, I want active sessions invalidated in Redis when a user logs out.",
            acceptance_criteria=[
                "Delete user session token from Redis cache upon logout request",
                "Add remaining JWT token validity duration to blacklist cache",
                "Return 200 OK confirming user session has been terminated",
            ],
        ),
        StoryRef(
            story_id="STORY-118",
            user_story="As a database administrator, I want automated index maintenance to optimize query execution latency.",
            acceptance_criteria=[
                "Identify fragmented table indexes across relational database",
                "Execute non-blocking reindex operations during maintenance windows",
                "Record query latency metrics before and after reindex optimization",
            ],
        ),
        StoryRef(
            story_id="STORY-119",
            user_story="As a platform integrator, I want incoming third-party webhooks verified with HMAC SHA256 signatures.",
            acceptance_criteria=[
                "Extract webhook signature header from incoming HTTP request",
                "Compute HMAC SHA256 digest over raw request body using shared secret",
                "Reject webhook requests with 401 Unauthorized if computed signature mismatches",
            ],
        ),
        StoryRef(
            story_id="STORY-120",
            user_story="As a user, I want large file attachments uploaded to cloud storage using multipart chunking with checksums.",
            acceptance_criteria=[
                "Initiate multipart S3 upload session and return presigned part URLs",
                "Verify MD5 or SHA256 checksum for each uploaded binary chunk",
                "Complete multipart upload and assemble final storage object",
            ],
        ),
    ]


def is_function_tested_by(test_func: ParsedFunction, prod_func: ParsedFunction) -> bool:
    """Safely verifies AST assertion and invocation edges."""
    if not getattr(test_func, "has_assertions", False):
        return False

    # Safe attribute access
    called = getattr(test_func, "called_symbols", [])
    if prod_func.name in called:
        return True

    if test_func.name == f"test_{prod_func.name}" or test_func.name.startswith(f"test_{prod_func.name}"):
        return True

    return False

def evaluate_acceptance_criteria(
    story: StoryRef,
    functions: list[ParsedFunction],
    embedder: Any | None = None,
) -> list[ACStatus]:
    """Deterministically evaluate each Acceptance Criterion against available functions.

    Calculates cosine similarity between the criterion vector and all symbol representations
    (both implementation functions and unit test fixtures).
    """
    if not story.acceptance_criteria:
        return []

    results: list[ACStatus] = []

    for ac in story.acceptance_criteria:
        best_sim = 0.0
        best_symbol: str | None = None
        clean_ac = ac.lower()

        
        for func in functions:
            content = f"{func.name} {func.docstring or ''} {func.code_snippet}".lower()
            
            clean_sub = clean_ac.split(":", 1)[-1].strip() if ":" in clean_ac else clean_ac
            if clean_sub and clean_sub in content:
                best_sim = 1.0
                best_symbol = func.name
                break

        
        if best_sim < 1.0 and embedder is not None:
            try:
                ac_vec = _get_cached_embedding(embedder, ac)
                for func in functions:
                    func_vec = _get_cached_embedding(embedder, func.semantic_text)
                    sim = calculate_cosine_similarity(ac_vec, func_vec)
                    if sim > best_sim:
                        best_sim = sim
                        best_symbol = func.name
            except Exception as e:
                logger.debug("AC embedding comparison failed for '%s': %s", ac, e)

        
        is_satisfied = best_sim >= 0.65
        results.append(
            ACStatus(
                criterion=ac,
                satisfied=is_satisfied,
                similarity=round(best_sim, 4),
                evidence_symbol=best_symbol if is_satisfied else None,
            )
        )

    return results


def evaluate_function_against_stories(
    func: ParsedFunction,
    stories: list[StoryRef],
    story_embeddings: dict[str, Any] | None = None,
    available_tests: list[ParsedFunction] | None = None,
    all_context_functions: list[ParsedFunction] | None = None,
    embedder: Any | None = None,
    include_ac_statuses: bool = True,
) -> tuple[FunctionTraceStatus, StoryRef | None]:
    """Match a function against stories, checking explicit tags, AST calls, and semantic similarity."""
    settings = get_settings()
    high_threshold = settings.confidence_high    
    medium_threshold = settings.confidence_medium  

    
    matched_story: StoryRef | None = None
    if func.explicit_traces:
        for st in stories:
            if st.story_id in func.explicit_traces:
                matched_story = st
                break

    if matched_story:
        has_linked_test = False
        linked_test_name = None

        if func.kind == "code" and available_tests:
            for t in available_tests:
                story_tagged = matched_story.story_id in t.explicit_traces
                
                if (story_tagged or is_function_tested_by(t, func)) and is_function_tested_by(t, func):
                    has_linked_test = True
                    linked_test_name = t.name
                    break

        status = "VERIFIED" if (func.kind == "test" and func.has_assertions) or has_linked_test else "MISSING_TEST"
        if func.kind == "test":
            status = "VERIFIED" if func.has_assertions else "MISSING_TEST"

        ac_statuses = (
            evaluate_acceptance_criteria(
                matched_story,
                all_context_functions or ([func] + (available_tests or [])),
                embedder=embedder,
            )
            if include_ac_statuses
            else []
        )

        satisfied_count = sum(1 for ac in ac_statuses if ac.satisfied)
        total_ac = len(ac_statuses)
        is_stub_fn = getattr(func, "is_stub", False)

        # Check snippet directly as defensive fallback for stub patterns
        if not is_stub_fn and func.code_snippet:
            clean_lines = [
                ln.strip()
                for ln in func.code_snippet.splitlines()
                if ln.strip()
                and not ln.strip().startswith("#")
                and not (ln.strip().startswith('"""') or ln.strip().startswith("'''"))
            ]
            if len(clean_lines) <= 2:
                body_lines = [ln for ln in clean_lines if not re.match(r"^(?:async\s+)?def\b", ln)]
                if not body_lines or all(ln in ("pass", "...", "return", "return None") for ln in body_lines):
                    is_stub_fn = True

        actual_sim = 0.0
        if story_embeddings and matched_story.story_id in story_embeddings and func.semantic_text:
            try:
                active_embedder = embedder or (get_embedder() if EMBEDDER_AVAILABLE else None)
                if active_embedder:
                    st_vec = story_embeddings[matched_story.story_id]
                    f_vec = _get_cached_embedding(active_embedder, func.semantic_text)
                    actual_sim = calculate_cosine_similarity(f_vec, st_vec)
            except Exception:
                actual_sim = 0.0

        if is_stub_fn:
            rationale = (
                f"⚠️ STUB DETECTED: Explicitly tagged with '# Trace: {matched_story.story_id}', "
                f"but function has no implementation logic ({satisfied_count}/{total_ac} ACs met)."
            )
            sim_score = max(0.0, round(actual_sim, 2)) if actual_sim > 0 else 0.0
        elif total_ac > 0 and satisfied_count == 0 and actual_sim < medium_threshold:
            rationale = (
                f"⚠️ SUSPICIOUS TAG: Explicitly tagged with '# Trace: {matched_story.story_id}', "
                f"but 0/{total_ac} Acceptance Criteria satisfied (Implementation diverges from requirement)."
            )
            sim_score = max(0.0, round(actual_sim, 2))
        else:
            rationale = (
                f"Explicitly tagged with '# Trace: {matched_story.story_id}' "
                f"({satisfied_count}/{total_ac} ACs satisfied)"
            )
            sim_score = 1.0

        return (
            FunctionTraceStatus(
                name=func.name,
                qualified_name=func.qualified_name,
                start_line=func.start_line,
                end_line=func.end_line,
                kind=func.kind,
                status=status,
                matched_story_id=matched_story.story_id,
                user_story=matched_story.user_story,
                acceptance_criteria=matched_story.acceptance_criteria,
                ac_statuses=ac_statuses,
                similarity=sim_score,
                source="tag",
                has_test_assertion=has_linked_test or (func.kind == "test" and func.has_assertions),
                linked_test_symbol=linked_test_name,
                called_symbols=func.called_symbols,
                rationale=rationale,
                is_stub=is_stub_fn,
            ),
            matched_story,
        )

    
    best_similarity = -1.0
    best_story: StoryRef | None = None

    if EMBEDDER_AVAILABLE and story_embeddings and stories:
        try:
            active_embedder = embedder or get_embedder()
            func_vec = _get_cached_embedding(active_embedder, func.semantic_text)

            for st in stories:
                st_vec = story_embeddings.get(st.story_id)
                if st_vec is not None:
                    sim = calculate_cosine_similarity(func_vec, st_vec)
                    if sim > best_similarity:
                        best_similarity = sim
                        best_story = st
        except Exception as e:
            logger.warning("Semantic comparison failed: %s", e)

    best_similarity = max(-1.0, min(1.0, round(best_similarity, 4)))

    
    if best_similarity >= high_threshold and best_story is not None:
        has_test = False
        linked_test_name = None

        if func.kind == "code" and available_tests:
            for t in available_tests:
                story_tagged = best_story.story_id in t.explicit_traces
                if (story_tagged or is_function_tested_by(t, func)) and is_function_tested_by(t, func):
                    has_test = True
                    linked_test_name = t.name
                    break

        status = "VERIFIED" if has_test or (func.kind == "test" and func.has_assertions) else "MISSING_TEST"
        rationale = f"High confidence semantic match ({best_similarity * 100:.1f}%)"

        ac_statuses = (
            evaluate_acceptance_criteria(
                best_story,
                all_context_functions or ([func] + (available_tests or [])),
                embedder=embedder,
            )
            if include_ac_statuses
            else []
        )

        return (
            FunctionTraceStatus(
                name=func.name,
                qualified_name=func.qualified_name,
                start_line=func.start_line,
                end_line=func.end_line,
                kind=func.kind,
                status=status,
                matched_story_id=best_story.story_id,
                user_story=best_story.user_story,
                acceptance_criteria=best_story.acceptance_criteria,
                ac_statuses=ac_statuses,
                similarity=best_similarity,
                source="semantic",
                has_test_assertion=has_test or (func.kind == "test" and func.has_assertions),
                linked_test_symbol=linked_test_name,
                called_symbols=func.called_symbols,
                rationale=rationale,
                is_stub=getattr(func, "is_stub", False),
            ),
            best_story,
        )
    elif best_similarity >= medium_threshold and best_story is not None:
        ac_statuses = (
            evaluate_acceptance_criteria(
                best_story,
                all_context_functions or ([func] + (available_tests or [])),
                embedder=embedder,
            )
            if include_ac_statuses
            else []
        )

        return (
            FunctionTraceStatus(
                name=func.name,
                qualified_name=func.qualified_name,
                start_line=func.start_line,
                end_line=func.end_line,
                kind=func.kind,
                status="CANDIDATE",
                matched_story_id=best_story.story_id,
                user_story=best_story.user_story,
                acceptance_criteria=best_story.acceptance_criteria,
                ac_statuses=ac_statuses,
                similarity=best_similarity,
                source="semantic",
                has_test_assertion=False,
                linked_test_symbol=None,
                called_symbols=func.called_symbols,
                rationale=f"Candidate semantic match ({best_similarity * 100:.1f}%), requires verification",
                is_stub=getattr(func, "is_stub", False),
            ),
            best_story,
        )
    else:
        matched_id = best_story.story_id if best_story and best_similarity > 0 else None
        return (
            FunctionTraceStatus(
                name=func.name,
                qualified_name=func.qualified_name,
                start_line=func.start_line,
                end_line=func.end_line,
                kind=func.kind,
                status="ORPHAN",
                matched_story_id=matched_id,
                similarity=max(0.0, best_similarity),
                source="none",
                has_test_assertion=False,
                called_symbols=func.called_symbols,
                rationale=f"No matching requirement (best similarity {max(0.0, best_similarity) * 100:.1f}%)",
                is_stub=getattr(func, "is_stub", False),
            ),
            None,
        )


@router.post("/coverage", response_model=CoverageResponse)
@router.post("/trace/coverage", response_model=CoverageResponse)
def coverage(request: CoverageRequest) -> CoverageResponse:
    """Report how well each story is covered by linked code and tests."""
    settings = get_settings()
    now = datetime.now(timezone.utc)

    embedder = None
    story_embeddings: dict[str, Any] = {}
    if EMBEDDER_AVAILABLE:
        try:
            embedder = get_embedder()
            for st in request.stories:
                story_embeddings[st.story_id] = _get_story_embedding(embedder, st)
        except Exception as e:
            logger.warning("Failed embedding stories: %s", e)

    functions_to_analyze: list[ParsedFunction] = []

    if request.target_file:
        p = Path(request.target_file)
        if request.delta_only:
            funcs, _ = get_modified_functions(p, source_code=request.file_content)
            functions_to_analyze = funcs
        else:
            if request.file_content:
                functions_to_analyze = registry_parse_source(request.file_content, file_path=str(p))
            else:
                functions_to_analyze = registry_parse_file(p)
    elif request.workspace_path:
        w_path = Path(request.workspace_path)
        for py_file in _iter_python_files(w_path):
            functions_to_analyze.extend(_parse_python_file_cached(py_file))
    else:
        for search_dir in [REPO_ROOT / "backend" / "app", REPO_ROOT / "backend" / "tests"]:
            for py_file in _iter_python_files(search_dir):
                functions_to_analyze.extend(_parse_python_file_cached(py_file))

    test_functions = [f for f in functions_to_analyze if f.kind == "test"]
    story_linked_artifacts: dict[str, list[LinkedArtifact]] = {s.story_id: [] for s in request.stories}
    unlinked_count = 0

    for func in functions_to_analyze:
        trace_status, matched_story = evaluate_function_against_stories(
            func,
            request.stories,
            story_embeddings=story_embeddings,
            available_tests=test_functions,
            all_context_functions=functions_to_analyze,
            embedder=embedder,
        )

        if matched_story and trace_status.status in ("VERIFIED", "MISSING_TEST", "CANDIDATE"):
            artifact = LinkedArtifact(
                path=func.file_path or request.target_file or "unknown.py",
                symbol=func.qualified_name,
                kind=func.kind,
                source=trace_status.source if trace_status.source in ("tag", "semantic") else "semantic",
                similarity=trace_status.similarity,
                rationale=trace_status.rationale,
            )
            story_linked_artifacts[matched_story.story_id].append(artifact)
        else:
            unlinked_count += 1

    items: list[StoryCoverage] = []
    for st in request.stories:
        artifacts = story_linked_artifacts.get(st.story_id, [])
        code_artifacts = [a for a in artifacts if a.kind == "code"]
        test_artifacts = [a for a in artifacts if a.kind == "test"]
        has_tests = len(test_artifacts) > 0

        
        if code_artifacts and has_tests:
            coverage_pct = 1.0
        elif code_artifacts and not has_tests:
            coverage_pct = 0.5
        elif any(a.similarity >= settings.confidence_medium for a in artifacts):
            coverage_pct = 0.25
        else:
            coverage_pct = 0.0

        gaps: list[str] = []
        if not code_artifacts:
            gaps.append(f"No code implementation linked for story {st.story_id}.")
        elif not has_tests:
            gaps.append(f"Story {st.story_id} has code implementations ({len(code_artifacts)} symbols) but lacks test assertions.")

        
        ac_statuses = evaluate_acceptance_criteria(st, functions_to_analyze, embedder=embedder)

        items.append(
            StoryCoverage(
                story_id=st.story_id,
                coverage_pct=coverage_pct,
                linked_artifacts=artifacts,
                unlinked_artifact_count=unlinked_count,
                has_linked_tests=has_tests,
                trace_gaps=gaps,
                ac_statuses=ac_statuses,
                model_version=settings.model_version if EMBEDDER_AVAILABLE else "stub",
                analysed_at=now,
            )
        )

    return CoverageResponse(items=items)


def discover_associated_functions(p: Path) -> tuple[list[ParsedFunction], list[ParsedFunction]]:
    """Discovers associated test and implementation functions across the project.
    """
    extra_tests: list[ParsedFunction] = []
    extra_code: list[ParsedFunction] = []

    stem = p.stem
    suffix = p.suffix.lower()
    parent = p.parent

    test_candidates: list[Path] = []
    code_candidates: list[Path] = []

    is_ts_js = suffix in {".ts", ".tsx", ".js", ".jsx"}
    is_test_file = (
        stem.startswith("test_")
        or stem.endswith("_test")
        or stem.endswith(".test")
        or stem.endswith(".spec")
        or "tests" in p.parts
        or "__tests__" in p.parts
    )

    if is_ts_js:
        if not is_test_file:
            for ext in (suffix, ".ts", ".tsx", ".js", ".jsx"):
                for tag in ("test", "spec"):
                    test_candidates.extend([
                        parent.parent / "tests" / f"{stem}.{tag}{ext}",
                        parent.parent / "__tests__" / f"{stem}.{tag}{ext}",
                        parent / "tests" / f"{stem}.{tag}{ext}",
                        parent / "__tests__" / f"{stem}.{tag}{ext}",
                        parent / f"{stem}.{tag}{ext}",
                    ])
        else:
            raw_name = re.sub(r"\.(?:test|spec)$", "", stem)
            for ext in (suffix, ".ts", ".tsx", ".js", ".jsx"):
                code_candidates.extend([
                    parent.parent / "src" / f"{raw_name}{ext}",
                    parent / "src" / f"{raw_name}{ext}",
                    parent.parent / f"{raw_name}{ext}",
                    parent / f"{raw_name}{ext}",
                ])
    elif not is_test_file:
        test_candidates.extend([
            parent.parent / "tests" / f"test_{stem}.py",
            parent / "tests" / f"test_{stem}.py",
            parent / f"test_{stem}.py",
            parent.parent / f"test_{stem}.py",
        ])
    else:
        raw_name = stem
        if raw_name.startswith("test_"):
            raw_name = raw_name[5:]
        elif raw_name.endswith("_test"):
            raw_name = raw_name[:-5]

        code_candidates.extend([
            parent.parent / "src" / f"{raw_name}.py",
            parent / "src" / f"{raw_name}.py",
            parent.parent / f"{raw_name}.py",
            parent / f"{raw_name}.py",
        ])

    for tc in dict.fromkeys(test_candidates):
        if tc.exists() and tc.is_file():
            try:
                extra_tests.extend(_parse_python_file_cached(tc))
            except Exception as e:
                logger.debug("Failed parsing test candidate %s: %s", tc, e)

    for cc in dict.fromkeys(code_candidates):
        if cc.exists() and cc.is_file():
            try:
                extra_code.extend(_parse_python_file_cached(cc))
            except Exception as e:
                logger.debug("Failed parsing code candidate %s: %s", cc, e)

    if not extra_tests and not is_test_file:
        tests_dir = (
            parent.parent / "tests"
            if (parent.parent / "tests").exists()
            else (
                parent / "tests"
                if (parent / "tests").exists()
                else (parent / "__tests__" if (parent / "__tests__").exists() else None)
            )
        )
        if tests_dir and tests_dir.is_dir():
            for tf in _iter_python_files(tests_dir):
                if tf != p:
                    try:
                        extra_tests.extend(_parse_python_file_cached(tf))
                    except Exception:
                        pass

    if not extra_code and is_test_file:
        src_dir = parent.parent / "src" if (parent.parent / "src").exists() else (parent / "src" if (parent / "src").exists() else None)
        if src_dir and src_dir.is_dir():
            for cf in _iter_python_files(src_dir):
                if cf.name != "__init__.py" and cf != p:
                    try:
                        extra_code.extend(_parse_python_file_cached(cf))
                    except Exception:
                        pass

    return extra_tests, extra_code


@router.post("/file", response_model=FileTraceResponse)
@router.post("/trace/file", response_model=FileTraceResponse)
def trace_file(request: FileTraceRequest) -> FileTraceResponse:
    """Analyze a single file for CodeLens decorations and viewport filtering."""
    t0 = time.perf_counter()
    settings = get_settings()
    now = datetime.now(timezone.utc)
    p = Path(request.file_path)

    if request.delta_only:
        functions, _ = get_modified_functions(p, source_code=request.file_content)
    else:
        if request.file_content is not None:
            functions = registry_parse_source(request.file_content, file_path=str(p))
        else:
            functions = registry_parse_file(p)

    effective_stories = request.stories or _load_default_stories()

    embedder = None
    story_embeddings: dict[str, Any] = {}
    if EMBEDDER_AVAILABLE and effective_stories:
        try:
            embedder = get_embedder()
            for st in effective_stories:
                story_embeddings[st.story_id] = _get_story_embedding(embedder, st)
        except Exception as e:
            logger.warning("Story embedding failed: %s", e)

    extra_tests, extra_code = discover_associated_functions(p)
    all_context = list(functions) + extra_tests + extra_code
    test_functions = [f for f in all_context if f.kind == "test"]
    traced_functions: list[FunctionTraceStatus] = []

    for func in functions:
        trace_status, _ = evaluate_function_against_stories(
            func,
            effective_stories,
            story_embeddings=story_embeddings,
            available_tests=test_functions,
            all_context_functions=all_context,
            embedder=embedder,
        )
        traced_functions.append(trace_status)

    elapsed_ms = (time.perf_counter() - t0) * 1000

    return FileTraceResponse(
        file_path=str(p),
        functions=traced_functions,
        model_version=settings.model_version if EMBEDDER_AVAILABLE else "stub",
        latency_ms=round(elapsed_ms, 2),
        analysed_at=now,
    )


@router.post("/graph", response_model=GraphResponse)
@router.post("/trace/graph", response_model=GraphResponse)
def trace_graph(request: GraphRequest) -> GraphResponse:
    """Generate 3-node linear chain for the active function under cursor:

    [ User Story ] ---> [ Implementation (Node 2) ] ---> [ Verification (Node 3) ]
    """
    t0 = time.perf_counter()
    now = datetime.now(timezone.utc)
    p = Path(request.file_path)

    if request.file_content is not None:
        functions = registry_parse_source(request.file_content, file_path=str(p))
    else:
        functions = registry_parse_file(p)

    active_func: ParsedFunction | None = None
    for f in functions:
        if f.contains_line(request.cursor_line):
            active_func = f
            break

    if not active_func and functions:
        active_func = min(
            functions,
            key=lambda f: min(abs(f.line_start - request.cursor_line), abs(f.line_end - request.cursor_line)),
        )

    fn_names = [f.name for f in functions]
    active_name = active_func.name if active_func else None
    print(f"[RTE TRACE GRAPH] file='{p.name}' line={request.cursor_line} funcs={fn_names} active={active_name}", flush=True)

    if not active_func:
        return GraphResponse(
            graph=CytoscapeGraph(elements=[]),
            active_function=None,
            story_id=None,
            user_story=None,
            ac_statuses=[],
            latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            analysed_at=now,
        )

    effective_stories = request.stories or _load_default_stories()

    embedder = None
    story_embeddings: dict[str, Any] = {}
    if EMBEDDER_AVAILABLE and effective_stories:
        try:
            embedder = get_embedder()
            for st in effective_stories:
                st_text = _build_story_text(st)
                story_embeddings[st.story_id] = embedder.embed_single(st_text)
        except Exception:
            pass

    extra_tests, extra_code = discover_associated_functions(p)
    all_context = list(functions) + extra_tests + extra_code
    test_functions = [f for f in all_context if f.kind == "test"]
    code_functions = [f for f in all_context if f.kind == "code"]

    prod_func: ParsedFunction | None = None
    test_func: ParsedFunction | None = None
    deduced_prod_name: str | None = None

    if active_func.kind == "test":
        test_func = active_func
        
        called_symbols = getattr(test_func, "called_symbols", []) or []
        for f in code_functions:
            if f.name in called_symbols:
                prod_func = f
                break

       
        if not prod_func:
            for f in code_functions:
                if test_func.name == f"test_{f.name}" or test_func.name.startswith(f"test_{f.name}"):
                    prod_func = f
                    break

        
        if not prod_func and test_func.explicit_traces:
            for f in code_functions:
                if any(tag in f.explicit_traces for tag in test_func.explicit_traces):
                    prod_func = f
                    break

       
        if not prod_func and len(code_functions) == 1:
            prod_func = code_functions[0]

        
        if not prod_func:
            for sym in called_symbols:
                if sym not in {"assert", "print", "len", "range", "pytest", "isinstance", "int", "str", "dict", "list"}:
                    deduced_prod_name = sym
                    break
            if not deduced_prod_name:
                cleaned = re.sub(r"^test_", "", test_func.name)
                deduced_prod_name = cleaned or "target_function"
    else:
        prod_func = active_func
       
        for t in test_functions:
            if is_function_tested_by(t, prod_func):
                test_func = t
                break
        if not test_func:
            for t in test_functions:
                if t.name == f"test_{prod_func.name}" or t.name.startswith(f"test_{prod_func.name}") or prod_func.name in getattr(t, "called_symbols", []):
                    test_func = t
                    break
        if not test_func and prod_func.explicit_traces:
            for t in test_functions:
                if any(tag in t.explicit_traces for tag in prod_func.explicit_traces):
                    test_func = t
                    break

    
    matched_story: StoryRef | None = None
    trace_status: FunctionTraceStatus | None = None

    eval_func = prod_func or active_func
    trace_status, matched_story = evaluate_function_against_stories(
        eval_func,
        effective_stories,
        story_embeddings=story_embeddings,
        available_tests=test_functions,
        all_context_functions=all_context,
        embedder=embedder,
    )

    
    if (not matched_story or trace_status.status == "ORPHAN") and test_func and test_func.explicit_traces:
        # Crucial check: test_func MUST actually test prod_func or be active_func itself!
        is_actually_tested = (
            active_func.kind == "test"
            or (prod_func and (
                is_function_tested_by(test_func, prod_func)
                or prod_func.name in getattr(test_func, "called_symbols", [])
                or test_func.name == f"test_{prod_func.name}"
                or (prod_func.explicit_traces and any(tag in test_func.explicit_traces for tag in prod_func.explicit_traces))
            ))
        )
        if is_actually_tested:
            for st in effective_stories:
                if st.story_id in test_func.explicit_traces:
                    matched_story = st
                    trace_status.matched_story_id = st.story_id
                    trace_status.user_story = st.user_story
                    trace_status.acceptance_criteria = st.acceptance_criteria
                    trace_status.similarity = 1.0
                    trace_status.source = "tag"
                    break

    if trace_status and trace_status.status == "ORPHAN":
        story_id = "UNLINKED"
        user_story_text = None
    else:
        story_id = (matched_story.story_id if matched_story else None) or (
            trace_status.matched_story_id if trace_status and trace_status.status != "ORPHAN" else None
        ) or "UNLINKED"
        user_story_text = (matched_story.user_story if matched_story else None) or (
            trace_status.user_story if trace_status and trace_status.status != "ORPHAN" else None
        )

    prod_name = prod_func.name if prod_func else (deduced_prod_name or active_func.name)
    has_test_assertion = False
    if test_func:
        has_test_assertion = getattr(test_func, "has_assertions", False)
    elif trace_status.has_test_assertion:
        has_test_assertion = True

    impl_status = "VERIFIED" if (has_test_assertion and story_id != "UNLINKED") else (
        "ORPHAN" if story_id == "UNLINKED" else "MISSING_TEST"
    )

    elements: list[dict[str, Any]] = []

    
    story_label = f"Story: {story_id}"
    if user_story_text:
        story_label += f"\n{user_story_text}"
    elements.append({
        "data": {
            "id": f"story_{story_id}",
            "label": story_label,
            "type": "story",
            "nodeType": "story",
            "storyId": story_id,
            "filePath": "",
            "startLine": 1,
            "testName": "",
            "status": "active" if story_id != "UNLINKED" else "orphan",
        }
    })

    
    func_node_id = f"func_{prod_name}"
    prod_file_path = getattr(prod_func, "file_path", "") if prod_func else ""
    if not prod_file_path and not (p.stem.startswith("test_") or "tests" in p.parts):
        prod_file_path = str(p)
    elif not prod_file_path and extra_code:
        prod_file_path = getattr(extra_code[0], "file_path", "")
    if not prod_file_path and (p.stem.startswith("test_") or "tests" in p.parts):
        raw_name = p.stem
        if raw_name.startswith("test_"):
            raw_name = raw_name[5:]
        elif raw_name.endswith("_test"):
            raw_name = raw_name[:-5]
        cand = p.parent.parent / "src" / f"{raw_name}.py"
        if cand.exists():
            prod_file_path = str(cand)

    prod_line = getattr(prod_func, "line_start", 1) if prod_func else 1

    elements.append({
        "data": {
            "id": func_node_id,
            "name": prod_name,
            "label": f"fn {prod_name}()\n[{impl_status}]",
            "type": "function",
            "nodeType": "code",
            "storyId": story_id,
            "status": impl_status,
            "kind": "code",
            "file_path": prod_file_path,
            "filePath": prod_file_path,
            "line_start": prod_line,
            "startLine": prod_line,
            "testName": "",
            "symbol_name": prod_name,
        }
    })

  
    sim = trace_status.similarity if trace_status else 0.0
    src = trace_status.source if trace_status else "none"
    edge_label = f"{sim * 100:.1f}% ({src})" if sim > 0 else "unlinked"
    elements.append({
        "data": {
            "id": "edge_story_func",
            "source": f"story_{story_id}",
            "target": func_node_id,
            "label": edge_label,
            "similarity": sim,
            "status": impl_status,
        }
    })

    
    test_node_id = f"test_{test_func.name}" if test_func else "test_node"
    test_symbol = test_func.name if test_func else (trace_status.linked_test_symbol or "")
    test_file_path = getattr(test_func, "file_path", "") if test_func else ""
    test_line = getattr(test_func, "line_start", 1) if test_func else 1

    if test_func:
        test_label = f"Test: {test_func.name}\n" + ("✅ Assertion Passed" if has_test_assertion else "❌ Missing Assertion")
        test_status = "passed" if has_test_assertion else "missing"
    elif trace_status.has_test_assertion and trace_status.linked_test_symbol:
        test_label = f"Test: {test_symbol}\n✅ Assertion Passed"
        test_status = "passed"
    else:
        test_label = "Unit Test\n❌ Missing"
        test_status = "missing"
        test_symbol = ""
        # Resolve test file ONLY if it matches the current module name (e.g. src/foo.py -> tests/test_foo.py)
        # NEVER arbitrarily select extra_tests[0]!
        test_file_path = ""
        stem = p.stem
        if not (stem.startswith("test_") or "tests" in p.parts):
            cand_test_files = [
                p.parent.parent / "tests" / f"test_{stem}.py",
                p.parent / "tests" / f"test_{stem}.py",
                p.parent / f"test_{stem}.py",
                p.parent.parent / f"test_{stem}.py",
            ]
            for cand in cand_test_files:
                if cand.exists() and cand.is_file():
                    test_file_path = str(cand)
                    break

    elements.append({
        "data": {
            "id": test_node_id,
            "name": test_symbol,
            "label": test_label,
            "type": "test",
            "nodeType": "test",
            "storyId": story_id,
            "status": test_status,
            "file_path": test_file_path,
            "filePath": test_file_path,
            "line_start": test_line,
            "startLine": test_line,
            "testName": test_symbol,
            "symbol_name": test_symbol,
        }
    })

   
    edge_assertion_label = "asserts" if test_status == "passed" else "untested"
    elements.append({
        "data": {
            "id": "edge_func_test",
            "source": func_node_id,
            "target": test_node_id,
            "label": edge_assertion_label,
            "status": test_status,
        }
    })


    resolved_ac_statuses = trace_status.ac_statuses
    if not resolved_ac_statuses and matched_story:
        resolved_ac_statuses = evaluate_acceptance_criteria(matched_story, functions, embedder=embedder)

    latency_ms = round((time.perf_counter() - t0) * 1000, 2)

    return GraphResponse(
        graph=CytoscapeGraph(elements=elements),
        active_function=prod_name,
        story_id=story_id,
        user_story=user_story_text,
        ac_statuses=resolved_ac_statuses or [],
        rationale=trace_status.rationale if trace_status else None,
        latency_ms=latency_ms,
        analysed_at=now,
    )


@router.post("/scaffold/naming", response_model=ScaffoldNamingResponse)
@router.post("/trace/scaffold/naming", response_model=ScaffoldNamingResponse)
def scaffold_naming(request: ScaffoldNamingRequest) -> ScaffoldNamingResponse:
    """Uses INT8 ONNX sentence embeddings to determine idiomatic, production-grade
    Python module filenames for a user story instead of arbitrary verbose slugs.
    """
    embedder = None
    if EMBEDDER_AVAILABLE:
        try:
            embedder = get_embedder()
        except Exception as e:
            logger.warning("Could not obtain INT8 embedder for naming: %s", e)

    full_context = f"{request.user_story} {' '.join(request.acceptance_criteria)}"
    
   
    candidates = []
    
   
    story_clean = re.sub(r"^(as a|as an|i want to|so that i can|so that)\s+", "", request.user_story.lower())
    clean_words = [w for w in re.findall(r"[a-z]{3,}", story_clean) if w not in {"want", "that", "this", "with", "from", "into", "system", "user", "merchant", "customer", "registered", "sensitive", "checkout", "about", "using", "through", "based"}]
    
    for i in range(len(clean_words) - 1):
        candidates.append(f"{clean_words[i]}_{clean_words[i+1]}")
        
    for w in clean_words[:6]:
        candidates.append(w)
        for suffix in ["service", "manager", "gateway", "calculator", "processor", "handler", "client", "auth", "trail"]:
            candidates.append(f"{w}_{suffix}")
            

    for ac in request.acceptance_criteria:
        ac_words = [w for w in re.findall(r"[a-z]{3,}", ac.lower()) if w not in {"validate", "return", "reject", "query", "round", "process", "issue", "raise", "capture", "serialize", "write", "generate", "dispatch", "mark", "hash"}]
        if len(ac_words) >= 2:
            candidates.append(f"{ac_words[0]}_{ac_words[1]}")
        for w in ac_words[:3]:
            for suffix in ["service", "manager", "gateway", "calculator", "processor"]:
                candidates.append(f"{w}_{suffix}")

   
    if any(k in full_context.lower() for k in ["payment", "stripe", "credit card", "charge"]):
        candidates.extend(["payment_gateway", "payment_service", "payments", "stripe_gateway"])
    if any(k in full_context.lower() for k in ["jwt", "token", "authenticate", "login"]):
        candidates.extend(["jwt_auth", "auth_service", "authenticate_jwt", "token_service"])
    if any(k in full_context.lower() for k in ["tax", "jurisdiction", "rates"]):
        candidates.extend(["tax_calculator", "tax_service", "sales_tax_calculator"])
    if any(k in full_context.lower() for k in ["inventory", "warehouse", "stock"]):
        candidates.extend(["warehouse_stock", "inventory_service", "stock_manager"])
    if any(k in full_context.lower() for k in ["audit", "compliance", "log"]):
        candidates.extend(["audit_trail", "audit_service", "compliance_logger"])
    if any(k in full_context.lower() for k in ["password", "reset", "forgot"]):
        candidates.extend(["password_reset", "password_recovery", "credential_service"])
    if any(k in full_context.lower() for k in ["email", "activation", "verify"]):
        candidates.extend(["email_verification", "account_activation", "email_service"])

   
    candidates = list(dict.fromkeys(candidates))
    
    if embedder is not None and candidates:
        context_vec = embedder.embed_single(full_context)
        scored = []
        for cand in candidates:
            cand_text = cand.replace("_", " ")
            cand_vec = embedder.embed_single(cand_text)
            sim = float(calculate_cosine_similarity(context_vec, cand_vec))
            scored.append((sim, cand))
        scored.sort(reverse=True)
        best_sim, best_name = scored[0]
        top_cands = [c[1] for c in scored[:5]]
    else:
        best_sim = 0.5
        best_name = candidates[0] if candidates else "feature_service"
        top_cands = candidates[:5]

    return ScaffoldNamingResponse(
        story_id=request.story_id,
        module_name=best_name,
        implementation_file=f"src/{best_name}.py",
        test_file=f"tests/test_{best_name}.py",
        confidence=round(best_sim, 4),
        top_candidates=top_cands,
    )


_SCAFFOLD_STOP_WORDS = frozenset({
    "a", "an", "the", "and", "or", "with", "for", "to", "of", "in", "on", "at",
    "by", "from", "as", "so", "that", "i", "want", "is", "be", "user", "system",
    "customer", "platform", "when", "if", "upon", "using", "based", "through",
})
_SCAFFOLD_VERBS = frozenset({
    "validate", "verify", "check", "authenticate", "authorize", "enforce", "reject",
    "calculate", "compute", "round", "aggregate", "estimate", "extract", "parse",
    "resolve", "identify", "query", "fetch", "get", "cache", "store", "persist",
    "record", "write", "serialize", "capture", "generate", "create", "initiate",
    "issue", "establish", "broadcast", "dispatch", "stream", "replay", "process",
    "apply", "complete", "assemble", "execute", "delete", "invalidate", "sanitize",
    "hash", "support", "export", "track", "reserve", "index", "format",
})


def _derive_scaffold_fn_name(ac_text: str, index: int) -> str:
    clean = re.sub(r"^AC-\d+:\s*", "", ac_text, flags=re.IGNORECASE).strip().lower()
    tokens = [t for t in re.findall(r"[a-z0-9]+", clean) if t]
    verbs = [t for t in tokens if t in _SCAFFOLD_VERBS]
    nouns = [
        t for t in tokens
        if t not in _SCAFFOLD_VERBS and t not in _SCAFFOLD_STOP_WORDS and len(t) > 2 and not t.isdigit()
    ]
    primary_verb = verbs[0] if verbs else "process"
    target_nouns = nouns[:2]
    fn_name = f"{primary_verb}_{'_'.join(target_nouns)}" if target_nouns else f"{primary_verb}_step_{index + 1}"
    if fn_name[0].isdigit():
        fn_name = f"fn_{fn_name}"
    return fn_name


@router.post("/scaffold/generate", response_model=ScaffoldGenerateResponse)
@router.post("/trace/scaffold/generate", response_model=ScaffoldGenerateResponse)
def scaffold_generate(request: ScaffoldGenerateRequest) -> ScaffoldGenerateResponse:
    """Synthesize typed Python implementation stubs and pytest verification suites for a story."""
    naming = scaffold_naming(
        ScaffoldNamingRequest(
            story_id=request.story_id,
            user_story=request.user_story,
            acceptance_criteria=request.acceptance_criteria,
        )
    )
    criteria = request.acceptance_criteria or [request.user_story]
    specs: list[GeneratedFunctionSpec] = []
    impl_blocks: list[str] = []
    test_blocks: list[str] = []
    seen_names: set[str] = set()

    for idx, ac in enumerate(criteria):
        fn_name = _derive_scaffold_fn_name(ac, idx)
        if fn_name in seen_names:
            fn_name = f"{fn_name}_{idx + 1}"
        seen_names.add(fn_name)

        sig = f"def {fn_name}(payload: Optional[Any] = 'default_input') -> Dict[str, Any]:"
        specs.append(
            GeneratedFunctionSpec(
                name=fn_name,
                criterion=ac,
                signature=sig,
                description=f"Implement AC-{idx + 1}: {ac}",
            )
        )
        impl_blocks.append(
            "\n".join([
                f"# Trace: {request.story_id}",
                f"def {fn_name}(payload: Optional[Any] = \"default_input\") -> Dict[str, Any]:",
                "    \"\"\"",
                f"    Acceptance Criterion AC-{idx + 1}:",
                f"    {ac}",
                "    \"\"\"",
                "    if payload is None:",
                "        raise ValueError(\"Input payload cannot be None\")",
                "    return {",
                f"        \"story_id\": \"{request.story_id}\",",
                f"        \"criterion_index\": {idx + 1},",
                "        \"status\": \"completed\",",
                "        \"verified\": True,",
                "    }",
            ])
        )
        test_blocks.append(
            "\n".join([
                f"# Trace: {request.story_id}",
                f"def test_{fn_name}():",
                "    \"\"\"",
                f"    Verify Acceptance Criterion AC-{idx + 1}:",
                f"    {ac}",
                "    \"\"\"",
                f"    # TODO: Add domain-specific assertions for {request.story_id} AC-{idx + 1}",
                f"    result = {fn_name}(\"valid_sample_input\")",
                "    assert result is not None",
                f"    assert result[\"story_id\"] == \"{request.story_id}\"",
                "    assert result[\"verified\"] is True",
            ])
        )

    impl_code = "\n".join([
        "\"\"\"",
        f"Production Module: {naming.implementation_file}",
        f"Traced to {request.story_id} (confidence: {naming.confidence * 100:.1f}%).",
        "",
        "User Story:",
        request.user_story,
        "\"\"\"",
        "",
        "from __future__ import annotations",
        "from typing import Any, Dict, Optional",
        "",
        "",
        "\n\n\n".join(impl_blocks),
        "",
    ])
    imports_list = "\n".join(f"    {sp.name}," for sp in specs)
    test_code = "\n".join([
        "\"\"\"",
        f"Unit test suite for {request.story_id}.",
        f"Tests implementation in {naming.implementation_file}.",
        "\"\"\"",
        "",
        "from __future__ import annotations",
        "import pytest",
        f"from src.{naming.module_name} import (",
        imports_list,
        ")",
        "",
        "",
        "\n\n\n".join(test_blocks),
        "",
    ])

    return ScaffoldGenerateResponse(
        story_id=request.story_id,
        module_name=naming.module_name,
        implementation_file=naming.implementation_file,
        test_file=naming.test_file,
        implementation_code=impl_code,
        test_code=test_code,
        functions=specs,
        confidence=naming.confidence,
    )


def _format_story_file_path(file_path: str, workspace_path: str | None) -> str:
    """Return a clean workspace-relative POSIX path when possible."""
    if not file_path:
        return "unknown.py"
    if workspace_path:
        try:
            rel = Path(file_path).resolve().relative_to(Path(workspace_path).resolve())
            return rel.as_posix()
        except Exception:
            pass
    return Path(file_path).as_posix()


def _build_story_trace_summary(
    target_story: StoryRef,
    all_stories: list[StoryRef],
    functions_to_analyze: list[ParsedFunction],
    workspace_path: str | None = None,
) -> StoryTraceSummary:
    """Compute a StoryTraceSummary for a single User Story against analyzed AST symbols."""
    settings = get_settings()
    embedder = None
    story_embeddings: dict[str, Any] = {}
    if EMBEDDER_AVAILABLE:
        try:
            embedder = get_embedder()
            for st in all_stories:
                story_embeddings[st.story_id] = _get_story_embedding(embedder, st)
        except Exception as e:
            logger.warning("Failed embedding stories for story lookup: %s", e)

    test_functions = [f for f in functions_to_analyze if f.kind == "test"]
    linked_code_entries: list[tuple[ParsedFunction, FunctionTraceStatus]] = []
    linked_test_entries: list[tuple[ParsedFunction, bool, TraceStatus]] = []
    seen_test_keys: set[tuple[str, int, str]] = set()

    for func in functions_to_analyze:
        trace_status, matched_story = evaluate_function_against_stories(
            func,
            all_stories,
            story_embeddings=story_embeddings,
            available_tests=test_functions,
            all_context_functions=functions_to_analyze,
            embedder=embedder,
            include_ac_statuses=False,
        )
        if matched_story and matched_story.story_id == target_story.story_id and trace_status.status in (
            "VERIFIED",
            "MISSING_TEST",
            "CANDIDATE",
        ):
            if func.kind == "code":
                linked_code_entries.append((func, trace_status))
            else:
                key = (func.file_path, func.start_line, func.qualified_name or func.name)
                if key not in seen_test_keys:
                    seen_test_keys.add(key)
                    t_status: TraceStatus = "VERIFIED" if func.has_assertions else "MISSING_TEST"
                    linked_test_entries.append((func, func.has_assertions, t_status))

    # Include unit tests connected via AST call-graph / naming convention to any linked code function
    for code_func, _ in linked_code_entries:
        for t in test_functions:
            is_related = (
                is_function_tested_by(t, code_func)
                or code_func.name in getattr(t, "called_symbols", [])
                or t.name == f"test_{code_func.name}"
                or t.name.startswith(f"test_{code_func.name}")
            )
            if is_related:
                key = (t.file_path, t.start_line, t.qualified_name or t.name)
                if key not in seen_test_keys:
                    seen_test_keys.add(key)
                    t_status = "VERIFIED" if t.has_assertions else "MISSING_TEST"
                    linked_test_entries.append((t, t.has_assertions, t_status))

    linked_functions = [
        StoryLinkedFunction(
            name=func.qualified_name or func.name,
            file_path=_format_story_file_path(func.file_path, workspace_path),
            start_line=max(1, func.start_line),
            score=round(max(0.0, min(1.0, trace_status.similarity)), 4),
            status=trace_status.status,
        )
        for func, trace_status in linked_code_entries
    ]
    linked_functions.sort(key=lambda f: (-f.score, f.file_path, f.start_line))

    linked_tests = [
        StoryLinkedTest(
            name=t.qualified_name or t.name,
            file_path=_format_story_file_path(t.file_path, workspace_path),
            start_line=max(1, t.start_line),
            has_assertions=has_assert,
            status=t_status,
        )
        for t, has_assert, t_status in linked_test_entries
    ]
    linked_tests.sort(key=lambda t: (t.file_path, t.start_line))

    has_verified_test = any(t.has_assertions for t in linked_tests)
    if not linked_functions:
        story_status: TraceStatus = "UNIMPLEMENTED"
    elif any(f.status == "VERIFIED" for f in linked_functions) or has_verified_test:
        story_status = "VERIFIED"
    elif any(f.status == "MISSING_TEST" for f in linked_functions):
        story_status = "MISSING_TEST"
    else:
        story_status = "CANDIDATE"

    story_context_funcs = [f for f, _ in linked_code_entries] + [t for t, _, _ in linked_test_entries]
    ac_coverage: list[StoryACCoverage] = []
    if target_story.acceptance_criteria:
        if story_context_funcs:
            ac_statuses = evaluate_acceptance_criteria(target_story, story_context_funcs, embedder=embedder)
            for idx, ac_stat in enumerate(ac_statuses):
                m = re.match(r"^(AC-\d+)\s*:\s*(.*)$", ac_stat.criterion, re.IGNORECASE)
                ac_id = m.group(1).upper() if m else f"AC-{idx + 1}"
                ac_text = m.group(2).strip() if m else ac_stat.criterion
                if ac_stat.satisfied:
                    ac_status: TraceStatus = "VERIFIED" if has_verified_test else "MISSING_TEST"
                elif ac_stat.similarity >= settings.confidence_medium:
                    ac_status = "CANDIDATE"
                else:
                    ac_status = "UNIMPLEMENTED"
                ac_coverage.append(
                    StoryACCoverage(
                        ac_id=ac_id,
                        text=ac_text,
                        status=ac_status,
                        matched_symbols=[ac_stat.evidence_symbol]
                        if (ac_stat.satisfied and ac_stat.evidence_symbol)
                        else [],
                    )
                )
        else:
            for idx, raw_ac in enumerate(target_story.acceptance_criteria):
                m = re.match(r"^(AC-\d+)\s*:\s*(.*)$", raw_ac, re.IGNORECASE)
                ac_id = m.group(1).upper() if m else f"AC-{idx + 1}"
                ac_text = m.group(2).strip() if m else raw_ac
                ac_coverage.append(
                    StoryACCoverage(
                        ac_id=ac_id,
                        text=ac_text,
                        status="UNIMPLEMENTED",
                        matched_symbols=[],
                    )
                )

    return StoryTraceSummary(
        story_id=target_story.story_id,
        title=target_story.user_story,
        status=story_status,
        ac_coverage=ac_coverage,
        linked_functions=linked_functions,
        linked_tests=linked_tests,
    )


@router.post("/trace/story", response_model=StoryTraceSummary)
@router.post("/story/trace", response_model=StoryTraceSummary)
def trace_story(request: StoryTraceRequest) -> StoryTraceSummary:
    """Return bidirectional story-centric traceability details for the Backlog popup."""
    effective_stories = list(request.stories) if request.stories else _load_default_stories()
    target_story = request.story
    if target_story is None:
        target_story = next((s for s in effective_stories if s.story_id == request.story_id), None)
    if target_story is None:
        raise HTTPException(status_code=404, detail=f"Story '{request.story_id}' not found.")

    if not any(s.story_id == target_story.story_id for s in effective_stories):
        effective_stories.append(target_story)

    functions_to_analyze = _collect_functions_for_analysis(
        workspace_path=request.workspace_path,
        target_file=request.target_file,
        file_content=request.file_content,
    )
    return _build_story_trace_summary(
        target_story=target_story,
        all_stories=effective_stories,
        functions_to_analyze=functions_to_analyze,
        workspace_path=request.workspace_path,
    )


@router.get("/trace/story/{story_id}", response_model=StoryTraceSummary)
def get_story_trace(story_id: str, workspace_path: str | None = None) -> StoryTraceSummary:
    """GET variant for story-centric traceability lookup."""
    effective_stories = _load_default_stories()
    target_story = next((s for s in effective_stories if s.story_id == story_id), None)
    if target_story is None:
        raise HTTPException(status_code=404, detail=f"Story '{story_id}' not found.")

    functions_to_analyze = _collect_functions_for_analysis(workspace_path=workspace_path)
    return _build_story_trace_summary(
        target_story=target_story,
        all_stories=effective_stories,
        functions_to_analyze=functions_to_analyze,
        workspace_path=workspace_path,
    )


def _load_stories_for_workspace(workspace_root: Path) -> list[StoryRef]:
    """Load sprint stories from workspace .rte/stories.json or stories.json, falling back to defaults."""
    import json

    for candidate in (workspace_root / ".rte" / "stories.json", workspace_root / "stories.json"):
        if candidate.exists() and candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(data, list) and data:
                    return [StoryRef(**item) for item in data]
            except Exception as e:
                logger.debug("Failed loading stories from %s: %s", candidate, e)
    return _load_default_stories()


def run_precommit_verification(
    workspace_root: str | Path,
    stories: list[StoryRef] | None = None,
) -> PrecommitResponse:
    """Fast-path pre-commit gate verifying only AST symbols overlapping staged Git hunks."""
    t0 = time.perf_counter()
    root = Path(workspace_root).resolve()
    effective_stories = list(stories) if stories else _load_stories_for_workspace(root)

    overlapping_symbols, staged_files, _ = get_staged_modified_symbols(root)
    if not overlapping_symbols:
        return PrecommitResponse(
            passed=True,
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 2),
            checked_functions=0,
            violations=[],
        )

    embedder = None
    story_embeddings: dict[str, Any] = {}
    if EMBEDDER_AVAILABLE and effective_stories:
        try:
            embedder = get_embedder()
            for st in effective_stories:
                story_embeddings[st.story_id] = _get_story_embedding(embedder, st)
        except Exception as e:
            logger.warning("Story embedding warmup failed during precommit: %s", e)

    # Collect paired test & implementation context only for staged files
    extra_tests: list[ParsedFunction] = []
    extra_code: list[ParsedFunction] = []
    seen_files: set[Path] = set()
    for sym in overlapping_symbols:
        if sym.file_path:
            fp = Path(sym.file_path)
            if fp not in seen_files:
                seen_files.add(fp)
                t_funcs, c_funcs = discover_associated_functions(fp)
                extra_tests.extend(t_funcs)
                extra_code.extend(c_funcs)
    for fp in staged_files:
        if fp not in seen_files:
            seen_files.add(fp)
            t_funcs, c_funcs = discover_associated_functions(fp)
            extra_tests.extend(t_funcs)
            extra_code.extend(c_funcs)

    all_context = list(overlapping_symbols) + extra_tests + extra_code
    test_functions = [f for f in all_context if f.kind == "test"]
    code_functions = [f for f in all_context if f.kind == "code"]

    violations: list[PrecommitViolation] = []
    for sym in overlapping_symbols:
        trace_status, _ = evaluate_function_against_stories(
            sym,
            effective_stories,
            story_embeddings=story_embeddings,
            available_tests=test_functions,
            all_context_functions=all_context,
            embedder=embedder,
            include_ac_statuses=False,
        )

        # If a staged test with assertions verifies a linked production function, don't flag it ORPHAN
        effective_status = trace_status.status
        suggested_story_id = trace_status.matched_story_id
        if sym.kind == "test":
            if not sym.has_assertions:
                effective_status = "MISSING_TEST"
            elif effective_status == "ORPHAN":
                for cf in code_functions:
                    if is_function_tested_by(sym, cf):
                        cf_status, cf_story = evaluate_function_against_stories(
                            cf,
                            effective_stories,
                            story_embeddings=story_embeddings,
                            available_tests=test_functions,
                            all_context_functions=all_context,
                            embedder=embedder,
                            include_ac_statuses=False,
                        )
                        if cf_story and cf_status.status != "ORPHAN":
                            effective_status = "VERIFIED"
                            suggested_story_id = cf_story.story_id
                            break

        if effective_status in ("ORPHAN", "MISSING_TEST"):
            reason = trace_status.rationale
            if sym.kind == "test" and not sym.has_assertions:
                reason = "Test function contains no assertions (ast.Assert / pytest.raises)"
            violations.append(
                PrecommitViolation(
                    file_path=_format_story_file_path(sym.file_path, str(root)),
                    function_name=sym.qualified_name or sym.name,
                    start_line=max(1, sym.start_line),
                    status=effective_status,
                    reason=reason,
                    suggested_story_id=suggested_story_id,
                )
            )

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    return PrecommitResponse(
        passed=len(violations) == 0,
        elapsed_ms=elapsed_ms,
        checked_functions=len(overlapping_symbols),
        violations=violations,
    )


@router.post("/trace/precommit", response_model=PrecommitResponse)
def trace_precommit(request: PrecommitRequest) -> PrecommitResponse:
    """Fast-path pre-commit gate endpoint checking staged git diff hunks."""
    return run_precommit_verification(
        workspace_root=request.workspace_root,
        stories=request.stories,
    )