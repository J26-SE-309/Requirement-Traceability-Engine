"""Dataset Loader, Schema Validator, and Expanded Multi-Repo Benchmark Builder."""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re
import sys
from typing import Any, Literal

from pydantic import BaseModel, Field

EVAL_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVAL_DIR.parents[1]
DEFAULT_DATASET_PATH = EVAL_DIR / "ground_truth_expanded.json"

NegativeType = Literal["none", "unrelated", "lexical_distractor", "assertionless_test"]


class BenchmarkPair(BaseModel):
    """Canonical PP2 ablation evaluation pair."""

    pair_id: str
    repo_name: str
    language: Literal["python", "typescript", "javascript"]
    story_id: str
    story_text: str
    acceptance_criteria: list[str] = Field(default_factory=list)
    code_snippet: str
    test_snippet: str
    ground_truth_verified: bool
    has_valid_assertions: bool
    negative_type: NegativeType = "none"


def load_expanded_dataset(dataset_path: Path | str | None = None) -> list[BenchmarkPair]:
    """Load `ground_truth_expanded.json` into validated BenchmarkPair records."""
    path = Path(dataset_path) if dataset_path else DEFAULT_DATASET_PATH
    if not path.exists():
        if path == DEFAULT_DATASET_PATH:
            pairs = build_expanded_dataset()
            path.write_text(
                json.dumps([p.model_dump() for p in pairs], indent=2),
                encoding="utf-8",
            )
            return pairs
        raise FileNotFoundError(f"Benchmark dataset not found: {path}")

    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Expected JSON array in {path}")
    return [BenchmarkPair(**item) for item in raw]


def validate_dataset(
    pairs: list[BenchmarkPair],
    min_pairs: int = 250,
    balance_tolerance: float = 0.12,
) -> dict[str, Any]:
    """Validate dataset integrity, class balance, and consistency invariants."""
    if len(pairs) < min_pairs:
        raise ValueError(f"Dataset has {len(pairs)} pairs, expected at least {min_pairs}.")

    seen_ids: set[str] = set()
    for p in pairs:
        if p.pair_id in seen_ids:
            raise ValueError(f"Duplicate pair_id detected: {p.pair_id}")
        seen_ids.add(p.pair_id)
        if p.ground_truth_verified and not p.has_valid_assertions:
            raise ValueError(f"Positive pair {p.pair_id} must have has_valid_assertions=True.")
        if p.ground_truth_verified and not p.test_snippet.strip():
            raise ValueError(f"Positive pair {p.pair_id} is missing test_snippet.")
        if p.negative_type == "assertionless_test" and p.has_valid_assertions:
            raise ValueError(f"assertionless_test pair {p.pair_id} cannot have has_valid_assertions=True.")

    pos_count = sum(1 for p in pairs if p.ground_truth_verified)
    neg_count = len(pairs) - pos_count
    pos_ratio = pos_count / len(pairs)
    if abs(pos_ratio - 0.5) > balance_tolerance:
        raise ValueError(
            f"Dataset class imbalance out of bounds: {pos_count} pos / {neg_count} neg "
            f"(ratio={pos_ratio:.2%})."
        )

    repo_counts = Counter(p.repo_name for p in pairs)
    lang_counts = Counter(p.language for p in pairs)
    neg_counts = Counter(p.negative_type for p in pairs if not p.ground_truth_verified)

    return {
        "total_pairs": len(pairs),
        "positive_count": pos_count,
        "negative_count": neg_count,
        "positive_ratio": round(pos_ratio, 4),
        "repositories": dict(sorted(repo_counts.items())),
        "languages": dict(sorted(lang_counts.items())),
        "negative_types": dict(sorted(neg_counts.items())),
    }


def print_dataset_summary(summary: dict[str, Any]) -> None:
    """Print human-readable dataset summary statistics before benchmark execution."""
    print("\n" + "=" * 68)
    print("  PP2 EXPANDED BENCHMARK DATASET SUMMARY")
    print("=" * 68)
    print(
        f"Total Pairs : {summary['total_pairs']} "
        f"(Positive: {summary['positive_count']} [{summary['positive_ratio'] * 100:.1f}%] | "
        f"Negative: {summary['negative_count']} [{(1 - summary['positive_ratio']) * 100:.1f}%])"
    )
    print(f"Languages   : {summary['languages']}")
    print(f"Repositories: {summary['repositories']}")
    print(f"Hard Negs   : {summary['negative_types']}")
    print("=" * 68 + "\n")


