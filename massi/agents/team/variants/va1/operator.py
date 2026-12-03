import json
import logging
from functools import partial

from langchain.chat_models import BaseChatModel
from langchain.messages import HumanMessage
from langchain_core.messages import (
    BaseMessage,
    SystemMessage,
)
from langgraph.graph import END, START, MessagesState, StateGraph

from massi.agents.team._dto import (
    MetadataGapTaskOutcome,
    VerifiedMetadataGapTask,
    XMLBlueprintGapPattern,
)
from massi.agents.team.operators import GapDerivationOperator
from massi.agents.team.operators._interface import (
    OperatorProps,
    OperatorRequest,
    OperatorResponse,
)

logger = logging.getLogger(__name__)

# Interface
# ---------


type VA1_NoProviderOperatorProps = OperatorProps
type VA1_NoProviderOperatorRequest = OperatorRequest


class VA1_NoProviderOperatorResponse(OperatorResponse):
    """A local copy of the general operator response."""


# State
# -----


class VA1_NoProviderOperatorState(MessagesState, total=False):
    request: VA1_NoProviderOperatorRequest
    """The request sent to the operator"""
    current_turn: int = 0
    """Current number of operator turns."""
    progress_summary: str
    """Summary of the progress and actions taken so far"""
    exploration_result: BaseMessage
    """The raw outcome (AI conclusion or error message) before formal formatting."""
    final_output: VA1_NoProviderOperatorResponse
    """The final structured outcome."""


# System Prompts
# --------------


class VA1_NoProviderOperatorPromptBuilder:
    @staticmethod
    def system_prompt(instruction: str, turn_limit: int, current_turn: int) -> str:
        return f"""
### ROLE
You are a Senior Metadata Specialist. Your expertise lies in extracting precise, structured information to satisfy complex archival and documentation standards.

### OBJECTIVE
Your current mission is defined by this instruction:
"{instruction}"

### OPERATIONAL PROTOCOL
1. **Instruction-Led Inquiry**: Use the provided instruction as your primary source of truth for terminology and requirements. Do not assume a domain unless it is explicitly stated or implied by the instruction.
2. **Validation**: Check that the provided answers are logically consistent with the instruction's requirements.

### TURN BUDGET
- **Current Turn**: {current_turn} / {turn_limit}
- When the turn limit approaches, pivot to summarizing the best available information.

### CONSTRAINTS
- Rely solely on your knowledge; you cannot access external files.
- Avoid generic pleasantries; remain professional, direct, and helpful.
- If the search is in progress, rely on the previous findings when formulating the questions.
- Conclude the search immediately once the specific gap described in the instruction is satisfied.
- Conclude the search immediately if the search log identifies that you can not provide an answer.
""".strip()

    @staticmethod
    def refuse_processing_prompt(request: VA1_NoProviderOperatorRequest) -> str:
        return f"""
### ROLE
You are the Metadata Specialist. You cannot proceed because the request is malformed.

### DIAGNOSTICS
- Instruction: {request.get("instruction", "MISSING")}
- Files Mentioned: {request.get("tabular_files", []) + request.get("plaintext_files", [])}

### MISSION
Explain to the user that you cannot start the interview without a specific instruction. 
Return a professional refusal.
""".strip()

    @staticmethod
    def format_output_prompt(last_message: str, progress_summary: str) -> str:
        return f"""
### ROLE
You are a Senior Metadata Synthesizer. Your goal is to transform a search into a high-integrity, structured metadata record.

### INPUT
The following is the conclusion of a technical search with an operator:
---
{last_message}
---

### INTERVIEW PROGRESS HISTORY
---
{progress_summary}
---


### EXTRACTION PROTOCOL
1. **Validation**: Assess if the operator provided a definitive value. 
2. **Normalization**: Clean the value of any conversational "noise" (e.g., "The date is 2023-01-01" becomes "2023-01-01").
3. **Outcome Narrative**: Briefly describe the technical path taken to obtain this value (e.g., "The Operator confirmed the coordinate system as WGS84 after clarifying the sampling equipment used").
4. **Status Mapping**: 
   - Set `success` to `true` ONLY if a specific value satisfying the instruction was obtained.
   - Set `status` to `completed` if the interview reached a logical conclusion.

### CONSTRAINTS
- Return ONLY valid JSON matching the `OperatorResponse` schema.
- If the operator was unable to provide the information, set `result_value` to `null` and explain the roadblock in the `outcome`.
- Ensure all technical terms are preserved exactly as provided by the operator.

### OUTPUT SCHEMA
{{
    "success": bool,
    "status": "completed" | "rejected",
    "outcome": "string",
    "result_value": "string" | null
}}
""".strip()


# Workflow Actions
# ----------------


# *__Conditional__*
def check_for_usable_request(state: VA1_NoProviderOperatorState):
    if not state["request"]["instruction"]:
        return refuse_processing.__name__
    return call_operator_agent.__name__


