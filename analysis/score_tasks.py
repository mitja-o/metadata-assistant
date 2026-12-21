"""
Per-task scorecard of ONE candidate system, for ranking candidates against each other.

Task = (schema, case_id): a dataset plus a target metadata schema. The ground truth `Gt` of a task is the
metadata instance in the log's ground-truth file. The scorecard of the candidate's output `i` for the task:
    parseable   1 if the output parses as XML, else 0
    cor         COR, clipped to [0, 1]
    sim_str     SIMstr (APTED) between the trees pruned to the scope, 0 where APTED did not run
    sem_t       mean over in-scope ground-truth nodes WITH text of the semantic similarity to the node at the same path
    sem_a       mean over in-scope ground-truth attributes WITH a value, same
`n_placeholders` counts the `not-derived-` placeholders in the output, to check whether abstaining costs validity.
The two scores that are ranked, one per rubric (structure and content):
    score_str    parseable * cor * sim_str
    score_cont   parseable * mean(sem_t, sem_a)   (a component without entries is left out of the mean;
                                                   NULL if the ground truth has no in-scope entry at all)
COR gates the structure only: it measures schema validity, and gating the content with it would punish an invalid
but accurate output twice. An unparseable output scores 0 on both.
Diagnostics next to it: n_out_of_scope and scope_share (in-scope share of all ground-truth entries), coverage (share
of in-scope entries the candidate answered), abstained (share it marked not-derived; the rest it omitted), fidelity
(mean similarity over the answered entries).

Differences to `compute_experiment_metrics`, which compares per sample:
    - the semantic entries are driven by the GROUND TRUTH: a node or attribute the candidate omitted stays a row
      and scores 0. Every candidate therefore has the same denominator for a task (n_text, n_attr).
    - per-entry similarity is 1 - acos(cos) / pi (range 0 to 1), then averaged.
    - nodes without a path (XML comments) are not entries.
    - paths are canonical: every step carries an index, a single sibling is [1], and namespaces are dropped. lxml
      omits the index when there is no same-tag sibling, so `creator` of a candidate with one author never matched
      `creator[1]` of the ground truth; `{ns}title` never matched `title`.
    - scope: the full ground truth is scored by default (`--scope=all`). `--scope=template` restricts EML to the
      sections of the prompt's template example (see SCOPE_TEMPLATE) as a sensitivity analysis.

Reuses the parsing, validation and embedding steps of `compute_experiment_metrics`.
Result tables stay in the DuckDB connection `conn`: cases, validation, scoped_apted, task_comparisons, scorecard.

Run once per candidate (`--strategy` only for a log that holds several strategies as separate candidates):
    python3 -m analysis.score_tasks \\
        --log_csv=<run log> --base_data_dir=<ground-truth root> --candidate=<label> [--strategy=<strategy>] \\
        --nodes_csv=<node comparisons csv> --scorecard_csv=<scorecard csv> [--scope=all|template]
"""

import copy
import json
import logging
import re
from functools import cache
from pathlib import Path

import apted
import click
from duckdb.sqltypes import INTEGER, VARCHAR
from lxml import etree

from .compute_experiment_metrics import (
    FEATURE_ATTRIBUTES,
    FEATURE_TEXT,
    NOT_DERIVED,
    SCHEMAS,
    SIDE_CONS,
    SIDE_GT,
    conn,
    configure_logging,
    convert_xml_to_apted,
    create_cases,
    create_validation,
    debug_query,
    embedding_model,
    get_root,
    json_udf,
    load_experiment_log,
    normalise_apted_edit_distance,
    outcome_tree,
    outcome_xml,
    parse_xml_file,
    register,
    sql_literal,
    validator,
)

# Config
# ------

# scorecard components that enter the macro average, with equal weight
SCORE_COMPONENTS = ["sim_str", "sem_t", "sem_a"]

