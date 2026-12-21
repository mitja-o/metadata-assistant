"""
Dependent variables and supporting insights of the experiment, computed from the run log.

Mirrors `experiment_results_collected.ipynb` from "Step 2: + Supporting Insights" onward,
restricted to the code that feeds:
    Dependent:  Nr Parseable, COR, SIMstr, SIMsemT, SIMsemA, STCS (gt, cons, harmonic)
                SIMsemT / SIMsemA also as sensitivity variants (`sim_sem_t__t9`, `sim_sem_a__t9`): node pairs below
                SEM_THRESHOLD count as 0
                Both also against the ground truth (`ag_gt__sim_sem_t`, `ag_gt__sim_sem_a` and their sensitivity
                variants): the same sums, divided by the number of ground-truth nodes with the feature
    Supporting: success, size, size+a, depth, out, JIPn, JIPp, APTEDsim, APTEDbr

Left out on purpose: sample / IV / treatment descriptives (Step 1), the AIB metric and plan
insights (Step 7), per-attribute-key and hierarchy diagnostics, statistical tests, plots.

SIMsemT and SIMsemA score the co-present node pairs whose ground-truth node carries the feature (see PAIR_* in the
config); the `pair_case` column of `node_comparisons` says which side of a pair carries it. The metrics export the
scored pairs (`nr_pairs_<feature>`), the ground-truth nodes with the feature (`nr_gt_<feature>`) and the share of them
that are scored (`pct_gt_<feature>_co_present`).

Result tables stay in the DuckDB connection `conn`:
    cases, tree_nodes, validation, validation_errors, apted, apted_operations, co_present, sem_pairs_*, sem_*, stcs_runs, stcs_chunks,
    stcs, case_metrics, node_comparisons
`case_metrics` joined to the input columns (plus `nr_data_files`, read from the log's `dwca_zip_info`) is exported to --output_csv, `node_comparisons` to --comparisons_csv and
`stcs_chunks` (one row per chunk and direction) to --stcs_csv. `validation_errors` (one row per schema-validation
error behind COR, with its kind, reason, element path and line) is exported to --validation_errors_csv.
`apted_operations` (one row per APTED edit operation, with the node labels involved) is exported to --apted_operations_csv.

STCS, the semantic tree content similarity (see "Operations: STCS"), compares the content of the two trees as a whole.
One tree is cut into chunks (subtrees), the other is read at the same root paths, and the flattened values of the two
are compared. This is done in both directions: the chunks of the ground truth read in the constructed tree (`stcs_gt`)
and the chunks of the constructed tree read in the ground truth (`stcs_cons`), and their harmonic mean (`stcs_harmonic`). Unlike SIMsemT and SIMsemA it does not need the same node index, and a chunk whose path does not exist in
the other tree scores 0.

Run:
    python3 -m analysis.compute_experiment_metrics \\
        --log_csv=<run log> --output_csv=<metrics csv> --base_data_dir=<ground-truth root>
"""

import json
import logging
import re
from collections.abc import Callable
from contextlib import nullcontext
from functools import cache, reduce, wraps
from pathlib import Path
from typing import NamedTuple, TypedDict

import apted
import click
import duckdb as ddb
import pandas as pd
from duckdb.sqltypes import DOUBLE, VARCHAR
from lxml import etree
from sentence_transformers import SentenceTransformer
from sklearn.metrics.pairwise import cosine_similarity

import massi.agents.tools as matls

# Config
# ------

# logger settings
LOG_FORMAT, LOG_DATE_FORMAT = "%(asctime)s %(levelname)-5s %(message)s", "%H:%M:%S"
# pandas settings for `--full_display`: print every column and never truncate cell text
FULL_DISPLAY_OPTIONS = {"display.max_columns": None, "display.max_colwidth": None}

# Decision: constants live here, not inline, so the module split into `config.py` is a cut-and-paste.
# The three file locations (log, output, ground-truth root) are not constants: they are CLI options of `main`.
EMBEDDING_MODEL = "all-MiniLM-L6-v2"

EXPERIMENT_IDENTIFIER_COLUMNS = ["scenario_x_case_tag", "short_scenario_x_case_tag"]
# experiment log columns the metrics need; everything else in the log is not loaded (original log column order)
EXPERIMENT_COMPUTE_LOG_COLUMNS = [
    "schema",
    "strategy",
    "ground_truth_metadata_eml",
    "ground_truth_metadata_dwc",
    "case_id",
    "success",
    "outcome_json",
]
RETAINED_LOG_COLUMNS = [*EXPERIMENT_IDENTIFIER_COLUMNS, *EXPERIMENT_COMPUTE_LOG_COLUMNS]
# The log column with the Python-dict text describing the dataset archive, and the counts read from it.
# `nr_data_files` = all files in the archive minus its XML (metadata) files; it is added to the input columns.
DWCA_INFO_COLUMN = "dwca_zip_info"
DWCA_KEY_XML_FILES, DWCA_KEY_ALL_FILES = "nr_xml_files", "total_file_count"
NR_DATA_FILES_COLUMN = "nr_data_files"

# metadata schema -> log column holding its ground-truth path, and the XSD that COR validates against
TREATMENT_LABELS = {
    "data-focus": "data-file-provider",
    "author-focus": "data-paper-provider",
}
SIDE_CONS, SIDE_GT = "cons", "gt"  # which tree a node row comes from
SCHEMAS = {
    "dwc": {
        "gt_column": "ground_truth_metadata_dwc",
        "xsd": "http://rs.tdwg.org/dwc/text/tdwg_dwc_text.xsd",
    },
    "eml": {
        "gt_column": "ground_truth_metadata_eml",
        "xsd": "https://eml.ecoinformatics.org/eml-2.2.0/eml.xsd",
    },
}
# one metric row per key
CASE_KEY = ["case_id", "mschema", "treatment_repl"]
# reporting groups: schema x treatment
GROUP_KEY = CASE_KEY[1:]

# a placeholder massi failed to fill
GAP_REGEX = re.compile(
    r"\{\{?(GAP_\d+):[^{}]*\{?.*?\}?\}(?=\s*(?:\"|</))",
    flags=re.DOTALL,
)
NOT_DERIVED = "not-derived-"
# cosine similarity assigned to equal values / to unfilled gaps
SIM_IDENTICAL, SIM_NOT_DERIVED = (1, -1)
# node features that are compared with the ground truth
FEATURE_TEXT, FEATURE_ATTRIBUTES = ("text", "attributes")
# node feature -> metric column
SEM_METRICS = {FEATURE_TEXT: "sim_sem_t", FEATURE_ATTRIBUTES: "sim_sem_a"}
# Sensitivity threshold of the semantic metrics: a node pair with a similarity below it counts as 0.
# The masked variant of each metric is named `<metric>__t<10 * threshold>`, e.g. `sim_sem_t__t9`.
SEM_THRESHOLD = 0.9
SEM_THRESHOLD_SUFFIX = f"__t{round(SEM_THRESHOLD * 100)}".rstrip("0")
# Prefix of the variants that divide by the ground-truth nodes with the feature, not by the co-present pairs
AG_GT_PREFIX = "ag_gt__"
# Scope of the semantic metrics: a co-present node pair is scored when the ground-truth node carries the feature
# (non-empty text, or at least one attribute). `pair_case` says which side of the pair carries it:
#   both       -> compute_cos_similarity of the two values;
#   gt_only    -> SIM_NOT_DERIVED (angular similarity 0): the constructed node leaves out what the ground truth has.
# Not scored, because the two nodes are not comparable (the exports of the attribute keys still label them):
#   cons_only  -> massi adds a value where the ground truth has none;
#   neither    -> both sides are empty; STS and COR already measure that the nodes sit at the same path.
PAIR_BOTH, PAIR_CONS_ONLY, PAIR_GT_ONLY = ("both", "cons_only", "gt_only")
# percentages are exported on a 0 to 100 scale
PERCENT = 100

# APTED edit kinds: key in the breakdown JSON, the cons_label and gt_label of a row (NULL where the node is on one side only).
# Tree 1 = constructed, tree 2 = ground truth: a "deletion" is a node only in the constructed tree (hallucinated),
# an "insertion" a node only in the ground truth (omitted), a "rename" a node pair whose tag or attribute keys differ.
_ELEMENT_LABEL = "json_extract_string(e.value, '$')"
_RENAMED_FROM, _RENAMED_TO = (f"json_extract_string(e.value, '$[{i}]')" for i in (0, 1))
APTED_OPERATIONS = {
    "deletion": ("deletions", _ELEMENT_LABEL, "NULL"),
    "insertion": ("insertions", "NULL", _ELEMENT_LABEL),
    "rename": ("renames", _RENAMED_FROM, _RENAMED_TO),
    "match": ("matches", _ELEMENT_LABEL, _ELEMENT_LABEL),
}
APTED_MISMATCHES = [kind for kind in APTED_OPERATIONS if kind != "match"]
# A node label is `tag` or `tag:{key__<attr>:{hidden_value}}...` (see convert_xml_to_apted). The tag may hold ':' itself.
APTED_ATTRIBUTES_REGEX = r":\{key__.*$"
APTED_ATTRIBUTE_KEY_REGEX = r"\{key__(.+?):\{hidden_value\}\}"
RENAME_TAG, RENAME_ATTRIBUTES, RENAME_BOTH = "tag", "attributes", "both"