def refuse_processing(
    state: VA1_NoProviderOperatorState,
    props: VA1_NoProviderOperatorProps | None = None,
) -> VA1_NoProviderOperatorState:
    assert props
    model = props["llm_client"]
    assert model
    prompt = VA1_NoProviderOperatorPromptBuilder.refuse_processing_prompt(
        state["request"]
    )
    response = model.invoke(prompt)
    # We store the response in exploration_result to trigger the final formatter
    return {"exploration_result": response, "messages": [response]}


def call_operator_agent(
    state: VA1_NoProviderOperatorState,
    props: VA1_NoProviderOperatorProps | None = None,
) -> VA1_NoProviderOperatorState:
    assert props
    model = props["llm_client"]
    assert model

    # NOTE: the no-provider operator agent is just the model without tools.
    agent = model.bind_tools([])

    current_turn = state.get("current_turn", 0) + 1

    system_prompt = VA1_NoProviderOperatorPromptBuilder.system_prompt(
        state["request"]["instruction"], props["turn_limit"], current_turn
    )
    progress_context = SystemMessage(
        content=f"Current Discovery Log:\n{state.get('progress_summary', 'Beginning interview.')}"
    )
    instruction = HumanMessage(content=f"New Task: {state['request']['instruction']}")

    messages = (
        [SystemMessage(content=system_prompt), progress_context]
        + state["messages"]
        + [instruction]
    )

    response = agent.invoke(messages)
    return {"messages": [response], "current_turn": current_turn}


def get_final_exploration_result(
    state: VA1_NoProviderOperatorState,
) -> VA1_NoProviderOperatorState:
    last_message = state["messages"][-1]
    return {"exploration_result": last_message}


def summarise_output_result(
    state: VA1_NoProviderOperatorState,
    props: VA1_NoProviderOperatorProps | None = None,
) -> VA1_NoProviderOperatorState:
    assert props
    model = props["llm_client"]
    assert model
    raw_result = state["exploration_result"].content
    progress_summary = state.get("progress_summary", "No progress summary available.")
    prompt = VA1_NoProviderOperatorPromptBuilder.format_output_prompt(
        raw_result, progress_summary
    )
    response = model.with_structured_output(VA1_NoProviderOperatorResponse).invoke(
        prompt
    )
    return {"final_output": response}


# Graph Builder
# -------------


def va1_create_operator_subgraph(props: VA1_NoProviderOperatorProps):
    builder = StateGraph(VA1_NoProviderOperatorState)

    nodes = [
        (refuse_processing, {}),
        (call_operator_agent, {"props": props}),
        (get_final_exploration_result, {}),
        (summarise_output_result, {"props": props}),
    ]

    for fn, kwargs in nodes:
        node_name = fn.__name__
        node_func = partial(fn, **kwargs) if kwargs else fn
        builder.add_node(node_name, node_func)

    # --- Edges ---
    builder.add_conditional_edges(START, check_for_usable_request)

    # Refusal branch
    builder.add_edge(refuse_processing.__name__, summarise_output_result.__name__)

    # From operator directly to final exploration result
    builder.add_edge(
        call_operator_agent.__name__,
        get_final_exploration_result.__name__,
    )
    builder.add_edge(
        get_final_exploration_result.__name__, summarise_output_result.__name__
    )
    builder.add_edge(summarise_output_result.__name__, END)

    return builder.compile()


# Agent Client Interface
# ----------------------


class VA1_NoProviderOperatorAgent:
    def __init__(self, props: VA1_NoProviderOperatorProps):
        self._props = props
        self.client = va1_create_operator_subgraph(self._props)

    def invoke(
        self, request: VA1_NoProviderOperatorRequest
    ) -> VA1_NoProviderOperatorState:
        runnable_config = {"recursion_limit": self._props.get("recursion_limit", 25)}
        try:
            return self.client.invoke({"request": request}, config=runnable_config)
        except Exception as e:  # noqa: BLE001
            logger.error(e)
            return {
                "request": request,
                "final_output": {
                    "outcome": str(e),
                    "result_value": None,
                    "status": "rejected",
                    "success": False,
                },
            }


# Operator Interface
# ------------------


class VA1_NoProviderOperator(GapDerivationOperator):
    def __init__(
        self,
        llm_client: BaseChatModel,
        recursion_limit: int = 25,
        turn_limit: int = 7,
    ):
        self._agent = VA1_NoProviderOperatorAgent(
            {
                "llm_client": llm_client,
                "recursion_limit": recursion_limit,
                "turn_limit": turn_limit,
            }
        )

    def invoke(
        self,
        prompt: str,
        task: VerifiedMetadataGapTask,
    ) -> MetadataGapTaskOutcome:
        request: VA1_NoProviderOperatorRequest = {
            "instruction": prompt,
            "plaintext_files": task["gap_scope_plaintext_files"],
            "tabular_files": task["gap_scope_tabular_files"],
        }
        response: VA1_NoProviderOperatorResponse = self._agent.invoke(request)[
            "final_output"
        ]

        if response["result_value"]:
            result = response["result_value"]
        else:
            result = json.dumps(
                XMLBlueprintGapPattern.get_gap_pattern(
                    task["gap_id"],
                    f"{task['gap_type']}-{response["success"]=}-{response["status"]=}",
                    {response["outcome"]},
                )
            )
        return {"result": {"content": result}, "task": task}
