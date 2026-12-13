.DEFAULT_GOAL := quality

.PHONY: quality evidence-reset evidence-init test record verify evidence full

# One isolated evidence run per make invocation. The random suffix keeps separate
# invocations from reusing (and mistaking) each other's producer artifacts.
EVIDENCE_RUN_ID := $(shell date -u +%Y%m%dT%H%M%SZ)-$(shell od -An -N4 -tx1 /dev/urandom | tr -d ' \n')
EVIDENCE_RUN_DIR := reports/evidence/$(EVIDENCE_RUN_ID)
export EVIDENCE_RUN_ID EVIDENCE_RUN_DIR

# Start every authoritative evidence process from a minimal, sanitized
# environment so inherited PYTHONPATH/BASH_ENV/GIT_* cannot affect it.
# For a release run, set EVIDENCE_PYTHON to the trusted absolute interpreter.
EVIDENCE_PYTHON ?= $(shell command -v python || command -v python3)
EVIDENCE := env -i 	PATH="$(dir $(EVIDENCE_PYTHON)):/usr/bin:/bin" 	HOME="$$HOME" LANG=C.UTF-8 PYTHONNOUSERSITE=1 	EVIDENCE_RUN_DIR="$(EVIDENCE_RUN_DIR)" EVIDENCE_RUN_ID="$(EVIDENCE_RUN_ID)" 	"$(EVIDENCE_PYTHON)" -m scripts.evidence

evidence-reset:
	$(EVIDENCE) reset

quality: evidence-reset
	ruff format --check .
	ruff check .
	python -m compileall -q python_helper tests scripts
	python scripts/check_workflow_policy.py
	python -m bandit -q -lll -iii -r python_helper scripts
	for script in scripts/*.sh; do bash -n "$$script"; done

evidence-init:
	$(EVIDENCE) begin --run-dir $(EVIDENCE_RUN_DIR)

test: quality evidence-init
	$(EVIDENCE) run --run-dir $(EVIDENCE_RUN_DIR) --name unit-tests --artifact unit.junit.xml -- \
		python -m pytest tests/unit --cov=python_helper --cov-report=term-missing \
		--cov-fail-under=90 --junitxml=$(EVIDENCE_RUN_DIR)/unit.junit.xml
	$(EVIDENCE) run --run-dir $(EVIDENCE_RUN_DIR) --name free-suite --artifact free-suite.junit.xml -- \
		python -m pytest tests --junitxml=$(EVIDENCE_RUN_DIR)/free-suite.junit.xml -q
	$(EVIDENCE) run --run-dir $(EVIDENCE_RUN_DIR) --name cassette-policy -- python scripts/check_cassette_policy.py

record: test
	./scripts/record_all_models.sh

verify: evidence-init
	@set -eu; \
	unset OPENROUTER_API_KEY; \
	$(EVIDENCE) run --run-dir $(EVIDENCE_RUN_DIR) --name vcr-precommit -- \
		python scripts/vcr_precommit.py --all-models; \
	$(EVIDENCE) run --run-dir $(EVIDENCE_RUN_DIR) --name benchmark-report --artifact benchmark-summary.json -- \
		python scripts/benchmark_report.py --output=$(EVIDENCE_RUN_DIR)/benchmark-summary.json; \
	VCR_MODE=playback $(EVIDENCE) run --run-dir $(EVIDENCE_RUN_DIR) --name playback-all \
		--artifact playback-manifest.json -- ./scripts/verify_all_models.sh

evidence: test verify
	$(EVIDENCE) finish --run-dir $(EVIDENCE_RUN_DIR)
	$(EVIDENCE) generate --run-dir $(EVIDENCE_RUN_DIR)

full: test verify evidence
