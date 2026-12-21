"""
Abstention agreement among the candidates that may abstain (the peers), as Cohen's kappa. One technique only.

The unit is a ground-truth entry: the text of a node, or one attribute value of a node, in one task. These are the same
entries `score_tasks` compares for the semantic similarity (the node CSVs, `in_scope` entries), so every kappa and every
example below can be read next to the similarity of the same entry.

Per entry and candidate the status is answered, abstained (`not-derived-` placeholder), omitted (no node in the output)
or failed (the output did not parse). The label is "abstained or not". Only CO-PRESENT entries are used: all peers have
the field (answered or abstained), so the same entries feed every pair. The focus (bl1) is never told to abstain, so
it is no rater: it is shown next to the peers in the examples.

Cohen's kappa (sklearn `cohen_kappa_score`) is computed for every pair of peers; the number reported is the mean over
the pairs, with min and max. It is low or undefined where one label dominates (a peer that never varies gives no
kappa): read it with `n`. The peers share the instruction, the model family and the tooling, so kappa measures
consistency between them, not that an abstention was justified. Hence the examples, for manual review.

Tables (CSV in `--output_dir`, and on stdout):
    kappa_overall.csv   per schema (and over both) and feature (text, attributes): n, pairs, mean, min, max kappa
    kappa_pairs.csv     the kappa of each pair of peers behind it
    kappa_fields.csv    the same per field (node path without sibling indices, `@key` for an attribute), not ranked
    review_examples.csv `--examples` random co-present entries per schema, feature and pattern ("peers split": some
                        abstain, some answer; "peers all abstain"), highest similarity of the focus first: case id,
                        path, ground truth, and per candidate the status, value and similarity to the ground truth

Run (the nodes and scorecard CSVs of every candidate, written by `score_tasks` with the same --scope):
    python3 -m analysis.abstention_agreement \\
        --nodes_csv=<a.nodes.csv> --nodes_csv=<b.nodes.csv> ... \\
        --scorecard_csv=<a.scorecard.csv> --scorecard_csv=<b.scorecard.csv> ... \\
        --focus=bl1 --output_dir=<dir>
"""

import itertools
import logging
import re
import warnings
from pathlib import Path

import click
import numpy as np
import pandas as pd
from sklearn.metrics import cohen_kappa_score

from .rank_candidates import CANDIDATE, LOG_DATE_FORMAT, LOG_FORMAT

# Config
# ------

TASK = ["schema", "case_id"]
ENTRY_KEY = [*TASK, "feature", "node_path", "node_attribute_key"]
ANSWERED, ABSTAINED, OMITTED, FAILED = "answered", "abstained", "omitted", "failed"
HAS_FIELD = (ANSWERED, ABSTAINED)  # the output has a node or attribute for the entry
SCOPE_ALL = "all"
STATUS, SIM, VALUE = (
    "status_",
    "sim_",
    "value_",
)  # prefixes of the per-candidate columns of the entry table
LABELS = [0, 1]  # 0 answered, 1 abstained
INDEX = re.compile(r"\[[0-9]+\]")
PEERS_SPLIT, PEERS_ABSTAIN = "peers split", "peers all abstain"
EXAMPLES = 5  # per schema, feature and pattern
SEED = 0  # the examples are a random sample, the same on every run
OVERALL_CSV, PAIRS_CSV, FIELDS_CSV, EXAMPLES_CSV = (
    "kappa_overall.csv",
    "kappa_pairs.csv",
    "kappa_fields.csv",
    "review_examples.csv",
)

logger = logging.getLogger(__name__)

# Steps
# -----


def load_entries(
    nodes_csvs: tuple[str, ...], scorecard_csvs: tuple[str, ...]
) -> pd.DataFrame:
    """Step 1: the in-scope entries of all candidates; entries of an output that did not parse are `failed`"""
    nodes = pd.concat(map(pd.read_csv, nodes_csvs), ignore_index=True)
    nodes = nodes[nodes["in_scope"].astype(bool)].copy()
    nodes["node_attribute_key"] = nodes["node_attribute_key"].fillna("")
    nodes = nodes[
        ~nodes.duplicated([CANDIDATE, *ENTRY_KEY])
    ]  # two GT nodes with one canonical path: the first is kept
    parsed = pd.concat(map(pd.read_csv, scorecard_csvs), ignore_index=True)[
        [CANDIDATE, *TASK, "parseable"]
    ]
    merged = nodes.merge(
        parsed, on=[CANDIDATE, *TASK], how="left", validate="many_to_one"
    )
    if merged["parseable"].isna().any():
        raise click.ClickException(
            "Some node rows have no scorecard row: pass the scorecards of the same candidates."
        )
    return merged.assign(
        status=merged["status"].where(merged["parseable"] == 1, FAILED)
    )


