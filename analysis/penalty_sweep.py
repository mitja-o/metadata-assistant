"""
Sensitivity of the candidate ranking to a penalty for wrong answers (lambda).

`score_tasks` scores an abstained or omitted entry 0 and every answer at least ~0.5 (unrelated text has cosine 0,
which maps to 0.5), so guessing is rewarded over admitting ignorance. Here the answered entries are rescored as
    entry = s - lambda * (1 - s)  =  (1 + lambda) * s - lambda        (s = sem_sim in [0, 1])
while abstained and omitted entries stay 0. An answer beats abstaining only if s > lambda / (1 + lambda):
lambda = 1 puts that break-even at 0.5 (unrelated text), lambda = 2 at 0.67. No chance baseline is estimated:
lambda states how related an answer must be to count as better than silence, and the sweep shows whether the
ranking depends on it.

Per task, sem_t and sem_a are the means of the rescored in-scope entries. Two scores change with lambda:
    semantics_score = parseable * mean(sem_t, sem_a)
    score           = parseable * cor * mean(sim_str, sem_t, sem_a)       (a component without entries is skipped)
`syntax_score` (parseable * cor * sim_str) does not depend on lambda: it is ranked once. `sim_str`, `parseable` and
`cor` come unchanged from the scorecards. Scores can turn negative; the Plackett-Luce fit only uses the order of
the scores, so they are not clipped. For lambda = 0 the scores must equal the scorecards' scores: this is checked.

Needs the outputs of `score_tasks` of every candidate (scorecard CSVs and node CSVs, matched by `candidate`):
    python3 -m analysis.penalty_sweep \\
        --scorecard_csv=<a.csv> --scorecard_csv=<b.csv> ... --nodes_csv=<a.nodes.csv> --nodes_csv=<b.nodes.csv> ... \\
        --output_dir=<dir> [--lambdas=0,0.5,1,1.5,2]
Writes `penalty_sweep.csv` (ranking per score type, lambda and scope; the lambda of the syntax rows is empty) and
`penalty_pairwise.csv` (paired differences between the candidates, with the Holm-corrected bootstrap p-values of
`rank_candidates`, per score type, lambda and scope). Ties within `--tie_tolerance` and the bootstrap over datasets
are as in `rank_candidates`. and `answered_similarity.csv` (how the similarity of the
answered entries is distributed, per candidate).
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
    SCORE,
    SCORE_TYPE,
    SCORES,
    SEED,
    SEMANTICS_SCORE,
    SYNTAX_SCORE,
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

DEFAULT_LAMBDAS = "0,0.5,1,1.5,2"
SWEEP_CSV, PAIRWISE_CSV, DISTRIBUTION_CSV = (
    "penalty_sweep.csv",
    "penalty_pairwise.csv",
    "answered_similarity.csv",
)
LAMBDA = "lambda"
ENTRY_KEY = [CANDIDATE, *TASK_KEY]
# values of the `feature`, `status` and `in_scope` columns that `score_tasks` writes
FEATURE_TEXT, FEATURE_ATTRIBUTES = "text", "attributes"
STATUS_ANSWERED = "answered"
# the semantic components of the scorecard, by the feature they average
COMPONENT_OF_FEATURE = {FEATURE_TEXT: "sem_t", FEATURE_ATTRIBUTES: "sem_a"}
SCORE_COMPONENTS = ["sim_str", "sem_t", "sem_a"]
SEMANTIC_COMPONENTS = ["sem_t", "sem_a"]
SIM = "sem_sim"
SIM_QUANTILES = [0.05, 0.25, 0.5, 0.75, 0.95]
SIM_BINS = np.linspace(0, 1, 11)  # deciles of the similarity range
LAMBDA_TOLERANCE = 1e-9
LAMBDA_SCORES = [SCORE, SEMANTICS_SCORE]  # the scores that change with lambda

logger = logging.getLogger(__name__)

# Steps
# -----


def parse_lambdas(text: str) -> list[float]:
    lambdas = sorted({float(part) for part in text.split(",")})
    if any(value < 0 for value in lambdas):
        raise click.BadParameter("lambda must not be negative")
    return lambdas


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


def entry_values(nodes: pd.DataFrame, penalty: float) -> pd.Series:
    """Step 2: an answered entry scores (1 + lambda) * s - lambda, an abstained or omitted one 0"""
    answered = nodes["status"] == STATUS_ANSWERED
    return (nodes[SIM] * (1 + penalty) - penalty).where(answered, 0.0)


def penalised_scorecards(
    scorecards: pd.DataFrame, nodes: pd.DataFrame, penalty: float
) -> pd.DataFrame:
    """Step 3: the scorecards with sem_t, sem_a and score recomputed for one lambda"""
    entries = nodes.assign(value=entry_values(nodes, penalty))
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
    rescored[SEMANTICS_SCORE] = rescored["parseable"] * rescored[
        SEMANTIC_COMPONENTS
    ].mean(axis=1, skipna=True)
    rescored[SCORE] = (
        rescored["parseable"]
        * rescored["cor"]
        * rescored[SCORE_COMPONENTS].mean(axis=1, skipna=True)
    )
    return rescored


def check_zero_penalty(scorecards: pd.DataFrame, rescored: pd.DataFrame):
    """lambda = 0 must give back the scorecards' own scores, otherwise the rescoring itself is wrong"""
    for column in SCORES:
        original, again = (
            frame.set_index(ENTRY_KEY)[column] for frame in (scorecards, rescored)
        )
        # equal_nan: a task without semantic entries has no semantics_score in either
        worst = np.nanmax(
            np.abs(original - again.reindex(original.index)).to_numpy(), initial=0.0
        )
        mismatched_nan = (original.isna() != again.reindex(original.index).isna()).sum()
        if not worst <= LAMBDA_TOLERANCE or mismatched_nan:
            raise click.ClickException(
                f"lambda = 0 does not reproduce the scorecard {column} (max difference {worst:.3g}, "
                f"{mismatched_nan} NaN mismatches)."
            )
    logger.info("Check passed: lambda = 0 reproduces the scorecard scores %s", SCORES)