# STCS: flattened chunk content, and the window of the encoder
STCS_GT, STCS_CON = (
    "gt",
    "cons",
)  # direction = the chunked (source) tree: GT chunks read in CON, CON chunks read in GT
STCS_PATH_SEPARATOR = (
    "/"  # steps of a chunk root path: tag names without namespace and index
)
STCS_VALUE_SEPARATOR = (
    " "  # flattened content: the values of a chunk, in document order
)
ENCODER_SPECIAL_TOKENS = (
    2  # [CLS] and [SEP]: the encoder window holds `max_seq_length` minus these
)

# SQL fragments derived from the config above (keeps the queries free of repeated literals)
TREATMENT_SQL = reduce(
    lambda expr, kv: f"replace({expr}, '{kv[0]}', '{kv[1]}')",
    TREATMENT_LABELS.items(),
    '"strategy"',
)
# ground-truth path as logged, relative to --base_data_dir
GT_RELATIVE_PATH_SQL = (
    'CASE "schema" '
    + " ".join(f"WHEN '{s}' THEN {c['gt_column']}" for s, c in SCHEMAS.items())
    + " END"
)

# Logging
# -------


# %% Setup
logger = logging.getLogger(__name__)


def configure_logging(verbose: int):
    # Decision: only OUR logger drops to DEBUG. The root stays at INFO, so that duckdb, transformers
    # and urllib3 do not flood the output with their own debug records.
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)


# Analysis Connection
# -------------------

# Decision: one fresh in-memory connection per run, so UDFs are registered once (no remove_function dance).
conn = ddb.connect()


def sql_literal(value) -> str:
    """Quotes a value as a SQL string literal. File locations come from the CLI and may hold apostrophes."""
    return "'" + str(value).replace("'", "''") + "'"


def debug_query(message: str, sql: str):
    """Logs `message` at DEBUG, filled with the one-row result of `sql`. The query only runs when DEBUG is on."""
    if logger.isEnabledFor(logging.DEBUG):
        (row,) = conn.execute(
            sql
        ).fetchall()  # fetchall, not fetchone: an unfinished result blocks the connection
        logger.debug(message, *row)


def register(f, *arg_types, ret=VARCHAR):
    """Registers a Python function as a DuckDB UDF under its own name. Types are explicit, not inferred."""
    conn.create_function(f.__name__, f, list(arg_types), ret)


# Service Loading
# ---------------


# Decision: heavy resources are lazy, so importing the module (or `--help`) stays instant.
# `main` warms them up front: a failure inside a UDF would be swallowed by `json_udf`.
@cache
def validator(mschema: str):
    return matls.get_xmlschema_validator(SCHEMAS[mschema]["xsd"])


@cache
def embedding_model():
    return SentenceTransformer(EMBEDDING_MODEL)


# Operations: tree basics
# -----------------------


def parse_xml_file(path: str | Path):
    return etree.parse(path)


def parse_xml_string(data: str):
    return etree.fromstring(data.encode())


def resolve_xml_content(r: dict) -> str:
    return r["resolutions"][0]["working_copy_xml_blueprint"]["content"]


def replace_gap_placeholders(xml_text: str) -> str:
    """Replace placeholders with `not-derived-<gap_id>`."""

    def _repl(match: re.Match[str]) -> str:
        gap_id = match.group(1).lower()
        return f"not-derived-{gap_id}"

    return GAP_REGEX.sub(_repl, xml_text)


def cleanup_gap_failures(xml_data: str):
    return replace_gap_placeholders(xml_data)


def cleanup_special_characters(xml_data: str):
    return re.sub("&", "&amp;", xml_data)


def outcome_xml(outcome_json: str) -> str:
    """Cleaned XML string of a run outcome. Raises if the run has no resolutions."""
    return cleanup_special_characters(
        cleanup_gap_failures(resolve_xml_content(json.loads(outcome_json)))
    )


def outcome_tree(outcome_json: str):
    return parse_xml_string(outcome_xml(outcome_json))


class NodeInfo(TypedDict):
    tag: str
    depth: int  # <-- `depth`
    degree: int  # <-- `out`
    is_leaf: bool  # <=> (degree == 0)
    attributes: dict
    attributes_count: int
    has_attributes: bool
    text: str | None
    has_text: bool
    path: str | None


class TreeInfo(TypedDict):
    size: int  # <-- |_nodes|, `size`
    size_with_attributes: int  # <-- |_nodes| + SUM(n.attributes_count), `size+a`
    _nodes: list[NodeInfo]


def get_root(tree):
    """Retrieves a root of the provided tree"""
    return tree.getroot() if hasattr(tree, "getroot") else tree


def get_tree_info(tree) -> TreeInfo:
    root = etree.ElementTree(get_root(tree))

    def _get_node_info(node) -> NodeInfo:
        return {
            "tag": "comment" if isinstance(node, etree._Comment) else node.tag,
            "depth": len(list(node.iterancestors())),
            "degree": len(node),
            "is_leaf": len(node) == 0,
            "attributes": dict(node.attrib.items()),
            "attributes_count": len(node.attrib.keys()),
            "has_attributes": bool(node.attrib),
            "text": node.text,
            "has_text": bool(node.text.strip()) if node.text else False,
            "path": None
            if isinstance(node, etree._Comment)
            else root.getelementpath(node),
        }

    nodes_info = list(map(_get_node_info, root.iter()))
    return {
        "size": len(nodes_info),
        "size_with_attributes": len(nodes_info)
        + sum(n["attributes_count"] for n in nodes_info),
        "_nodes": nodes_info,
    }


def json_udf(fail: Callable[[str], dict]):
    """
    Wraps `f` into a UDF that returns JSON and never raises: DuckDB aborts the whole query on an exception,
    and one broken XML must not take down 700 runs. `fail(error_message)` builds the failure payload.
    """

    def decorate(f):
        @wraps(f)
        def udf(*args):
            try:
                return json.dumps(f(*args))
            except Exception as e:  # noqa: BLE001
                logger.debug("%s failed: %r", f.__name__, e)
                return json.dumps(fail(str(e)))

        return udf

    return decorate


# Operations: tree info (Nr Parseable, size, size+a, depth, out)
# --------------------------------------------------------------

tree_failure = lambda error: {"parsed": False, "tree_info": None, "error": error}
tree_success = lambda tree: {
    "parsed": True,
    "tree_info": get_tree_info(tree),
    "error": None,
}


@json_udf(tree_failure)
def constructed_tree_info_json(outcome_json: str):
    return tree_success(outcome_tree(outcome_json))


@json_udf(tree_failure)
def ground_truth_tree_info_json(ground_truth_path: str):
    # Decision: gets the full path. `create_cases` joins --base_data_dir in SQL, so the UDFs need no global.
    return tree_success(parse_xml_file(ground_truth_path))


register(constructed_tree_info_json, VARCHAR)
register(ground_truth_tree_info_json, VARCHAR)


# Operations: COR (syntactical correspondence)
# --------------------------------------------


class ValidationInfo(TypedDict):
    completed_ok: bool
    is_valid_xml: bool
    error_count: int
    validation_errors: list[dict]
    failure: str | None = None


incorrect_validation: Callable[[str], ValidationInfo] = lambda failure: {
    "completed_ok": False,
    "is_valid_xml": False,
    "error_count": 0,
    "validation_errors": [],
    "failure": failure,
}


def validation_response_to_info(validated) -> ValidationInfo:
    if not isinstance(validated, tuple):
        return incorrect_validation(
            f"Incorrect validation output. Expected a tuple, got: {validated}."
        )
    is_ok, errors = validated
    return {
        "completed_ok": True,
        "is_valid_xml": is_ok and not errors,
        "error_count": len(errors),
        "validation_errors": [
            {
                "reason": e.reason,
                "error_kind": e.__class__.__name__,
                # where the error sits; getattr, because not every error type of xmlschema carries both
                "path": getattr(e, "path", None),
                "line": getattr(e, "sourceline", None),
            }
            for e in errors
        ],
    }


@json_udf(incorrect_validation)
def validate_xml_json(outcome_json: str, mschema: str):
    # Decision: one UDF taking the schema key, instead of a dwc and an eml twin.
    return validation_response_to_info(
        validator(mschema).validate(outcome_xml(outcome_json))
    )


register(validate_xml_json, VARCHAR, VARCHAR)

# Operations: SIMstr (structural tree similarity) via APTED, plus JIPn, JIPp, APTEDbr
# -----------------------------------------------------------------------------------


def convert_xml_to_apted(root):
    # Label = tag + sorted attribute KEYS. Attribute values are hidden on purpose: they belong to SIMsemA.
    attr_parts = [
        f"{{key__{k}:{{hidden_value}}}}" for k, _v in sorted(root.attrib.items())
    ]
    root_tag = "comment" if isinstance(root, etree._Comment) else root.tag
    node_label = f"{root_tag}:{':'.join(attr_parts)}" if root.attrib else root_tag
    return apted.helpers.Tree(node_label, *map(convert_xml_to_apted, root))


def xml_to_apted_tree(tree):
    return convert_xml_to_apted(get_root(tree))


def apted_tree_size(tree):
    return 1 + sum(map(apted_tree_size, tree.children))


def normalise_apted_edit_distance(raw_distance, tree1, tree2):
    max_dist = apted_tree_size(tree1) + apted_tree_size(tree2)
    return raw_distance / max_dist if max_dist > 0 else 0


class TreeEditBreakdownInfo(TypedDict):
    deletions: list
    insertions: list
    renames: list
    matches: list
    deletions_count: int
    insertions_count: int
    renames_count: int
    matches_count: int


