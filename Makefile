# Dev utilities
# =============
.PHONY: format
format: pyproject.toml
	uv run isort massi
	uv run black massi --target-version=py313

.PHONY: clean-build-artifacts
clean-build-artifacts clean-build: pyproject.toml
	rm -rf build
	rm -rf massi.egg-info
	rm -rf dist

.PHONY: clean-cache
clean-cache: pyproject.toml clean-build-artifacts
	find . -type d -name "__pycache__" -exec rm -r {} +
	find . -type f -name "*.pyc" -exec rm -f {} +
	find . -type f -name "*.pyo" -exec rm -f {} +

.PHONY: check
check: pyproject.toml
	uv run mypy massi

.PHONY: test
test: pyproject.toml
	uv run pytest

# Evaluations
# ===========

# Data Preparation
# ----------------

DATA_DIR=_data
GBIF_DATA_DIR=${DATA_DIR}/gbif_data_archive

# unpack the download
${GBIF_DATA_DIR}/.key: ${DATA_DIR}/gbif_data_archive.zip
	rm -rf ${GBIF_DATA_DIR}/.key
	unzip ${DATA_DIR}/gbif_data_archive.zip -d ${DATA_DIR}
	@echo "🗝️ Making a target key"
	touch ${GBIF_DATA_DIR}/.key

# Create the output storage directory
${GBIF_DATA_DIR}/out/.key: ${GBIF_DATA_DIR}/.key
	rm -rf ${GBIF_DATA_DIR}/out/.key
	mkdir -p ${GBIF_DATA_DIR}/out
	@echo "🗝️ Making a target key"
	touch ${GBIF_DATA_DIR}/out/.key

${DATA_DIR}/.key: ${GBIF_DATA_DIR}/out/.key
	rm -rf ${DATA_DIR}/.key
	@echo "🗝️ Making a target key"
	touch ${DATA_DIR}/.key

# Experiment Runs
# ---------------

# prepare the case inputs
evaluation/runtime/gbif_cases.csv: ${DATA_DIR}/.key ${GBIF_DATA_DIR}/downloaded_gbif_cases.csv
	mkdir -p evaluation/runtime/
	cp ${GBIF_DATA_DIR}/downloaded_gbif_cases.csv evaluation/runtime/gbif_cases.csv

# use the default experiment scenarios unless already defined
evaluation/runtime/experiment_scenarios.csv: evaluation/defaults/experiment_scenarios.csv
	mkdir -p evaluation/runtime/
	cp evaluation/defaults/experiment_scenarios.csv evaluation/runtime/experiment_scenarios.csv

# run the core experiments
.PHONY: evaluate
evaluate: pyproject.toml evaluation evaluation/runtime/gbif_cases.csv evaluation/runtime/experiment_scenarios.csv
	@echo "⚗️ Running the experiments"
	mkdir -p evaluation/reports/runs/
	uv run --group dev --group sandbox --group observability pytest --ignore=evaluation/variants evaluation \
		| tee 'evaluation/reports/runs/run-$(shell date +%s).txt'


evaluation-variants-cases: evaluation/defaults/bl1/experiment_scenarios.csv evaluation/defaults/va1/experiment_scenarios.csv evaluation/defaults/va2/experiment_scenarios.csv
	cp evaluation/defaults/bl1/experiment_scenarios.csv evaluation/runtime/bl1/experiment_scenarios.csv
	cp evaluation/defaults/va1/experiment_scenarios.csv evaluation/runtime/va1/experiment_scenarios.csv
	cp evaluation/defaults/va2/experiment_scenarios.csv evaluation/runtime/va2/experiment_scenarios.csv

# run the additional variant experiments
.PHONY: evaluate-variants
evaluate-variants evaluate-vvv:  pyproject.toml evaluation evaluation/runtime/gbif_cases.csv evaluation-variants-cases
	@echo "⚗️ Running additional variant experiments"
	mkdir -p evaluation/reports/runs/variants/
	uv run --group dev --group sandbox --group observability pytest evaluation/variants \
		| tee 'evaluation/reports/runs/variants/run-$(shell date +%s).txt'

# Experiment Analyses
# -------------------

