import json
import os
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter, time
from typing import Any, ClassVar, Literal, TypedDict

import pandas as pd
from langchain.chat_models import BaseChatModel
from langchain.embeddings import Embeddings

from massi.agents.interfaces import (
    Config,
    create_ollama_llm,
    create_openai_llm,
    create_uva_llm,
)
from massi.agents.team._dto import MetadataGoal, MetadataLevel, MetadataScope
from massi.agents.team.telecom.author_proxy import create_openai_embeddings
from massi.agents.workflow import (
    Dependencies,
    MassiResolutionWorkflowGraph,
    MassiWorkflow,
)


# FIXME: VARIANT_DEFAULTS is copied from the tracked runner's DEFAULTS; remove the duplication or import it so there is
#        one source. shared.py has already diverged (log group), so the copies will drift.
class VARIANT_DEFAULTS:
    lmnr_base_url = "http://0.0.0.0"
    recursion_limit = 30
    turn_limit = 5
    mask_probability = 0.5

    @staticmethod
    def ground_experiment_path(path_suffix: str | Path) -> Path:
        return Path("_data/gbif_data_archive") / path_suffix

    @staticmethod
    def default_embeddings(model_name: str) -> Embeddings:
        return create_openai_embeddings(
            Config(model_name=model_name, api_key=os.environ["OPENAI_API_TOKEN"])
        )

    @staticmethod
    def openai_llm(model_name: str) -> BaseChatModel:
        return create_openai_llm(
            Config(
                api_key=os.environ["OPENAI_API_TOKEN"],
                model_name=model_name,
            )
        )

    @staticmethod
    def uva_surf_llm(model_name: str) -> BaseChatModel:
        return create_uva_llm(
            Config(
                api_key=os.environ["UVA_SURF_LLM_API_TOKEN"],
                model_url=os.environ["UVA_LLM_PROXY_URL"],
                model_name=model_name,
            )
        )

    @staticmethod
    def uva_ivi_llm(model_name: str) -> BaseChatModel:
        return create_uva_llm(
            Config(
                api_key=os.environ["UVA_IVI_LLM_API_TOKEN"],
                model_url=os.environ["UVA_LLM_PROXY_URL"],
                model_name=model_name,
            )
        )

    @staticmethod
    def ollama_llm(model_name: str) -> BaseChatModel:
        return create_ollama_llm(
            Config(
                model_url=os.environ["OLLAMA_URL"],
                model_name=model_name,
            )
        )

    provider_to_llm_client_factory: ClassVar[
        dict[
            Literal["openai-platform", "openai", "surf", "ivi", "ollama"],
            Callable[[str], BaseChatModel],
        ]
    ] = {
        "openai-platform": openai_llm,
        "openai": openai_llm,
        "surf": uva_surf_llm,
        "ivi": uva_ivi_llm,
        "ollama": ollama_llm,
    }

    schema_to_metadata_goal: ClassVar[dict[Literal["dwc", "eml"], MetadataGoal]] = {
        "dwc": {
            "level": MetadataLevel.ITEM,
            "scopes": [
                MetadataScope.DESCRIPTIVE,
                MetadataScope.TECHNICAL,
                MetadataScope.USE,
            ],
            "target_filename": "meta.xml",
            "schema_source": "https://dwc.tdwg.org/text/tdwg_dwc_text.xsd",
            "description": (
                "This metadata file describes the archive and data file structure."
                "A descriptor metafile describes how the files in your archive are organized."
                "It describes the files in the archive and maps each data column to a corresponding standard Darwin Core or Extension term."
                "The metafile is a relatively simple XML file format."
            ),
            "metadata_goal_key": "darwin_core",
        },
        "eml": {
            "level": MetadataLevel.COLLECTION,
            "scopes": [
                MetadataScope.DESCRIPTIVE,
                MetadataScope.ADMINISTRATIVE,
                MetadataScope.PRESERVATION,
                MetadataScope.USE,
            ],
            "target_filename": "eml.xml",
            "schema_source": "https://eml.ecoinformatics.org/eml-2.2.0/eml.xsd",
            "description": (
                "This metadata file contains the dataset's aggregate metadata."
                "This is a resource metadata document that provides information about the dataset itself such as a description (abstract) of the dataset, the agents responsible for authorship, publication and documentation, bibliographic and citation information, collection methods and much more."
                "It is based on the Ecological Metadata Language."
            ),
            "metadata_goal_key": "eml",
        },
    }

    schema_to_ground_truth_key: ClassVar = {
        "dwc": "ground_truth_metadata_dwc",
        "eml": "ground_truth_metadata_eml",
    }


