"""
Persistence of the candidate ranking over the thresholds of `threshold_sweep`.

Reads `threshold_sweep.csv` and `threshold_pairwise.csv` and shows whether the order of the candidates survives a
rising threshold. The baseline is the lowest threshold (0: the scorecards as they are). For the score type that
depends on the threshold (`score_cont`; `score_str` has none) and per scope:
    ranks      rank of every candidate per threshold (1 = best), by Plackett-Luce strength and by mean score
    summary    per candidate: rank at baseline, best and worst rank, number of distinct ranks, first threshold
               at which the rank differs from the baseline
    tau        Kendall's tau between the order at the baseline and at each threshold (1 = same order)
    pairs      for every pair of candidates: the order of the pair at each threshold, relative to the baseline
               order (a barcode: `>` as at baseline, `<` reversed, `*` significant after Holm)
Figures: a bump chart of the ranks per score type, and the pair barcode as a heatmap.

Decision: the mean score is a rank without tie-breaking. The Plackett-Luce strength breaks tied scores at random, so
two thresholds with identical scores can still give different strengths. Rank changes among candidates whose
strengths differ by about 0.1 or less are therefore noise; the `rank_mean` rows show whether a change is real.

Run:
    python3 -m analysis.threshold_persistence --input_dir=<dir of threshold_sweep.csv> [--focus=bl1] [--rank_by=pl_log_strength]
Writes `persistence_ranks.csv`, `persistence_summary.csv`, `persistence_tau.csv`, `persistence_pairs.csv`,
`persistence_bump_<score type>.png` and `persistence_pairs_<score type>.png` to --input_dir.
"""

import logging
from pathlib import Path

import click
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.colors import ListedColormap
from scipy.stats import kendalltau

from .rank_candidates import (
    CANDIDATE,
    LOG_DATE_FORMAT,
    LOG_FORMAT,
    METRIC_MEAN,
    METRIC_STRENGTH,
    SCORE_TYPE,
)
from .threshold_sweep import (
    PAIRWISE_CSV,
    SWEEP_CSV,
    THRESHOLD,
    THRESHOLD_SCORES,
)

# Config
# ------

SCOPE = "scope"
RANK_COLUMNS = {METRIC_STRENGTH: "rank_pl", METRIC_MEAN: "rank_mean"}
RANKS_CSV, SUMMARY_CSV, TAU_CSV, PAIRS_CSV = (
    f"persistence_{name}.csv" for name in ("ranks", "summary", "tau", "pairs")
)
BUMP_PNG, BARCODE_PNG = "persistence_bump_{}.png", "persistence_pairs_{}.png"
DEFAULT_FOCUS = "bl1"
# state of a pair at a threshold, relative to the baseline order: sign = same (+) or reversed (-), size 2 = significant
STATE_SYMBOL = {2: ">*", 1: ">", -1: "<", -2: "<*"}
STATE_COLOR = {
    -2: "#b35806",
    -1: "#fdb863",
    1: "#b2c8e8",
    2: "#2166ac",
}  # orange: reversed, blue: same
PANEL_WIDTH, PANEL_HEIGHT, ROW_HEIGHT, FOCUS_WIDTH, LINE_WIDTH, DPI = (
    4.2,
    3.6,
    0.32,
    3.5,
    1.6,
    200,
)
LABEL_SIZE, MARGIN_X = 8, 0.3
KEY = [SCORE_TYPE, SCOPE]

logger = logging.getLogger(__name__)

# Steps
# -----


def load_tables(input_dir: Path) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Step 1: the sweep and the pairwise differences of the scores that depend on the threshold"""
    sweep, pairwise = (
        pd.read_csv(input_dir / name) for name in (SWEEP_CSV, PAIRWISE_CSV)
    )
    keep = lambda frame: frame[
        frame[SCORE_TYPE].isin(THRESHOLD_SCORES) & frame[THRESHOLD].notna()
    ]  # noqa: E731
    return keep(sweep), keep(pairwise)


def add_ranks(sweep: pd.DataFrame) -> pd.DataFrame:
    """Step 2: rank per threshold within score type and scope, 1 = best"""
    ranked = sweep.copy()
    for metric, column in RANK_COLUMNS.items():
        ranked[column] = (
            ranked.groupby([*KEY, THRESHOLD])[metric]
            .rank(ascending=False, method="min")
            .astype(int)
        )
    return ranked


def wide_ranks(ranked: pd.DataFrame, column: str) -> pd.DataFrame:
    return ranked.pivot_table(index=[*KEY, CANDIDATE], columns=THRESHOLD, values=column)


def summarise(ranks: pd.DataFrame) -> pd.DataFrame:
    """Step 3: how far does each candidate's rank move away from the baseline"""
    baseline = ranks.iloc[:, 0]
    moved = ranks.ne(baseline, axis=0)
    return pd.DataFrame(
        {
            "rank_at_baseline": baseline,
            "rank_best": ranks.min(axis=1),
            "rank_worst": ranks.max(axis=1),
            "n_distinct_ranks": ranks.nunique(axis=1),
            "first_change_at": moved.idxmax(axis=1).where(moved.any(axis=1)),
        }
    )


