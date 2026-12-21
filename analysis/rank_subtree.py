"""
Ranks candidate systems by their subtree similarity (see `subtree_similarity`), in the way `rank_candidates` ranks
the scorecards: one ranking of the candidates per task, a Plackett-Luce strength per candidate, a bootstrap over
datasets, paired pairwise differences with Holm. Ties, uncertainty and the pairwise tables are those of
`rank_candidates` (its functions are reused, see its docstring).

What is ranked. One ranking per representation (prompt, text, leaf), alignment mode (lenient, strict) and metric:
    f1       recall and precision of the subtree pairs: does the candidate cover the ground truth and add nothing
             that the ground truth lacks (hallucinated units and units under a path the ground truth lacks score 0)
    recall   the ground-truth side only, comparable with the semantic scores of the scorecard
Precision alone is not ranked: an output that abstains on everything has no precision (undefined) and would win it.
It is reported as a mean over the tasks where it is defined, in `subtree_descriptive.csv`. An unparseable output
scores 0 on every metric (as in the scorecard), so the parse rate enters through the tasks. The Holm correction is
applied within each ranking (score type and scope), not across the rankings: read the many rankings as a robustness
check of one question, not as many tests.

Separation. The representation to trust is the one that discriminates, so the null evaluation of every candidate
(`<prefix>.separation.csv`) is pooled here: per schema and representation, the mean similarity of the true pairs and
of the null pairs, weighted by the number of units, the gap, and the AUC. A ranking by a representation with a
small gap or an AUC near 0.5 says little.

Outputs (`--output_dir`):
    subtree_ranking.csv       ranking per score type (`<representation>.<mode>.<metric>`) and scope (all, dwc, eml)
    subtree_pairwise.csv      pairwise differences of PL strengths and mean scores with interval, p, Holm
    subtree_descriptive.csv   per candidate, schema, representation: parse rate and the mean metrics of both modes
    subtree_separation.csv    separation per candidate, and pooled over the candidates (candidate `all`)

Run (the CSVs of every candidate, written by `subtree_similarity`):
    python3 -m analysis.rank_subtree --tasks_csv=<a.tasks.csv> ... --separation_csv=<a.separation.csv> ... --output_dir=<dir>
"""

import logging
from pathlib import Path

import click
import numpy as np
import pandas as pd

from .rank_candidates import (
    CANDIDATE,
    HOLM_ALPHA,
    LOG_DATE_FORMAT,
    LOG_FORMAT,
    METRIC_MEAN,
    METRIC_STRENGTH,
    N_BOOTSTRAP,
    SCOPE_ALL,
    SCORE_TYPE,
    SEED,
    TASK_KEY,
    TIE_TOLERANCE,
    check_bootstrap_resolution,
    pairwise_wins,
    pivot_scores,
    rank_scopes,
    significant_text,
)

# Config
# ------

REPRESENTATION = "representation"
SCORE_TYPE_SEPARATOR = "."
METRIC_F1, METRIC_RECALL, METRIC_PRECISION = "f1", "recall", "precision"
RANKED_METRICS = [METRIC_F1, METRIC_RECALL]
FILES = {
    "ranking": "subtree_ranking.csv",
    "pairwise": "subtree_pairwise.csv",
    "descriptive": "subtree_descriptive.csv",
    "separation": "subtree_separation.csv",
}
POOLED = "all"  # the `candidate` of the separation rows pooled over the candidates

logger = logging.getLogger(__name__)

# Steps
# -----


def load_tasks(tasks_csvs: tuple[str, ...]) -> pd.DataFrame:
    """Step 1: stack the task tables of all candidates"""
    logger.info("Step 1: loading %d task files", len(tasks_csvs))
    return pd.concat(map(pd.read_csv, tasks_csvs), ignore_index=True)


