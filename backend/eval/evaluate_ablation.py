"""4-Way Academic Ablation Benchmark, McNemar Statistical Tests, and 300 DPI Charts for PP2.

Models Evaluated across thresholds [0.50, 0.60, 0.65, 0.70, 0.80]:
  - Model A (Lexical Baseline)   : Okapi BM25 (k1=1.5, b=0.75) on raw text
  - Model B (Raw Neural)         : INT8 ONNX all-MiniLM-L6-v2 on raw unnormalized code
  - Model C (Normalized Neural)  : INT8 ONNX all-MiniLM-L6-v2 + Multi-View Lexical Normalization
  - Model D (Proposed Hybrid RTE): INT8 ONNX + Lexical Normalization + AST Call-Graph & Assertion Gate
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import re
import sys
import time
from typing import Any, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from scipy.stats import binomtest, chi2

EVAL_DIR = Path(__file__).resolve().parent
BACKEND_DIR = EVAL_DIR.parent
REPO_ROOT = BACKEND_DIR.parent
ML_ENGINE_SRC = REPO_ROOT / "ml-engine" / "src"

for p in (str(BACKEND_DIR), str(ML_ENGINE_SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

from ast_parsers.registry import parse_source
from eval.dataset_schema import BenchmarkPair, load_expanded_dataset, print_dataset_summary, validate_dataset
from trace_ml.onnx_inference import calculate_cosine_similarity, get_embedder

THRESHOLDS = [0.50, 0.60, 0.65, 0.70, 0.80]
PRIMARY_TAU = 0.65
SLA_LATENCY_MS = 50.0


class OkapiBM25:
    """Standard Okapi BM25 lexical baseline (k1=1.5, b=0.75) on raw text."""

    def __init__(self, corpus: Sequence[str], k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self.corpus_size = len(corpus)
        self.tokenized_corpus = [self._tokenize_raw(doc) for doc in corpus]
        self.doc_lens = [len(doc) for doc in self.tokenized_corpus]
        self.avg_doc_len = sum(self.doc_lens) / self.corpus_size if self.corpus_size > 0 else 1.0

        self.df: dict[str, int] = Counter()
        for doc in self.tokenized_corpus:
            for term in set(doc):
                self.df[term] += 1

        self.idf: dict[str, float] = {
            term: math.log(1.0 + (self.corpus_size - freq + 0.5) / (freq + 0.5))
            for term, freq in self.df.items()
        }

    @staticmethod
    def _tokenize_raw(text: str) -> list[str]:
        return [w for w in re.findall(r"[A-Za-z0-9_]+", text.lower()) if len(w) > 1]

    def score(self, query: str, doc_index: int) -> float:
        query_terms = self._tokenize_raw(query)
        doc_terms = self.tokenized_corpus[doc_index]
        doc_len = self.doc_lens[doc_index]
        tf_counts = Counter(doc_terms)
        total = 0.0
        for term in query_terms:
            idf = self.idf.get(term)
            if idf is None:
                continue
            tf = tf_counts.get(term, 0)
            num = tf * (self.k1 + 1.0)
            den = tf + self.k1 * (1.0 - self.b + self.b * (doc_len / self.avg_doc_len))
            total += idf * (num / den)
        return total


def compute_pr_auc(scores: Sequence[float], labels: Sequence[bool]) -> float:
    """Compute exact Average Precision (PR-AUC) from continuous scores and ground-truth labels."""
    total_positives = sum(1 for y in labels if y)
    if total_positives == 0:
        return 0.0

    ranked = sorted(zip(scores, labels), key=lambda x: x[0], reverse=True)
    tp = 0
    precision_sum = 0.0
    for rank, (_, is_pos) in enumerate(ranked, start=1):
        if is_pos:
            tp += 1
            precision_sum += tp / rank
    return round(precision_sum / total_positives, 4)


def compute_binary_metrics(preds: Sequence[bool], labels: Sequence[bool], pr_auc: float) -> dict[str, Any]:
    """Compute confusion matrix and binary classification metrics."""
    tp = fp = tn = fn = 0
    for pred, gt in zip(preds, labels):
        if pred and gt:
            tp += 1
        elif pred and not gt:
            fp += 1
        elif not pred and gt:
            fn += 1
        else:
            tn += 1

    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * precision * recall) / (precision + recall) if (precision + recall) > 0 else 0.0
    fpr = fp / (fp + tn) if (fp + tn) > 0 else 0.0
    accuracy = (tp + tn) / len(labels) if labels else 0.0

    return {
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "fpr": round(fpr, 4),
        "accuracy": round(accuracy, 4),
        "pr_auc": pr_auc,
    }


def mcnemar_test(preds_a: Sequence[bool], preds_b: Sequence[bool], labels: Sequence[bool]) -> dict[str, Any]:
    """Run McNemar's exact binomial and continuity-corrected chi-square test (A vs B)."""
    n01 = 0  # A correct, B wrong
    n10 = 0  # A wrong, B correct
    for pa, pb, gt in zip(preds_a, preds_b, labels):
        a_ok = pa == gt
        b_ok = pb == gt
        if a_ok and not b_ok:
            n01 += 1
        elif not a_ok and b_ok:
            n10 += 1

    discordant = n01 + n10
    if discordant == 0:
        return {
            "n01_proposed_only": 0,
            "n10_baseline_only": 0,
            "chi2": 0.0,
            "chi2_p_value": 1.0,
            "exact_p_value": 1.0,
            "significant_at_0_05": False,
        }

    chi2_stat = ((abs(n01 - n10) - 1.0) ** 2) / discordant if abs(n01 - n10) > 0 else 0.0
    chi2_p = float(chi2.sf(chi2_stat, df=1))
    exact_p = float(binomtest(min(n01, n10), n=discordant, p=0.5, alternative="two-sided").pvalue)

    return {
        "n01_proposed_only": n01,
        "n10_baseline_only": n10,
        "chi2": round(chi2_stat, 4),
        "chi2_p_value": round(chi2_p, 6),
        "exact_p_value": round(exact_p, 6),
        "significant_at_0_05": exact_p < 0.05,
    }


