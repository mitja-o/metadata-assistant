import json
import logging
import os
import random
from pathlib import Path
from time import time

import pytest
from dotenv import load_dotenv
from langchain.chat_models import BaseChatModel
from lmnr import Laminar
from tenacity import Retrying, stop_after_attempt, stop_after_delay

from evaluation.variants.shared import (
    VARIANT_DEFAULTS,
    ScenarioBasedSuite,
    ScenarioXCase,
    build_log_entry,
    get_scenario_x_case_log_csv_path,
    load_scenarios_x_cases,
    pytest_generate_tests,
    timeit,
)
from massi.agents.team._dto import ExtraExecutionVariants, MetadataGoal
from massi.agents.team.architect import DarwinCoreArchitect, EMLArchitect
from massi.agents.team.planner import DarwinCorePlanner, EMLPlanner
from massi.agents.team.variants.va1.instructor import VA1_NoProviderInstructor
from massi.agents.team.variants.va1.operator import VA1_NoProviderOperator
from massi.agents.variants.va1_workflow import va1_build_goal_resolution_graph
from massi.agents.workflow import (
    Dependencies,
    MassiCoreState,
    MassiResolutionWorkflowGraph,
    MassiWorkflow,
    build_graph,
)

logger = logging.getLogger(__name__)

load_dotenv()

# Additional Evaluation Variants
# ------------------------------

VARIANT = ExtraExecutionVariants.VA1_OPERATOR_INSTRUCTOR_NO_PROVIDER

# Baseline BL1 setup
# ------------------


def build_core_dependencies(
    core_llm: BaseChatModel,
) -> Dependencies:
    return {
        "architect_map": {
            "darwin_core": DarwinCoreArchitect(core_llm),
            "eml": EMLArchitect(core_llm),
        },
        "planner_map": {
            "darwin_core": DarwinCorePlanner(core_llm),
            "eml": EMLPlanner(core_llm),
        },
        "gap_derivation_instructor_map": {
            ExtraExecutionVariants.VA1_OPERATOR_INSTRUCTOR_NO_PROVIDER: VA1_NoProviderInstructor(
                core_llm
            )
        },
        "derivation_map": {
            ExtraExecutionVariants.VA1_OPERATOR_INSTRUCTOR_NO_PROVIDER: VA1_NoProviderOperator(
                core_llm, recursion_limit=25, turn_limit=5
            )
        },
    }


# FIXME: build_subgraph_dependencies and merge_dependencies are copies of the tracked runner; import them.
def build_subgraph_dependencies(graph: MassiWorkflow[MassiResolutionWorkflowGraph]):
    return {"metadata_resolution_subgraph": graph}


def merge_dependencies(dependencies: Dependencies, extras: Dependencies):
    return dict(**dependencies, **extras)


# Experiment Execution
# --------------------


def evaluation_key(key: str) -> str:
    return f"evaluation-{key.lower().replace(' ', '-')}"


def evaluation_time_id(key: str) -> str:
    return f"{evaluation_key(key)}-{time()}"


@pytest.fixture()
def laminar_observer():
    load_dotenv()
    Laminar.initialize(
        base_url=os.getenv("LMNR_PROJECT_BASE_URL", VARIANT_DEFAULTS.lmnr_base_url),
        project_api_key=os.environ["LMNR_PROJECT_API_KEY"],
        http_port=int(os.environ["LMNR_PROJECT_HTTP_PORT"]),
        grpc_port=int(os.environ["LMNR_PROJECT_GRPC_PORT"]),
        metadata={"purpose": "experiment-run"},
    )


# Scenario Suites
# ===============

# Test Suites
# -----------


assert pytest_generate_tests
ONE_AND_HALF_HOUR_IN_SECONDS = 60 * 180


class Test_Massi_GBIF_Scenarios_X_Cases(ScenarioBasedSuite):
    scenarios_x_cases = load_scenarios_x_cases(
        {
            "variant": VARIANT,
            # "provider": "openai-platform",
        },
        # FIXME: remove case_head_limit=1 for the real run (all 179 cases).
        case_head_limit=1,
    )

    def test_scenario(self, id, tag, scenario_x_case, laminar_observer):
        # --- Arrange ---
        test_record = ScenarioXCase(**scenario_x_case)
        log_csv = get_scenario_x_case_log_csv_path(test_record["variant"])
        Path(log_csv).parent.mkdir(exist_ok=True)
        log_exists = Path(log_csv).exists()

        # setup the dependencies
        core_llm_builder = VARIANT_DEFAULTS.provider_to_llm_client_factory[
            test_record["provider"]
        ]
        core_dependencies = build_core_dependencies(
            core_llm_builder(test_record["config"]["core_llm"]),
        )

        # build the graph
        goal_workflow = va1_build_goal_resolution_graph(core_dependencies)
        full_dependencies = merge_dependencies(
            core_dependencies, build_subgraph_dependencies(goal_workflow)
        )
        workflow = build_graph(full_dependencies)
        graph = workflow.graph

        # prepare inputs
        goal_input: MetadataGoal = VARIANT_DEFAULTS.schema_to_metadata_goal[
            test_record["schema"]
        ]
        base_state: MassiCoreState = {
            "settings": {
                "runtime_config": {
                    # FIXME: check that this BL1 output directory cannot overwrite the original outputs of the same case
                    #        (the path is built from the same short_scenario_x_case_tag as the tracked runner).
                    "output_directory": str(
                        VARIANT_DEFAULTS.ground_experiment_path(
                            Path("out")
                            / VARIANT
                            / test_record["short_scenario_x_case_tag"]
                        )
                    ),
                    "working_directory": str(
                        VARIANT_DEFAULTS.ground_experiment_path(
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
                        stop_after_delay(ONE_AND_HALF_HOUR_IN_SECONDS)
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
