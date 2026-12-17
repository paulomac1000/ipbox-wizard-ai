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

# Durable paid budget scope. A generated scope is an explicit NEW authorization;
# an operator-provided LLM_BUDGET_SCOPE_ID is a RESUME and must have history.
if [[ -z "${LLM_BUDGET_SCOPE_ID:-}" ]]; then
  LLM_BUDGET_SCOPE_ID="ipbox-recording-${LLM_RECORDING_STARTED_AT}"
  export LLM_BUDGET_NEW=1
fi
export LLM_BUDGET_SCOPE_ID
printf 'Recording session started at %s; budget scope: %s; cassettes: %s; rejected: %s\n' \
  "$LLM_RECORDING_STARTED_AT" "$LLM_BUDGET_SCOPE_ID" "$VCR_CASSETTES_ROOT" "$VCR_REJECTED_ROOT"

mapfile -t models < <(python - <<'PY_MODELS'
from tests.llm.models import BENCHMARK_MODELS
print("\n".join(BENCHMARK_MODELS))
PY_MODELS
)

# Offline-only batches must not require writable ledger storage. Create the one
# explicit NEW scope only when some model actually needs a paid recording.
needs_paid=0
for model in "${models[@]}"; do
  cassette_count="$(python - "$model" <<'PY_COUNT'
import sys
from pathlib import Path

from tests.llm.models import model_slug

root = Path("tests/llm/vcr/cassettes") / model_slug(sys.argv[1])
if root.is_dir():
    print(sum(1 for path in root.glob("*.yaml") if path.name != "_manifest.yaml"))
else:
    print(0)
PY_COUNT
)"
  if (( cassette_count < 46 )); then
    needs_paid=1
    break
  fi
done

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