def _ext_for_lang(lang: str) -> str:
    if lang == "typescript":
        return ".ts"
    if lang == "javascript":
        return ".js"
    return ".py"


def _test_ext_for_lang(lang: str) -> str:
    if lang == "typescript":
        return ".test.ts"
    if lang == "javascript":
        return ".test.js"
    return ".py"


def _build_symbol_views(sym: Any) -> list[str]:
    """Build Multi-View Lexical Normalization texts for a parsed symbol."""
    natural_name = re.sub(r"[_\-]+", " ", re.sub(r"([a-z\d])([A-Z])", r"\1 \2", sym.name)).strip().lower()
    views: list[str] = []
    if sym.docstring:
        doc_clean = " ".join(sym.docstring.split())
        views.append(f"{natural_name}: {doc_clean}")
    if sym.normalized_text:
        views.append(sym.normalized_text)
    if not views:
        views.append(natural_name)
    return list(dict.fromkeys(views))


def _multi_view_similarity(embedder: Any, story_vec: Any, symbols: Sequence[Any], fallback_text: str) -> float:
    """Compute max cosine similarity across Multi-View Lexical Normalized symbol views."""
    views: list[str] = []
    for s in symbols:
        views.extend(_build_symbol_views(s))
    if not views:
        views = [fallback_text]
    best = 0.0
    for v in dict.fromkeys(views):
        vec = embedder.embed_single(v)
        sim = float(calculate_cosine_similarity(story_vec, vec))
        if sim > best:
            best = sim
    return max(0.0, min(1.0, best))


def _evaluate_ast_gate(pair: BenchmarkPair) -> tuple[list[Any], bool, str]:
    """Run real AST parser + Call-Graph & Assertion Gate for a pair.

    Returns (parsed_code_symbols, ast_gate_passed, gate_reason).
    """
    code_path = f"src/module{_ext_for_lang(pair.language)}"
    test_path = f"tests/{'test_module.py' if pair.language == 'python' else 'module' + _test_ext_for_lang(pair.language)}"

    code_symbols = parse_source(pair.code_snippet, file_path=code_path)
    test_symbols = parse_source(pair.test_snippet, file_path=test_path)

    if not code_symbols:
        return [], False, "No implementation symbol parsed"

    asserted_tests = [t for t in test_symbols if t.has_assertions]
    if not asserted_tests:
        return code_symbols, False, "Assertion gate failed: no assert/expect statements found"

    linked = False
    for t in asserted_tests:
        for c in code_symbols:
            owner_cls = c.qualified_name.split(".", 1)[0] if "." in c.qualified_name else ""
            if (
                c.name in t.called_symbols
                or (owner_cls and owner_cls in t.called_symbols)
                or t.name == f"test_{c.name}"
                or t.name.startswith(f"test_{c.name}")
                or (owner_cls and t.name.startswith(f"test_{owner_cls}"))
            ):
                linked = True
                break
        if linked:
            break

    if not linked:
        return code_symbols, False, "Call-graph gate failed: test does not invoke implementation symbol"

    return code_symbols, True, "AST assertion and call-graph gates passed"