# Scope. The prompt asks for a research-context subset of EML (its template example), but the ground truth is the
# full IPT document. Entries outside the template are not the task. Decision: the sections are fixed a priori
# from the example, never from the observed answer rates. A section is the first two path steps without indices;
# "." is the root, which carries packageId and system. The root is NOT listed: the prompt gives both attributes as
# literal placeholders (packageId="uuid-placeholder", system="knb"), so copying them would score ~0.8 for nothing.
# A schema without a list is scored in full.
SCOPE_TEMPLATE = {
    "eml": [
        "dataset/title",
        "dataset/creator",
        "dataset/methods",
        "dataset/project",
        "dataset/maintenance",
        "additionalMetadata/metadata",
    ],
}
SCOPE_ALL_OPTION, SCOPE_TEMPLATE_OPTION = "all", "template"

# how a candidate treated a ground-truth entry
STATUS_OMITTED, STATUS_ABSTAINED, STATUS_ANSWERED = "omitted", "abstained", "answered"

# one path step: an optional {namespace} (it may hold slashes), the name, an optional [index]
PATH_STEP = re.compile(r"(?:\{[^}]*\})?[^/\[\]{}]+(?:\[[0-9]+\])?")
NAMESPACE = re.compile(r"^\{[^}]*\}")
INDEX = re.compile(r"\[[0-9]+\]$")
ROOT_PATH = "."  # lxml's path of the root element

logger = logging.getLogger(__name__)

# Paths and scope
# ---------------


@cache
def canonical_path(path: str) -> str:
    """Indexes every step, a single sibling as [1], and drops namespaces: `{ns}a/b[2]` -> `a[1]/b[2]`. Root stays."""
    if path == ROOT_PATH:
        return path
    return "/".join(
        step if INDEX.search(step) else f"{step}[1]"
        for step in (NAMESPACE.sub("", s) for s in PATH_STEP.findall(path))
    )


@cache
def path_section(path: str) -> str:
    """The first two steps of a canonical path, without indices: `dataset[1]/creator[3]/x[1]` -> `dataset/creator`"""
    if path == ROOT_PATH:
        return path
    return "/".join(INDEX.sub("", step) for step in path.split("/")[:2])


def scope_for(scope_option: str) -> dict[str, list[str]]:
    return SCOPE_TEMPLATE if scope_option == SCOPE_TEMPLATE_OPTION else {}


def in_scope_sql(scope: dict[str, list[str]]) -> str:
    """SQL condition over `mschema` and `section`: a schema without a list is in scope as a whole"""
    branches = " ".join(
        f"WHEN mschema = {sql_literal(schema)} THEN section IN ({', '.join(map(sql_literal, sections))})"
        for schema, sections in scope.items()
    )
    return f"CASE {branches} ELSE TRUE END" if scope else "TRUE"


def prune_to_scope(tree, sections: list[str] | None):
    """Copy of the tree with namespaces dropped and without the out-of-scope sections (the children of the root's
    children outside the list). Attributes of the root and of its children are kept only where they are in scope."""
    root = copy.deepcopy(get_root(tree))
    for node in root.iter():
        if isinstance(node.tag, str):
            node.tag = etree.QName(node).localname
    if sections is None:
        return root
    if ROOT_PATH not in sections:
        root.attrib.clear()
    for container in list(root):
        if not isinstance(
            container.tag, str
        ):  # a comment at the top level: no path, no section
            root.remove(container)
            continue
        container.attrib.clear()
        for child in list(container):
            # a comment has no tag name, so it never matches a section and is removed
            if (
                not isinstance(child.tag, str)
                or f"{container.tag}/{child.tag}" not in sections
            ):
                container.remove(child)
    return root


@json_udf(lambda error: {"failed": error})
def scoped_sim_str_json(
    outcome_json: str, ground_truth_tree_path: str, mschema: str, scope_json: str
):
    # SIMstr as in the per-sample metric (1 - normalised APTED distance, tree 1 = constructed, tree 2 = ground
    # truth), but between the trees pruned to the scope: out-of-scope ground truth would otherwise set a floor
    # on the distance that no candidate can lower.
    sections = json.loads(scope_json).get(mschema)
    cons, gt = (
        prune_to_scope(tree, sections)
        for tree in (outcome_tree(outcome_json), parse_xml_file(ground_truth_tree_path))
    )
    cons_apted, gt_apted = convert_xml_to_apted(cons), convert_xml_to_apted(gt)
    distance = apted.APTED(cons_apted, gt_apted).compute_edit_distance()
    return {
        "sts_metric": 1 - normalise_apted_edit_distance(distance, cons_apted, gt_apted)
    }


