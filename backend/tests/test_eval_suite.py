"""Unit tests for PP2 Academic Evaluation Suite (dataset schema, ablation, McNemar, SUS)."""

from __future__ import annotations

from pathlib import Path

from eval.calculate_sus import bangor_adjective_rating, evaluate_sus_csv, score_sus_respondent
from eval.dataset_schema import load_expanded_dataset, validate_dataset
from eval.evaluate_ablation import compute_binary_metrics, compute_pr_auc, mcnemar_test


def test_expanded_dataset_schema_and_balance():
    pairs = load_expanded_dataset()
    summary = validate_dataset(pairs, min_pairs=250)
    assert summary["total_pairs"] >= 250
    assert 0.45 <= summary["positive_ratio"] <= 0.55
    assert len(summary["repositories"]) >= 4
    assert "assertionless_test" in summary["negative_types"]
    assert "lexical_distractor" in summary["negative_types"]
    assert "unrelated" in summary["negative_types"]


def test_ablation_metrics_pr_auc_and_mcnemar():
    labels = [True, True, False, False, True, False]
    scores = [0.95, 0.80, 0.70, 0.30, 0.85, 0.20]
    pr_auc = compute_pr_auc(scores, labels)
    assert 0.8 < pr_auc <= 1.0

    preds_d = [True, True, False, False, True, False]
    preds_c = [True, False, True, False, True, True]
    m = compute_binary_metrics(preds_d, labels, pr_auc)
    assert m["tp"] == 3 and m["fp"] == 0 and m["tn"] == 3 and m["fn"] == 0
    assert m["f1"] == 1.0

    # 3 discordant pairs where D is right and C is wrong -> binomial p = 0.25
    mc = mcnemar_test(preds_d, preds_c, labels)
    assert mc["n01_proposed_only"] == 3
    assert mc["n10_baseline_only"] == 0
    assert abs(mc["exact_p_value"] - 0.25) < 1e-6


def test_sus_brooke_formula_and_csv_export(tmp_path: Path):
    # All 5s on odd and 1s on even -> 100.0
    assert score_sus_respondent([5, 1, 5, 1, 5, 1, 5, 1, 5, 1]) == 100.0
    # Neutral 3s -> 50.0
    assert score_sus_respondent([3] * 10) == 50.0
    assert bangor_adjective_rating(86.0) == "Excellent"
    assert bangor_adjective_rating(78.0) == "Good"

    csv_file = tmp_path / "sus.csv"
    csv_file.write_text(
        "participant_id,Q1,Q2,Q3,Q4,Q5,Q6,Q7,Q8,Q9,Q10\n"
        "P1,5,1,5,1,5,1,5,1,5,1\n"
        "P2,4,2,4,2,4,2,4,2,4,2\n",
        encoding="utf-8",
    )
    chart = tmp_path / "sus.png"
    out_json = tmp_path / "sus.json"
    summary = evaluate_sus_csv(csv_path=csv_file, chart_path=chart, summary_json_path=out_json)
    assert summary["participant_count"] == 2
    assert summary["mean"] == 87.5
    assert summary["bangor_adjective_rating"] == "Excellent"
    assert chart.exists() and chart.stat().st_size > 0
    assert out_json.exists()
