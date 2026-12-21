import logging
from functools import partial
from pathlib import Path

from langgraph.graph import END, START, StateGraph

from massi.agents.team._dto import (
    ExtraExecutionVariants,
    VerifiedMetadataGapDerivationPlan,
)
from massi.agents.workflow import (
    Dependencies,
    MassiGoalResolutionState,
    MassiWorkflow,
    invoke_metadata_blueprint_architect,
    make_gap_derivation_plan,
    prepare_metadata_blueprint_architect,
    synthesize_metadata,
    take_valid_plan_tasks,
    verify_gap_derivation_plan,
)

# Logger
# ------

logger = logging.getLogger(__name__)


# Workflow nodes
# --------------

EXECUTION_MODE = ExtraExecutionVariants.VA1_OPERATOR_INSTRUCTOR_NO_PROVIDER


def va1_prepare_derivation_instruction(
    state: MassiGoalResolutionState, dependencies: Dependencies | None = None
) -> MassiGoalResolutionState:
    assert dependencies
    assert dependencies["gap_derivation_instructor_map"]
    execution_mode = EXECUTION_MODE
    instructor = dependencies["gap_derivation_instructor_map"][execution_mode]
    assert instructor

    valid_gap_tasks: VerifiedMetadataGapDerivationPlan = take_valid_plan_tasks(state)
    current_gap_task_pointer = state["current_gap_task_pointer"]
    current_gap_task = valid_gap_tasks["gaps"][current_gap_task_pointer]
    logger.debug(current_gap_task)

    instruction_prompt = instructor.get_instruction_prompt(
        current_gap_task,
        state["architect_prompt"],
        state["working_copy_xml_blueprint"]["content"],
    )
    rich_instruction: str = instructor.invoke(instruction_prompt)
    logger.debug(rich_instruction)

    return {"current_gap_instruction_prompt": rich_instruction}


def va1_execute_gap_derivation(
    state: MassiGoalResolutionState, dependencies: Dependencies | None = None
) -> MassiGoalResolutionState:
    assert dependencies
    assert dependencies["derivation_map"]
    execution_mode = EXECUTION_MODE
    operator = dependencies["derivation_map"][execution_mode]
    assert operator

    valid_gap_tasks: VerifiedMetadataGapDerivationPlan = take_valid_plan_tasks(state)
    current_task_pointer = state["current_gap_task_pointer"]
    current_gap_task = valid_gap_tasks["gaps"][current_task_pointer]
    current_gap_instruction = state["current_gap_instruction_prompt"]

    result = operator.invoke(current_gap_instruction, current_gap_task)

    return {"last_gap_derivation_result": result}


def va1_export_metadata(state: MassiGoalResolutionState) -> MassiGoalResolutionState:
    logger.debug("Reached the end")
    logger.debug(f"{state=}")
    working_metadata = state["working_copy_xml_blueprint"]["content"]
    out_file = state["goal"]["target_filename"]
    out_dir = Path(state["settings"]["runtime_config"]["output_directory"])

    out_dir.mkdir(exist_ok=True, parents=True)
    output_file = out_dir / out_file

    output_file.write_text(working_metadata)
    return {}

# *__Conditional__*
def va1_check_is_plan_usable(
    state: MassiGoalResolutionState, dependencies: Dependencies | None = None
) -> str:
    valid_gap_tasks: VerifiedMetadataGapDerivationPlan = take_valid_plan_tasks(state)
    total_steps_count = len(valid_gap_tasks["gaps"])

    if total_steps_count < len(state["verified_gap_derivation_plan"]["gaps"]):
        logger.warning(
            "Some gap task are not valid and are not included for execution."
        )

    current_pointer = state["current_gap_task_pointer"]
    completed = total_steps_count <= current_pointer
    if completed:
        return va1_export_metadata.__name__
    else:
        return va1_prepare_derivation_instruction.__name__


# Graph construction
# ------------------


def va1_build_goal_resolution_graph(
    dependencies: Dependencies,
) -> MassiWorkflow[MassiGoalResolutionState]:
    builder = StateGraph(MassiGoalResolutionState)

    nodes = [
        (prepare_metadata_blueprint_architect, {"dependencies": dependencies}),
        (invoke_metadata_blueprint_architect, {"dependencies": dependencies}),
        (make_gap_derivation_plan, {"dependencies": dependencies}),
        (verify_gap_derivation_plan, {}),
        (va1_prepare_derivation_instruction, {"dependencies": dependencies}),
        (va1_execute_gap_derivation, {"dependencies": dependencies}),
        (synthesize_metadata, {}),
        (va1_export_metadata, {}),
    ]
    for fn, kwargs in nodes:
        node_name = fn.__name__
        node_func = partial(fn, **kwargs) if kwargs else fn
        builder.add_node(node_name, node_func)

    # -- always prepare the architect input
    builder.add_edge(
        START,
        prepare_metadata_blueprint_architect.__name__,
    )
    # -- go directly to the architect
    builder.add_edge(
        prepare_metadata_blueprint_architect.__name__,
        invoke_metadata_blueprint_architect.__name__,
    )
    # -- regular 'full' flow with arhchitect
    builder.add_edge(
        invoke_metadata_blueprint_architect.__name__, make_gap_derivation_plan.__name__
    )
    builder.add_edge(
        make_gap_derivation_plan.__name__, verify_gap_derivation_plan.__name__
    )
    # -- export if completed, otherwise process
    builder.add_conditional_edges(
        verify_gap_derivation_plan.__name__,
        va1_check_is_plan_usable,
        [
            va1_export_metadata.__name__,
            va1_prepare_derivation_instruction.__name__,
        ],
    )
    builder.add_edge(
        va1_prepare_derivation_instruction.__name__, va1_execute_gap_derivation.__name__
    )
    builder.add_edge(va1_execute_gap_derivation.__name__, synthesize_metadata.__name__)
    # -- loop back to verification
    builder.add_edge(synthesize_metadata.__name__, verify_gap_derivation_plan.__name__)
    builder.add_edge(va1_export_metadata.__name__, END)

    return MassiWorkflow(
        graph=builder.compile(checkpointer=None),
        execution_settings={},
    )
