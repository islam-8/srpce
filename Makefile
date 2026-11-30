# SRPCE developer tasks. Run `make help` for the list.

PYTHON ?= python3
VENV   ?= .venv
BIN    := $(VENV)/bin
SRPCE  ?= $(BIN)/srpce

TOPOLOGY ?= examples/backbone.yaml
DEMANDS  ?= examples/demands.yaml
INTENTS  ?= examples/intents.yaml

.DEFAULT_GOAL := help
.PHONY: help venv lint format typecheck test cov check demo lab-configs frr-syntax lab-up lab-verify lab-down serve docker-build docker-run clean

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-14s %s\n", $$1, $$2}'

venv: ## Create .venv and install the package with all development dependencies
	$(PYTHON) -m venv $(VENV)
	$(BIN)/pip install --upgrade pip
	$(BIN)/pip install -e ".[dev]"

lint: ## Ruff lint and format check
	$(BIN)/ruff check src tests
	$(BIN)/ruff format --check src tests

format: ## Auto-format the code base
	$(BIN)/ruff format src tests
	$(BIN)/ruff check --fix src tests

typecheck: ## mypy in strict mode
	$(BIN)/mypy

test: ## Run the test-suite
	$(BIN)/pytest

cov: ## Run the test-suite with a coverage report (fails below 90 %)
	$(BIN)/pytest --cov=srpce --cov-report=term-missing

check: lint typecheck cov ## Everything CI runs: lint, types, tests with coverage

demo: ## Run a tour of the main commands against the example network
	$(SRPCE) validate -t $(TOPOLOGY)
	$(SRPCE) path -t $(TOPOLOGY) pe1 pe2 --metric delay
	$(SRPCE) disjoint -t $(TOPOLOGY) pe1 pe2 --mode srlg
	$(SRPCE) tilfa -t $(TOPOLOGY)
	$(SRPCE) simulate -t $(TOPOLOGY) -d $(DEMANDS) --top 5
	$(SRPCE) place -t $(TOPOLOGY) -d $(DEMANDS) --max-util 0.6
	$(SRPCE) compile -t $(TOPOLOGY) -i $(INTENTS)

lab-configs: ## Regenerate lab/ (router configs, containerlab file, verify script)
	$(SRPCE) underlay -t $(TOPOLOGY) -i $(INTENTS) -o lab/configs \
		--clab lab/srpce-lab.clab.yml --verify-script lab/scripts/verify.sh

frr-syntax: ## Validate lab/configs with FRR's own parser (needs FRR installed; may need sudo)
	@for conf in lab/configs/*/frr.conf; do \
		echo "vtysh -C -f $$conf"; vtysh -C -f "$$conf" || exit 1; \
	done

lab-up: ## Deploy the FRR lab with containerlab (Linux, needs Docker + MPLS kernel modules)
	sudo modprobe mpls_router mpls_iptunnel
	cd lab && sudo containerlab deploy -t srpce-lab.clab.yml

lab-verify: ## Check adjacencies, node SIDs and SR-TE policies in the running lab
	bash lab/scripts/verify.sh

lab-down: ## Destroy the lab
	cd lab && sudo containerlab destroy -t srpce-lab.clab.yml --cleanup

serve: ## Run the REST API on http://127.0.0.1:8080 (docs at /docs)
	$(SRPCE) serve -t $(TOPOLOGY) -d $(DEMANDS) -i $(INTENTS)

docker-build: ## Build the API container image
	docker build -t srpce:1.0.0 .

docker-run: docker-build ## Run the API container on http://127.0.0.1:8080
	docker run --rm -p 127.0.0.1:8080:8080 srpce:1.0.0

clean: ## Remove caches and build artefacts
	rm -rf build dist *.egg-info .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov coverage.xml
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
