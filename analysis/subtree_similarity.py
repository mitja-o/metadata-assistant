"""
Subtree semantic similarity of ONE candidate: a broader, path-free semantic comparison of the constructed XML
tree with the ground truth, next to the co-present-node scores of `score_tasks`. It touches no scorecard and is
not part of the composite score: first check that it separates (see `separation`), then decide.

Units. Both trees are cut into units at repeated-element boundaries:
    - a path (indices and namespaces dropped, e.g. `eml/dataset/creator`) is REPEATABLE if, in any ground truth of
      the schema, some parent has more than one child on it. The set comes from the ground-truth corpus, so the
      same cut applies to both trees, and it follows the schema as it is used, not the tree being measured.
    - an element on a repeatable path is a unit with everything below it, except nested repeatable elements, which
      are units of their own (`methods` -> its `methodStep`s).
    - elsewhere, every leaf is a unit, and so is a container that carries text or attributes of its own (the
      root with packageId, system).
    The unit key is the path without indices. A unit without any value is dropped. In the constructed tree, values
    holding the `not-derived-` placeholder are dropped first (an abstention is not content), and a unit left without
    values is dropped with them.

Alignment. Units are paired only inside a key (the path is a filter, the content selects): all ground-truth units
of one key against all constructed units of that key.
    lenient   each unit takes its best partner. Several ground-truth units may use the same constructed unit, so a
              merged node is not punished.
    strict    one-to-one (Hungarian). A split or merged node leaves a unit unmatched, which scores 0.
Per task: recall = mean over ground-truth units of the matched similarity (no partner scores 0, omitted or
abstained alike), precision = mean over constructed units (no partner in the ground truth scores 0), F1.
An unparseable output scores 0 on all three, as in the scorecard.

Representations of a unit (all go through the same alignment and scoring, each aligns on its own):
    prompt    lines `path: value` / `path@attribute: value`, as in a structured prompt
    text      the values only, as one continuous text
    leaf      every value on its own
A text longer than the encoder window is never truncated: it is split at the sentence boundary (token windows if
a sentence is still too long) and packed into chunks, so a unit is a set of items. Two units are compared by the
symmetric best match of their items (BERTScore F1) with the angular similarity 1 - acos(cos) / pi of `score_tasks`.
For a unit of one item this is that similarity itself. `leaf` has one item per value, so it is the fine level.

Null evaluation. Whether a representation discriminates is decided by its separation, not by its level (a shared
skeleton lifts every pair of the `prompt` representation). For each ground-truth unit the constructed unit of the
same key, but of another dataset, is its null. Reported per schema and representation: the mean similarity of the
true pairs and of the null pairs (the chance level), their gap, and the AUC (the share of unit x draw cases where
the true pair scores higher, ties half). Only units whose own task has a constructed unit of that key enter.

Outputs (`--output_prefix`):
    <prefix>.tasks.csv        one row per task x representation: n units, recall / precision / F1 for both modes
    <prefix>.units.csv        every unit with its lenient and strict similarity and best partner: for reading pairs
    <prefix>.separation.csv   the null evaluation
    <prefix>.tokens.csv       how many units did not fit one encoder window, per representation

Run once per candidate:
    python3 -m analysis.subtree_similarity \\
        --log_csv=<run log> --base_data_dir=<ground-truth root> --candidate=<label> [--strategy=<strategy>] \\
        --output_prefix=<path prefix>
"""

import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import NamedTuple

import click
import numpy as np
import pandas as pd
from lxml import etree
from scipy.optimize import linear_sum_assignment

from .compute_experiment_metrics import (
    GT_RELATIVE_PATH_SQL,
    NOT_DERIVED,
    SCHEMAS,
    configure_logging,
    conn,
    embedding_model,
    load_experiment_log,
    outcome_tree,
    parse_xml_file,
    sql_literal,
)
from .score_tasks import select_candidate_rows

# Config
# ------

