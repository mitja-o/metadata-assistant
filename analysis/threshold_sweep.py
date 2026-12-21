"""
Sensitivity of the candidate ranking to a threshold on the similarity of answered entries.

`score_tasks` scores an abstained or omitted entry 0 and every answer at least ~0.5 (unrelated text has cosine 0,
which maps to 0.5), so a guess earns credit. Here an answered entry keeps its similarity only from a threshold t on:
    entry = s if s >= t else 0        (s = sem_sim in [0, 1], t in [0, 1])
An answer below t earns 0, like an abstained or omitted entry. Abstained and omitted entries stay 0.
Decision: a hard cut, not a shift or a rescaling: the credit of an answer is its similarity, or nothing. The scores
stay on the 0 to 1 scale of the scorecards, so `--tie_tolerance` keeps its meaning at every t. Limitation: an entry
just under t loses all its credit and one just over keeps it, so the ranking can be sensitive to entries near t; read
the sweep over several t, not one. A wrong answer is never worse than silence: this sweep reduces the credit for
guesses, it does not reward abstaining (that is a separate treatment). No chance baseline is estimated: t states how
related an answer must be to earn credit, and the sweep shows whether the ranking depends on it.

Per task, sem_t and sem_a are the means of the rescored in-scope entries. One score changes with t:
    score_cont = parseable * mean(sem_t, sem_a)       (a component without entries is left out of the mean)
`score_str` (parseable * cor * sim_str) does not depend on t: it is ranked once. `sim_str`, `parseable` and
`cor` come unchanged from the scorecards. For t = 0 the scores must equal the scorecards' scores: this is checked.

Needs the outputs of `score_tasks` of every candidate (scorecard CSVs and node CSVs, matched by `candidate`):
    python3 -m analysis.threshold_sweep \\
        --scorecard_csv=<a.csv> --scorecard_csv=<b.csv> ... --nodes_csv=<a.nodes.csv> --nodes_csv=<b.nodes.csv> ... \\
        --output_dir=<dir> [--thresholds=0,0.25,0.5,0.75,0.9]
Writes `threshold_sweep.csv` (ranking per score type, threshold and scope; the threshold of the structure rows is empty)
and `threshold_pairwise.csv` (paired differences between the candidates, with the Holm-corrected bootstrap p-values of
`rank_candidates`, per score type, threshold and scope), and `answered_similarity.csv` (how the similarity of the
answered entries is distributed, per candidate). Ties within `--tie_tolerance` and the bootstrap over datasets
are as in `rank_candidates`.
"""

import logging
from pathlib import Path

import click
import numpy as np
import pandas as pd

from .rank_candidates import (
    CANDIDATE,
    LOG_DATE_FORMAT,
    LOG_FORMAT,
    METRIC_STRENGTH,
    N_BOOTSTRAP,
    SCORE_CONT,
    SCORE_STR,
    SCORE_TYPE,
    SCORES,
    SEED,
    TASK_KEY,
    TIE_TOLERANCE,
    check_bootstrap_resolution,
    check_scorecards,
    pivot_scores,
    rank_scopes,
    significant_text,
)

# Config
# ------

DEFAULT_THRESHOLDS = "0,0.25,0.5,0.75,0.9"
SWEEP_CSV, PAIRWISE_CSV, DISTRIBUTION_CSV = (
    "threshold_sweep.csv",
    "threshold_pairwise.csv",
    "answered_similarity.csv",
)
THRESHOLD = "threshold"
ENTRY_KEY = [CANDIDATE, *TASK_KEY]
# values of the `feature`, `status` and `in_scope` columns that `score_tasks` writes
FEATURE_TEXT, FEATURE_ATTRIBUTES = "text", "attributes"
STATUS_ANSWERED = "answered"
# the semantic components of the scorecard, by the feature they average
COMPONENT_OF_FEATURE = {FEATURE_TEXT: "sem_t", FEATURE_ATTRIBUTES: "sem_a"}
SEMANTIC_COMPONENTS = ["sem_t", "sem_a"]
SIM = "sem_sim"
SIM_QUANTILES = [0.05, 0.25, 0.5, 0.75, 0.95]
SIM_BINS = np.linspace(0, 1, 11)  # deciles of the similarity range
ZERO_TOLERANCE = 1e-9
THRESHOLD_SCORES = [SCORE_CONT]  # the scores that change with the threshold

logger = logging.getLogger(__name__)

# Steps
# -----


def parse_thresholds(text: str) -> list[float]:
    thresholds = sorted({float(part) for part in text.split(",")})
    if any(not 0 <= value <= 1 for value in thresholds):
        raise click.BadParameter("a threshold must lie in [0, 1]")
    return thresholds


