# `analysis/`: metrics, statistics and rankings for the massi experiments

This folder turns the run logs of the massi experiments into every numbers, tables and statistical tests.

The first section says what to run. The rest is reference.

## 1. Quick start: from the shipped logs to all numbers (no LLM calls)

> [!NOTE]
> Use "Restart kernel and run all". The shipped notebooks already contain outputs, so you can compare them with your run.

Rerunning the LLM experiments does not reproduce the numbers, because LLM output varies between runs. Start from the shipped logs.

1. Compute the metrics for the main and the additional experiments:

   ```bash
   make $LOGS compute-metrics compute-metrics-variants
   ```

   This writes five CSV files per experiment group.

2. Run the notebooks, from the `analysis/` directory as the working directory (they read files by relative path), in this order:

   1. `experiment_metric_comparison.ipynb`
   2. `experiment_sim_sem_node_comparisons.ipynb`
   3. `experiment_schema_validation_error_counts.ipynb` (needs an existing `analysis/.tmp/` directory: `mkdir -p analysis/.tmp`)
   4. `experiment_results_collected.ipynb` (also needs `_data/gbif_data_archive/` and the `massi` package)
   5. `experiment_sim_sem_comparisons.ipynb`

3. Check your run as described in section 5.

**Optional: parse errors.** This reads the logs directly and needs no other target:

```bash
make parse-errors PARSE_CANDIDATES="va1 bl1" PARSE_EXAMPLES=10
```

**Optional: per-task candidate ranking** (Plackett-Luce over per-task rankings, threshold sweep, tier tables, abstention agreement, subtree similarity). These were part of the analysis but are not reported in the paper:

```bash
make $LOGS rank-candidates          # scorecards and ranking
make $LOGS threshold-sweep threshold-persistence threshold-table
make $LOGS abstention-agreement
make $LOGS rank-subtree             # subtree similarity, then ranking by it
```

## 2. Notebooks

