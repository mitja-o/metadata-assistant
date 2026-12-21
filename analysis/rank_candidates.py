"""
Ranks candidate systems from their per-task scorecards (see `score_tasks`).

Each task yields one ranking of the candidates per score: the structure score `score_str` (parseable, COR, SIMstr)
and the content score `score_cont` (SIMsemT, SIMsemA). A Plackett-Luce model turns the rankings into one
strength per candidate, on a scale that does not depend on how hard a task is. Magnitudes of the scores are
discarded: only the order within a task counts. The mean score and the mean rank are reported next to it as
a plain cross-check.

TIES. Scores that differ by at most `--tie_tolerance` count as equal (greedy groups: a group starts at its best
score and takes every score within the tolerance of it), as do exactly equal ones such as the 0 of unparseable
outputs. Without it a win by 0.001 counts like a win by 0.3, which makes the order fragile where most entries
match exactly. `choix` has no ties, so a tie is broken at random, afresh in every bootstrap replicate. A task where
ALL candidates tie says nothing about their order: it is left out of the fit and the bootstrap (`n_informative`
counts the rest), but not out of the mean score and mean rank. A task without any semantic entry has no
`score_cont` (NaN for every candidate): it is dropped from that score.

UNCERTAINTY. The bootstrap resamples DATASETS (`case_id`), not rows: the EML and the DwC task of one dataset
are not independent, and the pooled scope would otherwise get intervals that are too narrow. Each replicate gives
the strengths and the mean scores of all candidates at once, so the pairwise differences come from the same
resamples (paired). `pairwise.csv` holds, per pair, the difference of the PL strengths and of the mean scores with
its interval and a bootstrap p-value (two-sided, from the share of replicates on the other side of 0), with a
Holm correction over the pairs of the same score, scope and metric. The p-value is an indication, not an exact test.

STRUCTURE BREAKDOWN. `structure_breakdown.csv` splits the structure score per candidate and schema into the parse rate, COR
and SIMstr (overall and among the parsed outputs), and, if the scorecards have `n_placeholders`, compares the COR of
outputs with and without `not-derived-` placeholders.

Run (one scorecard CSV per candidate, as written by `score_tasks`):
    python3 -m analysis.rank_candidates <scorecard csvs> --output_dir=<dir> [--tie_tolerance=0.01]
"""

import itertools
import logging
from pathlib import Path

import choix
import click
import numpy as np
import pandas as pd

# Config
# ------

# Decision: logging is set up here again (as in `configure_logging`), so that this module does not import the
# embedding stack of `compute_experiment_metrics`.
LOG_FORMAT, LOG_DATE_FORMAT = "%(asctime)s %(levelname)-5s %(message)s", "%H:%M:%S"
TASK_KEY = ["schema", "case_id"]
CLUSTER_LEVEL = "case_id"  # the dataset: the unit of the bootstrap
CANDIDATE, SCORE_TYPE = "candidate", "score_type"
SCORE_STR, SCORE_CONT = "score_str", "score_cont"
SCORES = [SCORE_STR, SCORE_CONT]
# columns that must be equal for every candidate of a task: they only depend on the ground truth
GROUND_TRUTH_COLUMNS = ["n_text", "n_attr", "n_out_of_scope"]
SCOPE_ALL = "all"
RANKING_CSV, PAIRWISE_CSV, BREAKDOWN_CSV = (
    "ranking.csv",
    "pairwise.csv",
    "structure_breakdown.csv",
)
# `choix` smoothing of the likelihood. Small, but it keeps the fit finite if a candidate loses every comparison.
PL_REGULARIZATION = 0.01
N_BOOTSTRAP, SEED = 1000, 0
CI_PERCENTILES = (2.5, 97.5)
# Decision: 0.01 on a 0-1 score. One entry in a hundred is not a difference worth a win. A sensitivity knob, not a truth.
TIE_TOLERANCE = 0.01
HOLM_ALPHA = 0.05
METRIC_STRENGTH, METRIC_MEAN = "pl_log_strength", "mean_score"
PLACEHOLDERS = "n_placeholders"

logger = logging.getLogger(__name__)

# Steps
# -----