def get_error_breakdown(apted_edit_mapping) -> TreeEditBreakdownInfo:
    """Splits an edit mapping by edit kind. Tree 1 = constructed, tree 2 = ground truth (see compute_apted_info_json)."""
    breakdown = {"deletions": [], "insertions": [], "renames": [], "matches": []}
    for node1, node2 in apted_edit_mapping:
        if node1 is None:  # only in ground truth: massi omitted it
            breakdown["insertions"].append(node2.name)
        elif node2 is None:  # only in constructed: massi hallucinated it
            breakdown["deletions"].append(node1.name)
        elif node1.name != node2.name:  # in both, tag or attribute keys differ
            breakdown["renames"].append((node1.name, node2.name))
        else:
            breakdown["matches"].append(node1.name)
    return {
        **breakdown,
        **{f"{kind}_count": len(nodes) for kind, nodes in breakdown.items()},
    }


def jaccard_index(node_key: str, cons_tree: TreeInfo, gt_tree: TreeInfo) -> float:
    cons_data, gt_data = (
        {n[node_key] for n in t["_nodes"]} for t in (cons_tree, gt_tree)
    )
    return len(cons_data & gt_data) / len(cons_data | gt_data)


@json_udf(lambda error: {"failed": error})
def compute_apted_info_json(outcome_json: str, ground_truth_tree_path: str):
    cons_tree, gt_tree = (
        outcome_tree(outcome_json),
        parse_xml_file(ground_truth_tree_path),
    )
    cons_apted, gt_apted = xml_to_apted_tree(cons_tree), xml_to_apted_tree(gt_tree)
    apted_result = apted.APTED(
        cons_apted, gt_apted
    )  # tree 1 = constructed, tree 2 = ground truth
    distance = apted_result.compute_edit_distance()
    norm_distance = normalise_apted_edit_distance(distance, cons_apted, gt_apted)
    cons_info, gt_info = get_tree_info(cons_tree), get_tree_info(gt_tree)
    return {
        "ted_distance": distance,
        "norm_ted_distance": norm_distance,
        "sts_metric": 1 - norm_distance,  # SIMstr
        "ted_breakdown": get_error_breakdown(
            apted_result.compute_edit_mapping()
        ),  # APTEDbr
        "jaccard_info": {  # JIPn, JIPp
            "node_index": jaccard_index("tag", cons_info, gt_info),
            "path_index": jaccard_index("path", cons_info, gt_info),
        },
    }


register(compute_apted_info_json, VARCHAR, VARCHAR)

# Operations: SIMsemT, SIMsemA (semantic value similarity)
# --------------------------------------------------------


@cache
def embed(value: str):
    # Decision: memoised. Encoding dominates the runtime and ground-truth values recur across treatments.
    # sentence-transformers shows a "Batches" tqdm bar per call whenever the root logger is at INFO or DEBUG,
    # which it now is. One bar per node value would bury the log, so it is switched off.
    return embedding_model().encode(value, show_progress_bar=False).reshape(1, -1)


def compute_cos_similarity(v1: str, v2: str) -> float:
    if v1 == v2:
        return SIM_IDENTICAL
    if (
        NOT_DERIVED in v1 or NOT_DERIVED in v2
    ):  # unfilled gap counts as maximally dissimilar (acos(-1) = pi)
        return SIM_NOT_DERIVED
    if not v1 or not v2:  # empty values are treated the same as not-derived
        return SIM_NOT_DERIVED
    return cosine_similarity(embed(v1), embed(v2))[0][0].item()
# Note: node values reach this function JSON-encoded (an empty text is `""`, a missing one `null`), so the emptiness of
# a node is decided in `create_semantic_similarities` from `node_has_<feature>`, not here. DuckDB does not call a UDF
# with a SQL NULL argument either, so the empty-value branch above only guards plain empty strings.


register(compute_cos_similarity, VARCHAR, VARCHAR, ret=DOUBLE)


# Operations: STCS (semantic tree content similarity)
# ---------------------------------------------------

# A path is the sequence of tag names from the root, without namespaces and indices. The directional score
# S(source -> target) is the mean, over the chunks of the source tree, of the similarity of the chunk to the content
# found in the target tree at the same path. It is computed twice, with the roles swapped:
#   stcs_gt       = S(GT -> CON): the chunks of the ground truth, read in the constructed tree;
#   stcs_cons     = S(CON -> GT): the chunks of the constructed tree, read in the ground truth;
#   stcs_harmonic = their harmonic mean (NULL if either is NULL, 0 if either is 0).
# These are means of similarities, not counts of matched items: they are not precision, recall or F1.
# The source tree is cut into chunks, from the root down:
#   1. a leaf is a chunk;
#   2. a node whose children are all of one tag, at least two (siblings), is a chunk, rooted at the node;
#   3. a node whose children are all leaves is a chunk, rooted at the node;
#   4. otherwise the node is split: a group of two or more same-tag children is one chunk, rooted at the group's
#      path (all creators together), and every other child is cut by the same rule.
# Decision (rule 4): a group is cut out, not the whole parent. In EML `dataset` holds the creators next to the
# title and the abstract: cutting at the parent would make the whole dataset one chunk.
# A chunk root path is unique within the tree, and nothing below a chunk root is cut again.
# The target tree is not cut. For a chunk with root path p it contributes every node on p (the siblings of a
# group, in document order), each with everything below it. No node on p: no match, the chunk scores 0, and the
# target columns of the chunk table are NULL (a left join). There is no fallback to an ancestor: a node
# cannot exist below an ancestor that does not exist, and an ancestor holds other content.
# Flattening: the text and attribute values of the chunk's nodes in document order, separated by a space. Each
# chunk starts with its preamble: the values of the nodes above its root (from the root down). Decision: container
# values (such as the attributes of the root) belong to no chunk otherwise. Limitation: the preamble is repeated in
# every chunk below its node. It weighs once per chunk, and it makes short chunks more alike.
# Decision (placeholders): `not-derived-` values are ordinary content, in both directions, as in SIMsemT / SIMsemA.
# An abstention is therefore compared as text, not skipped. A chunk without any value of its own (preamble not
# counted) is skipped as a source. A matched target without any value of its own scores 0 and its flattened content
# is NULL: else it would be credited for its preamble.
# Chunk similarity is 1 - acos(cos) / pi with the cosine of `compute_cos_similarity`, as in SIMsemT / SIMsemA.
# The encoder reads `max_seq_length` tokens only: a longer flattened content is cut. `src_tokens`, `tgt_tokens` and
# `truncated` of the chunk table say where that happened.
# Limitations: chunk boundaries come from the source tree, so the two directions need not agree. `stcs_cons` measures
# agreement with the GT, not correctness: a correct field that the GT lacks scores 0.


class Chunk(NamedTuple):
    path: tuple[str, ...]
    elements: tuple  # one node, or the siblings of a group


def local_name(tag) -> str:
    return etree.QName(tag).localname


def element_children(element) -> list:
    return [
        child for child in element if isinstance(child.tag, str)
    ]  # comments and instructions have no tag name


def own_values(element) -> list[str]:
    """Text and attribute values of the node itself, whitespace-trimmed, empty ones left out"""
    values = [element.text or "", *element.attrib.values()]
    return [stripped for v in values if (stripped := v.strip())]


def subtree_values(elements) -> list[str]:
    """Values of the given nodes and everything below them, in document order"""
    return [
        v
        for element in elements
        for node in element.iter()
        if isinstance(node.tag, str)
        for v in own_values(node)
    ]


def ancestors_of(elements) -> list:
    """The distinct nodes above the given ones, root first"""
    seen = {}
    for element in elements:
        seen.update({node: None for node in reversed(list(element.iterancestors()))})
    return list(seen)


def chunk_tree(element, path: tuple[str, ...] | None = None) -> list[Chunk]:
    """Cuts the tree below `element` into chunks, in document order"""
    path = path or (local_name(element.tag),)
    children = element_children(element)
    tags = [local_name(child.tag) for child in children]
    is_sibling_group = len(children) > 1 and len(set(tags)) == 1
    if not children or is_sibling_group or not any(map(element_children, children)):
        return [Chunk(path, (element,))]
    parts = []
    for tag in dict.fromkeys(tags):  # first appearance order
        members = tuple(child for child, t in zip(children, tags) if t == tag)
        parts += (
            [Chunk((*path, tag), members)]
            if len(members) > 1
            else chunk_tree(members[0], (*path, tag))
        )
    return parts


def nodes_at(root, path: tuple[str, ...]) -> list:
    """Every node of the tree on the path, in document order"""
    nodes = [root] if local_name(root.tag) == path[0] else []
    for tag in path[1:]:
        nodes = [
            child
            for node in nodes
            for child in element_children(node)
            if local_name(child.tag) == tag
        ]
    return nodes


def elements_xml(elements) -> str:
    """The nodes as XML, one after the other (a group of siblings is therefore not a single document)"""
    return "".join(
        etree.tostring(element, encoding="unicode", with_tail=False)
        for element in elements
    )


@cache
def token_count(text: str) -> int:
    return len(embedding_model().tokenizer(text, add_special_tokens=False)["input_ids"])


def flatten(values: list[str]) -> str | None:
    return STCS_VALUE_SEPARATOR.join(values) or None


