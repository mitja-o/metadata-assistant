"""
Tier table of the systems per score, with the threshold reflected, from the output of `threshold_sweep`.

Rows: the structure score `score_str`, and the content score `score_cont` per threshold tau. Consecutive thresholds
with identical tiers are merged into one row (so tau = 0, 0.25 and 0.5 appear as one row if they agree). Columns: the
systems. A cell is a tier letter: systems that share a letter do not differ significantly (Holm-corrected bootstrap
over datasets, from `threshold_pairwise.csv`), and `a` is the best tier. This is the compact letter display:
    1. the systems that are not significantly different form groups (the maximal sets in which no pair differs);
    2. every group gets a letter, in the order of the mean Plackett-Luce strength of its members;
    3. a system carries the letters of all groups it belongs to (`ab`: it does not differ from either tier).
Decision: tiers, not ranks. The Plackett-Luce strengths of systems that do not differ carry tie-breaking noise, so
their order is not shown. Only the shown columns enter the tiers: dropping a system can merge tiers.

Run:
    python3 -m analysis.threshold_table --input_dir=<dir of threshold_sweep.csv> [--scopes=all,dwc,eml] [--columns=bl1,va1,va2]
Writes `threshold_table_<scope>.tex` (a table environment with the tabular) and `threshold_table_<scope>.csv`
(the same cells, for checking) to --input_dir, and prints the tables.
"""

import logging
import string
from itertools import combinations, groupby
from pathlib import Path

import click
import numpy as np
import pandas as pd

from .rank_candidates import (
    CANDIDATE,
    LOG_DATE_FORMAT,
    LOG_FORMAT,
    METRIC_STRENGTH,
    SCORE_CONT,
    SCORE_STR,
    SCORE_TYPE,
)
from .threshold_sweep import PAIRWISE_CSV, SWEEP_CSV, THRESHOLD

# Config
# ------

SCOPE = "scope"
DEFAULT_COLUMNS = "bl1,va1,va2,og:data,og:author"
DEFAULT_SCOPES = "all"
TABLE_TEX, TABLE_CSV = "threshold_table_{}.tex", "threshold_table_{}.csv"
LETTERS = string.ascii_lowercase
HEADER_CELL = r"\texttt{\textbf{%s}}"
STRUCTURE_LABEL = r"Structure ($score_{str}$)"
CONTENT_LABEL = r"Content, $\tau %s$"
CAPTION = (
    "Tiers of the systems, scope %s. Systems that share a letter do not differ significantly "
    "(Plackett-Luce strengths of the per-task rankings, Holm-corrected bootstrap over datasets). "
    "Tier a is the best."
)
LABEL = "tab:threshold-tiers-%s"

logger = logging.getLogger(__name__)

# Steps
# -----


def tiers(
    candidates: list[str], strengths: dict[str, float], significant: set[frozenset]
) -> dict[str, str]:
    """Step 2: compact letter display. A group is a set of systems in which no pair differs significantly."""
    not_different = lambda group: all(
        frozenset(pair) not in significant for pair in combinations(group, 2)
    )  # noqa: E731
    groups = [
        set(g)
        for size in range(len(candidates), 0, -1)
        for g in combinations(candidates, size)
        if not_different(g)
    ]
    maximal = [g for g in groups if not any(g < other for other in groups)]
    ordered = sorted(
        maximal, key=lambda g: (-np.mean([strengths[c] for c in g]), sorted(g))
    )
    return {
        c: "".join(LETTERS[i] for i, group in enumerate(ordered) if c in group)
        for c in candidates
    }


def at_threshold(frame: pd.DataFrame, threshold: float) -> pd.DataFrame:
    """The rows of one threshold; NaN is the threshold of the structure rows"""
    return (
        frame[frame[THRESHOLD].isna()]
        if pd.isna(threshold)
        else frame[frame[THRESHOLD] == threshold]
    )