def count_placeholders(outcome_json: str) -> int:
    """Occurrences of the `not-derived-` placeholder (a gap the candidate left unfilled) in the outcome XML"""
    try:
        return outcome_xml(outcome_json).count(NOT_DERIVED)
    except Exception:  # noqa: BLE001  # no outcome to count in
        return 0


register(count_placeholders, VARCHAR, ret=INTEGER)
register(canonical_path, VARCHAR)
register(path_section, VARCHAR)
register(scoped_sim_str_json, VARCHAR, VARCHAR, VARCHAR, VARCHAR)

# Steps
# -----


def select_candidate_rows(strategy: str | None):
    """Step 1: keep one candidate's rows of the log, and make sure a task occurs once"""
    logger.info(
        "Step 1: selecting the candidate's rows (strategy filter: %s)", strategy
    )
    # Decision: fail instead of guessing. Two strategies under one label would silently mix two candidates.
    if strategy:
        conn.execute("DELETE FROM experiment_log WHERE strategy <> ?", [strategy])
    strategies = [
        s
        for (s,) in conn.execute(
            "SELECT DISTINCT strategy FROM experiment_log"
        ).fetchall()
    ]
    if not strategies:
        raise click.UsageError(
            f"No log rows left after filtering for strategy {strategy!r}."
        )
    if len(strategies) != 1:
        raise click.UsageError(
            f"Expected rows of exactly one strategy, found {strategies}. "
            "Pass --strategy to select the candidate's rows."
        )
    [(repeated,)] = conn.execute(
        'SELECT COUNT(*) - COUNT(DISTINCT (case_id, "schema")) FROM experiment_log'
    ).fetchall()
    if repeated:
        raise click.UsageError(
            f"{repeated} tasks (schema, case_id) occur more than once: one run per task expected."
        )
    debug_query(
        "experiment_log: %d tasks of strategy %s",
        "SELECT COUNT(*), ANY_VALUE(strategy) FROM experiment_log",
    )


def check_ground_truth():
    """Step 2.5: every ground truth must parse, otherwise its task has no scorecard"""
    [(failed,)] = conn.execute(
        "SELECT COUNT(*) FROM cases WHERE NOT gt_parsed OR gt_parsed IS NULL"
    ).fetchall()
    if failed:
        raise click.ClickException(
            f"{failed} ground-truth files failed to parse. Check --base_data_dir and the log."
        )


def create_scoped_apted(scope: dict[str, list[str]]):
    """Step 4: SIMstr on the trees pruned to the scope"""
    logger.info(
        "Step 4: computing tree edit distances with APTED on the in-scope trees (slow on large trees)"
    )
    scope_json = sql_literal(json.dumps(scope))
    conn.sql(f"""
    CREATE OR REPLACE TABLE scoped_apted AS
    WITH infos AS (
        SELECT case_id, mschema, treatment_repl,
            scoped_sim_str_json(outcome_json, gt_path, mschema, {scope_json}) AS apted_info
        FROM cases
        WHERE parsed
    )
    SELECT case_id, mschema, treatment_repl,
        json_extract_string(apted_info, '$.failed') AS apted_error,
        json_extract(apted_info, '$.sts_metric')::DOUBLE AS sim_str
    FROM infos
    """)
    debug_query(
        "scoped_apted: %d cases computed, %d failed (NULL sim_str)",
        "SELECT COUNT(*), COUNT(*) FILTER (WHERE apted_error IS NOT NULL) FROM scoped_apted",
    )


def unnest_nodes_sql(side: str, nodes_column: str, condition: str) -> str:
    """SQL unnesting a node list of `cases` into one row per node that has a path"""
    # Decision: values are unquoted (->>) and trimmed on both sides. The per-sample metrics embed JSON-encoded
    # values; here whitespace around a text and JSON escapes should not matter. Comments have no path: skipped.
    return f"""
    SELECT case_id, mschema, '{side}' AS side,
        canonical_path(n.value ->> '$.path') AS node_path,
        nullif(trim(n.value ->> '$.text'), '') AS node_text,
        (n.value ->> '$.has_text')::BOOLEAN AS node_has_text,
        n.value -> '$.attributes' AS node_attributes
    FROM cases, json_each({nodes_column}) AS n
    WHERE {condition} AND (n.value ->> '$.path') IS NOT NULL
    """


