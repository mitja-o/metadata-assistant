import logging
from functools import partial
from pathlib import Path

from langgraph.graph import END, START, StateGraph

from massi.agents.team.variants.va2.populator import VA2__MetadataPopulator
from massi.agents.workflow import (
    Dependencies,
    MassiGoalResolutionState,
    MassiWorkflow,
    invoke_metadata_blueprint_architect,
    prepare_metadata_blueprint_architect,
)

# Logger
# ------

logger = logging.getLogger(__name__)


# Workflow nodes
# --------------


def va2_populate_metadata_template(
    state: MassiGoalResolutionState,
    populator: VA2__MetadataPopulator | None = None,
) -> MassiGoalResolutionState:
    """Populate the working metadata template from the architect blueprint.

    Examples:
        >>> class StubPopulator:
        ...     def get_system_prompt(self, *args):
        ...         return "</>".join(map(str,args))
        ...     def invoke(self, prompt):
        ...         return {"content": f"<populated>{prompt}</populated>"}
        >>> state = {"architect_xml_blueprint": {"content": "<blueprint/>"}, "context_blocks": "ctx", "architect_prompt": "sys"}
        >>> result = va2_populate_metadata_template(state, StubPopulator())
        >>> result
        {'working_copy_xml_blueprint': {'content': '<populated>ctx</>sys</><blueprint/></populated>'}}
    """
    assert populator
    blueprint = state["architect_xml_blueprint"]

    populator_prompt = populator.get_system_prompt(
        state["context_blocks"],
        state["architect_prompt"],
        blueprint["content"],
    )
    metadata_instance = populator.invoke(populator_prompt)
    logger.debug(metadata_instance)

    return {"working_copy_xml_blueprint": metadata_instance}


def va2_export_metadata(state: MassiGoalResolutionState) -> MassiGoalResolutionState:
    logger.debug("Reached the end")
    logger.debug(f"{state=}")
    working_metadata = state["working_copy_xml_blueprint"]["content"]
    out_file = state["goal"]["target_filename"]
    out_dir = Path(state["settings"]["runtime_config"]["output_directory"])

    out_dir.mkdir(exist_ok=True, parents=True)
    output_file = out_dir / out_file

    output_file.write_text(working_metadata)
    return {}


# Graph builder
# -------------


def va2_build_goal_resolution_graph(
    dependencies: Dependencies,
    populator: VA2__MetadataPopulator,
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
        (va2_populate_metadata_template, {"populator": populator}),
        (va2_export_metadata, {}),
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
    # -- go directly to population
    builder.add_edge(
        invoke_metadata_blueprint_architect.__name__,
        va2_populate_metadata_template.__name__,
    )
    # -- export the population result
    builder.add_edge(
        va2_populate_metadata_template.__name__,
        va2_export_metadata.__name__,
    )
    builder.add_edge(va2_export_metadata.__name__, END)

    return MassiWorkflow(
        graph=builder.compile(checkpointer=None),
        execution_settings={},
    )