def load_scorecards(scorecard_csvs: tuple[str, ...]) -> pd.DataFrame:
    """Step 1: stack the scorecards of all candidates"""
    logger.info("Step 1: loading %d scorecard files", len(scorecard_csvs))
    scorecards = pd.concat(map(pd.read_csv, scorecard_csvs), ignore_index=True)
    logger.debug(
        "scorecards: %d rows, candidates %s",
        len(scorecards),
        sorted(scorecards[CANDIDATE].unique()),
    )
    return scorecards


def check_scorecards(scorecards: pd.DataFrame):
    """Step 2: every candidate must cover the same tasks, once. A ranking over unequal task sets would mislead."""
    logger.info("Step 2: checking that all candidates cover the same tasks")
    if scorecards[CANDIDATE].nunique() < 2:
        raise click.UsageError(
            "Ranking needs the scorecards of at least two candidates."
        )
    repeated = scorecards.duplicated([CANDIDATE, *TASK_KEY]).sum()
    if repeated:
        raise click.ClickException(
            f"{repeated} (candidate, schema, case_id) rows occur more than once."
        )
    tasks_per_candidate = {
        c: set(zip(g["schema"], g["case_id"])) for c, g in scorecards.groupby(CANDIDATE)
    }
    shared = set.intersection(*tasks_per_candidate.values())
    missing = {c: len(tasks) - len(shared) for c, tasks in tasks_per_candidate.items()}
    if any(missing.values()):
        raise click.ClickException(
            f"Candidates cover different tasks. Tasks outside the shared {len(shared)}: {missing}"
        )
    if missing_scores := [c for c in SCORES if c not in scorecards.columns]:
        raise click.ClickException(
            f"Scorecards lack the columns {missing_scores}: run `score_tasks` again."
        )
    # n_text and n_attr count ground-truth entries: a difference means another ground truth was used
    varying = scorecards.groupby(TASK_KEY)[GROUND_TRUTH_COLUMNS].nunique().max()
    if (varying > 1).any():
        raise click.ClickException(
            f"Ground-truth entry counts differ between candidates for a task: {dict(varying)}"
        )


def pivot_scores(scorecards: pd.DataFrame, column: str) -> pd.DataFrame:
    """Step 3: tasks (rows) by candidates (columns), for one of the scores"""
    scores = scorecards.pivot(index=TASK_KEY, columns=CANDIDATE, values=column)
    undefined = scores.isna()
    # The content entries come from the ground truth: a task without any has no content score for ANY candidate.
    if (undefined.any(axis=1) & ~undefined.all(axis=1)).any():
        raise click.ClickException(
            f"{column} is defined for some candidates of a task but not for others."
        )
    if undefined.all(axis=1).any():
        logger.info(
            "%s: %d tasks without a score for any candidate are left out",
            column,
            undefined.all(axis=1).sum(),
        )
    return scores.dropna(how="all")


def tie_levels(scores: np.ndarray, tolerance: float) -> np.ndarray:
    """Rank level of every score within its task, 0 = best. Scores within `tolerance` of the best of a group share it."""
    levels = np.zeros(scores.shape, dtype=int)
    for row, level_row in zip(scores, levels):
        level, leader = 0, None
        for candidate in np.argsort(-row, kind="stable"):
            if leader is None:
                leader = row[candidate]
            elif leader - row[candidate] > tolerance:
                level, leader = level + 1, row[candidate]
            level_row[candidate] = level
    return levels


def to_rankings(levels: np.ndarray, rng: np.random.Generator) -> list[list[int]]:
    """Best-first candidate orders per task. lexsort: primary key the level, ties broken by random noise."""
    noise = rng.random(levels.shape)
    return [
        list(np.lexsort((noise_row, level_row)))
        for level_row, noise_row in zip(levels, noise)
    ]