REPR_PROMPT, REPR_TEXT, REPR_LEAF = "prompt", "text", "leaf"
REPRESENTATIONS = [REPR_PROMPT, REPR_TEXT, REPR_LEAF]
MODE_LENIENT, MODE_STRICT = "lenient", "strict"
MODES = [MODE_LENIENT, MODE_STRICT]
SIDE_GT, SIDE_CONS = "gt", "cons"
SPECIAL_TOKENS = 2  # [CLS] and [SEP] of the encoder
EMBED_BATCH_SIZE = 64
NULL_DRAWS = 5
SEED = 0
MAX_TEXT_CHARS = 300  # how much of a unit the units CSV keeps, to read the pairs
VALUE_SEPARATOR = " | "
PATH_SEPARATOR = "/"
SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
TASK = ["schema", "case_id"]

logger = logging.getLogger(__name__)


class Value(NamedTuple):
    path: str  # path without indices
    attribute: str | None  # None for the text of the element
    text: str


@dataclass(frozen=True)
class Unit:
    key: str
    values: tuple[Value, ...]


@dataclass
class Task:
    schema: str
    case_id: str
    parseable: bool
    gt: list[Unit]
    cons: list[Unit]


# Units
# -----


def local_name(name) -> str:
    return etree.QName(name).localname


def element_children(element) -> list:
    return [
        child for child in element if isinstance(child.tag, str)
    ]  # comments have no tag name


def own_values(element, path: str) -> list[Value]:
    text = (element.text or "").strip()
    return [
        *([Value(path, None, text)] if text else []),
        *(
            Value(path, local_name(k), v.strip())
            for k, v in element.attrib.items()
            if v.strip()
        ),
    ]


def pool(element, path: str, repeatable: set[str]) -> tuple[list[Value], list[Unit]]:
    """Values of an element and everything below it, except below a nested repeatable element (its own units)"""
    values, nested = own_values(element, path), []
    for child in element_children(element):
        child_path = f"{path}{PATH_SEPARATOR}{local_name(child.tag)}"
        if child_path in repeatable:
            nested += cut(child, path, repeatable)
        else:
            child_values, child_nested = pool(child, child_path, repeatable)
            values, nested = [*values, *child_values], [*nested, *child_nested]
    return values, nested


def cut(element, parent_path: str, repeatable: set[str]) -> list[Unit]:
    """Units of an element: itself with its subtree if repeatable or a leaf, else its own values and its children"""
    path = (
        f"{parent_path}{PATH_SEPARATOR}{local_name(element.tag)}"
        if parent_path
        else local_name(element.tag)
    )
    children = element_children(element)
    if path in repeatable or not children:
        values, nested = pool(element, path, repeatable)
        return [*([Unit(path, tuple(values))] if values else []), *nested]
    own = own_values(element, path)
    return [
        *([Unit(path, tuple(own))] if own else []),
        *(unit for child in children for unit in cut(child, path, repeatable)),
    ]


def repeated_paths(element, path: str) -> set[str]:
    """Paths on which some parent below `element` has more than one child"""
    children = element_children(element)
    counts = Counter(local_name(child.tag) for child in children)
    here = {f"{path}{PATH_SEPARATOR}{name}" for name, n in counts.items() if n > 1}
    return here.union(
        *(
            repeated_paths(child, f"{path}{PATH_SEPARATOR}{local_name(child.tag)}")
            for child in children
        )
    )


def corpus_repeatable(trees: list) -> set[str]:
    return set().union(*(repeated_paths(tree, local_name(tree.tag)) for tree in trees))


def drop_placeholders(units: list[Unit]) -> list[Unit]:
    kept = [
        Unit(u.key, tuple(v for v in u.values if NOT_DERIVED not in v.text))
        for u in units
    ]
    return [u for u in kept if u.values]


# Items: what a unit is made of for the encoder
# ---------------------------------------------


@cache
def token_ids(text: str) -> list[int]:
    return embedding_model().tokenizer(text, add_special_tokens=False)["input_ids"]


def token_count(text: str) -> int:
    return len(token_ids(text))


def window_budget() -> int:
    return embedding_model().max_seq_length - SPECIAL_TOKENS


def windows(text: str, budget: int) -> list[str]:
    ids = token_ids(text)
    if len(ids) <= budget:
        return [text]
    return [
        embedding_model().tokenizer.decode(ids[i : i + budget])
        for i in range(0, len(ids), budget)
    ]