def chunk_comparison_rows(source_root, target_root) -> list[dict]:
    """One row per chunk of the source tree with the content of the target tree at its path. The target columns are
    None for a chunk without a node on the path."""
    rows = []
    for chunk in chunk_tree(source_root):
        content = subtree_values(chunk.elements)
        if not content:
            continue  # nothing to compare: a node without any value below it
        preamble = [
            v for node in ancestors_of(chunk.elements[:1]) for v in own_values(node)
        ]
        src_flat = flatten([*preamble, *content])
        matched = nodes_at(target_root, chunk.path)
        tgt_content = subtree_values(matched)
        tgt_preamble = [v for node in ancestors_of(matched) for v in own_values(node)]
        tgt_flat = flatten([*tgt_preamble, *tgt_content]) if tgt_content else None
        rows.append(
            {
                "src_root_path": STCS_PATH_SEPARATOR.join(chunk.path),
                "src_subtree": elements_xml(chunk.elements),
                "src_preamble": flatten(preamble),
                "src_flat": src_flat,
                "src_tokens": token_count(src_flat),
                "tgt_n_nodes": len(matched) or None,
                "tgt_subtree": elements_xml(matched) if matched else None,
                "tgt_preamble": flatten(tgt_preamble) if matched else None,
                "tgt_flat": tgt_flat,
                "tgt_tokens": token_count(tgt_flat) if tgt_flat else None,
            }
        )
    return rows


@json_udf(lambda error: {"error": error, "rows": []})
def stcs_comparison_json(outcome_json: str, ground_truth_tree_path: str):
    gt_root, cons_root = (
        get_root(parse_xml_file(ground_truth_tree_path)),
        get_root(outcome_tree(outcome_json)),
    )
    directions = ((STCS_GT, gt_root, cons_root), (STCS_CON, cons_root, gt_root))
    rows = [
        {"direction": d, **row}
        for d, source, target in directions
        for row in chunk_comparison_rows(source, target)
    ]
    return {"error": None, "rows": rows}


register(stcs_comparison_json, VARCHAR, VARCHAR)


# Steps
# -----


def dwca_count_sql(key: str) -> str:
    """SQL reading one integer out of the dict text in DWCA_INFO_COLUMN (NULL if it is missing).
    A regex instead of the notebook's quote replacement: it survives apostrophes elsewhere in the dict."""
    return rf"""TRY_CAST(regexp_extract({DWCA_INFO_COLUMN}, '[''"]{key}[''"]\s*:\s*(\d+)', 1) AS INT)"""


def load_experiment_log(log_csv):
    """Step 0: load the log"""
    logger.info("Step 0: loading the run log %s", log_csv)
    # Decision: a surrogate `log_row` id. It lets the export join metrics back to the exact input row,
    # without relying on (case, schema, strategy) being unique. It is dropped again on export.
    # Decision: an explicit retain list (not a drop list). The log has pandas merge artifacts
    # (`Unnamed: 0_x`, dotted `best_oa_location.*`), and a missing column fails with a clear binder error.
    columns = ", ".join(f'"{c}"' for c in RETAINED_LOG_COLUMNS)
    conn.sql(f"""
    CREATE OR REPLACE TABLE experiment_log AS
    SELECT row_number() OVER () AS log_row, {columns},
        {dwca_count_sql(DWCA_KEY_ALL_FILES)} - {dwca_count_sql(DWCA_KEY_XML_FILES)} AS {NR_DATA_FILES_COLUMN}
    FROM {sql_literal(log_csv)}
    """)
    debug_query(
        "experiment_log: %d rows, %d cases, %d repeated (case, schema, strategy) keys, %d without nr_data_files",
        f"""
        SELECT COUNT(*), COUNT(DISTINCT case_id),
            COUNT(*) - COUNT(DISTINCT (case_id, "schema", strategy)),
            COUNT(*) - COUNT({NR_DATA_FILES_COLUMN})
        FROM experiment_log
    """,
    )


def create_cases(base_data_dir):
    """Step 2.1: cases, one row per case x schema x treatment"""
    logger.info(
        "Step 2.1: parsing the constructed and ground-truth trees (base data dir %s)",
        base_data_dir,
    )
    # Holds `success`, Nr Parseable (`parsed`), size / size+a for the constructed and the ground-truth tree.
    # The node lists stay as JSON here and are unnested in the next step.
    conn.sql(f"""
    CREATE OR REPLACE TABLE cases AS
    WITH runs AS (
        SELECT
            log_row,
            case_id,
            "schema" AS mschema,
            {TREATMENT_SQL} AS treatment_repl,
            success,
            outcome_json,
            {sql_literal(base_data_dir)} || '/' || {GT_RELATIVE_PATH_SQL} AS gt_path
        FROM experiment_log
    ), infos AS (
        SELECT *,
            constructed_tree_info_json(outcome_json) AS cons_json,
            ground_truth_tree_info_json(gt_path) AS gt_json
        FROM runs
    )
    SELECT
        log_row, case_id, mschema, treatment_repl, success, outcome_json, gt_path,
        json_extract(cons_json, '$.parsed')::BOOLEAN AS parsed,
        json_extract(cons_json, '$.tree_info.size')::INT AS tree_size,
        json_extract(cons_json, '$.tree_info.size_with_attributes')::INT AS tree_size_with_attrs,
        json_extract(cons_json, '$.tree_info._nodes') AS cons_nodes,
        json_extract(gt_json, '$.parsed')::BOOLEAN AS gt_parsed,
        json_extract(gt_json, '$.tree_info.size')::INT AS gt_tree_size,
        json_extract(gt_json, '$.tree_info.size_with_attributes')::INT AS gt_tree_size_with_attrs,
        json_extract(gt_json, '$.tree_info._nodes') AS gt_nodes
    FROM infos
    """)
    debug_query(
        "cases: %d rows, constructed tree parsed in %d, failed in %d, no outcome in %d; "
        "ground truth failed to parse in %d",
        """
        SELECT COUNT(*), COUNT(*) FILTER (WHERE parsed), COUNT(*) FILTER (WHERE NOT parsed),
            COUNT(*) FILTER (WHERE parsed IS NULL), COUNT(*) FILTER (WHERE NOT gt_parsed OR gt_parsed IS NULL)
        FROM cases
    """,
    )


def create_tree_nodes():
    """Step 2.2: nodes, one row per node of either tree (depth, out, text, attributes)"""
    logger.info("Step 2.2: unnesting the nodes of the parsed trees")
    # Decision: one long table with a `side` column instead of separate constructed / ground-truth tables.
    # Like the notebook, ground-truth nodes are kept only for cases where the constructed tree parsed,
    # so both sides pair up. Values stay JSON-encoded (json_extract) to reproduce the reported numbers.
    conn.sql(f"""
    CREATE OR REPLACE TABLE tree_nodes AS
    SELECT
        c.case_id, c.mschema, c.treatment_repl, c.side,
        json_extract(n.value, '$.tag') AS node_tag,
        json_extract(n.value, '$.path') AS node_path,
        json_extract(n.value, '$.depth')::INT AS node_depth,
        json_extract(n.value, '$.degree')::INT AS node_degree,
        json_extract(n.value, '$.text') AS node_text,
        json_extract(n.value, '$.has_text')::BOOLEAN AS node_has_text,
        json_extract(n.value, '$.attributes') AS node_attributes,
        json_extract(n.value, '$.has_attributes')::BOOLEAN AS node_has_attributes
    FROM (
        SELECT case_id, mschema, treatment_repl, '{SIDE_CONS}' AS side, cons_nodes AS nodes FROM cases WHERE parsed
        UNION ALL
        SELECT case_id, mschema, treatment_repl, '{SIDE_GT}' AS side, gt_nodes AS nodes FROM cases WHERE parsed
    ) AS c, json_each(c.nodes) AS n
    """)
    debug_query(
        "tree_nodes: %d nodes (%d constructed, %d ground truth) from %d cases",
        f"""
        SELECT COUNT(*), COUNT(*) FILTER (WHERE side = '{SIDE_CONS}'),
            COUNT(*) FILTER (WHERE side = '{SIDE_GT}'), COUNT(DISTINCT (case_id, mschema, treatment_repl))
        FROM tree_nodes
    """,
    )


def create_validation():
    """Step 3: COR = 1 - |errors| / size+a"""
    logger.info("Step 3: validating the generated XML against the schemas (COR)")
    # NOTE: compute COR for all instances
    # Decision: the validator runs once per case. Its JSON answer is kept in `validation_raw`, and both the case
    # table (`validation`) and the error table (`validation_errors`) are read from it.
    conn.sql("""
    CREATE OR REPLACE TABLE validation_raw AS
    SELECT c.case_id, c.mschema, c.treatment_repl, c.tree_size_with_attrs,
        validate_xml_json(c.outcome_json, c.mschema) AS validation_json
    FROM cases AS c
    """)
    conn.sql("""
    CREATE OR REPLACE TABLE validation AS
    SELECT case_id, mschema, treatment_repl,
        json_extract(validation_json, '$.completed_ok')::BOOLEAN AS validation_completed_ok,
        json_extract(validation_json, '$.is_valid_xml')::BOOLEAN AS validation_is_valid_xml,
        json_extract(validation_json, '$.error_count')::INT AS validation_error_count,
        1 - validation_error_count / tree_size_with_attrs AS cor
    FROM validation_raw
    WHERE validation_completed_ok
    """)
    # One row per schema-validation error: the numerator of COR, with what went wrong and where. A case without
    # errors has no row (see `validation`: error_count = 0). `error_index` numbers the errors of a case from 0,
    # in the order of the validator. `path` and `line` are NULL where the error type has none.
    conn.sql("""
    CREATE OR REPLACE TABLE validation_errors AS
    SELECT r.case_id, r.mschema, r.treatment_repl,
        e.key::INT AS error_index,
        json_extract_string(e.value, '$.error_kind') AS error_kind,
        json_extract_string(e.value, '$.reason') AS reason,
        json_extract_string(e.value, '$.path') AS path,
        json_extract(e.value, '$.line')::INT AS line
    FROM validation_raw AS r, json_each(json_extract(r.validation_json, '$.validation_errors')) AS e
    """)
    debug_query(
        "validation: kept %d of %d cases, dropped %d (schema-valid, unparsed or validation failed); "
        "validation_errors: %d errors in %d cases",
        """
        SELECT (SELECT COUNT(*) FROM validation), (SELECT COUNT(*) FROM cases),
            (SELECT COUNT(*) FROM cases) - (SELECT COUNT(*) FROM validation),
            (SELECT COUNT(*) FROM validation_errors),
            (SELECT COUNT(DISTINCT (case_id, mschema, treatment_repl)) FROM validation_errors)
    """,
    )