# Core experiments
# ~~~~~~~~~~~~~~~~

# copy the experiment outputs for analysis
analysis/experiment_cross_scenarios_cases.log.csv: evaluation/runtime/experiment_cross_scenarios_cases.log.csv
	cp evaluation/runtime/experiment_cross_scenarios_cases.log.csv analysis/experiment_cross_scenarios_cases.log.csv

prep-analysis: analysis/experiment_cross_scenarios_cases.log.csv
	@echo "⚗️ Experiment results are ready for analysis"
	ls -l analysis/experiment_cross_scenarios_cases.log.csv

compute-metrics: prep-analysis
	@echo "📏 Computing the evaluation metrics"
	uv run --reinstall-package massi --group dev --group sandbox --group analysis \
		python3 -m analysis.compute_experiment_metrics \
		--log_csv=analysis/experiment_cross_scenarios_cases.log.csv \
		--base_data_dir=_data/gbif_data_archive/ \
		--output_csv=analysis/_metrics/experiment_cross_scenarios_cases.metrics.csv \
		--full_display

# Additional experiments
# ~~~~~~~~~~~~~~~~~~~~~~

analysis/bl1/experiment_cross_scenarios_cases.log.csv: evaluation/runtime/bl1/experiment_cross_scenarios_cases.log.csv
	mkdir -p analysis/bl1/
	cp evaluation/runtime/bl1/experiment_cross_scenarios_cases.log.csv analysis/bl1/experiment_cross_scenarios_cases.log.csv

analysis-bl1-log: analysis/bl1/experiment_cross_scenarios_cases.log.csv

analysis/va1/experiment_cross_scenarios_cases.log.csv: evaluation/runtime/va1/experiment_cross_scenarios_cases.log.csv
	mkdir -p analysis/va1/
	cp evaluation/runtime/va1/experiment_cross_scenarios_cases.log.csv analysis/va1/experiment_cross_scenarios_cases.log.csv

analysis-va1-log: analysis/va1/experiment_cross_scenarios_cases.log.csv

analysis/va2/experiment_cross_scenarios_cases.log.csv: evaluation/runtime/va2/experiment_cross_scenarios_cases.log.csv
	mkdir -p analysis/va2/
	cp evaluation/runtime/va2/experiment_cross_scenarios_cases.log.csv analysis/va2/experiment_cross_scenarios_cases.log.csv

analysis-va2-log: analysis/va2/experiment_cross_scenarios_cases.log.csv

prep-analysis-variants: analysis-bl1-log analysis-va1-log analysis-va2-log 
	@echo "⚗️ Additional experiment results are ready for analysis"
	ls -l analysis/bl1/experiment_cross_scenarios_cases.log.csv
	ls -l analysis/va1/experiment_cross_scenarios_cases.log.csv
	ls -l analysis/va2/experiment_cross_scenarios_cases.log.csv

compute-metrics-bl1: analysis-bl1-log
	@echo "📏 Computing the evaluation metrics"
	uv run --reinstall-package massi --group dev --group sandbox --group analysis \
		python3 -m analysis.compute_experiment_metrics \
		--log_csv=analysis/bl1/experiment_cross_scenarios_cases.log.csv \
		--base_data_dir=_data/gbif_data_archive/ \
		--output_csv=analysis/bl1/_metrics/experiment_cross_scenarios_cases.metrics.csv \
		--full_display

compute-metrics-va1: analysis-va1-log
	@echo "📏 Computing the evaluation metrics"
	uv run --reinstall-package massi --group dev --group sandbox --group analysis \
		python3 -m analysis.compute_experiment_metrics \
		--log_csv=analysis/va1/experiment_cross_scenarios_cases.log.csv \
		--base_data_dir=_data/gbif_data_archive/ \
		--output_csv=analysis/va1/_metrics/experiment_cross_scenarios_cases.metrics.csv \
		--full_display