def rank_for_lambda(
    rescored: pd.DataFrame,
    penalty: float,
    rng: np.random.Generator,
    n_bootstrap: int,
    tolerance: float,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Step 4: Plackett-Luce ranking and pairwise differences over all tasks and per schema, as in
    `rank_candidates`, for the scores that depend on lambda"""
    results = [
        rank_scopes(pivot_scores(rescored, column), column, rng, n_bootstrap, tolerance)
        for column in LAMBDA_SCORES
    ]
    return tuple(
        pd.concat(tables, ignore_index=True).assign(**{LAMBDA: penalty})
        for tables in zip(*results)
    )


def rank_syntax(
    scorecards: pd.DataFrame,
    rng: np.random.Generator,
    n_bootstrap: int,
    tolerance: float,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Step 4b: the syntax ranking does not depend on lambda: computed once, with an empty lambda"""
    tables = rank_scopes(
        pivot_scores(scorecards, SYNTAX_SCORE),
        SYNTAX_SCORE,
        rng,
        n_bootstrap,
        tolerance,
    )
    return tuple(table.assign(**{LAMBDA: np.nan}) for table in tables)


def answered_similarity(nodes: pd.DataFrame, lambdas: list[float]) -> pd.DataFrame:
    """Step 5: where the similarity of the answered entries lies, to choose a lambda by eye"""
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
    for penalty in lambdas:
        breakeven = penalty / (1 + penalty)
        summary[f"share_below_{breakeven:.2f}"] = groups.apply(
            lambda s, b=breakeven: (s < b).mean()
        )
    return summary.reset_index()


def report(sweep: pd.DataFrame, pairwise: pd.DataFrame, distribution: pd.DataFrame):
    """Reporting: candidate order per lambda for each score, the significant differences, the similarity distributions"""
    logger.info("Summary follows on stdout")
    for score_type in LAMBDA_SCORES:
        for scope, group in sweep[sweep[SCORE_TYPE] == score_type].groupby(
            "scope", sort=False
        ):
            print(
                f"-- {score_type}, {scope}: mean score / PL log-strength per lambda --"
            )
            print(
                group.pivot(index=CANDIDATE, columns=LAMBDA, values="mean_score").round(
                    3
                )
            )
            strength = group.pivot(
                index=CANDIDATE, columns=LAMBDA, values="pl_log_strength"
            )
            print(strength.round(3))
            orders = {
                p: " > ".join(strength[p].sort_values(ascending=False).index)
                for p in strength
            }
            print(
                "order per lambda:",
                *(f"  lambda={p:g}: {o}" for p, o in orders.items()),
                sep="\n",
            )
            print("order stable across lambda:", len(set(orders.values())) == 1)
            tasks = group.drop_duplicates(LAMBDA).set_index(LAMBDA)["n_informative"]
            print("informative tasks per lambda:", tasks.astype(int).to_dict())
            selected = pairwise[
                (pairwise[SCORE_TYPE] == score_type) & (pairwise["scope"] == scope)
            ]
            print("significant PL strength differences (Holm), per lambda:")
            for penalty, rows in selected.groupby(LAMBDA):
                print(
                    f"  lambda={penalty:g}: {significant_text(rows, METRIC_STRENGTH)}"
                )
    for scope, group in sweep[sweep[SCORE_TYPE] == SYNTAX_SCORE].groupby(
        "scope", sort=False
    ):
        print(
            f"-- {SYNTAX_SCORE}, {scope} (no lambda): mean score, PL log-strength, interval --"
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
            (pairwise[SCORE_TYPE] == SYNTAX_SCORE) & (pairwise["scope"] == scope)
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
    "--lambdas",
    default=DEFAULT_LAMBDAS,
    show_default=True,
    help="Comma-separated penalties. 0 is always added: it is the check against the scorecards.",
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
    lambdas,
    n_bootstrap,
    tie_tolerance,
    seed,
    verbose,
):
    """Reranks the candidates under a range of penalties for wrong answers."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    Path(output_dir).mkdir(exist_ok=True, parents=True)
    penalties = sorted({0.0, *parse_lambdas(lambdas)})
    scorecards, nodes = load_tables(scorecard_csvs, nodes_csvs)
    check_bootstrap_resolution(n_bootstrap, scorecards[CANDIDATE].nunique())

    logger.info("Steps 2-4: rescoring and ranking for lambda in %s", penalties)
    rescored = {
        penalty: penalised_scorecards(scorecards, nodes, penalty)
        for penalty in penalties
    }
    check_zero_penalty(scorecards, rescored[0.0])
    rng = np.random.default_rng(seed)
    results = [
        rank_for_lambda(rescored[p], p, rng, n_bootstrap, tie_tolerance)
        for p in penalties
    ]
    results.append(rank_syntax(scorecards, rng, n_bootstrap, tie_tolerance))
    sweep, pairwise = (pd.concat(tables, ignore_index=True) for tables in zip(*results))
    distribution = answered_similarity(nodes, penalties)

    sweep.to_csv(Path(output_dir) / SWEEP_CSV, index=False)
    pairwise.to_csv(Path(output_dir) / PAIRWISE_CSV, index=False)
    distribution.to_csv(Path(output_dir) / DISTRIBUTION_CSV, index=False)
    report(sweep, pairwise, distribution)
    logger.info("Done")


if __name__ == "__main__":
    main()