def create_apted():
    """Step 4: SIMstr, JIPn, JIPp, APTEDbr (counts in `apted`, the nodes behind them in `apted_operations`)"""
    logger.info(
        "Step 4: computing tree edit distances with APTED (slow on large trees)"
    )
    # Computed for parsed cases only: the others would return {"failed": ...} anyway, after parsing twice.
    # The slow UDF runs once, into `apted_raw`. `apted` and `apted_operations` are both read from it.
    conn.sql("""
    CREATE OR REPLACE TABLE apted_raw AS
    SELECT case_id, mschema, treatment_repl,
        compute_apted_info_json(outcome_json, gt_path) AS apted_info
    FROM cases
    WHERE parsed
    """)
    conn.sql("""
    CREATE OR REPLACE TABLE apted AS
    SELECT case_id, mschema, treatment_repl,
        json_extract_string(apted_info, '$.failed') AS apted_error,
        json_extract(apted_info, '$.ted_distance')::DOUBLE AS apted_distance,
        json_extract(apted_info, '$.norm_ted_distance')::DOUBLE AS apted_norm_distance,
        json_extract(apted_info, '$.sts_metric')::DOUBLE AS sim_str,
        json_extract(apted_info, '$.jaccard_info.node_index')::DOUBLE AS jip_n,
        json_extract(apted_info, '$.jaccard_info.path_index')::DOUBLE AS jip_p,
        json_extract(apted_info, '$.ted_breakdown.deletions_count')::INT AS apted_deletions,
        json_extract(apted_info, '$.ted_breakdown.insertions_count')::INT AS apted_insertions,
        json_extract(apted_info, '$.ted_breakdown.renames_count')::INT AS apted_renames,
        json_extract(apted_info, '$.ted_breakdown.matches_count')::INT AS apted_matches
    FROM apted_raw
    """)
    one_kind = lambda kind, key, cons, gt: (
        f"""
        SELECT r.case_id, r.mschema, r.treatment_repl, '{kind}' AS op_kind, e.key::INT AS op_index,
            {cons} AS cons_label, {gt} AS gt_label
        FROM apted_raw AS r, json_each(json_extract(r.apted_info, '$.ted_breakdown.{key}')) AS e
        WHERE json_extract_string(r.apted_info, '$.failed') IS NULL"""
    )
    all_kinds = " UNION ALL ".join(
        one_kind(kind, *spec) for kind, spec in APTED_OPERATIONS.items()
    )
    # One row per edit operation. The tags are the labels without their attribute keys. A rename changes the tag, the
    # attribute keys, or both.
    conn.sql(f"""
    CREATE OR REPLACE TABLE apted_operations AS
    WITH ops AS ({all_kinds}),
    tagged AS (
        SELECT *,
            regexp_replace(cons_label, '{APTED_ATTRIBUTES_REGEX}', '') AS cons_tag,
            regexp_replace(gt_label, '{APTED_ATTRIBUTES_REGEX}', '') AS gt_tag,
            list_sort(regexp_extract_all(cons_label, '{APTED_ATTRIBUTE_KEY_REGEX}', 1)) AS cons_attribute_keys,
            list_sort(regexp_extract_all(gt_label, '{APTED_ATTRIBUTE_KEY_REGEX}', 1)) AS gt_attribute_keys
        FROM ops
    )
    SELECT case_id, mschema, treatment_repl, op_kind, op_index, cons_label, gt_label, cons_tag, gt_tag,
        CASE WHEN op_kind = 'rename' THEN
            CASE WHEN cons_tag <> gt_tag AND cons_attribute_keys <> gt_attribute_keys THEN '{RENAME_BOTH}'
                 WHEN cons_tag <> gt_tag THEN '{RENAME_TAG}'
                 ELSE '{RENAME_ATTRIBUTES}' END
        END AS rename_cause
    FROM tagged
    """)
    debug_query(
        "apted: %d cases computed, %d failed (NULL sim_str); apted_operations: %d operations, %d of them mismatches",
        f"""
        SELECT (SELECT COUNT(*) FROM apted),
            (SELECT COUNT(*) FILTER (WHERE apted_error IS NOT NULL) FROM apted),
            (SELECT COUNT(*) FROM apted_operations),
            (SELECT COUNT(*) FROM apted_operations WHERE op_kind <> 'match')
    """,
    )


def create_co_present_nodes():
    """Step 4.5: number of co-present nodes per parsed case"""
    logger.info("Step 4.5: counting the co-present nodes (same path in both trees)")
    # Decision: every parsed case gets a row, with 0 when no path is shared. SIMsemT and SIMsemA are means over
    # co-present nodes, so they are undefined (NULL) at 0. This count makes that case visible and explainable:
    # a constructed tree whose element names sit in another XML namespace shares only the root path with the
    # ground truth, so it has nr_co_present_nodes = 1. Its root pair (usually without text) is not scored,
    # so SIMsemT is NULL there.
    conn.sql(f"""
    CREATE OR REPLACE TABLE co_present AS
    SELECT c.case_id, c.mschema, c.treatment_repl, COUNT(g.case_id) AS nr_co_present_nodes
    FROM cases AS c
        LEFT JOIN (
            SELECT a.case_id, a.mschema, a.treatment_repl
            FROM tree_nodes AS a
                JOIN tree_nodes AS b
                    ON  a.node_path = b.node_path
                    AND a.case_id = b.case_id
                    AND a.mschema = b.mschema
                    AND a.treatment_repl = b.treatment_repl
            WHERE a.side = '{SIDE_CONS}' AND b.side = '{SIDE_GT}'
        ) AS g USING (case_id, mschema, treatment_repl)
    WHERE c.parsed
    GROUP BY ALL
    """)
    debug_query(
        "co_present: %d parsed cases, %d with at most the root in common",
        """
        SELECT COUNT(*), COUNT(*) FILTER (WHERE nr_co_present_nodes <= 1) FROM co_present
    """,
    )


