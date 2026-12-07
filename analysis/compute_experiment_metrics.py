"""
Dependent variables and supporting insights of the experiment, computed from the run log.

Mirrors `experiment_results_collected.ipynb` from "Step 2: + Supporting Insights" onward,
restricted to the code that feeds:
    Dependent:  Nr Parseable, COR, SIMstr, SIMsemT, SIMsemA
    Supporting: success, size, size+a, depth, out, JIPn, JIPp, APTEDsim, APTEDbr

Left out on purpose: sample / IV / treatment descriptives (Step 1), the AIB metric and plan
insights (Step 7), per-attribute-key and hierarchy diagnostics, statistical tests, plots.

Result tables stay in the DuckDB connection `conn`:
    cases, tree_nodes, validation, apted, sem_pairs_*, sem_*, case_metrics, node_comparisons
`case_metrics` joined to the input columns is exported to --output_csv, `node_comparisons` to --comparisons_csv.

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
from typing import TypedDict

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

# experiment log columns the metrics need; everything else in the log is not loaded (original log column order)
RETAINED_LOG_COLUMNS = [
    "schema",
    "strategy",
    "ground_truth_metadata_eml",
    "ground_truth_metadata_dwc",
    "case_id",
    "success",
    "outcome_json",
]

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
GAP_PATTERN = r"\{(\{)?GAP_([0-9]+)[^\}]*\}+"
NOT_DERIVED = "not-derived-"
# cosine similarity assigned to equal values / to unfilled gaps
SIM_IDENTICAL, SIM_NOT_DERIVED = (1, -1)
# node features that are compared with the ground truth
FEATURE_TEXT, FEATURE_ATTRIBUTES = ("text", "attributes")
# node feature -> metric column
SEM_METRICS = {FEATURE_TEXT: "sim_sem_t", FEATURE_ATTRIBUTES: "sim_sem_a"}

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


def cleanup_gap_failures(xml_data: str):
    return re.sub(GAP_PATTERN, rf"{NOT_DERIVED}\1", xml_data)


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
            {"reason": e.reason, "error_kind": e.__class__.__name__} for e in errors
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


def compute_cos_similarity(v1: str, v2: str) -> float | None:
    if v1 == v2:
        return SIM_IDENTICAL
    if (
        NOT_DERIVED in v1 or NOT_DERIVED in v2
    ):  # unfilled gap counts as maximally dissimilar (acos(-1) = pi)
        return SIM_NOT_DERIVED
    if not v1 or not v2:
        return None
    return cosine_similarity(embed(v1), embed(v2))[0][0].item()


register(compute_cos_similarity, VARCHAR, VARCHAR, ret=DOUBLE)


# Steps
# -----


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
    SELECT row_number() OVER () AS log_row, {columns} FROM {sql_literal(log_csv)}
    """)
    debug_query(
        "experiment_log: %d rows, %d cases, %d repeated (case, schema, strategy) keys",
        """
        SELECT COUNT(*), COUNT(DISTINCT case_id),
            COUNT(*) - COUNT(DISTINCT (case_id, "schema", strategy))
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
    # NOTE: as in the notebook, schema-valid documents are dropped (`NOT is_valid_xml`),
    # so COR summarises schema-INVALID documents only. Remove that predicate to include them (COR = 1).
    conn.sql("""
    CREATE OR REPLACE TABLE validation AS
    WITH validated AS (
        SELECT c.case_id, c.mschema, c.treatment_repl, c.tree_size_with_attrs,
            validate_xml_json(c.outcome_json, c.mschema) AS validation_json
        FROM cases AS c
    )
    SELECT case_id, mschema, treatment_repl,
        json_extract(validation_json, '$.completed_ok')::BOOLEAN AS validation_completed_ok,
        json_extract(validation_json, '$.is_valid_xml')::BOOLEAN AS validation_is_valid_xml,
        json_extract(validation_json, '$.error_count')::INT AS validation_error_count,
        1 - validation_error_count / tree_size_with_attrs AS cor
    FROM validated
    WHERE validation_completed_ok
        AND NOT validation_is_valid_xml
    """)
    debug_query(
        "validation: kept %d of %d cases, dropped %d (schema-valid, unparsed or validation failed)",
        """
        SELECT (SELECT COUNT(*) FROM validation), (SELECT COUNT(*) FROM cases),
            (SELECT COUNT(*) FROM cases) - (SELECT COUNT(*) FROM validation)
    """,
    )


def create_apted():
    """Step 4: SIMstr, JIPn, JIPp, APTEDbr"""
    logger.info(
        "Step 4: computing tree edit distances with APTED (slow on large trees)"
    )
    # Computed for parsed cases only: the others would return {"failed": ...} anyway, after parsing twice.
    conn.sql("""
    CREATE OR REPLACE TABLE apted AS
    WITH infos AS (
        SELECT case_id, mschema, treatment_repl,
            compute_apted_info_json(outcome_json, gt_path) AS apted_info
        FROM cases
        WHERE parsed
    )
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
    FROM infos
    """)
    debug_query(
        "apted: %d cases computed, %d failed (NULL sim_str)",
        """
        SELECT COUNT(*), COUNT(*) FILTER (WHERE apted_error IS NOT NULL) FROM apted
    """,
    )


def create_semantic_similarities():
    """Steps 5 and 6: SIMsemT (text) and SIMsemA (attributes)"""
    # Decision: the notebook's eight copy-pasted tables (2 schemas x 2 treatments x text / attributes)
    # become one loop over the node feature. Treatments no longer need separate tables: the join key has them.
    for feat, metric in SEM_METRICS.items():
        logger.info("Steps 5 and 6: semantic similarity of node %s (%s)", feat, metric)
        # Node pairs: the same path in the constructed and the ground-truth tree, both carrying the feature.
        conn.sql(f"""
        CREATE OR REPLACE TABLE sem_pairs_{feat} AS
        SELECT c.case_id, c.mschema, c.treatment_repl, c.node_path, c.node_tag,
            c.node_{feat} AS cons_value,
            g.node_{feat} AS gt_value,
            compute_cos_similarity(c.node_{feat}, g.node_{feat}) AS cos_sim
        FROM tree_nodes AS c
            JOIN tree_nodes AS g
                ON  c.node_path = g.node_path                -- co-present nodes
                AND c.case_id = g.case_id                    -- in the same case
                AND c.mschema = g.mschema                    -- for the same metadata
                AND c.treatment_repl = g.treatment_repl      -- with the same information provider
        WHERE c.side = '{SIDE_CONS}' AND g.side = '{SIDE_GT}'
            AND c.node_has_{feat} AND g.node_has_{feat}      -- both have the feature
        """)
        # SVS = 1 - mean angular distance over the pairs. The DECIMAL cast (3 decimals) is kept from the
        # notebook: it rounds float noise such as 1.0000001 that would make acos() raise.
        conn.sql(f"""
        CREATE OR REPLACE TABLE sem_{feat} AS
        SELECT case_id, mschema, treatment_repl,
            1 - SUM(acos(cos_sim::DECIMAL)) / (pi() * COUNT(1)) AS {metric}
        FROM sem_pairs_{feat}
        GROUP BY ALL
        """)
        debug_query(
            f"sem_pairs_{feat}: %d node pairs, %d without similarity; sem_{feat}: %d cases scored",
            f"""
            SELECT (SELECT COUNT(*) FROM sem_pairs_{feat}),
                (SELECT COUNT(*) FROM sem_pairs_{feat} WHERE cos_sim IS NULL),
                (SELECT COUNT(*) FROM sem_{feat})
        """,
        )
    logger.debug("embedding cache: %s", embed.cache_info())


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
            AND (c.node_has_attributes OR g.node_has_attributes)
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
        cos_sim
    FROM sem_pairs_{FEATURE_TEXT}
    UNION ALL
    SELECT case_id, mschema, treatment_repl, node_path ->> '$', node_tag ->> '$',
        '{FEATURE_ATTRIBUTES}' AS feature,
        node_attribute_key,
        json_extract(cons_attributes, '$."' || node_attribute_key || '"') AS node_value,
        json_extract(gt_attributes, '$."' || node_attribute_key || '"') AS gt_node_value,
        compute_cos_similarity(node_value, gt_node_value) AS cos_sim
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
    conn.sql("""
    CREATE OR REPLACE TABLE case_metrics AS
    SELECT c.log_row, c.case_id, c.mschema, c.treatment_repl,
        c.success, c.parsed,
        c.tree_size, c.tree_size_with_attrs, c.gt_tree_size, c.gt_tree_size_with_attrs,
        v.cor,
        a.sim_str, a.apted_distance, a.apted_norm_distance, a.jip_n, a.jip_p,
        a.apted_deletions, a.apted_insertions, a.apted_renames, a.apted_matches, a.apted_error,
        t.sim_sem_t,
        s.sim_sem_a
    FROM cases AS c
        LEFT JOIN validation AS v USING (case_id, mschema, treatment_repl)
        LEFT JOIN apted AS a USING (case_id, mschema, treatment_repl)
        LEFT JOIN sem_text AS t USING (case_id, mschema, treatment_repl)
        LEFT JOIN sem_attributes AS s USING (case_id, mschema, treatment_repl)
    """)
    debug_query(
        "case_metrics: %d rows; non-empty cor=%d, sim_str=%d, sim_sem_t=%d, sim_sem_a=%d",
        """
        SELECT COUNT(*), COUNT(cor), COUNT(sim_str), COUNT(sim_sem_t), COUNT(sim_sem_a) FROM case_metrics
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

    print("-- APTED runs that failed (silently NULL in sim_str) --")
    print(
        conn.sql(
            "SELECT COUNT(*) AS nr_failed FROM apted WHERE apted_error IS NOT NULL"
        ).df()
    )
    print(conn.sql("SELECT * FROM apted WHERE apted_error IS NOT NULL").df())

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
def main(log_csv, output_csv, base_data_dir, comparisons_csv, verbose, full_display):
    """Computes all experiment metrics and exports them next to the input columns."""
    configure_logging(verbose)
    comparisons_csv = comparisons_csv or str(
        Path(output_csv).with_suffix(".node_comparisons.csv")
    )
    ensure_out_directories([Path(output_csv), Path(comparisons_csv)])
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
    create_semantic_similarities()
    create_case_metrics()
    create_node_comparisons()
    export_case_metrics(output_csv)
    export_node_comparisons(comparisons_csv)
    # Decision: scoped with option_context, so the pandas settings do not leak outside the report.
    with display_context(full_display):
        report()
    logger.info("Done")


if __name__ == "__main__":
    main()