def create_task_comparisons(scope: dict[str, list[str]]):
    """Step 5: one row per ground-truth text and attribute, with the candidate's value and the similarity"""
    logger.info(
        "Step 5: comparing the candidate's nodes against every ground-truth node (ground-truth driven)"
    )
    # The candidate's nodes exist only for parsed outputs; for the others every entry stays unmatched (score 0).
    conn.sql(f"""
    CREATE OR REPLACE TABLE task_comparisons AS
    WITH gt AS ({unnest_nodes_sql(SIDE_GT, "gt_nodes", "TRUE")}),
    cons AS ({unnest_nodes_sql(SIDE_CONS, "cons_nodes", "parsed")}),
    gt_attributes AS (
        -- an attribute counts only with a value (`an.value` in the scorecard definition)
        SELECT g.case_id, g.mschema, g.node_path, a.key AS node_attribute_key,
            nullif(trim(a.value ->> '$'), '') AS gt_value
        FROM gt AS g, json_each(g.node_attributes) AS a
    ), entries AS (
        SELECT g.case_id, g.mschema, '{FEATURE_TEXT}' AS feature, g.node_path,
            NULL::VARCHAR AS node_attribute_key, g.node_text AS gt_value, c.node_text AS value
        FROM gt AS g
            LEFT JOIN cons AS c USING (case_id, mschema, node_path)
        WHERE g.node_has_text AND g.node_text IS NOT NULL
        UNION ALL
        SELECT g.case_id, g.mschema, '{FEATURE_ATTRIBUTES}', g.node_path, g.node_attribute_key, g.gt_value,
            nullif(trim(json_extract_string(c.node_attributes, '$."' || g.node_attribute_key || '"')), '')
        FROM gt_attributes AS g
            LEFT JOIN cons AS c USING (case_id, mschema, node_path)
        WHERE g.gt_value IS NOT NULL
    ), flagged AS (
        SELECT *, value IS NOT NULL AS matched, path_section(node_path) AS section,
            CASE WHEN value IS NULL THEN '{STATUS_OMITTED}'
                 WHEN contains(value, '{NOT_DERIVED}') THEN '{STATUS_ABSTAINED}'
                 ELSE '{STATUS_ANSWERED}' END AS status
        FROM entries
    ), scoped AS (
        SELECT *, {in_scope_sql(scope)} AS in_scope
        FROM flagged
    ), scored AS (
        -- the similarity is only computed in scope: no embeddings for entries nobody is asked to fill
        SELECT *, CASE WHEN in_scope THEN compute_cos_similarity(gt_value, value) END AS cos_sim
        FROM scoped
    )
    -- Decision: an omitted or empty candidate value scores 0, like an unfilled gap (cos = -1 -> 0). The clamp
    -- replaces the DECIMAL cast of the per-sample metric: it removes float noise such as 1.0000001 for acos().
    SELECT *, CASE WHEN NOT in_scope THEN NULL
                   WHEN cos_sim IS NULL THEN 0
                   ELSE 1 - acos(least(1, greatest(-1, cos_sim))) / pi() END AS sem_sim
    FROM scored
    """)
    debug_query(
        "task_comparisons: %d entries (%d text, %d attribute), %d in scope, %d answered in scope, "
        "mean in-scope sem_sim %.3f",
        f"""
        SELECT COUNT(*), COUNT(*) FILTER (WHERE feature = '{FEATURE_TEXT}'),
            COUNT(*) FILTER (WHERE feature = '{FEATURE_ATTRIBUTES}'),
            COUNT(*) FILTER (WHERE in_scope), COUNT(*) FILTER (WHERE in_scope AND status = '{STATUS_ANSWERED}'),
            AVG(sem_sim)
        FROM task_comparisons
    """,
    )