def _extract_primary_symbol_name(code: str, lang: str) -> str:
    if lang == "python":
        m = re.search(r"^(?:async\s+)?def\s+([a-zA-Z0-9_]+)\s*\(", code, flags=re.MULTILINE)
        if m:
            return m.group(1)
        m_cls = re.search(r"^class\s+([a-zA-Z0-9_]+)\s*[:(]", code, flags=re.MULTILINE)
        if m_cls:
            return m_cls.group(1)
    else:
        for pat in (
            r"(?:export\s+)?(?:async\s+)?function\s+([a-zA-Z0-9_]+)\s*\(",
            r"(?:export\s+)?const\s+([a-zA-Z0-9_]+)\s*=",
        ):
            m = re.search(pat, code)
            if m:
                return m.group(1)
    return "targetHandler"


def _make_python_test(fn_name: str, story_id: str, with_assertion: bool) -> str:
    if with_assertion:
        return (
            f"def test_{fn_name}_verifies_{story_id.lower().replace('-', '_')}():\n"
            f"    result = {fn_name}('valid_input')\n"
            f"    assert result is not None\n"
        )
    return (
        f"def test_{fn_name}_smoke_stub():\n"
        f"    # Missing assert statement (assertionless smoke stub)\n"
        f"    _ = {fn_name}\n"
        f"    pass\n"
    )


def _make_ts_test(fn_name: str, story_id: str, with_assertion: bool) -> str:
    if with_assertion:
        return (
            f"it('verifies {fn_name} for {story_id}', () => {{\n"
            f"  const out = {fn_name}('valid_input');\n"
            f"  expect(out).toBeDefined();\n"
            f"}});\n"
        )
    return (
        f"test('smoke check {fn_name} without expect', () => {{\n"
        f"  console.log({fn_name});\n"
        f"}});\n"
    )


def _snake_to_camel(name: str) -> str:
    parts = [p for p in name.split("_") if p]
    if not parts:
        return name
    return parts[0] + "".join(p.capitalize() for p in parts[1:])


def _convert_python_case_to_ts(code: str, fn_name: str) -> tuple[str, str]:
    camel_name = _snake_to_camel(fn_name)
    doc_match = re.search(r'"""(.*?)"""', code, flags=re.DOTALL)
    doc_line = doc_match.group(1).strip().splitlines()[0] if doc_match else f"Execute {camel_name}."
    body_lines = [
        ln.strip()
        for ln in code.splitlines()
        if ln.strip() and not ln.strip().startswith(("def ", "class ", '"""', "@"))
    ]
    summary = " ".join(body_lines[:2]).replace('"', "'")
    ts_code = (
        f"/** {doc_line} */\n"
        f"export const {camel_name} = async (inputPayload: Record<string, unknown>): Promise<Record<string, unknown>> => {{\n"
        f"  if (!inputPayload) {{\n"
        f"    throw new Error('Invalid input payload');\n"
        f"  }}\n"
        f"  const traceSummary = \"{summary[:90]}\";\n"
        f"  return {{ status: 'ok', detail: traceSummary }};\n"
        f"}};\n"
    )
    return ts_code, camel_name


def _assign_repo(case_id: str, is_ts: bool) -> str:
    if is_ts:
        return "commerce-ts"
    prefix = case_id.split("-", 1)[0]
    if prefix in {"AUTH", "RBAC", "ABAC", "TENANT", "RESOURCE", "IMPERSONATION"}:
        return "auth-gateway"
    if prefix in {"PAY", "BILL", "TAX", "CART", "ORDER", "INVOICE", "REFUND", "LEDGER", "SUB", "COUPON"}:
        return "billing-ledger"
    if prefix in {"FILE", "S3", "CDN", "MEDIA", "EXPORT", "IMPORT", "BACKUP", "AUDIT"}:
        return "storage-pipeline"
    return "infra-ops"