def tau_against_baseline(ranks: pd.DataFrame) -> pd.DataFrame:
    """Step 4: Kendall's tau between the order at the baseline and at each threshold"""
    rows = {
        group: {
            t: kendalltau(frame.iloc[:, 0], frame[t]).statistic for t in frame.columns
        }
        for group, frame in ((g, f.droplevel(KEY)) for g, f in ranks.groupby(level=KEY))
    }
    return pd.DataFrame(rows).T.rename_axis(KEY)


def pair_states(pairwise: pd.DataFrame) -> pd.DataFrame:
    """Step 5: the order of every pair at every threshold, relative to the order at the baseline"""
    pairs = pairwise[pairwise["metric"] == METRIC_STRENGTH].copy()
    pairs["sign"] = np.sign(pairs["diff"]).astype(int)
    base = pairs[pairs[THRESHOLD] == pairs[THRESHOLD].min()]
    orientation = base.assign(
        orientation=np.where(base["sign"] >= 0, 1, -1), gap=base["diff"].abs()
    ).set_index([*KEY, "candidate_a", "candidate_b"])[["orientation", "gap"]]
    pairs = pairs.join(orientation, on=[*KEY, "candidate_a", "candidate_b"])
    pairs["state"] = (
        pairs["orientation"] * pairs["sign"] * (1 + pairs["significant"].astype(int))
    )
    winner_first = pairs["orientation"] > 0
    pairs["pair"] = np.where(
        winner_first,
        pairs["candidate_a"] + " vs " + pairs["candidate_b"],
        pairs["candidate_b"] + " vs " + pairs["candidate_a"],
    )
    # a zero state (an exact tie of the strengths) counts as the baseline order, not significant
    pairs["state"] = pairs["state"].replace(0, 1)
    wide = pairs.pivot_table(
        index=[*KEY, "pair"], columns=THRESHOLD, values="state", aggfunc="first"
    )
    gaps = pairs.groupby([*KEY, "pair"])["gap"].first()
    return (
        wide.join(gaps)
        .sort_values([*KEY, "gap"], ascending=[True, True, False])
        .drop(columns="gap")
    )


def plot_bump(
    ranked: pd.DataFrame, score_type: str, focus: str, column: str, path: Path
):
    """Step 6: rank of every candidate over the thresholds, one panel per scope"""
    data = ranked[ranked[SCORE_TYPE] == score_type]
    scopes = list(data[SCOPE].unique())
    fig, axes = plt.subplots(
        1,
        len(scopes),
        figsize=(PANEL_WIDTH * len(scopes), PANEL_HEIGHT),
        sharey=True,
        squeeze=False,
    )
    colors = dict(zip(sorted(data[CANDIDATE].unique()), plt.cm.tab10.colors))
    for ax, scope in zip(axes[0], scopes):
        wide = data[data[SCOPE] == scope].pivot(
            index=THRESHOLD, columns=CANDIDATE, values=column
        )
        x = np.arange(len(wide))
        for candidate in wide:
            width = FOCUS_WIDTH if candidate == focus else LINE_WIDTH
            ax.plot(
                x,
                wide[candidate],
                marker="o",
                lw=width,
                color=colors[candidate],
                label=candidate,
            )
            ax.text(
                x[-1] + 0.12,
                wide[candidate].iloc[-1],
                candidate,
                va="center",
                fontsize=LABEL_SIZE,
            )
            ax.text(
                x[0] - 0.12,
                wide[candidate].iloc[0],
                candidate,
                va="center",
                ha="right",
                fontsize=LABEL_SIZE,
            )
        ax.set_xticks(x, [f"{t:g}" for t in wide.index])
        ax.set_yticks(range(1, wide.shape[1] + 1))
        ax.set_title(scope)
        ax.set_xlabel("threshold t")
        ax.margins(x=MARGIN_X)
    axes[0][0].set_ylabel("rank (1 = best)")
    axes[0][0].invert_yaxis()
    metric = next(m for m, c in RANK_COLUMNS.items() if c == column)
    fig.suptitle(f"{score_type}: rank by {metric} over the thresholds")
    fig.tight_layout()
    fig.savefig(path, dpi=DPI)
    plt.close(fig)