def _latency_stats(latencies_ms: Sequence[float]) -> dict[str, float]:
    arr = np.asarray(latencies_ms, dtype=np.float64)
    return {
        "mean_ms": round(float(np.mean(arr)), 3),
        "p50_ms": round(float(np.percentile(arr, 50)), 3),
        "p95_ms": round(float(np.percentile(arr, 95)), 3),
        "min_ms": round(float(np.min(arr)), 3),
        "max_ms": round(float(np.max(arr)), 3),
    }


def run_ablation(
    pairs: list[BenchmarkPair],
    output_dir: Path = EVAL_DIR,
    thresholds: Sequence[float] = THRESHOLDS,
) -> dict[str, Any]:
    """Execute 4-way ablation benchmark and export reports, error analysis, and 300 DPI charts."""
    output_dir.mkdir(parents=True, exist_ok=True)
    embedder = get_embedder()

    # 10 explicit warmup iterations on ONNX session and AST parsers
    for idx in range(min(10, len(pairs))):
        sample = pairs[idx]
        _ = embedder.embed_single(sample.story_text)
        _ = embedder.embed_single(sample.code_snippet)
        _ = _evaluate_ast_gate(sample)

    labels = [bool(p.ground_truth_verified) for p in pairs]
    queries = [
        f"User Story: {p.story_text}. Acceptance Criteria: {' '.join(p.acceptance_criteria)}"
        for p in pairs
    ]

    # Precompute BM25 corpus over raw snippets
    raw_corpus = [f"{p.code_snippet}\n{p.test_snippet}" for p in pairs]
    bm25 = OkapiBM25(raw_corpus, k1=1.5, b=0.75)

    raw_bm25_scores: list[float] = []
    lat_a: list[float] = []
    scores_b: list[float] = []
    lat_b: list[float] = []
    scores_c: list[float] = []
    lat_c: list[float] = []
    scores_d: list[float] = []
    lat_d: list[float] = []
    ast_gate_flags: list[bool] = []
    ast_gate_reasons: list[str] = []

    for idx, pair in enumerate(pairs):
        query_text = queries[idx]
        # Pre-embedded story vector simulates cached _STORY_EMBEDDINGS_CACHE during live IDE save
        story_vec = embedder.embed_single(query_text)

        # Model A: Okapi BM25 on raw text
        t0 = time.perf_counter()
        bm_sc = bm25.score(query_text, idx)
        lat_a.append((time.perf_counter() - t0) * 1000)
        raw_bm25_scores.append(bm_sc)

        # Model B: Raw Neural (INT8 ONNX on raw code)
        t0 = time.perf_counter()
        raw_vec = embedder.embed_single(pair.code_snippet)
        sim_b = max(0.0, min(1.0, float(calculate_cosine_similarity(story_vec, raw_vec))))
        lat_b.append((time.perf_counter() - t0) * 1000)
        scores_b.append(sim_b)

        # Model C: Normalized Neural (Multi-View Lexical Normalization + ONNX, no AST gate)
        t0 = time.perf_counter()
        code_syms_c = parse_source(
            pair.code_snippet,
            file_path=f"src/module{_ext_for_lang(pair.language)}",
        )
        sim_c = _multi_view_similarity(embedder, story_vec, code_syms_c, pair.code_snippet)
        lat_c.append((time.perf_counter() - t0) * 1000)
        scores_c.append(sim_c)

        # Model D: Proposed Hybrid RTE (Multi-View Lexical Normalization + ONNX + AST Call-Graph & Assertion Gate)
        t0 = time.perf_counter()
        code_syms_d, gate_ok, gate_reason = _evaluate_ast_gate(pair)
        sim_d = _multi_view_similarity(embedder, story_vec, code_syms_d, pair.code_snippet)
        lat_d.append((time.perf_counter() - t0) * 1000)

        ast_gate_flags.append(gate_ok)
        ast_gate_reasons.append(gate_reason)
        scores_d.append(sim_d if gate_ok else 0.0)

    # Normalize BM25 scores to [0, 1] for threshold comparison
    bm_min = min(raw_bm25_scores) if raw_bm25_scores else 0.0
    bm_max = max(raw_bm25_scores) if raw_bm25_scores else 1.0
    bm_span = (bm_max - bm_min) if bm_max > bm_min else 1.0
    scores_a = [(s - bm_min) / bm_span for s in raw_bm25_scores]

    model_scores: dict[str, list[float]] = {
        "Model A (Lexical BM25)": scores_a,
        "Model B (Raw Neural)": scores_b,
        "Model C (Normalized Neural)": scores_c,
        "Model D (Proposed Hybrid RTE)": scores_d,
    }
    model_latencies: dict[str, list[float]] = {
        "Model A (Lexical BM25)": lat_a,
        "Model B (Raw Neural)": lat_b,
        "Model C (Normalized Neural)": lat_c,
        "Model D (Proposed Hybrid RTE)": lat_d,
    }

    models_report: dict[str, Any] = {}
    for model_name, m_scores in model_scores.items():
        pr_auc = compute_pr_auc(m_scores, labels)
        by_thresh: dict[str, Any] = {}
        for tau in thresholds:
            preds = [s >= tau for s in m_scores]
            by_thresh[f"{tau:.2f}"] = compute_binary_metrics(preds, labels, pr_auc=pr_auc)
        models_report[model_name] = {
            "pr_auc": pr_auc,
            "latency": _latency_stats(model_latencies[model_name]),
            "thresholds": by_thresh,
        }

    # McNemar's test at tau = 0.65
    preds_a_065 = [s >= PRIMARY_TAU for s in scores_a]
    preds_b_065 = [s >= PRIMARY_TAU for s in scores_b]
    preds_c_065 = [s >= PRIMARY_TAU for s in scores_c]
    preds_d_065 = [s >= PRIMARY_TAU for s in scores_d]

    mcnemar_results = {
        "model_d_vs_model_a": mcnemar_test(preds_d_065, preds_a_065, labels),
        "model_d_vs_model_c": mcnemar_test(preds_d_065, preds_c_065, labels),
    }

    # Breakdown by repo_name at tau = 0.65
    repo_indices: dict[str, list[int]] = defaultdict(list)
    for i, p in enumerate(pairs):
        repo_indices[p.repo_name].append(i)

    repo_breakdown: dict[str, Any] = {}
    for repo, idxs in sorted(repo_indices.items()):
        r_labels = [labels[i] for i in idxs]
        r_preds_d = [preds_d_065[i] for i in idxs]
        r_scores_d = [scores_d[i] for i in idxs]
        repo_breakdown[repo] = {
            "support": len(idxs),
            **compute_binary_metrics(r_preds_d, r_labels, compute_pr_auc(r_scores_d, r_labels)),
        }

    # Breakdown by negative_type (rejection / catch rate at tau = 0.65)
    neg_indices: dict[str, list[int]] = defaultdict(list)
    for i, p in enumerate(pairs):
        if not p.ground_truth_verified:
            neg_indices[p.negative_type].append(i)

    negative_breakdown: dict[str, Any] = {}
    preds_map = {
        "Model A (Lexical BM25)": preds_a_065,
        "Model B (Raw Neural)": preds_b_065,
        "Model C (Normalized Neural)": preds_c_065,
        "Model D (Proposed Hybrid RTE)": preds_d_065,
    }
    for neg_type, idxs in sorted(neg_indices.items()):
        cat_stats: dict[str, Any] = {"total": len(idxs)}
        for m_name, m_preds in preds_map.items():
            caught = sum(1 for i in idxs if not m_preds[i])
            cat_stats[m_name] = {
                "caught": caught,
                "false_positives": len(idxs) - caught,
                "catch_rate": round(caught / len(idxs), 4) if idxs else 0.0,
            }
        negative_breakdown[neg_type] = cat_stats

    # Error analysis of Model D FP/FN at tau = 0.65
    error_cases: list[dict[str, Any]] = []
    for i, pair in enumerate(pairs):
        pred = preds_d_065[i]
        gt = labels[i]
        if pred != gt:
            error_cases.append({
                "pair_id": pair.pair_id,
                "repo_name": pair.repo_name,
                "language": pair.language,
                "story_id": pair.story_id,
                "error_type": "FP" if pred and not gt else "FN",
                "score": round(scores_d[i], 4),
                "raw_normalized_sim": round(scores_c[i], 4),
                "ast_gate_passed": ast_gate_flags[i],
                "ast_gate_reason": ast_gate_reasons[i],
                "negative_type": pair.negative_type,
                "story_text": pair.story_text,
                "code_snippet": pair.code_snippet,
                "test_snippet": pair.test_snippet,
            })

    dataset_stats = validate_dataset(pairs, min_pairs=1)
    full_results = {
        "dataset": dataset_stats,
        "thresholds": list(thresholds),
        "primary_threshold": PRIMARY_TAU,
        "sla_latency_ms": SLA_LATENCY_MS,
        "models": models_report,
        "mcnemar_tau_0_65": mcnemar_results,
        "repo_breakdown_model_d_tau_0_65": repo_breakdown,
        "negative_category_catch_rates_tau_0_65": negative_breakdown,
        "model_d_error_count_tau_0_65": len(error_cases),
    }

    (output_dir / "evaluation_results_pp2.json").write_text(
        json.dumps(full_results, indent=2),
        encoding="utf-8",
    )
    (output_dir / "error_analysis_fp_fn.json").write_text(
        json.dumps(error_cases, indent=2),
        encoding="utf-8",
    )

    _generate_charts(output_dir, models_report, model_latencies, thresholds)
    _write_markdown_report(output_dir / "ablation_report.md", full_results, error_cases)
    return full_results