def entry_table(entries: pd.DataFrame) -> pd.DataFrame:
    """Step 2: one row per ground-truth entry, the status, value and similarity of every candidate in columns"""
    columns = ((STATUS, "status"), (SIM, "sem_sim"), (VALUE, "value"))
    wide = pd.concat(
        [
            entries.pivot(index=ENTRY_KEY, columns=CANDIDATE, values=column).add_prefix(
                prefix
            )
            for prefix, column in columns
        ],
        axis=1,
    )
    if wide.filter(like=STATUS).isna().any().any():
        raise click.ClickException(
            "Candidates do not share the same ground-truth entries: use the same --scope."
        )
    table = wide.join(
        entries.drop_duplicates(ENTRY_KEY).set_index(ENTRY_KEY)["gt_value"]
    ).reset_index()
    path = table["node_path"].str.replace(
        INDEX, "", regex=True
    )  # a field is a path without sibling indices
    attribute = table["node_attribute_key"]
    return table.assign(field=path + ("@" + attribute).where(attribute != "", ""))


def copresent_labels(table: pd.DataFrame, peers: list[str]) -> pd.DataFrame:
    """Step 3: 1 = abstained, 0 = answered, only for the entries ALL peers have the field for (one common population)"""
    status = table[[f"{STATUS}{peer}" for peer in peers]].set_axis(peers, axis=1)
    return status[status.isin(HAS_FIELD).all(axis=1)].eq(ABSTAINED).astype(int)


def kappa_of(a: pd.Series, b: pd.Series) -> float:
    """sklearn's Cohen's kappa; NaN where it is undefined (a rater never varies)"""
    with warnings.catch_warnings(), np.errstate(all="ignore"):
        warnings.simplefilter("ignore")
        return cohen_kappa_score(a, b, labels=LABELS)


def pair_kappas(
    table: pd.DataFrame, labelled: pd.DataFrame, keys: list[str]
) -> pd.DataFrame:
    """Step 4: per group and pair of peers, Cohen's kappa over the co-present entries"""
    rows = []
    for a, b in itertools.combinations(labelled.columns, 2):
        frame = table.loc[labelled.index, keys].assign(a=labelled[a], b=labelled[b])
        rows += [
            {
                **dict(zip(keys, key if isinstance(key, tuple) else (key,))),
                "pair": f"{a} / {b}",
                "n": len(group),
                "kappa": kappa_of(group["a"], group["b"]),
            }
            for key, group in frame.groupby(keys)
        ]
    return pd.DataFrame(rows)