def load_tables(
    scorecard_csvs: tuple[str, ...], nodes_csvs: tuple[str, ...]
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Step 1: stack the files of all candidates; only the in-scope entries count"""
    logger.info(
        "Step 1: loading %d scorecard and %d node files",
        len(scorecard_csvs),
        len(nodes_csvs),
    )
    scorecards = pd.concat(map(pd.read_csv, scorecard_csvs), ignore_index=True)
    nodes = pd.concat(map(pd.read_csv, nodes_csvs), ignore_index=True)
    nodes = nodes[nodes["in_scope"].astype(bool)]
    if set(scorecards[CANDIDATE]) != set(nodes[CANDIDATE]):
        raise click.UsageError(
            f"Candidates differ: scorecards {sorted(scorecards[CANDIDATE].unique())}, "
            f"nodes {sorted(nodes[CANDIDATE].unique())}."
        )
    check_scorecards(scorecards)
    logger.debug("%d in-scope entries, %d scorecard rows", len(nodes), len(scorecards))
    return scorecards, nodes


def entry_values(nodes: pd.DataFrame, threshold: float) -> pd.Series:
    """Step 2: an answered entry keeps its similarity s if s >= t, else 0; an abstained or omitted one is 0"""
    kept = (nodes["status"] == STATUS_ANSWERED) & (nodes[SIM] >= threshold)
    return nodes[SIM].where(kept, 0.0)


def thresholded_scorecards(
    scorecards: pd.DataFrame, nodes: pd.DataFrame, threshold: float
) -> pd.DataFrame:
    """Step 3: the scorecards with sem_t, sem_a and score_cont recomputed for one threshold"""
    entries = nodes.assign(value=entry_values(nodes, threshold))
    components = (
        entries.groupby([*ENTRY_KEY, "feature"])["value"]
        .mean()
        .unstack("feature")
        .rename(columns=COMPONENT_OF_FEATURE)
    )
    rescored = scorecards.drop(columns=list(COMPONENT_OF_FEATURE.values())).merge(
        components.reindex(columns=list(COMPONENT_OF_FEATURE.values())).reset_index(),
        on=ENTRY_KEY,
        how="left",
    )
    # NaN components (no entries of that feature) are skipped by the mean, like `list_avg` in `score_tasks`
    rescored[SCORE_CONT] = rescored["parseable"] * rescored[SEMANTIC_COMPONENTS].mean(
        axis=1, skipna=True
    )
    return rescored


def check_zero_threshold(scorecards: pd.DataFrame, rescored: pd.DataFrame):
    """t = 0 must give back the scorecards' own scores, otherwise the rescoring itself is wrong"""
    for column in SCORES:
        original, again = (
            frame.set_index(ENTRY_KEY)[column] for frame in (scorecards, rescored)
        )
        # equal_nan: a task without content entries has no score_cont in either
        worst = np.nanmax(
            np.abs(original - again.reindex(original.index)).to_numpy(), initial=0.0
        )
        mismatched_nan = (original.isna() != again.reindex(original.index).isna()).sum()
        if not worst <= ZERO_TOLERANCE or mismatched_nan:
            raise click.ClickException(
                f"t = 0 does not reproduce the scorecard {column} (max difference {worst:.3g}, "
                f"{mismatched_nan} NaN mismatches)."
            )
    logger.info("Check passed: t = 0 reproduces the scorecard scores %s", SCORES)


def rank_for_threshold(
    rescored: pd.DataFrame,
    threshold: float,
    rng: np.random.Generator,
    n_bootstrap: int,
    tolerance: float,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Step 4: Plackett-Luce ranking and pairwise differences over all tasks and per schema, as in
    `rank_candidates`, for the scores that depend on the threshold"""
    results = [
        rank_scopes(pivot_scores(rescored, column), column, rng, n_bootstrap, tolerance)
        for column in THRESHOLD_SCORES
    ]
    return tuple(
        pd.concat(tables, ignore_index=True).assign(**{THRESHOLD: threshold})
        for tables in zip(*results)
    )


def rank_structure(
    scorecards: pd.DataFrame,
    rng: np.random.Generator,
    n_bootstrap: int,
    tolerance: float,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Step 4b: the structure ranking does not depend on the threshold: computed once, with an empty threshold"""
    tables = rank_scopes(
        pivot_scores(scorecards, SCORE_STR), SCORE_STR, rng, n_bootstrap, tolerance
    )
    return tuple(table.assign(**{THRESHOLD: np.nan}) for table in tables)


def answered_similarity(nodes: pd.DataFrame, thresholds: list[float]) -> pd.DataFrame:
    """Step 5: where the similarity of the answered entries lies, to choose a threshold by eye"""
    answered = nodes[nodes["status"] == STATUS_ANSWERED]
    groups = answered.groupby([CANDIDATE, "schema"])[SIM]
    summary = (
        groups.quantile(SIM_QUANTILES)
        .unstack()
        .rename(columns=lambda q: f"q{int(q * 100):02d}")
    )
    summary["n_answered"] = groups.size()
    summary["share_of_entries"] = (
        groups.size() / nodes.groupby([CANDIDATE, "schema"]).size()
    )
    for threshold in thresholds:
        summary[f"share_below_{threshold:.2f}"] = groups.apply(
            lambda s, t=threshold: (s < t).mean()
        )
    return summary.reset_index()


def report(sweep: pd.DataFrame, pairwise: pd.DataFrame, distribution: pd.DataFrame):
    """Reporting: candidate order per threshold for each score, the significant differences, the similarity distributions"""
    logger.info("Summary follows on stdout")
    for score_type in THRESHOLD_SCORES:
        for scope, group in sweep[sweep[SCORE_TYPE] == score_type].groupby(
            "scope", sort=False
        ):
            print(
                f"-- {score_type}, {scope}: mean score / PL log-strength per threshold --"
            )
            print(
                group.pivot(
                    index=CANDIDATE, columns=THRESHOLD, values="mean_score"
                ).round(3)
            )
            strength = group.pivot(
                index=CANDIDATE, columns=THRESHOLD, values="pl_log_strength"
            )
            print(strength.round(3))
            orders = {
                p: " > ".join(strength[p].sort_values(ascending=False).index)
                for p in strength
            }
            print(
                "order per threshold:",
                *(f"  threshold={p:g}: {o}" for p, o in orders.items()),
                sep="\n",
            )
            print("order stable across thresholds:", len(set(orders.values())) == 1)
            tasks = group.drop_duplicates(THRESHOLD).set_index(THRESHOLD)[
                "n_informative"
            ]
            print("informative tasks per threshold:", tasks.astype(int).to_dict())
            selected = pairwise[
                (pairwise[SCORE_TYPE] == score_type) & (pairwise["scope"] == scope)
            ]
            print("significant PL strength differences (Holm), per threshold:")
            for threshold, rows in selected.groupby(THRESHOLD):
                print(
                    f"  threshold={threshold:g}: {significant_text(rows, METRIC_STRENGTH)}"
                )
    for scope, group in sweep[sweep[SCORE_TYPE] == SCORE_STR].groupby(
        "scope", sort=False
    ):
        print(
            f"-- {SCORE_STR}, {scope} (no threshold): mean score, PL log-strength, interval --"
        )
        print(
            group.set_index(CANDIDATE)[
                [
                    "mean_score",
                    "pl_log_strength",
                    "pl_ci_low",
                    "pl_ci_high",
                    "n_informative",
                ]
            ]
            .sort_values("pl_log_strength", ascending=False)
            .round(3)
        )
        rows = pairwise[
            (pairwise[SCORE_TYPE] == SCORE_STR) & (pairwise["scope"] == scope)
        ]
        print(
            "significant PL strength differences (Holm):",
            significant_text(rows, METRIC_STRENGTH),
        )
    print("-- similarity of answered entries --")
    print(distribution.round(3).to_string(index=False))


# CLI
# ---


@click.command()
@click.option(
    "--scorecard_csv",
    "scorecard_csvs",
    multiple=True,
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Scorecard of one candidate. Repeat per candidate.",
)
@click.option(
    "--nodes_csv",
    "nodes_csvs",
    multiple=True,
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Node comparisons of one candidate. Repeat.",
)
@click.option(
    "--output_dir",
    required=True,
    type=click.Path(file_okay=False),
    help="Where to write the results.",
)
@click.option(
    "--thresholds",
    default=DEFAULT_THRESHOLDS,
    show_default=True,
    help="Comma-separated thresholds in [0, 1]. 0 is always added: it is the check against the scorecards.",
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
    scorecard_csvs,
    nodes_csvs,
    output_dir,
    thresholds,
    n_bootstrap,
    tie_tolerance,
    seed,
    verbose,
):
    """Reranks the candidates under a range of thresholds on the similarity of answered entries."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    Path(output_dir).mkdir(exist_ok=True, parents=True)
    levels = sorted({0.0, *parse_thresholds(thresholds)})
    scorecards, nodes = load_tables(scorecard_csvs, nodes_csvs)
    check_bootstrap_resolution(n_bootstrap, scorecards[CANDIDATE].nunique())

    logger.info("Steps 2-4: rescoring and ranking for threshold in %s", levels)
    rescored = {
        level: thresholded_scorecards(scorecards, nodes, level) for level in levels
    }
    check_zero_threshold(scorecards, rescored[0.0])
    rng = np.random.default_rng(seed)
    results = [
        rank_for_threshold(rescored[t], t, rng, n_bootstrap, tie_tolerance)
        for t in levels
    ]
    results.append(rank_structure(scorecards, rng, n_bootstrap, tie_tolerance))
    sweep, pairwise = (pd.concat(tables, ignore_index=True) for tables in zip(*results))
    distribution = answered_similarity(nodes, levels)

    sweep.to_csv(Path(output_dir) / SWEEP_CSV, index=False)
    pairwise.to_csv(Path(output_dir) / PAIRWISE_CSV, index=False)
    distribution.to_csv(Path(output_dir) / DISTRIBUTION_CSV, index=False)
    report(sweep, pairwise, distribution)
    logger.info("Done")


if __name__ == "__main__":
    main()