def _generate_charts(
    output_dir: Path,
    models_report: dict[str, Any],
    model_latencies: dict[str, list[float]],
    thresholds: Sequence[float],
) -> None:
    """Export three 300 DPI publication-grade matplotlib PNG charts."""
    model_names = list(models_report.keys())
    short_labels = ["Model A\n(BM25)", "Model B\n(Raw ONNX)", "Model C\n(Norm ONNX)", "Model D\n(Hybrid RTE)"]

    # 1. Grouped Bar Chart at tau=0.65
    tau_key = f"{PRIMARY_TAU:.2f}"
    precisions = [models_report[m]["thresholds"][tau_key]["precision"] for m in model_names]
    recalls = [models_report[m]["thresholds"][tau_key]["recall"] for m in model_names]
    f1s = [models_report[m]["thresholds"][tau_key]["f1"] for m in model_names]

    x = np.arange(len(model_names))
    width = 0.25
    fig, ax = plt.subplots(figsize=(9, 5.2))
    b1 = ax.bar(x - width, precisions, width, label="Precision", color="#2b6cb0")
    b2 = ax.bar(x, recalls, width, label="Recall", color="#38a169")
    b3 = ax.bar(x + width, f1s, width, label="F1 Score", color="#d69e2e")

    for bars in (b1, b2, b3):
        for bar in bars:
            h = bar.get_height()
            ax.annotate(
                f"{h:.2f}",
                xy=(bar.get_x() + bar.get_width() / 2, h),
                xytext=(0, 3),
                textcoords="offset points",
                ha="center",
                va="bottom",
                fontsize=8,
            )

    ax.set_ylabel("Score")
    ax.set_title(f"4-Way Ablation Comparison at τ = {PRIMARY_TAU:.2f}")
    ax.set_xticks(x)
    ax.set_xticklabels(short_labels)
    ax.set_ylim(0, 1.12)
    ax.grid(axis="y", linestyle="--", alpha=0.4)
    ax.legend(loc="upper left")
    fig.tight_layout()
    fig.savefig(output_dir / "ablation_prf1_tau065.png", dpi=300)
    plt.close(fig)

    # 2. Threshold Sensitivity Curve across thresholds
    fig, ax = plt.subplots(figsize=(9, 5.2))
    tau_strs = [f"{t:.2f}" for t in thresholds]
    palette = ["#718096", "#3182ce", "#dd6b20", "#2f855a"]
    for idx, m_name in enumerate(model_names):
        f1_curve = [models_report[m_name]["thresholds"][tk]["f1"] for tk in tau_strs]
        ax.plot(thresholds, f1_curve, marker="o", linewidth=2.2, label=f"{m_name} F1", color=palette[idx])

    d_prec = [models_report["Model D (Proposed Hybrid RTE)"]["thresholds"][tk]["precision"] for tk in tau_strs]
    d_rec = [models_report["Model D (Proposed Hybrid RTE)"]["thresholds"][tk]["recall"] for tk in tau_strs]
    ax.plot(thresholds, d_prec, linestyle="--", marker="^", linewidth=1.6, label="Model D Precision", color="#1a365d")
    ax.plot(thresholds, d_rec, linestyle=":", marker="s", linewidth=1.6, label="Model D Recall", color="#276749")
    ax.axvline(PRIMARY_TAU, color="#e53e3e", linestyle="--", alpha=0.65, label="Operating τ = 0.65")

    ax.set_xlabel("Similarity Threshold (τ)")
    ax.set_ylabel("Score")
    ax.set_title("Threshold Sensitivity Curve (Precision / Recall / F1)")
    ax.set_xticks(list(thresholds))
    ax.set_ylim(0, 1.08)
    ax.grid(True, linestyle="--", alpha=0.4)
    ax.legend(loc="lower left", fontsize=8, ncol=2)
    fig.tight_layout()
    fig.savefig(output_dir / "threshold_sensitivity_curve.png", dpi=300)
    plt.close(fig)

    # 3. CPU Inference Latency Boxplot vs 50ms SLA
    fig, ax = plt.subplots(figsize=(9, 5.0))
    lat_data = [model_latencies[m] for m in model_names]
    bp = ax.boxplot(lat_data, tick_labels=short_labels, patch_artist=True, showfliers=False)
    box_colors = ["#cbd5e0", "#bee3f8", "#fbd38d", "#c6f6d5"]
    for patch, color in zip(bp["boxes"], box_colors):
        patch.set_facecolor(color)
    ax.axhline(SLA_LATENCY_MS, color="#e53e3e", linestyle="--", linewidth=1.8, label="50ms IDE Latency SLA")
    ax.set_ylabel("Per-Pair CPU Inference Latency (ms)")
    ax.set_title("CPU Inference Latency Distribution vs. 50ms SLA")
    ax.grid(axis="y", linestyle="--", alpha=0.4)
    ax.legend(loc="upper left")
    fig.tight_layout()
    fig.savefig(output_dir / "latency_boxplot.png", dpi=300)
    plt.close(fig)


