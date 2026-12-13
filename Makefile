.DEFAULT_GOAL := quality

.PHONY: quality evidence-reset evidence-init test record verify evidence full

# One isolated evidence run per make invocation. The random suffix keeps separate
# invocations from reusing (and mistaking) each other's producer artifacts.
EVIDENCE_RUN_ID := $(shell date -u +%Y%m%dT%H%M%SZ)-$(shell od -An -N4 -tx1 /dev/urandom | tr -d ' \n')
EVIDENCE_RUN_DIR := reports/evidence/$(EVIDENCE_RUN_ID)
export EVIDENCE_RUN_ID EVIDENCE_RUN_DIR

evidence-reset:
	python -m scripts.evidence reset

quality: evidence-reset
	ruff format --check .
	ruff check .
	python -m compileall -q python_helper tests scripts
	python scripts/check_workflow_policy.py
	python -m bandit -q -lll -iii -r python_helper scripts
	for script in scripts/*.sh; do bash -n "$$script"; done

evidence-init:
	python -m scripts.evidence begin --run-dir $(EVIDENCE_RUN_DIR)

test: quality evidence-init
	python -m scripts.evidence run --run-dir $(EVIDENCE_RUN_DIR) --name unit-tests --artifact unit.junit.xml -- \
		python -m pytest tests/unit --cov=python_helper --cov-report=term-missing \
		--cov-fail-under=90 --junitxml=$(EVIDENCE_RUN_DIR)/unit.junit.xml
	python -m scripts.evidence run --run-dir $(EVIDENCE_RUN_DIR) --name free-suite --artifact free-suite.junit.xml -- \
		python -m pytest tests --junitxml=$(EVIDENCE_RUN_DIR)/free-suite.junit.xml -q
	python -m scripts.evidence run --run-dir $(EVIDENCE_RUN_DIR) --name cassette-policy -- python scripts/check_cassette_policy.py

record: test
	./scripts/record_all_models.sh

verify: evidence-init
	@set -eu; \
	unset OPENROUTER_API_KEY; \
	python -m scripts.evidence run --run-dir $(EVIDENCE_RUN_DIR) --name vcr-precommit -- \
		python scripts/vcr_precommit.py --all-models; \
	python -m scripts.evidence run --run-dir $(EVIDENCE_RUN_DIR) --name benchmark-report --artifact benchmark-summary.json -- \
		python scripts/benchmark_report.py --output=$(EVIDENCE_RUN_DIR)/benchmark-summary.json; \
	VCR_MODE=playback python -m scripts.evidence run --run-dir $(EVIDENCE_RUN_DIR) --name playback-all \
		--artifact playback-manifest.json -- ./scripts/verify_all_models.sh

evidence: test verify
	python -m scripts.evidence finish --run-dir $(EVIDENCE_RUN_DIR)
	python -m scripts.evidence generate --run-dir $(EVIDENCE_RUN_DIR)

full: test verify evidence