# Experiment Scenario Loading
# ---------------------------

# Scenario Constructs
# ===================
type SupportedMetadataSchemaAbbreviations = Literal["dwc", "eml"]


class ScenarioConfig(TypedDict, total=False):
    core_platform: str
    core_llm: str
    proxy_platform: str
    embedding_model: str
    rag_llm: str


class ScenarioSpec(TypedDict, total=False):
    # -- computed identifier
    scenario_id: int
    scenario_tag: str
    # -- provided spec details
    idx: int
    variant: str
    schema: SupportedMetadataSchemaAbbreviations
    strategy: str
    provider: str
    config: ScenarioConfig


class DataCase(TypedDict, total=False):
    # -- computed identifier
    case_id: int
    # -- provided case details
    working_copy_data_dir: str
    ground_truth_paper_path: str
    ground_truth_metadata_dir: str
    ground_truth_metadata_eml: str
    ground_truth_metadata_dwc: str
    # --- case logging details
    success: bool = True
    outcome_json: str | None = None
    duration_seconds: float
    timestamp: float | None = None


class ScenarioXCase(ScenarioSpec, DataCase):
    scenario_x_case_tag: str
    short_scenario_x_case_tag: str


type Scenario = tuple[int, ScenarioXCase]


class ScenarioBasedSuite:
    scenarios_x_cases: list[Scenario]


class MetaScenarioSuite:
    cls: type[ScenarioBasedSuite]


def pytest_generate_tests(metafunc: MetaScenarioSuite):
    """A Pytest hook that parametrises the test suite from the loaded scenarios.

    Args:
        metafunc (n/a): the test function picked up by pytest
    """
    run_ids = []
    input_arguments = []
    input_values = []
    for id, scenario_x_case in metafunc.cls.scenarios_x_cases:
        input_arguments = ["id", "tag", "scenario_x_case"]
        input_values.append(
            (
                id,
                scenario_x_case["scenario_x_case_tag"],
                scenario_x_case,
            )
        )
        run_ids.append(scenario_x_case["scenario_x_case_tag"])
    metafunc.parametrize(input_arguments, input_values, ids=run_ids, scope="class")


# Scenario Loading and Logging
# ============================


@contextmanager
def timeit() -> Generator[Callable[[], float]]:
    t1 = t2 = perf_counter()
    yield lambda: t2 - t1
    t2 = perf_counter()


def get_cases_csv_path() -> Path:
    """Return the path to the GBIF cases CSV.

    Examples:
        >>> get_cases_csv_path().as_posix()
        'evaluation/runtime/gbif_cases.csv'
    """
    return Path("./evaluation/runtime/gbif_cases.csv")


def get_scenario_csv_path(scenario_group: str = "") -> Path:
    """Return the path to the experiment scenarios CSV.

    Examples:
        >>> get_scenario_csv_path().as_posix()
        'evaluation/runtime/experiment_scenarios.csv'
        >>> get_scenario_csv_path("run_01").as_posix()
        'evaluation/runtime/run_01/experiment_scenarios.csv'
    """
    return Path("./evaluation/runtime/") / scenario_group / "experiment_scenarios.csv"