compute-metrics-va2: analysis-va2-log
	@echo "📏 Computing the evaluation metrics"
	uv run --reinstall-package massi --group dev --group sandbox --group analysis \
		python3 -m analysis.compute_experiment_metrics \
		--log_csv=analysis/va2/experiment_cross_scenarios_cases.log.csv \
		--base_data_dir=_data/gbif_data_archive/ \
		--output_csv=analysis/va2/_metrics/experiment_cross_scenarios_cases.metrics.csv \
		--full_display

compute-metrics-variants compute-metrics-vvv: compute-metrics-bl1 compute-metrics-va1 compute-metrics-va2

# Per-task scoring and candidate ranking
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

# Decision: the paths and the uv call are variables, so that the five scoring rules differ only by candidate.
SCORE_DIR := analysis/_scorecards
RANK_DIR := analysis/_ranking
GT_DIR := _data/gbif_data_archive/
UV_ANALYSIS := uv run --reinstall-package massi --group dev --group sandbox --group analysis

# the scorecards are real files: `make` skips a candidate whose log has not changed
SCORECARDS := $(SCORE_DIR)/og-data.scorecard.csv \
	$(SCORE_DIR)/og-author.scorecard.csv \
	$(SCORE_DIR)/bl1.scorecard.csv \
	$(SCORE_DIR)/va1.scorecard.csv \
	$(SCORE_DIR)/va2.scorecard.csv

# og:data and og:author are two candidates of the same log, told apart by --strategy
$(SCORE_DIR)/og-data.scorecard.csv score-tasks-og-data: analysis/experiment_cross_scenarios_cases.log.csv
	@echo "🎯 Scoring candidate og:data per task"
	$(UV_ANALYSIS) \
		python3 -m analysis.score_tasks \
		--log_csv=analysis/experiment_cross_scenarios_cases.log.csv \
		--base_data_dir=$(GT_DIR) \
		--candidate=og:data \
		--strategy=data-focus \
		--nodes_csv=$(SCORE_DIR)/og-data.nodes.csv \
		--scorecard_csv=$(SCORE_DIR)/og-data.scorecard.csv

$(SCORE_DIR)/og-author.scorecard.csv score-tasks-og-author: analysis/experiment_cross_scenarios_cases.log.csv
	@echo "🎯 Scoring candidate og:author per task"
	$(UV_ANALYSIS) \
		python3 -m analysis.score_tasks \
		--log_csv=analysis/experiment_cross_scenarios_cases.log.csv \
		--base_data_dir=$(GT_DIR) \
		--candidate=og:author \
		--strategy=author-focus \
		--nodes_csv=$(SCORE_DIR)/og-author.nodes.csv \
		--scorecard_csv=$(SCORE_DIR)/og-author.scorecard.csv

# the variants have one hard-wired strategy: no --strategy
$(SCORE_DIR)/bl1.scorecard.csv score-tasks-bl1: analysis/bl1/experiment_cross_scenarios_cases.log.csv
	@echo "🎯 Scoring candidate bl1 per task"
	$(UV_ANALYSIS) \
		python3 -m analysis.score_tasks \
		--log_csv=analysis/bl1/experiment_cross_scenarios_cases.log.csv \
		--base_data_dir=$(GT_DIR) \
		--candidate=bl1 \
		--nodes_csv=$(SCORE_DIR)/bl1.nodes.csv \
		--scorecard_csv=$(SCORE_DIR)/bl1.scorecard.csv

$(SCORE_DIR)/va1.scorecard.csv score-tasks-va1: analysis/va1/experiment_cross_scenarios_cases.log.csv
	@echo "🎯 Scoring candidate va1 per task"
	$(UV_ANALYSIS) \
		python3 -m analysis.score_tasks \
		--log_csv=analysis/va1/experiment_cross_scenarios_cases.log.csv \
		--base_data_dir=$(GT_DIR) \
		--candidate=va1 \
		--nodes_csv=$(SCORE_DIR)/va1.nodes.csv \
		--scorecard_csv=$(SCORE_DIR)/va1.scorecard.csv

$(SCORE_DIR)/va2.scorecard.csv score-tasks-va2: analysis/va2/experiment_cross_scenarios_cases.log.csv
	@echo "🎯 Scoring candidate va2 per task"
	$(UV_ANALYSIS) \
		python3 -m analysis.score_tasks \
		--log_csv=analysis/va2/experiment_cross_scenarios_cases.log.csv \
		--base_data_dir=$(GT_DIR) \
		--candidate=va2 \
		--nodes_csv=$(SCORE_DIR)/va2.nodes.csv \
		--scorecard_csv=$(SCORE_DIR)/va2.scorecard.csv

