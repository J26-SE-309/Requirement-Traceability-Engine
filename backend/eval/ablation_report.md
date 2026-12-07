# PP2 Academic Ablation & Statistical Evaluation Report

## 1. Dataset Summary
- **Total Pairs**: 260 (`130` positive / `130` negative, ratio `50.00%`)
- **Languages**: {'python': 160, 'typescript': 100}
- **Repositories**: {'auth-gateway': 42, 'billing-ledger': 23, 'commerce-ts': 100, 'infra-ops': 87, 'storage-pipeline': 8}
- **Hard Negative Categories**: {'assertionless_test': 45, 'lexical_distractor': 45, 'unrelated': 40}

## 2. 4-Way Ablation Comparison (`tau = 0.65`)
| Model | TP | FP | TN | FN | Precision | Recall | F1 | FPR | PR-AUC | P50 (ms) | P95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Model A (Lexical BM25) | 43 | 16 | 114 | 87 | 0.7288 | 0.3308 | 0.4550 | 0.1231 | 0.7416 | 0.13 | 0.28 |
| Model B (Raw Neural) | 63 | 23 | 107 | 67 | 0.7326 | 0.4846 | 0.5833 | 0.1769 | 0.7450 | 17.34 | 86.01 |
| Model C (Normalized Neural) | 54 | 17 | 113 | 76 | 0.7606 | 0.4154 | 0.5373 | 0.1308 | 0.7551 | 18.78 | 83.86 |
| Model D (Proposed Hybrid RTE) | 54 | 1 | 129 | 76 | 0.9818 | 0.4154 | 0.5838 | 0.0077 | 0.9474 | 18.46 | 82.81 |

## 3. McNemar Statistical Significance (`tau = 0.65`)
| Comparison | n01 (D Correct, Base Wrong) | n10 (D Wrong, Base Correct) | Chi2 | Exact p-value | Significant (p < 0.05) |
| --- | ---: | ---: | ---: | ---: | --- |
| Model D vs. Model A (BM25) | 46 | 20 | 9.4697 | 0.001858 | True |
| Model D vs. Model C (Norm Neural) | 16 | 0 | 14.0625 | 3.1e-05 | True |

## 4. Negative Category Rejection / Catch Rates (`tau = 0.65`)
| Negative Type | Total | Model A Catch | Model B Catch | Model C Catch | Model D Catch |
| --- | ---: | ---: | ---: | ---: | ---: |
| assertionless_test | 45 | 64.44% | 51.11% | 64.44% | 100.00% |
| lexical_distractor | 45 | 100.00% | 97.78% | 97.78% | 97.78% |
| unrelated | 40 | 100.00% | 100.00% | 100.00% | 100.00% |

## 5. Model D Per-Repository Breakdown (`tau = 0.65`)
| Repository | Support | Precision | Recall | F1 | PR-AUC |
| --- | ---: | ---: | ---: | ---: | ---: |
| auth-gateway | 42 | 1.0000 | 0.5000 | 0.6667 | 0.9392 |
| billing-ledger | 23 | 1.0000 | 0.5000 | 0.6667 | 1.0000 |
| commerce-ts | 100 | 1.0000 | 0.3833 | 0.5542 | 0.9984 |
| infra-ops | 87 | 0.9412 | 0.3810 | 0.5424 | 0.8441 |
| storage-pipeline | 8 | 1.0000 | 0.6250 | 0.7692 | 1.0000 |

## 6. Model D Error Analysis (`tau = 0.65`)
- Total Errors: `77` (`1` False Positives, `76` False Negatives) exported to `error_analysis_fp_fn.json`.

## 7. Generated Artifacts
- `ablation_prf1_tau065.png` (300 DPI)
- `threshold_sensitivity_curve.png` (300 DPI)
- `latency_boxplot.png` (300 DPI)
- `evaluation_results_pp2.json`
- `error_analysis_fp_fn.json`