def get_scenario_x_case_log_csv_path(scenario_group: str = "") -> Path:
    """Return the path to the scenario-by-case log CSV.

    Examples:
        >>> get_scenario_x_case_log_csv_path().as_posix()
        'evaluation/runtime/experiment_cross_scenarios_cases.log.csv'
        >>> get_scenario_x_case_log_csv_path("run_01").as_posix()
        'evaluation/runtime/run_01/experiment_cross_scenarios_cases.log.csv'
    """
    return (
        Path("./evaluation/runtime")
        / scenario_group
        / "experiment_cross_scenarios_cases.log.csv"
    )


def make_scenario_tag(idx: Any, spec: ScenarioSpec) -> str:
    return f"s_{idx}--{spec['variant']}-{spec['schema']}-{spec['strategy']}-{spec['provider']}-{spec['config']}"


def make_case_tag(scenario_tag: str, case_id: int) -> str:
    return f"c_{case_id}-x-{scenario_tag}"


def load_scenarios_x_cases(
    scenario_query: ScenarioSpec,
    case_head_limit: int | None = None,
) -> list[Scenario]:
    cases_csv = get_cases_csv_path()
    scenario_group = scenario_query["variant"]
    scenarios_csv = get_scenario_csv_path(scenario_group)
    scenario_x_case_log_csv = get_scenario_x_case_log_csv_path(scenario_group)

    scenarios = pd.read_csv(scenarios_csv)
    scenarios["config"] = scenarios["config"].apply(json.loads)
    cases = pd.read_csv(cases_csv)
    scenario_x_case_log = (
        pd.read_csv(scenario_x_case_log_csv)
        if scenario_x_case_log_csv.exists()
        else None
    )

    # -- select scenarios
    scenarios["scenario_id"] = scenarios.index
    selected_scenarios = scenarios[
        scenarios.apply(
            lambda s: all(s[qk] == qv for qk, qv in scenario_query.items()), axis=1
        )
    ]
    selected_scenarios["scenario_tag"] = selected_scenarios.apply(
        lambda r: make_scenario_tag(r["scenario_id"], r), axis=1
    )

    # -- select cases
    cases["case_id"] = cases.index
    selected_cases = cases if case_head_limit is None else cases.head(case_head_limit)

    # -- generate selected scenario x case entries
    cross_scenario_cases = selected_scenarios.merge(selected_cases, how="cross")
    cross_scenario_cases["scenario_x_case_tag"] = cross_scenario_cases.apply(
        lambda r: make_case_tag(r["scenario_tag"], r["case_id"]), axis=1
    )
    cross_scenario_cases["short_scenario_x_case_tag"] = cross_scenario_cases.apply(
        lambda t: f"v_{t['variant']}--c_{t['case_id']}-x-s_{t['scenario_id']}", axis=1
    )

    # -- filter out the logged scenario x case entries
    remaining_sources = (
        cross_scenario_cases
        if not scenario_x_case_log_csv.exists()
        else (
            cross_scenario_cases[
                cross_scenario_cases["scenario_x_case_tag"].apply(
                    lambda t: (t not in logged_case_tags)
                )
            ]
            if (logged_case_tags := scenario_x_case_log["scenario_x_case_tag"].tolist()) or (True)
            else pd.DataFrame()
        )
    )

    return [(i, r.to_dict()) for i, r in remaining_sources.iterrows()]


def build_log_entry(
    scenario_x_case: ScenarioXCase,
    duration_seconds: float,
    success: bool = True,
    outcome_json: str | None = None,
) -> pd.DataFrame:
    return pd.DataFrame.from_records(
        [
            {
                **scenario_x_case,
                "success": success,
                "outcome_json": outcome_json,
                "duration_seconds": duration_seconds,
                "timestamp": time(),
            }
        ]
    )


# Workflow Building
# -----------------


def build_subgraph_dependencies(graph: MassiWorkflow[MassiResolutionWorkflowGraph]):
    return {"metadata_resolution_subgraph": graph}


def merge_dependencies(dependencies: Dependencies, extras: Dependencies):
    return dict(**dependencies, **extras)