def fit_plackett_luce(levels: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Log-strengths of the candidates, centred on 0"""
    return choix.ilsr_rankings(
        levels.shape[1], to_rankings(levels, rng), alpha=PL_REGULARIZATION
    )


def bootstrap_datasets(
    values: np.ndarray,
    levels: np.ndarray,
    informative: np.ndarray,
    clusters: np.ndarray,
    rng: np.random.Generator,
    n_bootstrap: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Plackett-Luce log-strengths and mean scores of `n_bootstrap` resamples of the DATASETS, one row each.
    A replicate draws clusters with replacement; every row of a drawn cluster enters as often as it was drawn."""
    n_clusters = clusters.max() + 1
    informative_rows = np.flatnonzero(informative)
    strengths, means = [], []
    for _ in range(n_bootstrap):
        times_drawn = np.bincount(
            rng.integers(0, n_clusters, n_clusters), minlength=n_clusters
        )[clusters]
        if times_drawn[informative_rows].sum() == 0:
            continue  # a replicate without any informative task cannot be fitted
        means.append((values * times_drawn[:, None]).sum(axis=0) / times_drawn.sum())
        strengths.append(
            fit_plackett_luce(
                levels[np.repeat(informative_rows, times_drawn[informative_rows])], rng
            )
        )
    return np.array(strengths), np.array(means)


def holm(p_values: np.ndarray) -> np.ndarray:
    """Holm-Bonferroni adjusted p-values"""
    order = np.argsort(p_values)
    adjusted = np.minimum(
        1, (len(p_values) - np.arange(len(p_values))) * p_values[order]
    )
    result = np.empty_like(adjusted)
    result[order] = np.maximum.accumulate(adjusted)
    return result


def bootstrap_p_value(differences: np.ndarray) -> float:
    """Two-sided: twice the smaller tail around 0, with +1 so that p is never 0 for finitely many replicates"""
    tail = min((differences <= 0).sum(), (differences >= 0).sum())
    return min(1.0, 2 * (tail + 1) / (len(differences) + 1))


def check_bootstrap_resolution(n_bootstrap: int, n_candidates: int):
    """The smallest bootstrap p-value is 2 / (n_bootstrap + 1); Holm multiplies it by the number of pairs"""
    n_pairs = n_candidates * (n_candidates - 1) // 2
    if 2 / (n_bootstrap + 1) * n_pairs >= HOLM_ALPHA:
        logger.warning(
            "%d bootstrap replicates cannot reach Holm-significance for %d pairs (smallest corrected p "
            "%.3f >= %s): raise --n_bootstrap to at least %d",
            n_bootstrap,
            n_pairs,
            2 / (n_bootstrap + 1) * n_pairs,
            HOLM_ALPHA,
            int(2 * n_pairs / HOLM_ALPHA),
        )


def pair_differences(
    candidates, point: dict[str, np.ndarray], replicates: dict[str, np.ndarray]
) -> pd.DataFrame:
    """Difference of candidate a minus candidate b per metric: point estimate, paired interval, bootstrap p-value"""
    tables = []
    for metric, estimates in point.items():
        boot = replicates[metric]
        rows = []
        for a, b in itertools.combinations(range(len(candidates)), 2):
            differences = (
                boot[:, a] - boot[:, b]
            )  # paired: both from the same resamples
            low, high = np.percentile(differences, CI_PERCENTILES)
            rows.append(
                {
                    "metric": metric,
                    "candidate_a": candidates[a],
                    "candidate_b": candidates[b],
                    "diff": estimates[a] - estimates[b],
                    "ci_low": low,
                    "ci_high": high,
                    "p_bootstrap": bootstrap_p_value(differences),
                    "n_bootstrap": len(differences),
                }
            )
        table = pd.DataFrame(rows)
        table["p_holm"] = holm(table["p_bootstrap"].to_numpy())
        table["significant"] = table["p_holm"] < HOLM_ALPHA
        tables.append(table)
    return pd.concat(tables, ignore_index=True)


def rank_scope(
    scope: str,
    scores: pd.DataFrame,
    rng: np.random.Generator,
    n_bootstrap: int,
    tolerance: float,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """The ranking table and the pairwise differences for the tasks in `scores`"""
    values = scores.to_numpy()
    levels = tie_levels(values, tolerance)
    informative = (levels != levels[:, :1]).any(
        axis=1
    )  # a task where all candidates tie cannot separate them
    tied_tasks = int((np.diff(np.sort(levels, axis=1), axis=1) == 0).any(axis=1).sum())
    logger.info(
        "Scope %s: %d tasks, %d candidates, %d tasks with tied scores, %d tasks where all tie",
        scope,
        *values.shape,
        tied_tasks,
        (~informative).sum(),
    )
    if not informative.any():
        raise click.ClickException(
            f"Scope {scope}: no task separates the candidates, nothing to rank."
        )
    clusters = pd.factorize(scores.index.get_level_values(CLUSTER_LEVEL))[0]
    strengths = fit_plackett_luce(levels[informative], rng)
    boot_strengths, boot_means = bootstrap_datasets(
        values, levels, informative, clusters, rng, n_bootstrap
    )
    low, high = np.percentile(boot_strengths, CI_PERCENTILES, axis=0)
    candidates = list(scores.columns)
    mean_score = values.mean(axis=0)
    ranking = pd.DataFrame(
        {
            "scope": scope,
            CANDIDATE: candidates,
            "n_tasks": len(values),
            "n_informative": int(informative.sum()),
            METRIC_MEAN: mean_score,
            "mean_rank": scores.rank(axis=1, ascending=False).mean().to_numpy(),
            METRIC_STRENGTH: strengths,
            "pl_ci_low": low,
            "pl_ci_high": high,
            "pl_weight": np.exp(strengths) / np.exp(strengths).sum(),
        }
    )
    pairwise = pair_differences(
        candidates,
        {METRIC_STRENGTH: strengths, METRIC_MEAN: mean_score},
        {METRIC_STRENGTH: boot_strengths, METRIC_MEAN: boot_means},
    ).assign(scope=scope)
    return ranking, pairwise


def rank_scopes(
    scores: pd.DataFrame,
    score_type: str,
    rng: np.random.Generator,
    n_bootstrap: int,
    tolerance: float,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Step 4: the ranking and pairwise tables of one score. One scale across the schemas, plus one fit per schema
    as a check: differing orders are a finding."""
    scopes = {
        SCOPE_ALL: scores,
        **{schema: group for schema, group in scores.groupby(level="schema")},
    }
    results = [
        rank_scope(scope, group, rng, n_bootstrap, tolerance)
        for scope, group in scopes.items()
    ]
    ranking, pairwise = (
        pd.concat(tables, ignore_index=True).assign(**{SCORE_TYPE: score_type})
        for tables in zip(*results)
    )
    return ranking, pairwise


def pairwise_wins(scores: pd.DataFrame, tolerance: float) -> pd.DataFrame:
    """Share of tasks where the row candidate scores higher than the column candidate by more than the tolerance"""
    wins = {
        a: {b: (scores[a] - scores[b] > tolerance).mean() for b in scores.columns}
        for a in scores.columns
    }
    return pd.DataFrame(wins).T


def structure_breakdown(scorecards: pd.DataFrame) -> pd.DataFrame:
    """Step 5: where the structure score comes from, per candidate and schema (and over both)"""
    frame = pd.concat(
        [scorecards, scorecards.assign(schema=SCOPE_ALL)], ignore_index=True
    )
    parsed = frame[frame["parseable"] == 1]
    by = [CANDIDATE, "schema"]
    table = pd.DataFrame(
        {
            "n_tasks": frame.groupby(by).size(),
            "parse_rate": frame.groupby(by)["parseable"].mean(),
            "cor_mean": frame.groupby(by)["cor"].mean(),
            "cor_given_parsed": parsed.groupby(by)["cor"].mean(),
            "sim_str_mean": frame.groupby(by)["sim_str"].mean(),
            "sim_str_given_parsed": parsed.groupby(by)["sim_str"].mean(),
            "score_str_mean": frame.groupby(by)[SCORE_STR].mean(),
        }
    )
    if PLACEHOLDERS in scorecards.columns:
        flagged = parsed.assign(flag=parsed[PLACEHOLDERS] > 0)
        table["share_with_placeholders"] = flagged.groupby(by)["flag"].mean()
        table["cor_with_placeholders"] = (
            flagged[flagged["flag"]].groupby(by)["cor"].mean()
        )
        table["cor_without_placeholders"] = (
            flagged[~flagged["flag"]].groupby(by)["cor"].mean()
        )
    else:
        logger.warning(
            "Scorecards have no %s column (written by a newer `score_tasks`): placeholder check skipped",
            PLACEHOLDERS,
        )
    return table.reset_index().sort_values(["schema", CANDIDATE])


def significant_text(pairwise: pd.DataFrame, metric: str) -> str:
    """Pairs whose difference is significant after Holm, as `a > b`"""
    rows = pairwise[(pairwise["metric"] == metric) & pairwise["significant"]]
    pairs = [
        (r.candidate_a, r.candidate_b) if r.diff > 0 else (r.candidate_b, r.candidate_a)
        for r in rows.itertuples()
    ]
    return ", ".join(f"{a} > {b}" for a, b in pairs) or "none"


def report(ranking, pairwise, scores_by_type, breakdown, tolerance):
    logger.info("Ranking follows on stdout")
    for score_type, scores in scores_by_type.items():
        print(
            f"== {score_type}: Plackett-Luce ranking (log-strengths, 95% bootstrap interval over datasets) =="
        )
        table = ranking[ranking[SCORE_TYPE] == score_type].drop(columns=SCORE_TYPE)
        print(
            table.sort_values(["scope", METRIC_STRENGTH], ascending=[True, False])
            .round(3)
            .to_string(index=False)
        )
        print(f"-- {score_type}: significant differences (Holm {HOLM_ALPHA}) --")
        for scope, group in pairwise[pairwise[SCORE_TYPE] == score_type].groupby(
            "scope", sort=False
        ):
            print(
                f"{scope}: PL strength: {significant_text(group, METRIC_STRENGTH)}; "
                f"mean score: {significant_text(group, METRIC_MEAN)}"
            )
        print(
            f"-- {score_type}: share of tasks where the row candidate beats the column candidate "
            f"by more than {tolerance} (all tasks) --"
        )
        print(pairwise_wins(scores, tolerance).round(2).to_string())
    print("== structure breakdown ==")
    print(breakdown.round(3).to_string(index=False))


# CLI
# ---


@click.command()
@click.argument(
    "scorecard_csvs",
    nargs=-1,
    required=True,
    type=click.Path(exists=True, dir_okay=False),
)
@click.option(
    "--output_dir",
    required=True,
    type=click.Path(file_okay=False),
    help=f"Where to write {RANKING_CSV}, {PAIRWISE_CSV} and {BREAKDOWN_CSV}.",
)
@click.option(
    "--n_bootstrap",
    default=N_BOOTSTRAP,
    show_default=True,
    help="Dataset resamples for the intervals.",
)
@click.option(
    "--tie_tolerance",
    default=TIE_TOLERANCE,
    show_default=True,
    help="Scores that differ by at most this count as tied. 0: only equal scores tie.",
)
@click.option(
    "--seed",
    default=SEED,
    show_default=True,
    help="Seed of the tie breaking and the bootstrap.",
)
@click.option(
    "--verbose",
    "-v",
    count=True,
    help="Log intermediate statistics too (DEBUG instead of INFO).",
)
def main(scorecard_csvs, output_dir, n_bootstrap, tie_tolerance, seed, verbose):
    """Ranks the candidates of the given scorecard CSVs with a Plackett-Luce model."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    Path(output_dir).mkdir(exist_ok=True, parents=True)
    rng = np.random.default_rng(seed)

    scorecards = load_scorecards(scorecard_csvs)
    check_scorecards(scorecards)
    check_bootstrap_resolution(n_bootstrap, scorecards[CANDIDATE].nunique())
    scores_by_type = {
        score_type: pivot_scores(scorecards, score_type) for score_type in SCORES
    }
    results = [
        rank_scopes(scores, score_type, rng, n_bootstrap, tie_tolerance)
        for score_type, scores in scores_by_type.items()
    ]
    ranking, pairwise = (
        pd.concat(tables, ignore_index=True) for tables in zip(*results)
    )
    breakdown = structure_breakdown(scorecards)
    ranking.to_csv(Path(output_dir) / RANKING_CSV, index=False)
    pairwise.to_csv(Path(output_dir) / PAIRWISE_CSV, index=False)
    breakdown.to_csv(Path(output_dir) / BREAKDOWN_CSV, index=False)
    report(ranking, pairwise, scores_by_type, breakdown, tie_tolerance)
    logger.info("Done")


if __name__ == "__main__":
    main()
