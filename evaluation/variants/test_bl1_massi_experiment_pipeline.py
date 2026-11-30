import json
import logging
import os
import random
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter, time

import pytest
from dotenv import load_dotenv
from langchain.chat_models import BaseChatModel
from lmnr import Laminar
from tenacity import Retrying, stop_after_attempt, stop_after_delay

from evaluation.variants.shared import (
    DEFAULTS,
    ScenarioBasedSuite,
    ScenarioXCase,
    build_log_entry,
    get_scenario_x_case_log_csv_path,
    load_scenarios_x_cases,
)
from massi.agents.team._dto import (
    MetadataGoal,
)
from massi.agents.team.variants.bl1.architect import (
    BL1__DarwinCoreArchitect,
    BL1__EMLArchitect,
)
from massi.agents.workflow import (
    Dependencies,
    MassiCoreState,
    MassiResolutionWorkflowGraph,
    MassiWorkflow,
    _build_goal_resolution_graph,
    build_graph,
)

logger = logging.getLogger(__name__)

load_dotenv()

# Additional Evaluation Variants
# ------------------------------

VARIANT = "bl1"

# Baseline BL1 setup
# ------------------


def build_core_dependencies(
    core_llm: BaseChatModel,
) -> Dependencies:
    architect_map = {
        "darwin_core": BL1__DarwinCoreArchitect(core_llm),
        "eml": BL1__EMLArchitect(core_llm),
    }
    return {
        "architect_map": architect_map,
    }


def build_subgraph_dependencies(graph: MassiWorkflow[MassiResolutionWorkflowGraph]):
    return {"metadata_resolution_subgraph": graph}


def merge_dependencies(dependencies: Dependencies, extras: Dependencies):
    return dict(**dependencies, **extras)


# Experiment Execution
# --------------------


@contextmanager
def timeit() -> Generator[Callable[[], float]]:
    t1 = t2 = perf_counter()
    yield lambda: t2 - t1
    t2 = perf_counter()


def evaluation_key(key: str) -> str:
    return f"evaluation-{key.lower().replace(' ', '-')}"


def evaluation_time_id(key: str) -> str:
    return f"{evaluation_key(key)}-{time()}"


@pytest.fixture()
def laminar_observer():
    load_dotenv()
    Laminar.initialize(
        base_url=os.getenv("LMNR_PROJECT_BASE_URL", DEFAULTS.lmnr_base_url),
        project_api_key=os.environ["LMNR_PROJECT_API_KEY"],
        http_port=int(os.environ["LMNR_PROJECT_HTTP_PORT"]),
        grpc_port=int(os.environ["LMNR_PROJECT_GRPC_PORT"]),
        metadata={"purpose": "experiment-run"},
    )


# Scenario Suites
# ===============

# Test Suites
# -----------


class Test_Massi_GBIF_Scenarios_X_Cases(ScenarioBasedSuite):
    scenarios_x_cases = load_scenarios_x_cases(
        {
            "variant": VARIANT,
            "provider": "openai-platform",
        },
        case_head_limit=1,
    )

    def test_scenario(self, id, tag, scenario_x_case, laminar_observer):
        # --- Execution Settings ---
        one_and_half_hour_in_seconds = 60 * 180
        # --- Arrange ---
        test_record = ScenarioXCase(**scenario_x_case)
        log_csv = get_scenario_x_case_log_csv_path()
        log_exists = Path(log_csv).exists()

        # setup the dependencies
        core_llm_builder = DEFAULTS.provider_to_llm_client_factory[
            test_record["provider"]
        ]
        core_dependencies = build_core_dependencies(
            core_llm_builder(test_record["config"]["core_llm"]),
        )

        # build the graph
        goal_workflow = _build_goal_resolution_graph(core_dependencies)
        full_dependencies = merge_dependencies(
            core_dependencies, build_subgraph_dependencies(goal_workflow)
        )
        workflow = build_graph(full_dependencies)
        graph = workflow.graph

        # prepare inputs
        ground_truth_goal: MetadataGoal = (
            {
                "ground_truth_metadata_file": DEFAULTS.ground_experiment_path(
                    test_record[
                        DEFAULTS.schema_to_ground_truth_key[test_record["schema"]]
                    ]
                )
            }
            if test_record["variant"] == "ablation"
            else {}
        )
        core_goal: MetadataGoal = DEFAULTS.schema_to_metadata_goal[
            test_record["schema"]
        ]
        goal_input = {**core_goal, **ground_truth_goal}
        base_state: MassiCoreState = {
            "settings": {
                "runtime_config": {
                    "output_directory": str(
                        DEFAULTS.ground_experiment_path(
                            Path("out") / test_record["short_scenario_x_case_tag"]
                        )
                        / VARIANT
                    ),
                    "working_directory": str(
                        DEFAULTS.ground_experiment_path(
                            test_record["working_copy_data_dir"]
                        )
                    ),
                },
            },
            "goals": [goal_input],
        }

        # --- Act ---
        logger.info(f"{id=} | {tag=}")
        thread_config = {"configurable": {"thread_id": str(random.randint(1, 100))}}
        with (
            Laminar.start_as_current_span(
                session_id=test_record["scenario_x_case_tag"],
                name=test_record["short_scenario_x_case_tag"],
                metadata={
                    "evaluation_id": evaluation_time_id(f"run-{__name__}"),
                    "run_id": id,
                    "tag": tag,
                    "experiment_tag": test_record["short_scenario_x_case_tag"],
                    "variant": VARIANT,
                    "test_record": test_record,
                },
            ) as _span,
            timeit() as timer,
        ):
            try:
                for attempt in Retrying(
                    stop=(
                        stop_after_delay(one_and_half_hour_in_seconds)
                        | stop_after_attempt(1)
                    )
                ):
                    with attempt:
                        outcome, success = (
                            graph.invoke(base_state, thread_config),
                            True,
                        )
            except Exception as e:  # noqa: BLE001
                logger.error(e)
                outcome, success = (
                    {
                        "status": "exception",
                        "error_content": str(e),
                        "error_trace": str(e.__traceback__),
                    },
                    False,
                )
            Laminar.set_span_output(outcome)
        execution_time = timer()
        logger.info(f"{outcome=}")

        # --- Log ---
        build_log_entry(
            test_record,
            execution_time,
            success=success,
            outcome_json=json.dumps(outcome),
        ).to_csv(log_csv, mode="a", index=False, header=not log_exists)

        # --- Assert ---
        assert success, f"Failed to terminate properly: {outcome!s}"