score-tasks: $(SCORECARDS)
	@echo "🎯 All candidates are scored per task"
	ls -l $(SCORECARDS)

# the ranking needs no massi: no --reinstall-package, no sandbox group
rank-candidates: score-tasks
	@echo "🏆 Ranking the candidates (Plackett-Luce over per-task rankings)"
	uv run --group analysis \
		python3 -m analysis.rank_candidates \
		$(SCORECARDS) \
		--output_dir=$(RANK_DIR)

# threshold sweep: rescoring from the node CSVs, so no massi and no APTED
NODES_CSVS := $(SCORECARDS:.scorecard.csv=.nodes.csv)

threshold-sweep: score-tasks
	@echo "⚖️ Reranking under a threshold on the similarity of answered entries (threshold sweep)"
	uv run --group analysis \
		python3 -m analysis.threshold_sweep \
		$(addprefix --scorecard_csv=,$(SCORECARDS)) \
		$(addprefix --nodes_csv=,$(NODES_CSVS)) \
		--output_dir=$(RANK_DIR)/threshold

# persistence of the threshold ranking: reads the CSVs of `threshold-sweep` and draws the rank charts
threshold-persistence: threshold-sweep
	@echo "📈 Tracing whether the ranking persists over the thresholds"
	uv run --group analysis \
		python3 -m analysis.threshold_persistence \
		--input_dir=$(RANK_DIR)/threshold \
		--focus=bl1

# tier table of the systems per score and threshold: reads the CSVs of `threshold-sweep`
threshold-table: threshold-sweep
	@echo "🧮 Building the tier tables from the threshold sweep"
	uv run --group analysis \
		python3 -m analysis.threshold_table \
		--input_dir=$(RANK_DIR)/threshold \
		--scopes=all,dwc,eml

# parse errors: re-parses the outputs of the run logs with the functions of compute_metrics and prints the runs that
# failed, with the reason and the text, for manual review. Restrict it to candidates and choose the number of examples:
#   make parse-errors PARSE_CANDIDATES="va1 bl1" PARSE_EXAMPLES=10
PARSE_EXAMPLES ?= 5
parse-errors:
	@echo "🧯 Parse errors of the candidates' outputs"
	$(UV_ANALYSIS) \
		python3 -m analysis.parse_errors \
		$(addprefix --candidate=,$(PARSE_CANDIDATES)) \
		--examples=$(PARSE_EXAMPLES) \
		--output_dir=$(RANK_DIR)/parse

# abstention agreement: a read-only look at the node and scorecard CSVs, so no massi and no APTED.
# Review examples per schema, feature and pattern: `make abstention-agreement EXAMPLES=10` (default: that of the script)
abstention-agreement: score-tasks
	@echo "🤝 Comparing what bl1 answers against what the other candidates decline"
	uv run --group analysis \
		python3 -m analysis.abstention_agreement \
		$(addprefix --nodes_csv=,$(NODES_CSVS)) \
		$(addprefix --scorecard_csv=,$(SCORECARDS)) \
		--focus=bl1 \
		$(if $(EXAMPLES),--examples=$(EXAMPLES)) \
		--output_dir=$(RANK_DIR)/agreement

# Subtree similarity: a broader semantic comparison per task, outside the composite score. One run per candidate
# (the ground-truth units are embedded again each time). Needs massi for the log helpers, like `score-tasks`.
SUBTREE_DIR := analysis/_subtree

# $(call SUBTREE_RULE,<target label>,<candidate label>,<log csv>,<extra options>)
define SUBTREE_RULE
$(SUBTREE_DIR)/$(1).tasks.csv subtree-similarity-$(1): $(3)
	@echo "🌳 Subtree similarity of candidate $(2)"
	$$(UV_ANALYSIS) \
		python3 -m analysis.subtree_similarity \
		--log_csv=$(3) \
		--base_data_dir=$$(GT_DIR) \
		--candidate=$(2) \
		$(4) \
		--output_prefix=$(SUBTREE_DIR)/$(1)
