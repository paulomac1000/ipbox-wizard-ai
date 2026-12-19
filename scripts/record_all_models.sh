#!/usr/bin/env bash
set -euo pipefail

EXPECTED_CONFIRMATION='RUN_PAID_BENCHMARK'
if [[ "${LLM_PAID_RUN_CONFIRMATION:-}" != "$EXPECTED_CONFIRMATION" ]]; then
  echo "Refusing paid recording: set LLM_PAID_RUN_CONFIRMATION=$EXPECTED_CONFIRMATION explicitly in the process environment" >&2
  exit 2
fi

# The former `python scripts/local_env.py --get VCR_REJECTED_ROOT` lookup is now
# centralized in scripts.vcr_paths so cassette and rejected roots share one
# validation, .env precedence and absolute-path normalization contract.
vcr_cassettes_root="$(python - <<'PY_CASSETTES'
from scripts.vcr_paths import resolve_cassette_root
print(resolve_cassette_root())
PY_CASSETTES
)"
export VCR_CASSETTES_ROOT="$vcr_cassettes_root"

vcr_rejected_root="$(python - <<'PY_REJECTED'
from scripts.vcr_paths import resolve_rejected_root
print(resolve_rejected_root())
PY_REJECTED
)"
export VCR_REJECTED_ROOT="$vcr_rejected_root"

generate_benchmark_report() {
  original_status=$?
  report_status=0
  trap - EXIT
  python scripts/benchmark_report.py || report_status=$?
  if ((original_status != 0)); then
    exit "$original_status"
  fi
  exit "$report_status"
}
trap generate_benchmark_report EXIT

ruff format --check .
ruff check .
python -m compileall -q python_helper tests scripts
pytest tests/unit --cov=python_helper --cov-report=term-missing --cov-fail-under=90
pytest -q
for script in scripts/*.sh; do bash -n "$script"; done

if [[ -z "${LLM_RECORDING_STARTED_AT:-}" ]]; then
  LLM_RECORDING_STARTED_AT="$(python - <<'PY_TIME'
import time
print(time.time())
PY_TIME
)"
fi
export LLM_RECORDING_STARTED_AT

# Durable paid budget scope. Authorization is always explicit: an operator-provided
# LLM_BUDGET_SCOPE_ID with LLM_BUDGET_NEW=1 starts one NEW scope; the same scope id
# alone is a RESUME and must have history. A recording timestamp is never a budget
# authorization, and an all-offline batch needs no scope at all.
export LLM_BUDGET_SCOPE_ID
printf 'Recording session started at %s; budget scope: %s; cassettes: %s; rejected: %s\n' \
  "$LLM_RECORDING_STARTED_AT" "${LLM_BUDGET_SCOPE_ID:-none}" "$VCR_CASSETTES_ROOT" "$VCR_REJECTED_ROOT"

mapfile -t models < <(python - <<'PY_MODELS'
from tests.llm.models import BENCHMARK_MODELS
print("\n".join(BENCHMARK_MODELS))
PY_MODELS
)

# Offline-only batches must not require writable ledger storage. Create the one
# explicit NEW scope only when some model actually needs a paid recording.
# A paid recording is needed when any required scenario cassette is missing.
# The required inventory is the exact scenario set, not a file-count heuristic,
# and the tree is the configured VCR_CASSETTES_ROOT, never a hardcoded path.
needs_paid=0
for model in "${models[@]}"; do
  missing="$(python - "$model" <<'PY_COUNT'
import os
import sys
from pathlib import Path

from tests.llm.models import model_slug
from tests.llm.test_scenarios import SCENARIO_DIR

root = Path(os.environ["VCR_CASSETTES_ROOT"]) / model_slug(sys.argv[1])
required = sorted(path.stem for path in SCENARIO_DIR.glob("*.yaml"))
print(sum(1 for stem in required if not (root / f"{stem}.yaml").is_file()))
PY_COUNT
)"
  if (( missing > 0 )); then
    needs_paid=1
    break
  fi
done

if [[ "${needs_paid}" == "1" && -z "${LLM_BUDGET_SCOPE_ID:-}" && "${LLM_BUDGET_NEW:-}" != "1" ]]; then
  echo "Refusing paid recording: set LLM_BUDGET_SCOPE_ID and LLM_BUDGET_NEW=1 for a new authorized scope, or LLM_BUDGET_SCOPE_ID alone to RESUME. A recording timestamp is never a budget authorization." >&2
  exit 3
fi

if [[ "${LLM_BUDGET_NEW:-}" == "1" && "${needs_paid}" == "1" ]]; then
  python scripts/record_model.py --init-scope-only "$@"
  unset LLM_BUDGET_NEW
fi

failed=()
for model in "${models[@]}"; do
  if ! python scripts/record_model.py --model "$model" "${@}"; then
    failed+=("$model")
    break
  fi
done

if ((${#failed[@]})); then
  printf 'Recording stopped after failure for: %s\n' "${failed[*]}" >&2
  exit 1
fi

./scripts/verify_all_models.sh