def create_semantic_similarities():
    """Steps 5 and 6: SIMsemT (text) and SIMsemA (attributes)"""
    # Decision: the notebook's eight copy-pasted tables (2 schemas x 2 treatments x text / attributes)
    # become one loop over the node feature. Treatments no longer need separate tables: the join key has them.
    for feat, metric in SEM_METRICS.items():
        logger.info("Steps 5 and 6: semantic similarity of node %s (%s)", feat, metric)
        # Node pairs: the same path in the constructed and the ground-truth tree, where the ground-truth node
        # carries the feature. `pair_case` tells whether the constructed node does too: a `both` pair is compared by
        # value, a `gt_only` pair is maximally dissimilar (see PAIR_* above).
        # Decision: the emptiness comes from `node_has_<feature>` (whitespace-only text is empty), not from the
        # string: the node values are JSON-encoded, so an empty text arrives as `""` or `null`, which never is "".
        # The values of a side without the feature are NULL in the table, so the exports show no `null` or `""`.
        conn.sql(f"""
        CREATE OR REPLACE TABLE sem_pairs_{feat} AS
        SELECT c.case_id, c.mschema, c.treatment_repl, c.node_path, c.node_tag,
            CASE WHEN c.node_has_{feat} THEN '{PAIR_BOTH}' ELSE '{PAIR_GT_ONLY}' END AS pair_case,
            CASE WHEN c.node_has_{feat} THEN c.node_{feat} END AS cons_value,
            g.node_{feat} AS gt_value,
            CASE pair_case
                WHEN '{PAIR_BOTH}' THEN compute_cos_similarity(c.node_{feat}, g.node_{feat})
                ELSE {SIM_NOT_DERIVED} END AS cos_sim,
            -- angular similarity of the pair, as the metric below averages it (same DECIMAL cast)
            1 - acos(cos_sim::DECIMAL) / pi() AS ang_sim
        FROM tree_nodes AS c
            JOIN tree_nodes AS g
                ON  c.node_path = g.node_path                -- co-present nodes
                AND c.case_id = g.case_id                    -- in the same case
                AND c.mschema = g.mschema                    -- for the same metadata
                AND c.treatment_repl = g.treatment_repl      -- with the same information provider
        WHERE c.side = '{SIDE_CONS}' AND g.side = '{SIDE_GT}' AND g.node_has_{feat}
        """)
        # SVS = 1 - mean angular distance over the scored pairs. The DECIMAL cast (3 decimals) is kept from the
        # notebook: it rounds float noise such as 1.0000001 that would make acos() raise.
        # Decision: built from the parsed cases, LEFT JOINed to the pairs, so a case without pairs keeps its row
        # with nr_pairs_{feat} = 0. Its metric stays NULL (NULLIF avoids a division by zero): a mean over no
        # pairs is undefined, and 0 or 1 would claim a similarity that nothing was measured for.
        # Every scored pair has a ground-truth node with the feature, so `nr_pairs_<feat>` of the ground-truth
        # nodes with the feature (`nr_gt_<feat>`) have a co-present partner: that share is the coverage of the
        # metric (`pct_gt_<feat>_co_present`).
        # Against the ground truth (`ag_gt__`): the same sums, divided by every ground-truth node that carries the
        # feature, not only by the co-present ones. A ground-truth node without a partner in the constructed tree
        # (omitted, or at another path) adds 0 to the sum and 1 to the denominator, so a perfect output scores 1 and a
        # case without any pair scores 0 (COALESCE), not NULL. NULL only when the ground truth has no node with the
        # feature. Parsed cases only, like the other variants. It equals the metric times the coverage.
        conn.sql(f"""
        CREATE OR REPLACE TABLE sem_{feat} AS
        WITH gt_counts AS (
            SELECT case_id, mschema, treatment_repl, COUNT(*) AS nr_gt_{feat}
            FROM tree_nodes
            WHERE side = '{SIDE_GT}' AND node_has_{feat}
            GROUP BY ALL
        )
        SELECT case_id, mschema, treatment_repl,
            COUNT(p.case_id) AS nr_pairs_{feat},
            COALESCE(ANY_VALUE(g.nr_gt_{feat}), 0) AS nr_gt_{feat},
            1 - SUM(acos(p.cos_sim::DECIMAL)) / (pi() * NULLIF(COUNT(p.case_id), 0)) AS {metric},
            -- Sensitivity variant: the same mean, but a pair below SEM_THRESHOLD counts as 0. The denominator
            -- is unchanged (all scored pairs), so the value is never above the unmasked metric.
            SUM(CASE WHEN p.ang_sim >= {SEM_THRESHOLD} THEN p.ang_sim ELSE 0 END)
                / NULLIF(COUNT(p.case_id), 0) AS {metric}{SEM_THRESHOLD_SUFFIX},
            COALESCE(SUM(p.ang_sim), 0)
                / NULLIF(ANY_VALUE(g.nr_gt_{feat}), 0) AS {AG_GT_PREFIX}{metric},
            SUM(CASE WHEN p.ang_sim >= {SEM_THRESHOLD} THEN p.ang_sim ELSE 0 END)
                / NULLIF(ANY_VALUE(g.nr_gt_{feat}), 0) AS {AG_GT_PREFIX}{metric}{SEM_THRESHOLD_SUFFIX}
        FROM cases AS c
            LEFT JOIN sem_pairs_{feat} AS p USING (case_id, mschema, treatment_repl)
            LEFT JOIN gt_counts AS g USING (case_id, mschema, treatment_repl)
        WHERE c.parsed
        GROUP BY ALL
        """)
        debug_query(
            f"sem_pairs_{feat}: %d node pairs, %d without similarity; sem_{feat}: %d parsed cases, %d without pairs",
            f"""
            SELECT (SELECT COUNT(*) FROM sem_pairs_{feat}),
                (SELECT COUNT(*) FROM sem_pairs_{feat} WHERE cos_sim IS NULL),
                (SELECT COUNT(*) FROM sem_{feat}),
                (SELECT COUNT(*) FROM sem_{feat} WHERE nr_pairs_{feat} = 0)
        """,
        )
    logger.debug("embedding cache: %s", embed.cache_info())


def create_stcs():
    """Step 6.5: STCS, the semantic tree content similarity (see "Operations: STCS")"""
    logger.info(
        "Step 6.5: semantic tree content similarity (STCS): chunking, matching and comparing the chunks"
    )
    # Chunks and matches come from one UDF per parsed case; the similarity is computed in SQL like SIMsemT / SIMsemA.
    conn.sql("""
    CREATE OR REPLACE TABLE stcs_runs AS
    SELECT case_id, mschema, treatment_repl, stcs_comparison_json(outcome_json, gt_path) AS result
    FROM cases
    WHERE parsed
    """)
    window = embedding_model().max_seq_length - ENCODER_SPECIAL_TOKENS
    # Decision: the left join of the specification: a chunk without a node at its path in the other tree keeps its
    # row, with NULL for everything of the target side and a chunk similarity of 0.
    # The DECIMAL cast is the one of SIMsemT / SIMsemA (it rounds float noise such as 1.0000001 before acos()).
    conn.sql(f"""
    CREATE OR REPLACE TABLE stcs_chunks AS
    SELECT r.case_id, r.mschema, r.treatment_repl,
        json_extract_string(n.value, '$.direction') AS direction,
        json_extract_string(n.value, '$.src_root_path') AS src_root_path,
        json_extract_string(n.value, '$.src_subtree') AS src_subtree,
        json_extract_string(n.value, '$.src_preamble') AS src_preamble,
        json_extract_string(n.value, '$.src_flat') AS src_flat,
        json_extract(n.value, '$.tgt_n_nodes')::INT AS tgt_n_nodes,
        json_extract_string(n.value, '$.tgt_subtree') AS tgt_subtree,
        json_extract_string(n.value, '$.tgt_preamble') AS tgt_preamble,
        json_extract_string(n.value, '$.tgt_flat') AS tgt_flat,
        json_extract(n.value, '$.src_tokens')::INT AS src_tokens,
        json_extract(n.value, '$.tgt_tokens')::INT AS tgt_tokens,
        coalesce(src_tokens > {window}, FALSE) OR coalesce(tgt_tokens > {window}, FALSE) AS truncated,
        compute_cos_similarity(src_flat, tgt_flat) AS cos_sim,
        coalesce(1 - acos(cos_sim::DECIMAL) / pi(), 0) AS chunk_sim
    FROM stcs_runs AS r, json_each(json_extract(r.result, '$.rows')) AS n
    """)
    # one row per parsed case, also without chunks: a mean over nothing is NULL. F is the harmonic mean of the two.
    conn.sql(f"""
    CREATE OR REPLACE TABLE stcs AS
    SELECT *,
        CASE WHEN stcs_gt IS NULL OR stcs_cons IS NULL THEN NULL
            WHEN stcs_gt + stcs_cons = 0 THEN 0
            ELSE 2 * stcs_gt * stcs_cons / (stcs_gt + stcs_cons) END AS stcs_harmonic
    FROM (
        SELECT c.case_id, c.mschema, c.treatment_repl,
            COUNT(s.case_id) FILTER (WHERE s.direction = '{STCS_GT}') AS nr_chunks_gt,
            COUNT(s.tgt_n_nodes) FILTER (WHERE s.direction = '{STCS_GT}') AS nr_chunks_gt_matched,
            COUNT(s.case_id) FILTER (WHERE s.direction = '{STCS_CON}') AS nr_chunks_con,
            COUNT(s.tgt_n_nodes) FILTER (WHERE s.direction = '{STCS_CON}') AS nr_chunks_con_matched,
            AVG(s.chunk_sim) FILTER (WHERE s.direction = '{STCS_GT}') AS stcs_gt,
            AVG(s.chunk_sim) FILTER (WHERE s.direction = '{STCS_CON}') AS stcs_cons
        FROM cases AS c
            LEFT JOIN stcs_chunks AS s USING (case_id, mschema, treatment_repl)
        WHERE c.parsed
        GROUP BY ALL
    )
    """)
    debug_query(
        "stcs_runs: %d cases, %d failed (no chunks); stcs_chunks: %d chunks, %d matched, %d truncated",
        """
        SELECT (SELECT COUNT(*) FROM stcs_runs),
            (SELECT COUNT(*) FROM stcs_runs WHERE json_extract_string(result, '$.error') IS NOT NULL),
            (SELECT COUNT(*) FROM stcs_chunks), (SELECT COUNT(*) FROM stcs_chunks WHERE tgt_n_nodes IS NOT NULL),
            (SELECT COUNT(*) FROM stcs_chunks WHERE truncated)
    """,
    )