def mean_kappa(pairs: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    """Step 5: one row per group: kappa averaged over the pairs where it is defined, with the spread over the pairs"""
    return (
        pairs.groupby(keys)
        .agg(
            n=("n", "max"),
            n_pairs=("pair", "size"),
            n_defined=("kappa", "count"),
            kappa=("kappa", "mean"),
            kappa_min=("kappa", "min"),
            kappa_max=("kappa", "max"),
        )
        .reset_index()
    )


def review_examples(
    table: pd.DataFrame,
    labelled: pd.DataFrame,
    candidates: list[str],
    focus: str,
    per_group: int,
) -> pd.DataFrame:
    """Step 6: random co-present entries where the peers split or all abstained, for manual review. Within a schema,
    feature and pattern they are ordered by the similarity of the focus, highest first (no similarity last)."""
    common = table.loc[labelled.index]
    abstained = labelled.sum(axis=1)
    pattern = np.select(
        [abstained == len(labelled.columns), abstained > 0],
        [PEERS_ABSTAIN, PEERS_SPLIT],
        default="",
    )
    common = common.assign(pattern=pattern)
    common = common[common["pattern"] != ""]
    columns = [
        "schema",
        "feature",
        "pattern",
        "case_id",
        "node_path",
        "node_attribute_key",
        "gt_value",
        *[f"{prefix}{c}" for c in candidates for prefix in (STATUS, VALUE, SIM)],
    ]
    sample = pd.concat(
        [
            group.sample(min(per_group, len(group)), random_state=SEED)
            for _, group in common.groupby(["schema", "feature", "pattern"])
        ]
    )
    order = sample.sort_values(
        ["schema", "feature", "pattern", f"{SIM}{focus}", "case_id"],
        ascending=[True, True, True, False, True],
        na_position="last",
    )
    return order[columns].reset_index(drop=True)


def flat(text):
    """A value on one line: the full text, with runs of whitespace (line breaks, indentation) collapsed"""
    return " ".join(text.split()) if isinstance(text, str) else text


def show_examples(frame: pd.DataFrame, candidates: list[str], focus: str):
    """Each example under its own numbered separator, counted within its schema, feature and pattern"""
    for (schema, feature, pattern), group in frame.groupby(
        ["schema", "feature", "pattern"], sort=False
    ):
        for index, (_, row) in enumerate(group.iterrows(), start=1):
            attribute = (
                f"@{row['node_attribute_key']}" if row["node_attribute_key"] else ""
            )
            print(
                f"\n--- [example {index}/{len(group)}] {schema}, {feature}, {pattern} ---"
            )
            print(f"case {row['case_id']}, {row['node_path']}{attribute}")
            print(f"    {'GT':<10} {flat(row['gt_value'])}")
            for candidate in [c for c in candidates if c != focus] + [focus]:
                sim = row[f"{SIM}{candidate}"]
                print(
                    f"    {candidate:<10} {row[f'{STATUS}{candidate}']:<10} sim {'  -  ' if pd.isna(sim) else f'{sim:.2f}'}  "
                    f"{flat(row[f'{VALUE}{candidate}'])}"
                )
    print("\n--- end of examples ---")


# CLI
# ---


@click.command()
@click.option(
    "--nodes_csv",
    "nodes_csvs",
    multiple=True,
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Node comparisons of one candidate. Repeat per candidate.",
)
@click.option(
    "--scorecard_csv",
    "scorecard_csvs",
    multiple=True,
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Scorecard of one candidate. Repeat per candidate.",
)
@click.option(
    "--focus",
    default="bl1",
    show_default=True,
    help="Candidate that is not told to abstain: no rater, shown in the examples.",
)
@click.option(
    "--examples",
    default=EXAMPLES,
    show_default=True,
    help="Review examples per schema, feature and pattern.",
)
@click.option(
    "--output_dir",
    required=True,
    type=click.Path(file_okay=False),
    help="Where to write the tables.",
)
@click.option(
    "--verbose",
    "-v",
    count=True,
    help="Log intermediate statistics too (DEBUG instead of INFO).",
)
def main(nodes_csvs, scorecard_csvs, focus, examples, output_dir, verbose):
    """Cohen's kappa of the abstain-or-not label among the candidates that may abstain, and examples to review."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    out = Path(output_dir)
    out.mkdir(exist_ok=True, parents=True)

    entries = load_entries(nodes_csvs, scorecard_csvs)
    candidates = sorted(entries[CANDIDATE].unique())
    peers = [c for c in candidates if c != focus]
    if focus not in candidates or len(peers) < 2:
        raise click.UsageError(
            f"Need the focus {focus!r} and at least two peers, found {candidates}."
        )
    table = entry_table(entries)
    labelled = copresent_labels(table, peers)
    logger.info(
        "%d entries, %d co-present for all peers %s; focus %s",
        len(table),
        len(labelled),
        peers,
        focus,
    )

    both = pd.concat(
        [table, table.assign(schema=SCOPE_ALL)], ignore_index=True
    )  # the schemas, then over both
    overall_pairs = pair_kappas(
        both, copresent_labels(both, peers), ["schema", "feature"]
    )
    overall = mean_kappa(overall_pairs, ["schema", "feature"])
    field_pairs = pair_kappas(table, labelled, ["schema", "feature", "field"])
    fields = mean_kappa(field_pairs, ["schema", "feature", "field"])
    sample = review_examples(table, labelled, candidates, focus, examples)

    for name, frame in (
        (OVERALL_CSV, overall),
        (PAIRS_CSV, overall_pairs),
        (FIELDS_CSV, fields),
        (EXAMPLES_CSV, sample),
    ):
        frame.to_csv(out / name, index=False)
    logger.info("Summary follows on stdout")
    print(
        "-- Cohen's kappa of abstained-or-not: mean over the pairs of peers (min, max: the pairs); n: co-present entries --"
    )
    print(overall.round(3).to_string(index=False))
    print(
        f"-- fields: {len(fields)}; kappa undefined (a peer never varies): {fields['kappa'].isna().sum()} --"
    )
    print(
        f"-- review examples (random, seed {SEED}); the focus {focus} is not a rater --"
    )
    show_examples(sample, candidates, focus)
    logger.info("Done")


if __name__ == "__main__":
    main()
