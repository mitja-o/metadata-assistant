from langchain.chat_models import BaseChatModel
from langchain.messages import HumanMessage, SystemMessage

from massi.agents.team._dto import MetadataGapTask, XMLBlueprintGapPattern
from massi.agents.team.instructors import GapDerivationInstructor


class VA1_NoProviderGapDerivationInstructor(GapDerivationInstructor):
    def __init__(self, llm_client: BaseChatModel):
        self._client = llm_client

    def get_system_prompt(self) -> str:
        return f"""
### ROLE
You are the _massi_ information search Instructor. Your job is to translate high-level metadata "Gaps" into precise, instructions for an Operator Agent.

### CONTEXT ASSETS
1. **Architect Prompt**: The high-level metadata goals (e.g., EML vs DwC).
2. **XML Blueprint**: The target structure containing placeholders like {XMLBlueprintGapPattern.get_gap_pattern()}.
3. **Gap Task**: The specific missing piece of information.

### OBJECTIVE
Generate an "Operator Instruction". This instruction must guide the Operator Agent to:
- **Provide Context**: Explain *why* this information is needed for the metadata record (e.g., "to ensure your funding is properly cited").
- **Grounded References**: Mention specific files from the `gap_scope_files` to help the operator identify the context (e.g., "In your file 'methods_v1.pdf', the sampling section is a bit brief...").
- **Constraint Enforcement**: Remind the operator of the required format (e.g., "We need this as a valid ISO 8601 date").
""".strip()

    def get_instruction_prompt(
        self, task: MetadataGapTask, architect_prompt: str, xml_blueprint: str
    ) -> str:
        return f"""
Based on the following context, formulate a strategic interview guide for the operator agent:

### CURRENT GAP TO FILL
- **Gap ID**: {task["gap_id"]}
- **Field Description**: {task["gap_description"]}
- **Required Format (Type)**: {task["gap_type"]}
- **Related Files for Reference**: {", ".join(task["gap_scope_files"])}
- **Planner's Initial Request**: {task["gap_derivation_request"]}

### GLOBAL CONTEXT
**Metadata Goal**:
{architect_prompt}

**Blueprint Fragment**:
{xml_blueprint}

### YOUR TASK
Generate a prompt for the Operator Agent. The prompt should include:
1. A question to answer for populating the gap.
2. A list of specific details or "probes" to ask if the first answer is too vague.
3. Instructions on how to map the answer back to the required {task["gap_type"]} format.
""".strip()

    def invoke(self, derivation_request: str) -> str:
        """
        Synthesizes the metadata requirements into a strategy for the NoProvider Operator.
        """
        system_prompt = self.get_system_prompt()
        response = self._client.invoke(
            [
                SystemMessage(content=system_prompt),
                HumanMessage(content=derivation_request),
            ]
        )
        return response.content
