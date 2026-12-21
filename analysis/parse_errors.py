"""
Parse errors: which outputs of a candidate did not parse, and why. For manual review.

`compute_experiment_metrics` marks a run as unparseable (`parsed` false, `parseable` 0 in the scorecard) when its
outcome does not turn into an XML tree, but it keeps neither the reason nor the text: the exception is only logged at
DEBUG level inside a UDF. This script takes the run logs again and repeats the same steps with the same functions
(`outcome_xml`, `parse_xml_string`, `get_tree_info`), so a run fails here exactly when it fails there. For every failure
it keeps the reason and the text that was parsed (the cleaned XML, the one the line numbers refer to).

A failure is one of:
    no outcome        the log row has no outcome
    invalid JSON      the outcome is not JSON
    no resolution     the outcome JSON has no resolution with an XML blueprint (missing key or empty list or content)
    XML syntax error  the XML does not parse; the error says the line and the column
    other             anything else raised on the way

Candidates are the five of `Makefile.ranking.mk`: where their logs are (below `--log_dir`) and which strategy of the
log is theirs is in CANDIDATE_LOGS. `--candidate` restricts the run to a candidate; repeat it to keep several. Without
it, all candidates are used.

Output (stdout, and CSV in `--output_dir`):
    parse_summary.csv   per candidate and schema (and over both): tasks, parsed, failed, share parsed
    parse_failures.csv  every failure: candidate, schema, case id, the `success` flag of the log, kind, message, line,
                        column and the full text that was parsed
and on stdout, per candidate: the summary, the failures per kind, the most frequent messages (numbers masked) and
`--examples` random failures, each under its own numbered separator, with the text around the error (`--context` lines
either side; 0 prints the whole text).

Run (from the repository root, where the logs are):
    python3 -m analysis.parse_errors --candidate=va1 --examples=10 --output_dir=<dir>
"""

import json
import logging
import re
from pathlib import Path

import click
import pandas as pd
from lxml import etree

from .compute_experiment_metrics import (
    LOG_DATE_FORMAT,
    LOG_FORMAT,
    get_tree_info,
    outcome_xml,
    parse_xml_string,
)

# Config
# ------

LOG_DIR = "analysis"
LOG_NAME = "experiment_cross_scenarios_cases.log.csv"
# candidate: (log below --log_dir, strategy of the log that belongs to it, or None for all rows). og:data and
# og:author are two candidates of one log, told apart by the strategy, as in `score-tasks`.
CANDIDATE_LOGS = {
    "og:data": (LOG_NAME, "data-focus"),
    "og:author": (LOG_NAME, "author-focus"),
    "bl1": (f"bl1/{LOG_NAME}", None),
    "va1": (f"va1/{LOG_NAME}", None),
    "va2": (f"va2/{LOG_NAME}", None),
}
LOG_COLUMNS = ["schema", "strategy", "case_id", "success", "outcome_json"]
NO_OUTCOME, INVALID_JSON, NO_RESOLUTION, XML_SYNTAX, OTHER = (
    "no outcome",
    "invalid JSON",
    "no resolution",
    "XML syntax error",
    "other",
)
KINDS = [NO_OUTCOME, INVALID_JSON, NO_RESOLUTION, XML_SYNTAX, OTHER]
SCOPE_ALL = "all"
EXAMPLES = 5
CONTEXT = 5  # lines either side of the error line
LINE_WIDTH = 240  # characters of a very long line shown around the error column
TOP_MESSAGES = 5
SEED = 0  # the examples are a random sample, the same on every run
NUMBER = re.compile(r"[0-9]+")
POSITION = re.compile(
    r",? line [0-9]+, column [0-9]+$"
)  # lxml appends the position to its message
SUMMARY_CSV, FAILURES_CSV = "parse_summary.csv", "parse_failures.csv"
FAILURE_COLUMNS = [
    "candidate",
    "schema",
    "case_id",
    "success",
    "kind",
    "message",
    "line",
    "column",
    "text",
]

logger = logging.getLogger(__name__)

# Steps
# -----