def plot_barcode(states: pd.DataFrame, score_type: str, path: Path):
    """Step 7: the pair barcode as a heatmap: does each pair keep its baseline order, and is it significant"""
    data = states.xs(score_type, level=SCORE_TYPE)
    scopes = list(data.index.get_level_values(SCOPE).unique())
    height = ROW_HEIGHT * data.groupby(level=SCOPE).size().max() + 1.5
    fig, axes = plt.subplots(
        1, len(scopes), figsize=(PANEL_WIDTH * len(scopes), height), squeeze=False
    )
    order = sorted(STATE_COLOR)
    cmap = ListedColormap([STATE_COLOR[s] for s in order])
    for ax, scope in zip(axes[0], scopes):
        frame = data.xs(scope, level=SCOPE)
        ax.imshow(
            frame.replace({s: i for i, s in enumerate(order)}).to_numpy(float),
            cmap=cmap,
            vmin=0,
            vmax=len(order) - 1,
            aspect="auto",
        )
        for (i, j), state in np.ndenumerate(frame.to_numpy()):
            ax.text(
                j,
                i,
                STATE_SYMBOL[int(state)],
                ha="center",
                va="center",
                fontsize=LABEL_SIZE,
            )
        ax.set_xticks(range(frame.shape[1]), [f"{t:g}" for t in frame.columns])
        ax.set_yticks(range(len(frame)), frame.index)
        ax.set_title(scope)
        ax.set_xlabel("threshold t")
    fig.suptitle(
        f"{score_type}: order of each pair vs the baseline order (> same, < reversed, * significant, Holm)"
    )
    fig.tight_layout()
    fig.savefig(path, dpi=DPI)
    plt.close(fig)


def report(summary: pd.DataFrame, tau: pd.DataFrame, rank_by: str):
    logger.info("Summary follows on stdout")
    print(
        f"-- rank persistence by {rank_by}: per candidate (rank at baseline, best, worst, distinct, first change) --"
    )
    print(summary.to_string())
    print(
        "-- Kendall tau between the baseline order and the order at each threshold --"
    )
    print(tau.round(2).to_string())


# CLI
# ---


@click.command()
@click.option(
    "--input_dir",
    required=True,
    type=click.Path(exists=True, file_okay=False),
    help="Directory with threshold_sweep.csv and threshold_pairwise.csv. The results go there too.",
)
@click.option(
    "--focus",
    default=DEFAULT_FOCUS,
    show_default=True,
    help="Candidate drawn thicker in the bump chart.",
)
@click.option(
    "--rank_by",
    type=click.Choice(list(RANK_COLUMNS)),
    default=METRIC_STRENGTH,
    show_default=True,
    help="Which column ranks the candidates in the figures and the summary.",
)
@click.option(
    "--verbose",
    "-v",
    count=True,
    help="Log intermediate statistics too (DEBUG instead of INFO).",
)
def main(input_dir, focus, rank_by, verbose):
    """Traces whether the ranking of the candidates persists over the thresholds."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    out = Path(input_dir)
    sweep, pairwise = load_tables(out)
    ranked = add_ranks(sweep)
    column = RANK_COLUMNS[rank_by]
    wides = {metric: wide_ranks(ranked, col) for metric, col in RANK_COLUMNS.items()}
    pd.concat(
        {col: wides[metric] for metric, col in RANK_COLUMNS.items()}, names=["rank_by"]
    ).to_csv(out / RANKS_CSV)
    summary = summarise(wides[rank_by])
    tau = tau_against_baseline(wides[rank_by])
    states = pair_states(pairwise)
    summary.to_csv(out / SUMMARY_CSV)
    tau.to_csv(out / TAU_CSV)
    states.replace(STATE_SYMBOL).to_csv(out / PAIRS_CSV)
    for score_type in ranked[SCORE_TYPE].unique():
        plot_bump(ranked, score_type, focus, column, out / BUMP_PNG.format(score_type))
        plot_barcode(states, score_type, out / BARCODE_PNG.format(score_type))
    report(summary, tau, rank_by)
    logger.info("Done")


if __name__ == "__main__":
    main()
