import logging
from functools import partial
from pathlib import Path

from langgraph.graph import END, START, StateGraph

from massi.agents.workflow import (
    Dependencies,
    MassiGoalResolutionState,
    MassiWorkflow,
    invoke_metadata_blueprint_architect,
    prepare_metadata_blueprint_architect,
)

# Logger
# ------

# logging.basicConfig(stream=sys.stdout, level=logging.DEBUG)
logger = logging.getLogger(__name__)


# Workflow nodes
# --------------


def bl1_export_metadata(state: MassiGoalResolutionState) -> MassiGoalResolutionState:
    """Exports the metadata instance directly from the architect's template (aka blueprint).

    Args:
        state (MassiGoalResolutionState): the workflow state

    Returns:
        MassiGoalResolutionState: the workflow state with `working_copy_xml_blueprint` set to the Architect's output.

    Examples:
        >>> import tempfile
        >>> from pathlib import Path
        >>> with tempfile.TemporaryDirectory() as tmp_dir:
        ...     state = {
        ...         "architect_xml_blueprint": {"content": "foo"},
        ...         "goal": {"target_filename": "metadata.xml"},
        ...         "settings": {"runtime_config": {"output_directory": tmp_dir}},
        ...     }
        ...     assert bl1_export_metadata(state) == {"working_copy_xml_blueprint": {"content": "foo"}}
        ...     assert (Path(tmp_dir) / "metadata.xml").read_text() == "foo"
    """
    logger.debug("Reached the end")
    logger.debug(f"{state=}")
    working_metadata = state["architect_xml_blueprint"]["content"]
    out_file = state["goal"]["target_filename"]
    out_dir = Path(state["settings"]["runtime_config"]["output_directory"])

    out_dir.mkdir(exist_ok=True, parents=True)
    output_file = out_dir / out_file

    output_file.write_text(working_metadata)
    return {"working_copy_xml_blueprint": state["architect_xml_blueprint"]}


def bl1_build_goal_resolution_graph(
    dependencies: Dependencies,
) -> MassiWorkflow[MassiGoalResolutionState]:
    """Builds a workflow that only invokes the Architect and exports its result as a final metadata instance.

    Args:
        dependencies (Dependencies): _description_

    Returns:
        MassiWorkflow[MassiGoalResolutionState]: _description_
    """
    builder = StateGraph(MassiGoalResolutionState)

    nodes = [
        (prepare_metadata_blueprint_architect, {"dependencies": dependencies}),
        (invoke_metadata_blueprint_architect, {"dependencies": dependencies}),
        (bl1_export_metadata, {}),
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
    # -- regular 'full' flow with arhchitect
    builder.add_edge(
        prepare_metadata_blueprint_architect.__name__,
        invoke_metadata_blueprint_architect.__name__,
    )
    builder.add_edge(
        invoke_metadata_blueprint_architect.__name__,
        bl1_export_metadata.__name__,
    )
    builder.add_edge(bl1_export_metadata.__name__, END)

    return MassiWorkflow(
        graph=builder.compile(checkpointer=None),
        execution_settings={},
    )