endef

# og:data and og:author are two candidates of the same log, told apart by --strategy
$(eval $(call SUBTREE_RULE,og-data,og:data,analysis/experiment_cross_scenarios_cases.log.csv,--strategy=data-focus))
$(eval $(call SUBTREE_RULE,og-author,og:author,analysis/experiment_cross_scenarios_cases.log.csv,--strategy=author-focus))
$(eval $(call SUBTREE_RULE,bl1,bl1,analysis/bl1/experiment_cross_scenarios_cases.log.csv,))
$(eval $(call SUBTREE_RULE,va1,va1,analysis/va1/experiment_cross_scenarios_cases.log.csv,))
$(eval $(call SUBTREE_RULE,va2,va2,analysis/va2/experiment_cross_scenarios_cases.log.csv,))

SUBTREE_TASKS := $(addprefix $(SUBTREE_DIR)/,$(addsuffix .tasks.csv,og-data og-author bl1 va1 va2))

subtree-similarity: $(SUBTREE_TASKS)
	@echo "🌳 Subtree similarity computed for all candidates; separation per candidate:"
	ls -l $(SUBTREE_DIR)/*.separation.csv

# ranking by subtree similarity: reads the CSVs of `subtree-similarity`, so no massi and no embeddings
SUBTREE_SEPARATIONS := $(SUBTREE_TASKS:.tasks.csv=.separation.csv)

rank-subtree: subtree-similarity
	@echo "🏆 Ranking the candidates by subtree similarity (Plackett-Luce over per-task rankings)"
	uv run --group analysis \
		python3 -m analysis.rank_subtree \
		$(addprefix --tasks_csv=,$(SUBTREE_TASKS)) \
		$(addprefix --separation_csv=,$(SUBTREE_SEPARATIONS)) \
		--output_dir=$(RANK_DIR)/subtree

# Scoring Utilities
# ~~~~~~~~~~~~~~~~~

clean-metrics:
	rm -rf analysis/_metrics analysis/bl1/_metrics analysis/va1/_metrics analysis/va2/_metrics

clean-scores-and-rankings:
	rm -rf ${SCORE_DIR} ${RANK_DIR}

# Developer hints
# ===============

.PHONY: dev-hint
dev-hint:
	@echo "===== OLLAMA ====="
	@echo "To get Ollama up:       $$ make start-ollama"
	@echo "To get local models up: $$ make run-model"
	@echo "\n===== Observability ====="
	@echo "To get Luminar tracer running: $$ make start-lmnr"
	@echo "\n===== Notebook ======"
	@echo "To get the Notebook running: $$ make start-nb"

# OLLAMA utilities
# ================

MODEL=lfm2.5-thinking

.PHONY: ollama-start
start-ollama ollama:
	ollama start

.PHONY: ollama-run-moodel
run-ollama-model run-model:
	ollama run ${MODEL}

# Observability tooling
# =====================

.PHONY: start-observer-lmnr
start-observer-lmnr start-luminar start-lmnr: ./utils/lmnr
	cd utils/lmnr && docker compose up --pull never

.PHONY: check-lmnr-frontend-port
check-lmnr-frontend-port: ./utils/lmnr
	docker container inspect -f '{{.NetworkSettings.Ports}}' lmnr-frontend-1

# Local dev platform
# ==================

.PHONY: start-local-notebook
start-local-notebook start-lnb:
	pip install -v . --group notebook
	jupyter lab

# Containerized (dev) runtime
# ===========================

NB_CONTAINER_NAME = miagis-assistant-jupyter-nb

.PHONY: start-notebook
start-notebook start-nb:
	docker compose --profile nb-only up

.PHONY: stop
stop: docker-compose.yaml
	docker compose down

.PHONY: list-jupyterd
list-jupyter:
	docker exec $(NB_CONTAINER_NAME) jupyter server list

.PHONY: attach-jupyter-container
attach-jupyter-container:
	docker exec -it $(NB_CONTAINER_NAME) bash