def check_tasks(tasks: pd.DataFrame):
    """Step 2: every candidate must cover the same tasks, once per representation"""
    logger.info("Step 2: checking that all candidates cover the same tasks")
    if tasks[CANDIDATE].nunique() < 2:
        raise click.UsageError(
            "Ranking needs the task tables of at least two candidates."
        )
    repeated = tasks.duplicated([CANDIDATE, *TASK_KEY, REPRESENTATION]).sum()
    if repeated:
        raise click.ClickException(
            f"{repeated} (candidate, schema, case_id, representation) rows occur more than once."
        )
    shared = set.intersection(
        *(set(zip(g["schema"], g["case_id"])) for _, g in tasks.groupby(CANDIDATE))
    )
    outside = {
        c: len(set(zip(g["schema"], g["case_id"])) - shared)
        for c, g in tasks.groupby(CANDIDATE)
    }
    if any(outside.values()):
        raise click.ClickException(
            f"Candidates cover different tasks. Tasks outside the shared {len(shared)}: {outside}"
        )


def metric_columns(tasks: pd.DataFrame, metrics: list[str]) -> dict[str, str]:
    """Score type -> column, for every representation x mode x metric. Modes are read from the `<mode>_f1` columns."""
    modes = [
        c.removesuffix(f"_{METRIC_F1}")
        for c in tasks.columns
        if c.endswith(f"_{METRIC_F1}")
    ]
    return {
        f"{r}{SCORE_TYPE_SEPARATOR}{mode}{SCORE_TYPE_SEPARATOR}{metric}": (
            r,
            f"{mode}_{metric}",
        )
        for r in sorted(tasks[REPRESENTATION].unique())
        for mode in modes
        for metric in metrics
    }


def descriptive(tasks: pd.DataFrame) -> pd.DataFrame:
    """Parse rate and the mean metrics per candidate, schema (and over both) and representation. Precision is the
    mean over the tasks where it is defined (an output that abstained on everything has none)."""
    frame = pd.concat([tasks, tasks.assign(schema=SCOPE_ALL)], ignore_index=True)
    by = [CANDIDATE, "schema", REPRESENTATION]
    metrics = [
        c
        for c in tasks.columns
        if c.endswith((f"_{METRIC_F1}", f"_{METRIC_RECALL}", f"_{METRIC_PRECISION}"))
    ]
    table = frame.groupby(by)[
        ["parseable", "n_gt_units", "n_cons_units", *metrics]
    ].mean()
    undefined = (
        frame[frame["parseable"] == 1]
        .assign(
            undefined=lambda d: (
                d[[c for c in metrics if c.endswith(METRIC_PRECISION)]]
                .isna()
                .any(axis=1)
            )
        )
        .groupby(by)["undefined"]
        .mean()
    )
    table["share_without_precision"] = undefined
    table.insert(0, "n_tasks", frame.groupby(by).size())
    return table.reset_index().sort_values(["schema", REPRESENTATION, CANDIDATE])


def pooled_separation(separation: pd.DataFrame) -> pd.DataFrame:
    """Separation per candidate, and pooled over the candidates, weighted by the number of units"""
    pooled = []
    for (schema, representation), g in separation[separation["n_units"] > 0].groupby(
        ["schema", REPRESENTATION]
    ):
        w = g["n_units"].to_numpy()
        mean = lambda column: float(np.average(g[column], weights=w))  # noqa: E731
        pooled.append(
            {
                CANDIDATE: POOLED,
                "schema": schema,
                REPRESENTATION: representation,
                "n_units": int(w.sum()),
                "mean_true": mean("mean_true"),
                "mean_null": mean("mean_null"),
                "gap": mean("mean_true") - mean("mean_null"),
                "auc": mean("auc"),
            }
        )
    return pd.concat([separation, pd.DataFrame(pooled)], ignore_index=True)