def create_node_comparisons():
    """Step 8: node-to-node comparisons, for exploration like the notebook's `..._spread` tables"""
    logger.info("Step 8: collecting the node-to-node comparisons")
    # Decision: one long table, one row per compared value pair, with a `feature` discriminator.
    # - text rows: one per co-present node pair, `node_attribute_key` is NULL;
    # - attributes rows: the notebook's "spread", but as a FULL OUTER join over the attribute keys of a
    #   co-present node pair. A key on one side only gets a NULL value on the other: NULL `gt_node_value`
    #   is an attribute massi hallucinated, NULL `node_value` one it omitted. Their `cos_sim` is NULL.
    #   Unlike the notebook, nodes where only ONE side has attributes are included as well, otherwise a
    #   node whose attributes were all omitted would stay invisible. This changes the spread only, not SIMsemA.
    #   Nodes missing from one tree altogether are not comparisons: see the APTED counts in case_metrics.
    # Values stay JSON-encoded, as in the notebook, so that grouped counts match the notebook's.
    # Path and tag are identifiers, not compared values: they are unquoted (->> '$') to be filterable as plain text.
    conn.sql(f"""
    CREATE OR REPLACE TABLE node_comparisons AS
    WITH attribute_pairs AS (  -- co-present nodes, at least one side with attributes
        SELECT c.case_id, c.mschema, c.treatment_repl, c.node_path, c.node_tag,
            c.node_attributes AS cons_attributes, g.node_attributes AS gt_attributes
        FROM tree_nodes AS c
            JOIN tree_nodes AS g
                ON  c.node_path = g.node_path
                AND c.case_id = g.case_id
                AND c.mschema = g.mschema
                AND c.treatment_repl = g.treatment_repl
        WHERE c.side = '{SIDE_CONS}' AND g.side = '{SIDE_GT}'
            AND g.node_has_attributes  -- the scored pairs: the ground-truth node carries attributes
    ), attribute_keys AS (  -- every key of either side; UNION (not ALL) keeps a shared key once
        -- `p.*`, not `*`: a bare `*` would drag in json_each's own columns, which differ per side and defeat the UNION
        SELECT p.*, je.key AS node_attribute_key FROM attribute_pairs AS p, json_each(p.cons_attributes) AS je
        UNION
        SELECT p.*, je.key AS node_attribute_key FROM attribute_pairs AS p, json_each(p.gt_attributes) AS je
    )
    SELECT case_id, mschema, treatment_repl, node_path ->> '$' AS node_path, node_tag ->> '$' AS node_tag,
        '{FEATURE_TEXT}' AS feature,
        NULL::VARCHAR AS node_attribute_key,
        cons_value AS node_value,
        gt_value AS gt_node_value,
        cos_sim,
        pair_case
    FROM sem_pairs_{FEATURE_TEXT}
    UNION ALL
    SELECT case_id, mschema, treatment_repl, node_path ->> '$', node_tag ->> '$',
        '{FEATURE_ATTRIBUTES}' AS feature,
        node_attribute_key,
        json_extract(cons_attributes, '$."' || node_attribute_key || '"') AS node_value,
        json_extract(gt_attributes, '$."' || node_attribute_key || '"') AS gt_node_value,
        compute_cos_similarity(node_value, gt_node_value) AS cos_sim,
        -- a key on one side only is a hallucinated (`cons_only`) or omitted (`gt_only`) attribute
        CASE WHEN node_value IS NOT NULL AND gt_node_value IS NOT NULL THEN '{PAIR_BOTH}'
             WHEN node_value IS NOT NULL THEN '{PAIR_CONS_ONLY}'
             ELSE '{PAIR_GT_ONLY}' END AS pair_case
    FROM attribute_keys
    """)
    debug_query(
        "node_comparisons: %d rows (%d text, %d attribute keys: %d on both sides, "
        "%d hallucinated, %d omitted), %d without similarity",
        f"""
        SELECT COUNT(*), COUNT(*) FILTER (WHERE feature = '{FEATURE_TEXT}'),
            COUNT(*) FILTER (WHERE feature = '{FEATURE_ATTRIBUTES}'),
            COUNT(*) FILTER (WHERE feature = '{FEATURE_ATTRIBUTES}' AND node_value IS NOT NULL AND gt_node_value IS NOT NULL),
            COUNT(*) FILTER (WHERE feature = '{FEATURE_ATTRIBUTES}' AND gt_node_value IS NULL),
            COUNT(*) FILTER (WHERE feature = '{FEATURE_ATTRIBUTES}' AND node_value IS NULL),
            COUNT(*) FILTER (WHERE cos_sim IS NULL)
        FROM node_comparisons
    """,
    )


def create_case_metrics():
    """Step 7: one row per case x schema x treatment with every variable"""
    logger.info("Step 7: assembling one row of metrics per case")
    # Coverage of the semantic metrics: the share of the ground-truth nodes with the feature (non-empty text, or at
    # least one attribute) that have a co-present node in the constructed tree, i.e. the part of the ground truth that
    # `sim_sem_*` is computed over. NULL where the ground truth has no such node or the tree did not parse.
    share_columns = lambda alias, feat: (
        f"{PERCENT} * {alias}.nr_pairs_{feat} / NULLIF({alias}.nr_gt_{feat}, 0) AS pct_gt_{feat}_co_present"
    )
    conn.sql(f"""
    CREATE OR REPLACE TABLE case_metrics AS
    SELECT c.log_row, c.case_id, c.mschema, c.treatment_repl,
        c.success, c.parsed,
        c.tree_size, c.tree_size_with_attrs, c.gt_tree_size, c.gt_tree_size_with_attrs,
        v.cor, v.validation_error_count,
        a.sim_str, a.apted_distance, a.apted_norm_distance, a.jip_n, a.jip_p,
        a.apted_deletions, a.apted_insertions, a.apted_renames, a.apted_matches, a.apted_error,
        cp.nr_co_present_nodes,
        t.nr_pairs_text, t.nr_gt_text,
        t.sim_sem_t, t.sim_sem_t{SEM_THRESHOLD_SUFFIX},
        t.{AG_GT_PREFIX}sim_sem_t, t.{AG_GT_PREFIX}sim_sem_t{SEM_THRESHOLD_SUFFIX},
        s.nr_pairs_attributes, s.nr_gt_attributes,
        s.sim_sem_a, s.sim_sem_a{SEM_THRESHOLD_SUFFIX},
        s.{AG_GT_PREFIX}sim_sem_a, s.{AG_GT_PREFIX}sim_sem_a{SEM_THRESHOLD_SUFFIX},
        {share_columns("t", FEATURE_TEXT)}, {share_columns("s", FEATURE_ATTRIBUTES)},
        st.nr_chunks_gt, st.nr_chunks_gt_matched, st.nr_chunks_con, st.nr_chunks_con_matched,
        st.stcs_gt, st.stcs_cons, st.stcs_harmonic
    FROM cases AS c
        LEFT JOIN validation AS v USING (case_id, mschema, treatment_repl)
        LEFT JOIN apted AS a USING (case_id, mschema, treatment_repl)
        LEFT JOIN co_present AS cp USING (case_id, mschema, treatment_repl)
        LEFT JOIN sem_text AS t USING (case_id, mschema, treatment_repl)
        LEFT JOIN sem_attributes AS s USING (case_id, mschema, treatment_repl)
        LEFT JOIN stcs AS st USING (case_id, mschema, treatment_repl)
    """)
    debug_query(
        "case_metrics: %d rows; non-empty cor=%d, sim_str=%d, sim_sem_t=%d, sim_sem_a=%d, stcs_gt=%d, stcs_cons=%d, stcs_harmonic=%d",
        """
        SELECT COUNT(*), COUNT(cor), COUNT(sim_str), COUNT(sim_sem_t), COUNT(sim_sem_a), COUNT(stcs_gt), COUNT(stcs_cons),
            COUNT(stcs_harmonic) FROM case_metrics
    """,
    )


def export_case_metrics(output_csv):
    """Export: every input column, then the computed metrics, in input row order"""
    # `success` and `case_id` are already input columns, so they are not repeated. `mschema` and
    # `treatment_repl` are kept: they are the normalised forms of `schema` and `strategy`.
    logger.info("Exporting the metrics to %s", output_csv)
    [(exported,)] = conn.execute(f"""
    COPY (
        SELECT l.* EXCLUDE (log_row), m.* EXCLUDE (log_row, case_id, success)
        FROM experiment_log AS l
            JOIN case_metrics AS m USING (log_row)
        ORDER BY l.log_row
    ) TO {sql_literal(output_csv)} (HEADER)
    """).fetchall()
    debug_query(
        "export: %d rows written, log has %d",
        f"SELECT {exported}, COUNT(*) FROM experiment_log",
    )


def export_node_comparisons(comparisons_csv):
    """Export: the node-to-node comparisons, loadable with DuckDB's read_csv"""
    logger.info("Exporting the node comparisons to %s", comparisons_csv)
    [(exported,)] = conn.execute(f"""
    COPY (
        SELECT * FROM node_comparisons
        ORDER BY case_id, mschema, treatment_repl, node_path, feature, node_attribute_key
    ) TO {sql_literal(comparisons_csv)} (HEADER)
    """).fetchall()
    logger.debug("export: %d comparison rows written", exported)


def export_stcs_chunks(stcs_csv):
    """Export: one row per chunk and direction with the content of the other tree at its path (NULL columns: no match)"""
    logger.info("Exporting the STCS chunks to %s", stcs_csv)
    [(exported,)] = conn.execute(f"""
    COPY (
        SELECT * FROM stcs_chunks ORDER BY case_id, mschema, treatment_repl, direction DESC, src_root_path
    ) TO {sql_literal(stcs_csv)} (HEADER)
    """).fetchall()
    logger.debug("export: %d chunk rows written", exported)


def export_validation_errors(validation_errors_csv):
    """Export: one row per schema-validation error, with the identifiers to join it back to the case metrics"""
    logger.info("Exporting the validation errors to %s", validation_errors_csv)
    [(exported,)] = conn.execute(f"""
    COPY (
        SELECT * FROM validation_errors ORDER BY case_id, mschema, treatment_repl, error_index
    ) TO {sql_literal(validation_errors_csv)} (HEADER)
    """).fetchall()
    logger.debug("export: %d validation error rows written", exported)


def export_apted_operations(apted_operations_csv):
    """Export: one row per APTED edit operation (matches included), joinable to the case metrics"""
    logger.info("Exporting the APTED operations to %s", apted_operations_csv)
    [(exported,)] = conn.execute(f"""
    COPY (
        SELECT * FROM apted_operations ORDER BY case_id, mschema, treatment_repl, op_kind, op_index
    ) TO {sql_literal(apted_operations_csv)} (HEADER)
    """).fetchall()
    logger.debug("export: %d APTED operation rows written", exported)


def display_context(full_display):
    """Scoped pandas display settings; a no-op context keeps the pandas defaults (option_context() needs 2+ args)"""
    options = [part for item in FULL_DISPLAY_OPTIONS.items() for part in item]
    return pd.option_context(*options) if full_display else nullcontext()