| Notebook | Reads | What it gives you | Note |
| --- | --- | --- | --- |
| `experiment_metric_comparison.ipynb` | `*/_metrics/experiment_cross_scenarios_cases.metrics.csv` | Per-system metric tables (Parsed, COR, STS, SVS, COV), Jaccard indices, APTED edit shares, Pearson correlations with the number of data files and between text and attribute SVS, histograms and boxplots | Metric-level tables and plots (Parsed, COR, STS, SVS, COV) |
| `experiment_sim_sem_node_comparisons.ipynb` | `_metrics/...metrics.csv` and `...metrics.node_comparisons.csv` of all five candidates | What SVS is made of, per-dataset scores, **paired Wilcoxon tests with Holm correction**, similarity bands, key-level attribute diagnostics, DwC filename mismatches | Source of all test statistics for text SVS. Includes a consistency check that recomputes SVS from the node rows and compares it with the case CSV. |
| `experiment_schema_validation_error_counts.ipynb` | `*/_metrics/...metrics.validation_errors.csv` | Schema violations per variant and error kind | Writes `.tmp/violation_errors_comp*.csv` |
| `experiment_results_collected.ipynb` | log, ground truth files | Structure tables of ground truth and constructed instances, STS edit breakdowns, **AIB**, Planner plan details, **pooled node-level tests of DwC and EML attributes (per tag and per key)** and the EML edge cases | Main experiments only. It computes SVS with an older rule (only node pairs where both sides carry the feature), so its SVS values differ from the metric CSVs, mainly for EML attributes. Take SVS from the CSV-based notebooks. |
| `experiment_sim_sem_comparisons.ipynb` | `*.metrics.node_comparisons.csv` | Old pooled node-level tests (Welch, Mann-Whitney, Cohen's d) across variants, and the share of correct DwC filenames | Legacy. The pooled tests treat nodes of one dataset as independent. Use the paired tests of `..._node_comparisons.ipynb` for inference. |

The LaTeX results table is filled from these outputs.

## 3. Make targets

| Target | Needs | Writes |
| --- | --- | --- |
| `prep-analysis`, `prep-analysis-variants` | logs in `evaluation/runtime/` | copies logs into `analysis/`, `analysis/bl1/`, `analysis/va1/`, `analysis/va2/` |
| `compute-metrics` | main log, `_data/gbif_data_archive/` | `analysis/_metrics/` |
| `compute-metrics-bl1`, `-va1`, `-va2`, `compute-metrics-variants` | variant logs | `analysis/<variant>/_metrics/` |
| `score-tasks` (or `score-tasks-og-data`, `-og-author`, `-bl1`, `-va1`, `-va2`) | all five logs | `analysis/_scorecards/<candidate>.scorecard.csv` and `.nodes.csv` |
| `rank-candidates` | scorecards | `analysis/_ranking/` |
| `threshold-sweep` | scorecards and node CSVs | `analysis/_ranking/threshold/` |
| `threshold-persistence`, `threshold-table` | `threshold-sweep` | charts, `.tex` and `.csv` tier tables in `analysis/_ranking/threshold/` |
| `parse-errors` | logs | `analysis/_ranking/parse/parse_summary.csv`, `parse_failures.csv` |
| `abstention-agreement` | scorecards and node CSVs | `analysis/_ranking/agreement/` (variable `EXAMPLES`) |
| `subtree-similarity`, `rank-subtree` | logs, embeddings | `analysis/_subtree/`, `analysis/_ranking/subtree/` |
| `clean-scores-and-rankings` | none | deletes `analysis/_scorecards` and `analysis/_ranking` |

Files written by `compute-metrics` per candidate group (names relative to `_metrics/`):

| File | Content |
| --- | --- |
| `experiment_cross_scenarios_cases.metrics.csv` | one row per case, schema and strategy: all metrics |
| `...metrics.node_comparisons.csv` | one row per scored node pair (text) or attribute key |
| `...metrics.validation_errors.csv` | one row per schema violation behind COR |
| `...metrics.apted_operations.csv` | one row per tree edit operation behind STS |
| `...metrics.stcs_chunks.csv` | one row per chunk and direction of the subtree content similarity (STCS) |

`penalty_sweep.py` has no Makefile target. Its docstring shows the call (`python3 -m analysis.penalty_sweep ...`, run from the repository root).

## 4. Metrics and columns

The definitions are in the paper (Evaluation Metrics). The CSV columns map as follows.

| Column | Meaning |
| --- | --- |
| `parsed` | the output parses as XML |
| `cor` | COR, `1 - validation errors / size with attributes` |
| `sim_str` | STS, `1 - normalised APTED distance` |
| `jip_n`, `jip_p` | Jaccard index over node tags and over node paths |
| `sim_sem_t`, `sim_sem_a` | SVS for text and attributes, per case |
| `sim_sem_t__t9`, `sim_sem_a__t9` | strict SVS: angular similarity below `SEM_THRESHOLD` = 0.9 counts as 0 (suffix `__t9`) |
| `ag_gt__sim_sem_*` | the same sums divided by all ground truth nodes with the feature. Identity: `ag_gt__x = x * pct_gt_*_co_present / 100`. |
| `nr_pairs_text`, `nr_pairs_attributes` | scored node pairs |
| `nr_gt_text`, `nr_gt_attributes` | ground truth nodes with the feature |
| `pct_gt_text_co_present`, `pct_gt_attributes_co_present` | COV: `100 * nr_pairs / nr_gt`, the share of ground truth nodes with the feature that have a co-present node |

**Scoring policy** (`pair_case` in `node_comparisons`). Co-present nodes whose ground truth node carries the feature are scored. `both` (the constructed node carries it too) scores by angular similarity of the embeddings. `gt_only` (the constructed node lacks it) scores 0. `cons_only` (a value the ground truth lacks) and nodes without the feature on both sides are not scored. SVS therefore does not penalise values that massi adds. Angular similarity is `1 - arccos(cos) / pi`, with the cosine rounded to three decimals first.

AIB is not in the metric CSVs. It comes from the plan details in `experiment_results_collected.ipynb`.

## 5. Checking your run

The shipped notebooks contain executed outputs from the paper's run. After step 4, compare these with your own outputs:

1. In `experiment_metric_comparison.ipynb`, the per-system tables of Parsed, COR, STS, SVS and COV.
2. In `experiment_sim_sem_node_comparisons.ipynb`, the section "Consistency with the metric-level notebook" (it recomputes `sim_sem_t` from the node rows) and the paired-test table of section 4.
3. In `experiment_results_collected.ipynb`, the AIB values and the attribute tests.

Metric values should match exactly, because the metric computation has no random component. The ranking outputs should match when the seed is unchanged.

## 6. Reproducibility notes

**Determinism.** The metric computation has no random component. The ranking scripts use a bootstrap over datasets with 1000 replicates, seed 0 and a tie tolerance of 0.01. The random examples of `parse-errors` use seed 0.

**Stale CSVs.** If you changed `compute_experiment_metrics.py`, rerun `compute-metrics` before the notebooks. The notebooks read the CSVs as they are.

**`clean-metrics`.** This target removes `_metrics`, `bl1/_metrics`, `va1/_metrics` and `va2/_metrics` in this directory.