def pack(lines: list[str], budget: int, separator: str) -> list[str]:
    """Greedy packing of lines into chunks of at most `budget` tokens"""
    chunks, current, used = [], [], 0
    for line in lines:
        n = token_count(line)
        if current and used + n > budget:
            chunks.append(separator.join(current))
            current, used = [], 0
        current.append(line)
        used += n
    return [*chunks, separator.join(current)] if current else chunks


def pieces(text: str, budget: int) -> list[str]:
    """The text as one piece if it fits, else split at sentences (token windows for a longer sentence)"""
    if token_count(text) <= budget:
        return [text]
    parts = [
        w for sentence in SENTENCE_SPLIT.split(text) for w in windows(sentence, budget)
    ]
    return pack(parts, budget, " ")


def prompt_lines(value: Value, budget: int) -> list[str]:
    prefix = (
        f"{value.path}: "
        if value.attribute is None
        else f"{value.path}@{value.attribute}: "
    )
    room = max(1, budget - token_count(prefix))
    return [prefix + piece for piece in pieces(value.text, room)]


def unit_items(unit: Unit, representation: str, budget: int) -> tuple[list[str], bool]:
    """The items of a unit, and whether its text did not fit one window (`leaf`: a single value did not)"""
    if representation == REPR_LEAF:
        per_value = [pieces(v.text, budget) for v in unit.values]
        return [piece for ps in per_value for piece in ps], any(
            len(ps) > 1 for ps in per_value
        )
    if representation == REPR_TEXT:
        lines, separator = [p for v in unit.values for p in pieces(v.text, budget)], " "
    else:
        lines, separator = (
            [line for v in unit.values for line in prompt_lines(v, budget)],
            "\n",
        )
    chunks = pack(lines, budget, separator)
    return chunks, len(chunks) > 1


def readable(unit: Unit) -> str:
    return VALUE_SEPARATOR.join(v.text for v in unit.values)[:MAX_TEXT_CHARS]


# Similarity
# ----------


def angular(cosine):
    return 1 - np.arccos(np.clip(cosine, -1, 1)) / np.pi


def unit_similarity(a: np.ndarray, b: np.ndarray) -> float:
    """BERTScore F1 of two item sets (rows are normalised embeddings)"""
    s = angular(a @ b.T)
    recall, precision = s.max(axis=1).mean(), s.max(axis=0).mean()
    return (
        float(2 * recall * precision / (recall + precision))
        if recall + precision
        else 0.0
    )


def group_by_key(units: list[Unit]) -> dict[str, list[int]]:
    groups = defaultdict(list)
    for i, unit in enumerate(units):
        groups[unit.key].append(i)
    return groups


@dataclass
class Alignment:
    lenient_gt: np.ndarray
    lenient_cons: np.ndarray
    strict_gt: np.ndarray
    strict_cons: np.ndarray
    partner_gt: np.ndarray  # index of the best constructed unit, -1 for none
    partner_cons: np.ndarray


def align(
    gt: list[Unit], gt_vecs: list, cons: list[Unit], cons_vecs: list
) -> Alignment:
    a = Alignment(
        *(np.zeros(n) for n in (len(gt), len(cons), len(gt), len(cons))),
        np.full(len(gt), -1, dtype=int),
        np.full(len(cons), -1, dtype=int),
    )
    cons_groups = group_by_key(cons)
    for key, gi in group_by_key(gt).items():
        ci = cons_groups.get(key)
        if not ci:
            continue
        gi, ci = np.array(gi), np.array(ci)
        s = np.array(
            [[unit_similarity(gt_vecs[g], cons_vecs[c]) for c in ci] for g in gi]
        )
        a.lenient_gt[gi], a.partner_gt[gi] = s.max(axis=1), ci[s.argmax(axis=1)]
        a.lenient_cons[ci], a.partner_cons[ci] = s.max(axis=0), gi[s.argmax(axis=0)]
        rows, cols = linear_sum_assignment(-s)
        a.strict_gt[gi[rows]], a.strict_cons[ci[cols]] = s[rows, cols], s[rows, cols]
    return a