def _write_markdown_report(
    report_path: Path,
    results: dict[str, Any],
    error_cases: list[dict[str, Any]],
) -> None:
    ds = results["dataset"]
    tau_key = f"{PRIMARY_TAU:.2f}"
    models = results["models"]
    mc = results["mcnemar_tau_0_65"]

    lines: list[str] = [
        "# PP2 Academic Ablation & Statistical Evaluation Report",
        "",
        "## 1. Dataset Summary",
        f"- **Total Pairs**: {ds['total_pairs']} (`{ds['positive_count']}` positive / `{ds['negative_count']}` negative, ratio `{ds['positive_ratio']:.2%}`)",
        f"- **Languages**: {ds['languages']}",
        f"- **Repositories**: {ds['repositories']}",
        f"- **Hard Negative Categories**: {ds['negative_types']}",
        "",
        f"## 2. 4-Way Ablation Comparison (`tau = {tau_key}`)",
        "| Model | TP | FP | TN | FN | Precision | Recall | F1 | FPR | PR-AUC | P50 (ms) | P95 (ms) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    for m_name, m_data in models.items():
        t = m_data["thresholds"][tau_key]
        lat = m_data["latency"]
        lines.append(
            f"| {m_name} | {t['tp']} | {t['fp']} | {t['tn']} | {t['fn']} | "
            f"{t['precision']:.4f} | {t['recall']:.4f} | {t['f1']:.4f} | {t['fpr']:.4f} | "
            f"{m_data['pr_auc']:.4f} | {lat['p50_ms']:.2f} | {lat['p95_ms']:.2f} |"
        )

    lines.extend([
        "",
        "## 3. McNemar Statistical Significance (`tau = 0.65`)",
        "| Comparison | n01 (D Correct, Base Wrong) | n10 (D Wrong, Base Correct) | Chi2 | Exact p-value | Significant (p < 0.05) |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ])
    for label, key in [("Model D vs. Model A (BM25)", "model_d_vs_model_a"), ("Model D vs. Model C (Norm Neural)", "model_d_vs_model_c")]:
        r = mc[key]
        lines.append(
            f"| {label} | {r['n01_proposed_only']} | {r['n10_baseline_only']} | "
            f"{r['chi2']:.4f} | {r['exact_p_value']:.6g} | {r['significant_at_0_05']} |"
        )

    lines.extend([
        "",
        "## 4. Negative Category Rejection / Catch Rates (`tau = 0.65`)",
        "| Negative Type | Total | Model A Catch | Model B Catch | Model C Catch | Model D Catch |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ])
    for neg_type, stats in results["negative_category_catch_rates_tau_0_65"].items():
        lines.append(
            f"| {neg_type} | {stats['total']} | "
            f"{stats['Model A (Lexical BM25)']['catch_rate']:.2%} | "
            f"{stats['Model B (Raw Neural)']['catch_rate']:.2%} | "
            f"{stats['Model C (Normalized Neural)']['catch_rate']:.2%} | "
            f"{stats['Model D (Proposed Hybrid RTE)']['catch_rate']:.2%} |"
        )

    lines.extend([
        "",
        "## 5. Model D Per-Repository Breakdown (`tau = 0.65`)",
        "| Repository | Support | Precision | Recall | F1 | PR-AUC |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ])
    for repo, r_stats in results["repo_breakdown_model_d_tau_0_65"].items():
        lines.append(
            f"| {repo} | {r_stats['support']} | {r_stats['precision']:.4f} | "
            f"{r_stats['recall']:.4f} | {r_stats['f1']:.4f} | {r_stats['pr_auc']:.4f} |"
        )

    fp_count = sum(1 for e in error_cases if e["error_type"] == "FP")
    fn_count = sum(1 for e in error_cases if e["error_type"] == "FN")
    lines.extend([
        "",
        "## 6. Model D Error Analysis (`tau = 0.65`)",
        f"- Total Errors: `{len(error_cases)}` (`{fp_count}` False Positives, `{fn_count}` False Negatives) exported to `error_analysis_fp_fn.json`.",
        "",
        "## 7. Generated Artifacts",
        "- `ablation_prf1_tau065.png` (300 DPI)",
        "- `threshold_sensitivity_curve.png` (300 DPI)",
        "- `latency_boxplot.png` (300 DPI)",
        "- `evaluation_results_pp2.json`",
        "- `error_analysis_fp_fn.json`",
    ])
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run PP2 4-way ablation benchmark")
    parser.add_argument("--dataset", default=None, help="Path to ground_truth_expanded.json")
    parser.add_argument("--output-dir", default=str(EVAL_DIR), help="Directory to save reports & charts")
    args = parser.parse_args()

    pairs = load_expanded_dataset(args.dataset)
    summary = validate_dataset(pairs, min_pairs=250)
    print_dataset_summary(summary)

    results = run_ablation(pairs, output_dir=Path(args.output_dir))
    tau_key = f"{PRIMARY_TAU:.2f}"
    d_tau = results["models"]["Model D (Proposed Hybrid RTE)"]["thresholds"][tau_key]
    d_lat = results["models"]["Model D (Proposed Hybrid RTE)"]["latency"]
    print(
        f"[Model D @ tau=0.65] P={d_tau['precision']:.4f}, R={d_tau['recall']:.4f}, "
        f"F1={d_tau['f1']:.4f}, PR-AUC={d_tau['pr_auc']:.4f}, "
        f"P50={d_lat['p50_ms']:.2f}ms, P95={d_lat['p95_ms']:.2f}ms"
    )
    print(f"McNemar (D vs A): p={results['mcnemar_tau_0_65']['model_d_vs_model_a']['exact_p_value']}")
    print(f"McNemar (D vs C): p={results['mcnemar_tau_0_65']['model_d_vs_model_c']['exact_p_value']}")


if __name__ == "__main__":
    main()