def create_scorecard(candidate: str):
    """Step 6: one scorecard row per task"""
    logger.info("Step 6: assembling the scorecard of candidate %s", candidate)
    # Decision: list_avg skips NULL, so a component without entries (a ground truth with no text, say) drops out
    # of the mean instead of counting as 0. `parseable` (and `cor`, for the structure) gate the score as a product.
    conn.sql(f"""
    CREATE OR REPLACE TABLE scorecard AS
    WITH means AS (
        SELECT case_id, mschema,
            COUNT(*) FILTER (WHERE in_scope AND feature = '{FEATURE_TEXT}') AS n_text,
            AVG(sem_sim) FILTER (WHERE in_scope AND feature = '{FEATURE_TEXT}') AS sem_t,
            COUNT(*) FILTER (WHERE in_scope AND feature = '{FEATURE_ATTRIBUTES}') AS n_attr,
            AVG(sem_sim) FILTER (WHERE in_scope AND feature = '{FEATURE_ATTRIBUTES}') AS sem_a,
            COUNT(*) FILTER (WHERE NOT in_scope) AS n_out_of_scope,
            COUNT(*) FILTER (WHERE in_scope AND status = '{STATUS_ANSWERED}')
                / NULLIF(COUNT(*) FILTER (WHERE in_scope), 0) AS coverage,
            COUNT(*) FILTER (WHERE in_scope AND status = '{STATUS_ABSTAINED}')
                / NULLIF(COUNT(*) FILTER (WHERE in_scope), 0) AS abstained,
            AVG(sem_sim) FILTER (WHERE in_scope AND status = '{STATUS_ANSWERED}') AS fidelity
        FROM task_comparisons
        GROUP BY ALL
    ), parts AS (
        SELECT {sql_literal(candidate)} AS candidate, c.mschema AS "schema", c.case_id,
            COALESCE(c.parsed, FALSE)::INT AS parseable,
            least(1, greatest(0, COALESCE(v.cor, 0))) AS cor,
            COALESCE(a.sim_str, 0) AS sim_str,
            m.sem_t, m.sem_a,
            COALESCE(m.n_text, 0) AS n_text, COALESCE(m.n_attr, 0) AS n_attr,
            COALESCE(m.n_out_of_scope, 0) AS n_out_of_scope,
            COALESCE(count_placeholders(c.outcome_json), 0) AS n_placeholders,
            COALESCE(m.coverage, 0) AS coverage, COALESCE(m.abstained, 0) AS abstained, m.fidelity
        FROM cases AS c
            LEFT JOIN validation AS v USING (case_id, mschema, treatment_repl)
            LEFT JOIN scoped_apted AS a USING (case_id, mschema, treatment_repl)
            LEFT JOIN means AS m USING (case_id, mschema)
    )
    SELECT *, (n_text + n_attr) / NULLIF(n_text + n_attr + n_out_of_scope, 0) AS scope_share,
        parseable * cor * sim_str AS score_str,
        parseable * list_avg([sem_t, sem_a]) AS score_cont
    FROM parts
    ORDER BY "schema", case_id
    """)
    # Parsed outputs that lose a component to a failed check are scored 0 there: say how many.
    [(no_cor, no_apted)] = conn.execute("""
        SELECT COUNT(*) FILTER (WHERE c.parsed AND v.cor IS NULL),
            COUNT(*) FILTER (WHERE c.parsed AND a.sim_str IS NULL)
        FROM cases AS c
            LEFT JOIN validation AS v USING (case_id, mschema, treatment_repl)
            LEFT JOIN scoped_apted AS a USING (case_id, mschema, treatment_repl)
    """).fetchall()
    if no_cor or no_apted:
        logger.warning(
            "Parsed outputs scored 0 for a failed check: %d without COR (validation failed), "
            "%d without SIMstr (APTED failed, e.g. on XML comments in the output)",
            no_cor,
            no_apted,
        )
    debug_query(
        "scorecard: %d tasks, %d parseable, mean score %.3f, %d with a zero score",
        "SELECT COUNT(*), SUM(parseable), AVG(score), COUNT(*) FILTER (WHERE score = 0) FROM scorecard",
    )