def f1(recall: float, precision: float) -> float:
    return 2 * recall * precision / (recall + precision) if recall + precision else 0.0


def task_scores(a: Alignment | None) -> dict:
    """Recall, precision and F1 per mode. No alignment (unparseable output) scores 0. No constructed unit left
    (everything abstained) gives recall 0 and an undefined precision."""
    if a is None:
        return {f"{m}_{k}": 0.0 for m in MODES for k in ("recall", "precision", "f1")}
    out = {}
    for mode, gt_sims, cons_sims in (
        (MODE_LENIENT, a.lenient_gt, a.lenient_cons),
        (MODE_STRICT, a.strict_gt, a.strict_cons),
    ):
        recall = gt_sims.mean() if len(gt_sims) else np.nan
        precision = cons_sims.mean() if len(cons_sims) else np.nan
        out |= {
            f"{mode}_recall": recall,
            f"{mode}_precision": precision,
            f"{mode}_f1": f1(recall, 0 if np.isnan(precision) else precision),
        }
    return out


# Null evaluation
# ---------------


def separation(
    tasks: list[Task], vecs: dict, representation: str, draws: int, rng
) -> pd.DataFrame:
    """True against null similarity of the ground-truth units, per schema (see the module docstring)"""
    rows = []
    for schema in SCHEMAS:
        idx = [i for i, t in enumerate(tasks) if t.schema == schema and t.parseable]
        # key -> task -> vectors of the constructed units of that key
        pool_ = defaultdict(lambda: defaultdict(list))
        for i in idx:
            for unit, vec in zip(tasks[i].cons, vecs[(i, SIDE_CONS)]):
                pool_[unit.key][i].append(vec)
        true_sims, null_sims, wins = [], [], []
        for i in idx:
            gt_vecs = vecs[(i, SIDE_GT)]
            for g, unit in enumerate(tasks[i].gt):
                own, others = (
                    pool_[unit.key].get(i),
                    [t for t in pool_[unit.key] if t != i],
                )
                if not own or not others:
                    continue
                true = max(unit_similarity(gt_vecs[g], v) for v in own)
                nulls = [
                    max(
                        unit_similarity(gt_vecs[g], v)
                        for v in pool_[unit.key][others[j]]
                    )
                    for j in rng.choice(
                        len(others), size=min(draws, len(others)), replace=False
                    )
                ]
                true_sims.append(true)
                null_sims.append(np.mean(nulls))
                wins.append(np.mean([(true > n) + 0.5 * (true == n) for n in nulls]))
        rows.append(
            {
                "schema": schema,
                "representation": representation,
                "n_units": len(true_sims),
                "mean_true": np.mean(true_sims) if true_sims else np.nan,
                "mean_null": np.mean(null_sims) if null_sims else np.nan,
                "gap": (np.mean(true_sims) - np.mean(null_sims))
                if true_sims
                else np.nan,
                "auc": np.mean(wins) if wins else np.nan,
            }
        )
    return pd.DataFrame(rows)


# Pipeline
# --------


def load_tasks(base_data_dir: str) -> list[Task]:
    """Step 2: parse the ground truths and the outputs, cut both into units"""
    logger.info("Step 2: parsing the trees and cutting them into units")
    runs = conn.execute(f"""
        SELECT case_id, "schema", outcome_json, {sql_literal(base_data_dir)} || '/' || {GT_RELATIVE_PATH_SQL}
        FROM experiment_log ORDER BY "schema", case_id
    """).fetchall()
    gts = {(s, c): parse_xml_file(p).getroot() for c, s, _, p in runs}
    repeatable = {
        s: corpus_repeatable([t for (sc, _), t in gts.items() if sc == s])
        for s in SCHEMAS
    }
    logger.info(
        "repeatable paths per schema: %s", {s: len(r) for s, r in repeatable.items()}
    )

    def parse_output(outcome_json):
        try:
            return outcome_tree(outcome_json)
        except Exception:  # noqa: BLE001  # an unparseable or missing output scores 0
            return None

    tasks = []
    for case_id, schema, outcome_json, _ in runs:
        output = parse_output(outcome_json)
        tasks.append(
            Task(
                schema,
                case_id,
                output is not None,
                cut(gts[(schema, case_id)], "", repeatable[schema]),
                []
                if output is None
                else drop_placeholders(cut(output, "", repeatable[schema])),
            )
        )
    logger.info(
        "%d tasks, %d unparseable; ground-truth units: %d, constructed units: %d",
        len(tasks),
        sum(not t.parseable for t in tasks),
        sum(len(t.gt) for t in tasks),
        sum(len(t.cons) for t in tasks),
    )
    return tasks


