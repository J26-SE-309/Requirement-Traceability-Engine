"""System Usability Scale (SUS) Calculator and Bar Chart Exporter (Brooke, 1996 / Bangor, 2009)."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

EVAL_DIR = Path(__file__).resolve().parent
DEFAULT_SUS_CSV = EVAL_DIR / "sus_responses.csv"
DEFAULT_SUS_CHART = EVAL_DIR / "sus_scores.png"
DEFAULT_SUS_JSON = EVAL_DIR / "sus_summary.json"


def score_sus_respondent(responses: Sequence[int]) -> float:
    """Apply Brooke's SUS scoring formula to 10 Likert (1-5) responses."""
    if len(responses) != 10:
        raise ValueError(f"Expected exactly 10 Likert responses, got {len(responses)}.")

    total = 0
    for idx, raw in enumerate(responses):
        val = int(raw)
        if val < 1 or val > 5:
            raise ValueError(f"Likert score at Q{idx + 1} must be in [1, 5], got {val}.")
        if (idx + 1) % 2 == 1:
            total += val - 1
        else:
            total += 5 - val
    return round(total * 2.5, 2)


def bangor_adjective_rating(mean_sus: float) -> str:
    """Map SUS mean score to Bangor et al. (2009) adjective scale."""
    if mean_sus >= 90.9:
        return "Best Imaginable"
    if mean_sus >= 85.5:
        return "Excellent"
    if mean_sus >= 71.4:
        return "Good"
    if mean_sus >= 50.9:
        return "OK"
    if mean_sus >= 35.7:
        return "Poor"
    return "Awful"


def load_sus_csv(csv_path: Path | str) -> list[tuple[str, list[int]]]:
    """Load participant IDs and Q1..Q10 Likert scores from a CSV file."""
    path = Path(csv_path)
    if not path.exists():
        raise FileNotFoundError(f"SUS CSV file not found: {path}")

    rows: list[tuple[str, list[int]]] = []
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError(f"CSV file {path} has no header row.")

        lower_map = {name.strip().lower(): name for name in reader.fieldnames}
        q_cols = [lower_map.get(f"q{i}") for i in range(1, 11)]
        if any(col is None for col in q_cols):
            raise ValueError(f"CSV header must include Q1..Q10 columns; found {reader.fieldnames}")

        pid_col = lower_map.get("participant_id") or lower_map.get("participant") or lower_map.get("tester_id")
        for idx, row in enumerate(reader, start=1):
            pid = row[pid_col].strip() if (pid_col and row.get(pid_col)) else f"Tester-{idx}"
            answers = [int(row[col]) for col in q_cols if col is not None]
            rows.append((pid, answers))

    if not rows:
        raise ValueError(f"No participant rows found in {path}")
    return rows


def evaluate_sus_csv(
    csv_path: Path | str = DEFAULT_SUS_CSV,
    chart_path: Path | str = DEFAULT_SUS_CHART,
    summary_json_path: Path | str | None = DEFAULT_SUS_JSON,
) -> dict[str, Any]:
    """Compute SUS statistics, Bangor adjective rating, and export 300 DPI bar chart."""
    participants = load_sus_csv(csv_path)
    scored = [
        {"participant_id": pid, "sus_score": score_sus_respondent(ans), "responses": ans}
        for pid, ans in participants
    ]
    scores = np.array([item["sus_score"] for item in scored], dtype=np.float64)

    mean_score = round(float(np.mean(scores)), 2)
    median_score = round(float(np.median(scores)), 2)
    std_dev = round(float(np.std(scores, ddof=1)), 2) if len(scores) > 1 else 0.0
    min_score = round(float(np.min(scores)), 2)
    max_score = round(float(np.max(scores)), 2)
    rating = bangor_adjective_rating(mean_score)

    summary = {
        "participant_count": len(scored),
        "mean": mean_score,
        "median": median_score,
        "std_dev": std_dev,
        "min": min_score,
        "max": max_score,
        "bangor_adjective_rating": rating,
        "participants": scored,
    }

    _plot_sus_chart(scored, summary, Path(chart_path))
    if summary_json_path is not None:
        Path(summary_json_path).write_text(json.dumps(summary, indent=2), encoding="utf-8")

    return summary


def _plot_sus_chart(
    scored: list[dict[str, Any]],
    summary: dict[str, Any],
    chart_path: Path,
) -> None:
    chart_path.parent.mkdir(parents=True, exist_ok=True)
    labels = [item["participant_id"] for item in scored]
    values = [item["sus_score"] for item in scored]
    colors = ["#2f855a" if v >= 85.5 else ("#3182ce" if v >= 71.4 else "#dd6b20") for v in values]

    fig, ax = plt.subplots(figsize=(8.8, 4.8))
    bars = ax.bar(labels, values, color=colors, width=0.55, edgecolor="#1a202c", linewidth=0.6)
    for bar in bars:
        h = bar.get_height()
        ax.annotate(
            f"{h:.1f}",
            xy=(bar.get_x() + bar.get_width() / 2, h),
            xytext=(0, 3),
            textcoords="offset points",
            ha="center",
            va="bottom",
            fontsize=8.5,
        )

    ax.axhline(summary["mean"], color="#e53e3e", linestyle="--", linewidth=1.8, label=f"Mean SUS = {summary['mean']:.1f} ({summary['bangor_adjective_rating']})")
    ax.axhline(71.4, color="#3182ce", linestyle=":", linewidth=1.3, label="Bangor 'Good' Threshold (71.4)")
    ax.axhline(85.5, color="#2f855a", linestyle=":", linewidth=1.3, label="Bangor 'Excellent' Threshold (85.5)")

    ax.set_ylabel("SUS Score (0–100)")
    ax.set_title("Developer System Usability Scale (SUS) Evaluation")
    ax.set_ylim(0, 108)
    ax.grid(axis="y", linestyle="--", alpha=0.4)
    ax.legend(loc="lower right", fontsize=8)
    fig.tight_layout()
    fig.savefig(chart_path, dpi=300)
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description="Calculate Brooke SUS usability metrics from CSV")
    parser.add_argument("--csv", default=str(DEFAULT_SUS_CSV), help="Path to SUS Likert CSV")
    parser.add_argument("--chart", default=str(DEFAULT_SUS_CHART), help="Output PNG path")
    args = parser.parse_args()

    summary = evaluate_sus_csv(csv_path=args.csv, chart_path=args.chart)
    print("\n" + "=" * 54)
    print("  DEVELOPER SUS USABILITY SUMMARY")
    print("=" * 54)
    print(f"Participants : {summary['participant_count']}")
    print(f"Mean SUS     : {summary['mean']:.2f} ({summary['bangor_adjective_rating']})")
    print(f"Median SUS   : {summary['median']:.2f}")
    print(f"Std Dev      : {summary['std_dev']:.2f}")
    print(f"Min / Max    : {summary['min']:.2f} / {summary['max']:.2f}")
    print(f"Chart Saved  : {args.chart}")
    print("=" * 54 + "\n")


if __name__ == "__main__":
    main()