def load_log(log_dir: str, candidate: str) -> pd.DataFrame:
    """Step 1: the log rows of one candidate"""
    name, strategy = CANDIDATE_LOGS[candidate]
    path = Path(log_dir) / name
    if not path.exists():
        raise click.ClickException(f"The log of {candidate} is missing: {path}")
    log = pd.read_csv(path, usecols=LOG_COLUMNS)
    if strategy is not None:
        log = log[log["strategy"] == strategy]
    elif log["strategy"].nunique() > 1:
        logger.warning(
            "%s: the log holds several strategies %s and no filter applies",
            candidate,
            sorted(log["strategy"].unique()),
        )
    return log.reset_index(drop=True)


def diagnose(outcome_json) -> dict | None:
    """Step 2: the same steps as `constructed_tree_info_json`; None where the outcome parses, else the failure"""
    failure = lambda kind, message, text, line=None, column=None: {  # noqa: E731
        "kind": kind,
        "message": message,
        "line": line,
        "column": column,
        "text": text,
    }
    if not isinstance(outcome_json, str) or not outcome_json.strip():
        return failure(NO_OUTCOME, "the log row has no outcome", "")
    try:
        xml = outcome_xml(outcome_json)
    except json.JSONDecodeError as error:
        return failure(INVALID_JSON, str(error), outcome_json)
    except (KeyError, IndexError, TypeError) as error:
        return failure(NO_RESOLUTION, f"{type(error).__name__}: {error}", outcome_json)
    try:
        get_tree_info(parse_xml_string(xml))
    except etree.XMLSyntaxError as error:
        line, column = error.position if error.position else (None, None)
        return failure(
            XML_SYNTAX,
            POSITION.sub("", getattr(error, "msg", None) or str(error)),
            xml,
            line,
            column,
        )
    except Exception as error:  # noqa: BLE001  # as in the metrics: any error on the way is a failed parse
        return failure(OTHER, f"{type(error).__name__}: {error}", xml)
    return None


def candidate_failures(log: pd.DataFrame, candidate: str) -> pd.DataFrame:
    """Step 3: one row per run that did not parse"""
    rows = [
        {
            "candidate": candidate,
            "schema": run.schema,
            "case_id": run.case_id,
            "success": run.success,
            **failure,
        }
        for run in log.itertuples()
        if (failure := diagnose(run.outcome_json)) is not None
    ]
    return pd.DataFrame(rows, columns=FAILURE_COLUMNS).astype(
        {"line": "Int64", "column": "Int64"}
    )


def summarise(
    log: pd.DataFrame, failures: pd.DataFrame, candidate: str
) -> pd.DataFrame:
    """Step 4: tasks, parsed and failed per schema and over both"""
    rows = []
    for scope in [SCOPE_ALL, *sorted(log["schema"].unique())]:
        n_tasks = len(log) if scope == SCOPE_ALL else (log["schema"] == scope).sum()
        n_failed = (
            len(failures) if scope == SCOPE_ALL else (failures["schema"] == scope).sum()
        )
        rows.append(
            {
                "candidate": candidate,
                "schema": scope,
                "n_tasks": n_tasks,
                "n_parsed": n_tasks - n_failed,
                "n_failed": n_failed,
                "share_parsed": (n_tasks - n_failed) / n_tasks
                if n_tasks
                else float("nan"),
            }
        )
    return pd.DataFrame(rows)


def mask_numbers(message: str) -> str:
    return NUMBER.sub("N", message)