def embed_items(tasks: list[Task]):
    """Step 3: items of every unit per representation, embedded once (rows normalised).
    Returns vecs[representation][(task index, side)] -> one array of item embeddings per unit, and token statistics."""
    logger.info("Step 3: building the items and embedding them")
    budget = window_budget()
    items = {r: {} for r in REPRESENTATIONS}  # r -> (task, side) -> [items per unit]
    split_flags = defaultdict(list)  # (r, side, schema) -> [bool per unit]
    for i, task in enumerate(tasks):
        for side, units in ((SIDE_GT, task.gt), (SIDE_CONS, task.cons)):
            for r in REPRESENTATIONS:
                built = [unit_items(u, r, budget) for u in units]
                items[r][(i, side)] = [b[0] for b in built]
                split_flags[(r, side, task.schema)] += [b[1] for b in built]
    texts = sorted(
        {
            t
            for r in items.values()
            for per_unit in r.values()
            for unit in per_unit
            for t in unit
        }
    )
    logger.info("embedding %d distinct items", len(texts))
    matrix = embedding_model().encode(
        texts, batch_size=EMBED_BATCH_SIZE, show_progress_bar=False
    )
    matrix = matrix / np.linalg.norm(matrix, axis=1, keepdims=True)
    index = {t: k for k, t in enumerate(texts)}
    vecs = {
        r: {
            key: [matrix[[index[t] for t in unit]] for unit in per_unit]
            for key, per_unit in r_items.items()
        }
        for r, r_items in items.items()
    }
    over = sum(token_count(t) > budget for t in texts)
    if over:
        logger.warning(
            "%d items exceed the %d-token window after re-tokenising a split text; the encoder cuts them",
            over,
            budget,
        )
    tokens = pd.DataFrame(
        [
            {
                "representation": r,
                "side": side,
                "schema": schema,
                "n_units": len(flags),
                "n_items": sum(
                    len(u)
                    for (i, sd), per_unit in items[r].items()
                    if sd == side and tasks[i].schema == schema
                    for u in per_unit
                ),
                "share_split": float(np.mean(flags)) if flags else np.nan,
                "window_tokens": budget,
                "n_items_over_window": over,
            }
            for (r, side, schema), flags in split_flags.items()
        ]
    )
    return vecs, tokens


def score_tasks_all(tasks: list[Task], vecs: dict, candidate: str):
    """Step 4: alignment and scores per task x representation, and the unit table"""
    logger.info("Step 4: aligning and scoring")
    task_rows, unit_rows = [], []
    for r in REPRESENTATIONS:
        for i, t in enumerate(tasks):
            a = (
                align(t.gt, vecs[r][(i, SIDE_GT)], t.cons, vecs[r][(i, SIDE_CONS)])
                if t.parseable
                else None
            )
            task_rows.append(
                {
                    "candidate": candidate,
                    "schema": t.schema,
                    "case_id": t.case_id,
                    "representation": r,
                    "parseable": int(t.parseable),
                    "n_gt_units": len(t.gt),
                    "n_cons_units": len(t.cons),
                    **task_scores(a),
                }
            )
            if a is None:
                continue
            for side, units, partner_units, lenient, strict, partner in (
                (SIDE_GT, t.gt, t.cons, a.lenient_gt, a.strict_gt, a.partner_gt),
                (
                    SIDE_CONS,
                    t.cons,
                    t.gt,
                    a.lenient_cons,
                    a.strict_cons,
                    a.partner_cons,
                ),
            ):
                unit_rows += [
                    {
                        "candidate": candidate,
                        "schema": t.schema,
                        "case_id": t.case_id,
                        "representation": r,
                        "side": side,
                        "key": u.key,
                        "text": readable(u),
                        f"{MODE_LENIENT}_sim": lenient[k],
                        f"{MODE_STRICT}_sim": strict[k],
                        "partner_text": readable(partner_units[partner[k]])
                        if partner[k] >= 0
                        else None,
                    }
                    for k, u in enumerate(units)
                ]
    return pd.DataFrame(task_rows), pd.DataFrame(unit_rows)