def export_tables(candidate, nodes_csv, scorecard_csv):
    """Export: the node-level and the scorecard-level table, both with the candidate label"""
    logger.info(
        "Exporting the node comparisons to %s and the scorecard to %s",
        nodes_csv,
        scorecard_csv,
    )
    # `task_comparisons` carries no label itself: it is added here, next to the task key.
    [(nodes,)] = conn.execute(f"""
    COPY (
        SELECT {sql_literal(candidate)} AS candidate, mschema AS "schema", case_id, feature, node_path,
            node_attribute_key, section, in_scope, gt_value, value, status, sem_sim
        FROM task_comparisons
        ORDER BY "schema", case_id, feature, node_path, node_attribute_key
    ) TO {sql_literal(nodes_csv)} (HEADER)
    """).fetchall()
    [(tasks,)] = conn.execute(
        f"COPY scorecard TO {sql_literal(scorecard_csv)} (HEADER)"
    ).fetchall()
    logger.debug("export: %d node rows, %d scorecard rows written", nodes, tasks)


def report():
    """Reporting: a quick look at the scorecards per schema"""
    logger.info("Summary statistics follow on stdout")
    print("-- tasks per schema --")
    print(
        conn.sql("""
        SELECT "schema", COUNT(*) AS nr_tasks, SUM(parseable) AS nr_parseable,
            AVG(n_text)::INT AS mean_n_text, AVG(n_attr)::INT AS mean_n_attr,
            AVG(scope_share) AS mean_scope_share, AVG(coverage) AS mean_coverage
        FROM scorecard GROUP BY ALL ORDER BY ALL
    """).df()
    )
    print("-- scorecard components and scores --")
    scorecard = conn.sql("SELECT * FROM scorecard").df()
    for schema, group in scorecard.groupby("schema"):
        print(f"-- {schema} --")
        columns = [
            "parseable",
            "cor",
            *SCORE_COMPONENTS,
            "coverage",
            "abstained",
            "fidelity",
        ]
        print(group[[*columns, "score_str", "score_cont"]].describe())


# CLI
# ---


@click.command()
@click.option(
    "--log_csv",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Run log of this candidate: one row per task (case x schema).",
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
    help="Label of the candidate system. It becomes the `candidate` column of both outputs.",
)
@click.option(
    "--strategy",
    default=None,
    help="Keep only the log rows of this strategy. For a log that holds several candidates, e.g. data-focus.",
)
@click.option(
    "--nodes_csv",
    required=True,
    type=click.Path(dir_okay=False),
    help="Where to write the node-level comparisons, one row per ground-truth text or attribute.",
)
@click.option(
    "--scorecard_csv",
    required=True,
    type=click.Path(dir_okay=False),
    help="Where to write the scorecard, one row per task.",
)
@click.option(
    "--scope",
    "scope_option",
    default=SCOPE_ALL_OPTION,
    type=click.Choice([SCOPE_TEMPLATE_OPTION, SCOPE_ALL_OPTION]),
    show_default=True,
    help="template: score only the sections of the prompt's template example. all: the full ground truth.",
)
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
    nodes_csv,
    scorecard_csv,
    scope_option,
    verbose,
):
    """Scores one candidate on every task: node-level comparisons and a scorecard per task."""
    configure_logging(verbose)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    for out_file in map(Path, (nodes_csv, scorecard_csv)):
        out_file.parent.mkdir(exist_ok=True, parents=True)
    logger.info(
        "Scoring candidate %s: log=%s, base data dir=%s",
        candidate,
        log_csv,
        base_data_dir,
    )
    # Fail fast on missing resources, before any query runs.
    embedding_model()
    list(map(validator, SCHEMAS))

    load_experiment_log(log_csv)
    select_candidate_rows(strategy)
    create_cases(base_data_dir)
    check_ground_truth()
    create_validation()
    scope = scope_for(scope_option)
    create_scoped_apted(scope)
    create_task_comparisons(scope)
    create_scorecard(candidate)
    export_tables(candidate, nodes_csv, scorecard_csv)
    report()
    logger.info("Done")


if __name__ == "__main__":
    main()