def excerpt(text: str, line: int | None, column: int | None, context: int) -> str:
    """The text around the error, numbered, the error line marked, with a caret under the column. context 0: all"""
    lines = text.split("\n")
    first, last = (
        (1, len(lines))
        if context == 0
        else (
            (max(1, line - context), min(len(lines), line + context))
            if line
            else (1, min(len(lines), 2 * context + 1))
        )
    )
    out = []
    for number in range(first, last + 1):
        content, mark = lines[number - 1], ">>" if number == line else "  "
        offset = 0
        if (
            context and len(content) > LINE_WIDTH
        ):  # a very long line: the part around the column
            offset = max(0, (column or 0) - LINE_WIDTH // 2)
            content = (
                ("..." if offset else "")
                + content[offset : offset + LINE_WIDTH]
                + "..."
            )
        out.append(f"{mark} {number:>5} | {content}")
        if number == line and column:
            out.append(
                f"   {'':>5} | {' ' * (column - 1 - offset + (3 if offset else 0))}^"
            )
    return "\n".join(out)


def show_candidate(
    candidate: str,
    summary: pd.DataFrame,
    failures: pd.DataFrame,
    examples: int,
    context: int,
):
    total = summary[summary["schema"] == SCOPE_ALL].iloc[0]
    print(
        f"\n=== {candidate}: {total['n_failed']} of {total['n_tasks']} tasks failed to parse "
        f"({total['share_parsed']:.1%} parsed) ==="
    )
    print(summary.drop(columns="candidate").round(3).to_string(index=False))
    if failures.empty:
        return
    kinds = (
        failures.groupby(["kind", "schema"])
        .size()
        .unstack(fill_value=0)
        .reindex([k for k in KINDS if k in set(failures["kind"])])
    )
    print("-- failures per kind --")
    print(kinds.assign(**{SCOPE_ALL: kinds.sum(axis=1)}).to_string())
    print(f"-- most frequent messages (numbers masked as N, top {TOP_MESSAGES}) --")
    common = (
        failures.assign(message=failures["message"].map(mask_numbers))
        .groupby(["kind", "message"])
        .size()
    )
    for (kind, message), count in (
        common.sort_values(ascending=False).head(TOP_MESSAGES).items()
    ):
        print(f"{count:>5}  [{kind}] {message}")
    sample = failures.sample(
        min(examples, len(failures)), random_state=SEED
    ).sort_values(["kind", "schema", "case_id"])
    for index, (_, row) in enumerate(sample.iterrows(), start=1):
        print(f"\n--- [example {index}/{len(sample)}] {candidate}, {row['kind']} ---")
        place = (
            f", line {int(row['line'])}, column {int(row['column'])}"
            if pd.notna(row["line"])
            else ""
        )
        print(
            f"case {row['case_id']}, {row['schema']}; log success flag: {row['success']}"
        )
        print(f"error: {row['message']}{place}")
        print(
            excerpt(
                row["text"],
                None if pd.isna(row["line"]) else int(row["line"]),
                None if pd.isna(row["column"]) else int(row["column"]),
                context,
            )
            if row["text"]
            else "(empty text)"
        )
    print(f"\n--- end of examples of {candidate} ---")


# CLI
# ---


@click.command()
@click.option(
    "--candidate",
    "flagged",
    multiple=True,
    type=click.Choice(list(CANDIDATE_LOGS)),
    help="Restrict the run to this candidate. Repeat to keep several. Default: all.",
)
@click.option(
    "--examples",
    default=EXAMPLES,
    show_default=True,
    help="Failed runs shown per candidate.",
)
@click.option(
    "--context",
    default=CONTEXT,
    show_default=True,
    type=click.IntRange(min=0),
    help="Lines of text shown either side of the error line. 0: the whole text.",
)
@click.option(
    "--log_dir",
    default=LOG_DIR,
    show_default=True,
    type=click.Path(file_okay=False),
    help="Where the run logs of CANDIDATE_LOGS are.",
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
def main(flagged, examples, context, log_dir, output_dir, verbose):
    """The runs of a candidate that did not parse, with the reason and the text, for manual review."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    out = Path(output_dir)
    out.mkdir(exist_ok=True, parents=True)
    selected = [c for c in CANDIDATE_LOGS if not flagged or c in flagged]
    logger.info("Candidates: %s", ", ".join(selected))

    summaries, all_failures, results = [], [], []
    for candidate in selected:
        log = load_log(log_dir, candidate)
        failures = candidate_failures(log, candidate)
        summary = summarise(log, failures, candidate)
        logger.info(
            "%s: %d runs, %d failed to parse", candidate, len(log), len(failures)
        )
        summaries.append(summary)
        all_failures.append(failures)
        results.append((candidate, summary, failures))

    pd.concat(summaries, ignore_index=True).to_csv(out / SUMMARY_CSV, index=False)
    pd.concat(all_failures, ignore_index=True).to_csv(out / FAILURES_CSV, index=False)
    logger.info("Summary follows on stdout")
    for candidate, summary, failures in results:
        show_candidate(candidate, summary, failures, examples, context)
    logger.info("Done")


if __name__ == "__main__":
    main()
