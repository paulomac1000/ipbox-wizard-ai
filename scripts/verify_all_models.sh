#!/usr/bin/env bash
set -euo pipefail

vcr_cassettes_root="$("${PYTHON:-python}" - <<'PY_CASSETTES'
from scripts.vcr_paths import resolve_cassette_root
print(resolve_cassette_root())
PY_CASSETTES
)"
export VCR_CASSETTES_ROOT="$vcr_cassettes_root"
unset OPENROUTER_API_KEY || true

# Reader-generation binding (#14): hold a SHARED publication lock for the
# whole verification so no promotion can commit (or be rolled back) between
# the reads; writers take the same lock exclusively.
publication_lock_file="$("${PYTHON:-python}" - "$VCR_CASSETTES_ROOT" <<'PY_LOCK'
import sys
from pathlib import Path
from tests.llm.vcr.publication import locks_dir_for
locks_dir = locks_dir_for(Path(sys.argv[1]))
locks_dir.mkdir(parents=True, exist_ok=True)
print(locks_dir / "publication.lock")
PY_LOCK
)"
exec 9>>"$publication_lock_file"
if ! /usr/bin/flock -s -w 120 9; then
  echo "shared reader lock unavailable on $publication_lock_file" >&2
  exit 1
fi

# Capture the accepted generation before any playback and refuse to report a
# mixed read if it changes underneath us (defence in depth under the lock).
generation_before="$("${PYTHON:-python}" - "$VCR_CASSETTES_ROOT" <<'PY_GEN'
import sys
from pathlib import Path
from tests.llm.vcr.publication import read_generation
info = read_generation(Path(sys.argv[1]))
print("" if info is None else f"{info.generation_id} {info.collection_digest}")
PY_GEN
)"

evidence_dir="${EVIDENCE_RUN_DIR:-}"
manifest_tmp=""
run_id="${EVIDENCE_RUN_ID:-local}"
if [[ -n "$evidence_dir" ]]; then
  mkdir -p "$evidence_dir"
  if [[ -f "$evidence_dir/run.json" ]]; then
    run_id="$("${PYTHON:-python}" - "$evidence_dir/run.json" <<'PY_RUN_ID'
import json
import sys
from pathlib import Path
print(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["run_id"])
PY_RUN_ID
)"
  fi
  manifest_tmp="$(mktemp)"
fi

mapfile -t models < <("${PYTHON:-python}" - <<'PY_MODELS'
from tests.llm.models import BENCHMARK_MODELS
print("\n".join(BENCHMARK_MODELS))
PY_MODELS
)

for model in "${models[@]}"; do
  slug="$("${PYTHON:-python}" - "$model" <<'PY_SLUG'
import sys
from tests.llm.models import model_slug
print(model_slug(sys.argv[1]))
PY_SLUG
)"
  pytest_args=(tests/llm/test_scenarios.py --run-llm --vcr-mode=playback -q)
  if [[ -n "$evidence_dir" ]]; then
    junit_name="playback-${slug}.junit.xml"
    pytest_args+=("--junitxml=$evidence_dir/$junit_name")
    printf '%s\t%s\n' "$model" "$junit_name" >> "$manifest_tmp"
  fi
  PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  LLM_PROVIDER=openrouter \
  LLM_MODEL="$model" \
  VCR_MODE=playback \
  "${PYTHON:-python}" -m pytest "${pytest_args[@]}"
  "${PYTHON:-python}" scripts/vcr_precommit.py --model "$model"
done

if [[ -n "$generation_before" ]]; then
  "${PYTHON:-python}" - "$VCR_CASSETTES_ROOT" "$generation_before" <<'PY_VERIFY'
import sys
from pathlib import Path
from tests.llm.vcr.publication import verify_generation
root, before = Path(sys.argv[1]), sys.argv[2]
generation_id, collection_digest = before.split()
info = verify_generation(root)
if info.generation_id != generation_id or info.collection_digest != collection_digest:
    raise SystemExit(
        "accepted generation changed during verification; refusing to report "
        "a mixed read as accepted"
    )
print(f"generation binding ok: {generation_id[:12]}")
PY_VERIFY
fi

if [[ -n "$evidence_dir" ]]; then
  "${PYTHON:-python}" - "$manifest_tmp" "$evidence_dir/playback-manifest.json" "$run_id" \
    "$VCR_CASSETTES_ROOT" "$generation_before" <<'PY_MANIFEST'
import hashlib
import json
import sys
from pathlib import Path

tsv_path, output_path, run_id, cassette_root, generation_before = sys.argv[1:6]
root = Path(cassette_root).resolve()
marker_digest = None
generation_id = None
if generation_before.strip():
    generation_id, marker_digest = generation_before.split()


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


cassette_digest = hashlib.sha256()
for path in sorted(root.glob("*/*.yaml")):
    relative = path.relative_to(root).as_posix()
    cassette_digest.update(relative.encode("utf-8"))
    cassette_digest.update(b"\0")
    cassette_digest.update(sha256(path).encode("ascii"))
    cassette_digest.update(b"\n")

entries = []
for line in Path(tsv_path).read_text(encoding="utf-8").splitlines():
    if not line.strip():
        continue
    model, junit = line.split("\t")
    junit_path = Path(output_path).parent / junit
    entries.append(
        {
            "model": model,
            "junit": junit,
            "sha256": sha256(junit_path),
            "bytes": junit_path.stat().st_size,
        }
    )
if marker_digest is not None and marker_digest != cassette_digest.hexdigest():
    raise SystemExit(
        "cassette set digest does not match the accepted generation marker; "
        "refusing to publish verification evidence for a mixed tree"
    )
payload = {
    "schema_version": "playback-manifest/1",
    "run_id": run_id,
    "cassette_root": str(root),
    "cassette_set_digest": cassette_digest.hexdigest(),
    "accepted_generation_id": generation_id,
    "entries": entries,
}
Path(output_path).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
PY_MANIFEST
  rm -f "$manifest_tmp"
fi

"${PYTHON:-python}" scripts/check_cassette_policy.py