def build_expanded_dataset() -> list[BenchmarkPair]:
    """Build 260 balanced multi-repo Python & TypeScript benchmark pairs."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from benchmarks.datasets.fetch_deep_se import BENCHMARK_CASES

    pairs: list[BenchmarkPair] = []
    idx = 1

    # 1. 60 Python positive pairs from 60 distinct Deep-SE specs
    for case in BENCHMARK_CASES:
        fn = _extract_primary_symbol_name(case["positive"], "python")
        repo = _assign_repo(case["id"], is_ts=False)
        pairs.append(
            BenchmarkPair(
                pair_id=f"PP2-{idx:03d}",
                repo_name=repo,
                language="python",
                story_id=case["id"],
                story_text=case["story"],
                acceptance_criteria=list(case["acs"]),
                code_snippet=case["positive"],
                test_snippet=_make_python_test(fn, case["id"], with_assertion=True),
                ground_truth_verified=True,
                has_valid_assertions=True,
                negative_type="none",
            )
        )
        idx += 1

    # 2. 60 TypeScript positive pairs derived from the 60 specs in commerce-ts / ts services
    for case in BENCHMARK_CASES:
        py_fn = _extract_primary_symbol_name(case["positive"], "python")
        ts_code, ts_fn = _convert_python_case_to_ts(case["positive"], py_fn)
        pairs.append(
            BenchmarkPair(
                pair_id=f"PP2-{idx:03d}",
                repo_name="commerce-ts",
                language="typescript",
                story_id=f"{case['id']}-TS",
                story_text=case["story"],
                acceptance_criteria=list(case["acs"]),
                code_snippet=ts_code,
                test_snippet=_make_ts_test(ts_fn, f"{case['id']}-TS", with_assertion=True),
                ground_truth_verified=True,
                has_valid_assertions=True,
                negative_type="none",
            )
        )
        idx += 1

    # 3. 10 additional curated Python positive pairs (class methods & async handlers)
    extra_pos_specs = [
        ("EXTRA-01", "auth-gateway", "As a security engineer, I want IP-based sliding window rate limits enforced on login attempts.", ["Track request counter per client IP in 60s window", "Reject bursts with RateLimitExceededError"], "def enforce_login_rate_limit(client_ip: str, counter_store: dict) -> bool:\n    \"\"\"Enforce sliding 60-second login rate limit per client IP address.\"\"\"\n    count = counter_store.get(client_ip, 0) + 1\n    counter_store[client_ip] = count\n    if count > 5:\n        raise RateLimitExceededError('Too many login attempts')\n    return True"),
        ("EXTRA-02", "billing-ledger", "As an accountant, I want multi-currency invoice amounts converted using daily FX rates.", ["Lookup daily FX rate for target currency", "Round converted amount to two decimal places"], "def convert_invoice_currency(amount: float, rate: float) -> float:\n    \"\"\"Convert invoice total using FX rate and round to two decimal places.\"\"\"\n    if rate <= 0:\n        raise ValueError('FX rate must be positive')\n    return round(amount * rate, 2)"),
        ("EXTRA-03", "storage-pipeline", "As a platform admin, I want uploaded artifacts verified against SHA-256 checksums before storage.", ["Compute SHA-256 digest of uploaded bytes", "Reject payload when digest mismatches expected checksum"], "def verify_artifact_sha256(payload: bytes, expected_hex: str) -> bool:\n    \"\"\"Verify SHA-256 checksum of uploaded binary artifact before persisting.\"\"\"\n    digest = hashlib.sha256(payload).hexdigest()\n    return secrets.compare_digest(digest, expected_hex.lower())"),
        ("EXTRA-04", "infra-ops", "As an SRE, I want readiness health probes to verify database and Redis connectivity.", ["Execute lightweight database ping query", "Return degraded status when dependency fails"], "def check_service_readiness(db_ping, redis_ping) -> dict:\n    \"\"\"Verify database and Redis readiness probes for service health check.\"\"\"\n    db_ok = bool(db_ping())\n    cache_ok = bool(redis_ping())\n    return {'healthy': db_ok and cache_ok, 'db': db_ok, 'redis': cache_ok}"),
        ("EXTRA-05", "auth-gateway", "As a user, I want single-use 2FA recovery codes invalidated immediately upon redemption.", ["Verify recovery code exists in unused code set", "Remove redeemed recovery code atomically"], "def redeem_recovery_code(code: str, active_codes: set[str]) -> bool:\n    \"\"\"Validate and consume single-use 2FA backup recovery code.\"\"\"\n    if code not in active_codes:\n        return False\n    active_codes.remove(code)\n    return True"),
        ("EXTRA-06", "billing-ledger", "As a merchant, I want webhook payloads authenticated with HMAC-SHA256 signatures.", ["Compute HMAC-SHA256 digest over raw body", "Reject invalid webhook signature with 401"], "def verify_webhook_hmac(raw_body: bytes, signature: str, secret: bytes) -> bool:\n    \"\"\"Authenticate webhook payload using HMAC-SHA256 signature verification.\"\"\"\n    expected = hmac.new(secret, raw_body, hashlib.sha256).hexdigest()\n    return hmac.compare_digest(expected, signature)"),
        ("EXTRA-07", "storage-pipeline", "As a data analyst, I want monthly revenue metrics exported as RFC-4180 CSV rows.", ["Format header row with month and net revenue", "Escape embedded commas and quotes safely"], "def format_revenue_csv_rows(records: list[dict]) -> str:\n    \"\"\"Serialize monthly revenue metrics into RFC-4180 CSV format.\"\"\"\n    lines = ['month,gross_revenue,net_revenue']\n    for r in records:\n        lines.append(f\"{r['month']},{r['gross']},{r['net']}\")\n    return '\\n'.join(lines)"),
        ("EXTRA-08", "infra-ops", "As an ops engineer, I want dead-letter queue messages replayed with exponential backoff.", ["Compute exponential retry delay from attempt count", "Cap maximum backoff duration"], "def compute_dlq_backoff_seconds(attempt: int, base_sec: float = 2.0) -> float:\n    \"\"\"Compute capped exponential backoff delay for dead-letter queue replay.\"\"\"\n    return min(300.0, base_sec * (2 ** max(0, attempt)))"),
        ("EXTRA-09", "billing-ledger", "As a shopper, I want expired promotional coupon codes rejected at checkout.", ["Verify coupon expiry timestamp against current UTC time", "Return discount percentage when active"], "def validate_promo_coupon(coupon: dict, now_ts: int) -> float:\n    \"\"\"Validate promotional coupon expiry and return active discount ratio.\"\"\"\n    if not coupon.get('active') or coupon.get('expires_at', 0) < now_ts:\n        raise InvalidCouponError('Coupon expired or inactive')\n    return float(coupon['discount_pct'])"),
        ("EXTRA-10", "storage-pipeline", "As a media pipeline, I want uploaded images resized to 128x128 thumbnail dimensions.", ["Validate image MIME type is JPEG or PNG", "Resize image to 128x128 thumbnail"], "def resize_profile_thumbnail(mime_type: str, width: int, height: int) -> tuple[int, int]:\n    \"\"\"Validate image MIME type and target 128x128 thumbnail resize dimensions.\"\"\"\n    if mime_type not in ('image/jpeg', 'image/png', 'image/webp'):\n        raise UnsupportedMediaError('Invalid image MIME type')\n    return (128, 128)"),
    ]
    for sid, repo, story, acs, code in extra_pos_specs:
        fn = _extract_primary_symbol_name(code, "python")
        pairs.append(
            BenchmarkPair(
                pair_id=f"PP2-{idx:03d}",
                repo_name=repo,
                language="python",
                story_id=sid,
                story_text=story,
                acceptance_criteria=acs,
                code_snippet=code,
                test_snippet=_make_python_test(fn, sid, with_assertion=True),
                ground_truth_verified=True,
                has_valid_assertions=True,
                negative_type="none",
            )
        )
        idx += 1

    # 4. 45 Hard Negatives: assertionless_test (30 Python + 15 TypeScript)
    for case in BENCHMARK_CASES[:30]:
        fn = _extract_primary_symbol_name(case["positive"], "python")
        pairs.append(
            BenchmarkPair(
                pair_id=f"PP2-{idx:03d}",
                repo_name=_assign_repo(case["id"], is_ts=False),
                language="python",
                story_id=f"{case['id']}-NOASSERT",
                story_text=case["story"],
                acceptance_criteria=list(case["acs"]),
                code_snippet=case["positive"],
                test_snippet=_make_python_test(fn, case["id"], with_assertion=False),
                ground_truth_verified=False,
                has_valid_assertions=False,
                negative_type="assertionless_test",
            )
        )
        idx += 1

    for case in BENCHMARK_CASES[30:45]:
        py_fn = _extract_primary_symbol_name(case["positive"], "python")
        ts_code, ts_fn = _convert_python_case_to_ts(case["positive"], py_fn)
        pairs.append(
            BenchmarkPair(
                pair_id=f"PP2-{idx:03d}",
                repo_name="commerce-ts",
                language="typescript",
                story_id=f"{case['id']}-TS-NOASSERT",
                story_text=case["story"],
                acceptance_criteria=list(case["acs"]),
                code_snippet=ts_code,
                test_snippet=_make_ts_test(ts_fn, case["id"], with_assertion=False),
                ground_truth_verified=False,
                has_valid_assertions=False,
                negative_type="assertionless_test",
            )
        )
        idx += 1

    # 5. 45 Hard Negatives: lexical_distractor (35 Python + 10 TypeScript)
    for case in BENCHMARK_CASES[:35]:
        neg_fn = _extract_primary_symbol_name(case["negative"], "python")
        pairs.append(
            BenchmarkPair(
                pair_id=f"PP2-{idx:03d}",
                repo_name=_assign_repo(case["id"], is_ts=False),
                language="python",
                story_id=f"{case['id']}-DISTRACT",
                story_text=case["story"],
                acceptance_criteria=list(case["acs"]),
                code_snippet=case["negative"],
                test_snippet=_make_python_test(neg_fn, case["id"], with_assertion=True),
                ground_truth_verified=False,
                has_valid_assertions=True,
                negative_type="lexical_distractor",
            )
        )
        idx += 1

    for case in BENCHMARK_CASES[35:45]:
        neg_py_fn = _extract_primary_symbol_name(case["negative"], "python")
        ts_neg_code, ts_neg_fn = _convert_python_case_to_ts(case["negative"], neg_py_fn)
        pairs.append(
            BenchmarkPair(
                pair_id=f"PP2-{idx:03d}",
                repo_name="commerce-ts",
                language="typescript",
                story_id=f"{case['id']}-TS-DISTRACT",
                story_text=case["story"],
                acceptance_criteria=list(case["acs"]),
                code_snippet=ts_neg_code,
                test_snippet=_make_ts_test(ts_neg_fn, case["id"], with_assertion=True),
                ground_truth_verified=False,
                has_valid_assertions=True,
                negative_type="lexical_distractor",
            )
        )
        idx += 1

    # 6. 40 Hard Negatives: unrelated cross-domain pairs (25 Python + 15 TypeScript)
    n_cases = len(BENCHMARK_CASES)
    for i in range(25):
        story_case = BENCHMARK_CASES[i]
        other_case = BENCHMARK_CASES[(i + 29) % n_cases]
        other_fn = _extract_primary_symbol_name(other_case["positive"], "python")
        pairs.append(
            BenchmarkPair(
                pair_id=f"PP2-{idx:03d}",
                repo_name=_assign_repo(story_case["id"], is_ts=False),
                language="python",
                story_id=f"{story_case['id']}-UNREL",
                story_text=story_case["story"],
                acceptance_criteria=list(story_case["acs"]),
                code_snippet=other_case["positive"],
                test_snippet=_make_python_test(other_fn, other_case["id"], with_assertion=True),
                ground_truth_verified=False,
                has_valid_assertions=True,
                negative_type="unrelated",
            )
        )
        idx += 1

    for i in range(25, 40):
        story_case = BENCHMARK_CASES[i]
        other_case = BENCHMARK_CASES[(i + 23) % n_cases]
        other_py_fn = _extract_primary_symbol_name(other_case["positive"], "python")
        ts_other_code, ts_other_fn = _convert_python_case_to_ts(other_case["positive"], other_py_fn)
        pairs.append(
            BenchmarkPair(
                pair_id=f"PP2-{idx:03d}",
                repo_name="commerce-ts",
                language="typescript",
                story_id=f"{story_case['id']}-TS-UNREL",
                story_text=story_case["story"],
                acceptance_criteria=list(story_case["acs"]),
                code_snippet=ts_other_code,
                test_snippet=_make_ts_test(ts_other_fn, other_case["id"], with_assertion=True),
                ground_truth_verified=False,
                has_valid_assertions=True,
                negative_type="unrelated",
            )
        )
        idx += 1

    return pairs


if __name__ == "__main__":
    dataset = build_expanded_dataset()
    DEFAULT_DATASET_PATH.write_text(
        json.dumps([p.model_dump() for p in dataset], indent=2),
        encoding="utf-8",
    )
    summary = validate_dataset(dataset)
    print_dataset_summary(summary)