def report(
    tasks_df: pd.DataFrame, separation_df: pd.DataFrame, tokens_df: pd.DataFrame
):
    logger.info(
        "Mean per schema and representation (unparseable outputs count as 0):\n%s",
        tasks_df.groupby(["schema", "representation"])[
            [f"{m}_{k}" for m in MODES for k in ("recall", "precision", "f1")]
        ]
        .mean()
        .round(3)
        .to_string(),
    )
    logger.info(
        "Separation of true pairs from null pairs (a representation discriminates by its gap and AUC, not its level):\n%s",
        separation_df.round(3).to_string(index=False),
    )
    logger.info(
        "Units that did not fit one %s-token window:\n%s",
        tokens_df["window_tokens"].iloc[0],
        tokens_df.drop(columns=["window_tokens", "n_items_over_window"])
        .round(3)
        .to_string(index=False),
    )


@click.command()
@click.option(
    "--log_csv",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Run log of the candidate.",
)
@click.option(
    "--base_data_dir",
    required=True,
    type=click.Path(exists=True, file_okay=False),
    help="Root that the ground-truth metadata paths in the log are relative to.",
)
@click.option(
    "--candidate",
    required=True,
    help="Label of the candidate system, the `candidate` column of the outputs.",
)
@click.option(
    "--strategy",
    default=None,
    help="Keep only the log rows of this strategy, for a log with several candidates.",
)
@click.option(
    "--output_prefix",
    required=True,
    type=click.Path(dir_okay=False),
    help="Path prefix of the four output CSVs (.tasks.csv, .units.csv, .separation.csv, .tokens.csv).",
)
@click.option(
    "--null_draws",
    default=NULL_DRAWS,
    show_default=True,
    help="Null pairs per ground-truth unit.",
)
@click.option("--seed", default=SEED, show_default=True, help="Seed of the null draws.")
@click.option(
    "--verbose",
    "-v",
    count=True,
    help="Log intermediate statistics too (DEBUG instead of INFO).",
)
def main(
    log_csv,
    base_data_dir,
    candidate,
    strategy,
    output_prefix,
    null_draws,
    seed,
    verbose,
):
    """Subtree semantic similarity of one candidate: tasks, units, null separation and token statistics."""
    configure_logging(verbose)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    Path(output_prefix).parent.mkdir(exist_ok=True, parents=True)
    logger.info(
        "Subtree similarity of candidate %s: log=%s, base data dir=%s",
        candidate,
        log_csv,
        base_data_dir,
    )
    embedding_model()  # fail fast on a missing model

    load_experiment_log(log_csv)
    select_candidate_rows(strategy)
    tasks = load_tasks(base_data_dir)
    vecs, tokens_df = embed_items(tasks)
    tasks_df, units_df = score_tasks_all(tasks, vecs, candidate)
    rng = np.random.default_rng(seed)
    separation_df = pd.concat(
        [separation(tasks, vecs[r], r, null_draws, rng) for r in REPRESENTATIONS],
        ignore_index=True,
    )
    separation_df.insert(0, "candidate", candidate)
    tokens_df.insert(0, "candidate", candidate)
    for name, df in (
        ("tasks", tasks_df),
        ("units", units_df),
        ("separation", separation_df),
        ("tokens", tokens_df),
    ):
        df.to_csv(f"{output_prefix}.{name}.csv", index=False)
    report(tasks_df, separation_df, tokens_df)
    logger.info("Done")


if __name__ == "__main__":
    main()