def tiers_at(sweep, pairwise, scope, score_type, threshold, columns) -> dict[str, str]:
    """Step 1: strengths and significant pairs of one score type and threshold, restricted to the shown columns"""
    select = lambda frame: at_threshold(
        frame[(frame[SCOPE] == scope) & (frame[SCORE_TYPE] == score_type)], threshold
    )  # noqa: E731
    strengths = select(sweep).set_index(CANDIDATE)[METRIC_STRENGTH].to_dict()
    pairs = select(
        pairwise[(pairwise["metric"] == METRIC_STRENGTH) & pairwise["significant"]]
    )
    significant = {
        frozenset(pair) for pair in zip(pairs["candidate_a"], pairs["candidate_b"])
    }
    return tiers(columns, strengths, significant)


def threshold_text(thresholds: list[float]) -> str:
    values = ", ".join(f"{t:g}" for t in thresholds)
    return f"= {values}" if len(thresholds) == 1 else rf"\in \{{{values}\}}"


def table_rows(
    sweep, pairwise, scope: str, columns: list[str]
) -> list[tuple[str, dict[str, str]]]:
    """Step 3: the structure row, then the content rows; consecutive thresholds with the same tiers share a row"""
    structure = [
        (STRUCTURE_LABEL, tiers_at(sweep, pairwise, scope, SCORE_STR, np.nan, columns))
    ]
    levels = sorted(
        sweep.loc[sweep[SCORE_TYPE] == SCORE_CONT, THRESHOLD].dropna().unique()
    )
    by_level = [
        (t, tiers_at(sweep, pairwise, scope, SCORE_CONT, t, columns)) for t in levels
    ]
    merged = [
        (list(group), key)
        for key, group in groupby(by_level, key=lambda item: tuple(item[1].items()))
    ]
    content = [
        (CONTENT_LABEL % threshold_text([t for t, _ in group]), dict(key))
        for group, key in merged
    ]
    return structure + content


def to_latex(rows, columns: list[str], scope: str) -> str:
    header = " & ".join(["", *(HEADER_CELL % c for c in columns)]) + r" \\"
    body = [
        " & ".join([label, *(tiers[c] for c in columns)]) + r" \\"
        for label, tiers in rows
    ]
    lines = [
        r"\begin{table}[t]",
        r"\centering",
        r"\caption{%s}" % (CAPTION % scope),
        r"\label{%s}" % (LABEL % scope),
        r"\begin{tabular}{l%s}" % ("c" * len(columns)),
        r"\toprule",
        header,
        r"\midrule",
        *body,
        r"\bottomrule",
        r"\end{tabular}",
        r"\end{table}",
    ]
    return "\n".join(lines) + "\n"


# CLI
# ---


@click.command()
@click.option(
    "--input_dir",
    required=True,
    type=click.Path(exists=True, file_okay=False),
    help="Directory with threshold_sweep.csv and threshold_pairwise.csv. The tables go there too.",
)
@click.option(
    "--scopes",
    default=DEFAULT_SCOPES,
    show_default=True,
    help="Comma-separated scopes (all, dwc, eml).",
)
@click.option(
    "--columns",
    default=DEFAULT_COLUMNS,
    show_default=True,
    help="Comma-separated systems, in the order of the columns. Others are left out of the tiers.",
)
@click.option(
    "--verbose",
    "-v",
    count=True,
    help="Log intermediate statistics too (DEBUG instead of INFO).",
)
def main(input_dir, scopes, columns, verbose):
    """Builds the tier table of the systems per score and threshold."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    out = Path(input_dir)
    sweep, pairwise = (pd.read_csv(out / name) for name in (SWEEP_CSV, PAIRWISE_CSV))
    shown = [c for c in columns.split(",") if c in set(sweep[CANDIDATE])]
    if missing := set(columns.split(",")) - set(shown):
        logger.warning("Systems not in the sweep, left out: %s", sorted(missing))
    for scope in scopes.split(","):
        rows = table_rows(sweep, pairwise, scope, shown)
        (out / TABLE_TEX.format(scope)).write_text(to_latex(rows, shown, scope))
        frame = pd.DataFrame(
            [tiers for _, tiers in rows], index=[label for label, _ in rows]
        )
        frame.to_csv(out / TABLE_CSV.format(scope))
        print(
            f"-- tiers, scope {scope} (same letter: no significant difference; a = best) --"
        )
        print(frame.to_string())
    logger.info("Done")


if __name__ == "__main__":
    main()