def report(ranking, pairwise, scores_by_type, separation, descriptive_table, tolerance):
    logger.info("Ranking follows on stdout")
    print(
        "== separation of true pairs from null pairs, pooled over the candidates (decides which representation to trust) =="
    )
    print(
        separation[separation[CANDIDATE] == POOLED]
        .drop(columns=CANDIDATE)
        .round(3)
        .to_string(index=False)
    )
    print("== descriptive means over all tasks (precision where defined) ==")
    shown = descriptive_table[descriptive_table["schema"] == SCOPE_ALL]
    print(
        shown.filter(
            regex=f"^(candidate|{REPRESENTATION}|parseable|n_cons_units|lenient_|share_)"
        )
        .round(3)
        .to_string(index=False)
    )
    for score_type, scores in scores_by_type.items():
        print(
            f"== {score_type}: Plackett-Luce ranking (log-strengths, 95% bootstrap interval over datasets) =="
        )
        table = ranking[
            (ranking[SCORE_TYPE] == score_type) & (ranking["scope"] == SCOPE_ALL)
        ]
        print(
            table.drop(columns=[SCORE_TYPE, "scope"])
            .sort_values(METRIC_STRENGTH, ascending=False)
            .round(3)
            .to_string(index=False)
        )
        for scope, group in pairwise[pairwise[SCORE_TYPE] == score_type].groupby(
            "scope", sort=False
        ):
            print(
                f"{scope}: PL strength: {significant_text(group, METRIC_STRENGTH)}; "
                f"mean score: {significant_text(group, METRIC_MEAN)}  (Holm {HOLM_ALPHA})"
            )
        print(
            f"share of tasks where the row beats the column by more than {tolerance}:"
        )
        print(pairwise_wins(scores, tolerance).round(2).to_string())


# CLI
# ---


@click.command()
@click.option(
    "--tasks_csv",
    "tasks_csvs",
    multiple=True,
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Task table of a candidate (`<prefix>.tasks.csv`). Repeat for every candidate.",
)
@click.option(
    "--separation_csv",
    "separation_csvs",
    multiple=True,
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Separation table of a candidate (`<prefix>.separation.csv`). Repeat for every candidate.",
)
@click.option(
    "--output_dir",
    required=True,
    type=click.Path(file_okay=False),
    help=f"Where to write {', '.join(FILES.values())}.",
)
@click.option(
    "--metric",
    "metrics",
    multiple=True,
    type=click.Choice(RANKED_METRICS),
    default=RANKED_METRICS,
    show_default=True,
    help="Metrics to rank. Repeat for several.",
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
def main(
    tasks_csvs,
    separation_csvs,
    output_dir,
    metrics,
    n_bootstrap,
    tie_tolerance,
    seed,
    verbose,
):
    """Ranks the candidates by subtree similarity with a Plackett-Luce model, and pools the null separation."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    Path(output_dir).mkdir(exist_ok=True, parents=True)
    rng = np.random.default_rng(seed)

    tasks = load_tasks(tasks_csvs)
    check_tasks(tasks)
    check_bootstrap_resolution(n_bootstrap, tasks[CANDIDATE].nunique())
    columns = metric_columns(tasks, list(metrics))
    logger.info(
        "Step 3: ranking %d score types (representation x mode x metric), each over all tasks and per schema",
        len(columns),
    )
    scores_by_type = {
        score_type: pivot_scores(tasks[tasks[REPRESENTATION] == r], column)
        for score_type, (r, column) in columns.items()
    }
    results = [
        rank_scopes(scores, score_type, rng, n_bootstrap, tie_tolerance)
        for score_type, scores in scores_by_type.items()
    ]
    ranking, pairwise = (
        pd.concat(tables, ignore_index=True) for tables in zip(*results)
    )
    separation = pooled_separation(
        pd.concat(map(pd.read_csv, separation_csvs), ignore_index=True)
    )
    descriptive_table = descriptive(tasks)
    for name, table in (
        ("ranking", ranking),
        ("pairwise", pairwise),
        ("descriptive", descriptive_table),
        ("separation", separation),
    ):
        table.to_csv(Path(output_dir) / FILES[name], index=False)
    report(
        ranking, pairwise, scores_by_type, separation, descriptive_table, tie_tolerance
    )
    logger.info("Done")


if __name__ == "__main__":
    main()