def report():
    """Reporting: quick look, same shape as the notebook's describe() calls"""
    logger.info("Summary statistics follow on stdout")
    print("-- Nr Parseable --")
    print(
        conn.sql("""
        SELECT mschema, treatment_repl,
            COUNT(*) AS nr_generated,
            COUNT(*) FILTER (WHERE parsed) AS nr_parseable
        FROM cases GROUP BY ALL ORDER BY ALL
    """).df()
    )

    print("-- COR: validation errors (per schema, treatment and error kind) --")
    print(
        conn.sql("""
        SELECT mschema, treatment_repl, error_kind,
            COUNT(*) AS nr_errors,
            COUNT(DISTINCT case_id) AS nr_cases
        FROM validation_errors GROUP BY ALL ORDER BY ALL
    """).df()
    )
    print(
        "-- COR: most frequent validation reasons (top 10 per schema and treatment) --"
    )
    print(
        conn.sql("""
        SELECT * FROM (
            SELECT mschema, treatment_repl, reason, COUNT(*) AS nr_errors,
                row_number() OVER (PARTITION BY mschema, treatment_repl ORDER BY COUNT(*) DESC, reason) AS rank
            FROM validation_errors GROUP BY mschema, treatment_repl, reason
        ) WHERE rank <= 10 ORDER BY mschema, treatment_repl, rank
    """).df()
    )

    mismatch_kinds = ", ".join(map(sql_literal, APTED_MISMATCHES))
    print(
        "-- APTED: edit operations (per schema, treatment and kind; matches left out) --"
    )
    print(
        conn.sql(f"""
        SELECT mschema, treatment_repl, op_kind,
            COUNT(*) AS nr_operations,
            COUNT(DISTINCT case_id) AS nr_cases
        FROM apted_operations WHERE op_kind IN ({mismatch_kinds}) GROUP BY ALL ORDER BY ALL
    """).df()
    )
    print("-- APTED: renames by cause (tag, attribute keys or both) --")
    print(
        conn.sql("""
        SELECT mschema, treatment_repl, rename_cause, COUNT(*) AS nr_renames, COUNT(DISTINCT case_id) AS nr_cases
        FROM apted_operations WHERE op_kind = 'rename' GROUP BY ALL ORDER BY ALL
    """).df()
    )
    print(
        "-- APTED: most frequent mismatched nodes (top 10 per schema, treatment and kind) --"
    )
    print(
        conn.sql(f"""
        SELECT * FROM (
            SELECT mschema, treatment_repl, op_kind, node, COUNT(*) AS nr_operations,
                row_number() OVER (PARTITION BY mschema, treatment_repl, op_kind ORDER BY COUNT(*) DESC, node) AS rank
            FROM (
                SELECT mschema, treatment_repl, op_kind,
                    CASE op_kind WHEN 'rename' THEN
                            CASE rename_cause WHEN '{RENAME_ATTRIBUTES}' THEN cons_tag || ' (attribute keys differ)'
                                 ELSE cons_tag || ' -> ' || gt_tag END
                        ELSE COALESCE(cons_tag, gt_tag) END AS node
                FROM apted_operations WHERE op_kind IN ({mismatch_kinds})
            ) GROUP BY mschema, treatment_repl, op_kind, node
        ) WHERE rank <= 10 ORDER BY mschema, treatment_repl, op_kind, rank
    """).df()
    )

    print("-- APTED runs that failed (silently NULL in sim_str) --")
    print(
        conn.sql(
            "SELECT COUNT(*) AS nr_failed FROM apted WHERE apted_error IS NOT NULL"
        ).df()
    )
    print(conn.sql("SELECT * FROM apted WHERE apted_error IS NOT NULL").df())

    print("-- parsed cases without a semantic score (no co-present node pairs) --")
    print(
        conn.sql("""
        SELECT mschema, treatment_repl,
            COUNT(*) AS nr_parsed,
            COUNT(*) FILTER (WHERE sim_sem_t IS NULL) AS nr_no_sim_sem_t,
            COUNT(*) FILTER (WHERE sim_sem_a IS NULL) AS nr_no_sim_sem_a,
            median(nr_co_present_nodes) FILTER (WHERE sim_sem_t IS NULL) AS median_co_present_without_t
        FROM case_metrics WHERE parsed GROUP BY ALL ORDER BY ALL
    """).df()
    )

    print("-- STCS: chunks and matches (per schema, treatment and direction) --")
    print(
        conn.sql("""
        SELECT mschema, treatment_repl, direction,
            COUNT(*) AS nr_chunks,
            COUNT(*) FILTER (WHERE tgt_n_nodes IS NOT NULL) AS nr_matched,
            COUNT(*) FILTER (WHERE tgt_n_nodes IS NOT NULL AND tgt_flat IS NULL) AS nr_matched_without_content,
            COUNT(*) FILTER (WHERE truncated) AS nr_truncated,
            avg(chunk_sim) AS mean_chunk_sim
        FROM stcs_chunks GROUP BY ALL ORDER BY ALL
    """).df()
    )

    print("-- per case --")
    case_metrics = conn.sql("SELECT * FROM case_metrics").df()
    for name, group in case_metrics.groupby(GROUP_KEY):
        print(f"-- {name} --")
        print(group.drop(columns=CASE_KEY + ["apted_error"]).describe())

    print("-- per node: depth, out --")
    node_info = conn.sql(
        "SELECT mschema, treatment_repl, side, node_depth, node_degree FROM tree_nodes"
    ).df()
    for name, group in node_info.groupby(GROUP_KEY + ["side"]):
        print(f"-- {name} --")
        print(group[["node_depth", "node_degree"]].describe())


# CLI
# ---


def ensure_out_directories(out_files: list[Path]):
    for file in out_files:
        file.parent.mkdir(exist_ok=True, parents=True)


@click.command()
@click.option(
    "--log_csv",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Run log: one row per case x schema x treatment.",
)
@click.option(
    "--output_csv",
    required=True,
    type=click.Path(dir_okay=False),
    help="Where to write the input columns followed by the computed metrics.",
)
@click.option(
    "--base_data_dir",
    required=True,
    type=click.Path(exists=True, file_okay=False),
    help="Root that the ground-truth metadata paths in the log are relative to.",
)
@click.option(
    "--comparisons_csv",
    default=None,
    type=click.Path(dir_okay=False),
    help="Where to write the node-to-node comparisons. Default: next to --output_csv, "
    "as <output name>.node_comparisons.csv.",
)
@click.option(
    "--stcs_csv",
    default=None,
    type=click.Path(dir_okay=False),
    help="Where to write the STCS chunks (one row per chunk and direction, with its match and similarity). "
    "Default: next to --output_csv, as <output name>.stcs_chunks.csv.",
)
@click.option(
    "--validation_errors_csv",
    default=None,
    type=click.Path(dir_okay=False),
    help="Where to write the schema-validation errors behind COR (one row per error, with kind, reason, path and "
    "line). Default: next to --output_csv, as <output name>.validation_errors.csv.",
)
@click.option(
    "--apted_operations_csv",
    default=None,
    type=click.Path(dir_okay=False),
    help="Where to write the APTED edit operations behind the counts (one row per operation, with the node labels). "
    "Default: next to --output_csv, as <output name>.apted_operations.csv.",
)
# count=True so that `-v`, `-vv` and `-vvv` all work. There are only two levels, so any count means DEBUG.
@click.option(
    "--verbose",
    "-v",
    count=True,
    help="Log intermediate statistics too (DEBUG instead of INFO).",
)
@click.option(
    "--full_display",
    is_flag=True,
    help="Print all columns and full cell text in the report, e.g. the APTED error messages.",
)
def main(
    log_csv,
    output_csv,
    base_data_dir,
    comparisons_csv,
    stcs_csv,
    validation_errors_csv,
    apted_operations_csv,
    verbose,
    full_display,
):
    """Computes all experiment metrics and exports them next to the input columns."""
    configure_logging(verbose)
    comparisons_csv = comparisons_csv or str(
        Path(output_csv).with_suffix(".node_comparisons.csv")
    )
    stcs_csv = stcs_csv or str(Path(output_csv).with_suffix(".stcs_chunks.csv"))
    validation_errors_csv = validation_errors_csv or str(
        Path(output_csv).with_suffix(".validation_errors.csv")
    )
    apted_operations_csv = apted_operations_csv or str(
        Path(output_csv).with_suffix(".apted_operations.csv")
    )
    ensure_out_directories(
        [
            Path(output_csv),
            Path(comparisons_csv),
            Path(stcs_csv),
            Path(validation_errors_csv),
            Path(apted_operations_csv),
        ]
    )
    logger.info(
        "Computing experiment metrics: log=%s, output=%s, base data dir=%s",
        log_csv,
        output_csv,
        base_data_dir,
    )
    # Fail fast on missing resources, before any query runs.
    logger.info(
        "Loading the embedding model %s and the XSD validators %s",
        EMBEDDING_MODEL,
        list(SCHEMAS),
    )
    embedding_model()
    list(map(validator, SCHEMAS))

    load_experiment_log(log_csv)
    create_cases(base_data_dir)
    create_tree_nodes()
    create_validation()
    create_apted()
    create_co_present_nodes()
    create_semantic_similarities()
    create_stcs()
    create_case_metrics()
    create_node_comparisons()
    export_case_metrics(output_csv)
    export_node_comparisons(comparisons_csv)
    export_stcs_chunks(stcs_csv)
    export_validation_errors(validation_errors_csv)
    export_apted_operations(apted_operations_csv)
    # Decision: scoped with option_context, so the pandas settings do not leak outside the report.
    with display_context(full_display):
        report()
    logger.info("Done")


if __name__ == "__main__":
    main()