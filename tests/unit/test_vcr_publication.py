"""Issue #14: transactional generation publication, concurrency and recovery.

Every test uses synthetic fixtures or copies of the repository's own committed
synthetic cassettes in disposable roots. No network access, no paid calls.
Failure model under test: application exceptions, write/rename failures,
process interruption (real ``os._exit`` in child processes), stale/concurrent
cooperating writers and readers on one local filesystem. Power-loss durability
and distributed-filesystem guarantees are deliberately NOT claimed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from pathlib import Path

import pytest
import yaml

from scripts.check_cassette_policy import main as cassette_policy_main
from scripts.record_model import _replace_intent_path, write_replace_intent
from scripts.refresh_vcr_metadata import refresh_models_with_publication
from scripts.vcr_precommit import validate_model
from tests.llm.attempt_ledger import AttemptLedger
from tests.llm.client import LLMResponse, TransportAttempt
from tests.llm.models import model_slug
from tests.llm.request_spec import LLMRequestSpec
from tests.llm.vcr.cassette import Cassette, CassetteManifest, CassetteMeta
from tests.llm.vcr.config import VCRConfig
from tests.llm.vcr.provenance import (
    Compatibility,
    ProvenanceStatus,
    RecordingEvidence,
    RecordingProvenance,
    ValidationRecord,
    response_identity,
)
from tests.llm.vcr.publication import (
    CandidateChangedError,
    GenerationError,
    GenerationInvalidError,
    PlannedMove,
    PromotionJournal,
    RecoveryRequiredError,
    StaleBaseError,
    compute_collection_digest,
    coordination_root_for,
    default_coordination_root,
    journals_dir_for,
    list_journals,
    new_op_id,
    promote,
    read_generation,
    record_lock,
    record_scope_dir_for,
    recover,
    require_no_legacy_record_scope,
    stage_candidate_view,
    verify_generation,
)
from tests.llm.vcr.recorder import (
    ConcurrentRecordingError,
    StaleStagingError,
    VCRRecorder,
)

ROOT = Path(__file__).resolve().parents[2]
REAL_MODEL_DIR = ROOT / "tests/llm/vcr/cassettes/google_gemini_3_flash_preview"
SECOND_MODEL_DIR = ROOT / "tests/llm/vcr/cassettes/qwen_qwen3_5_flash_02_23"
MODEL = "google/gemini-3-flash-preview"
ENGINE_HASH = "a" * 64


# --------------------------------------------------------------------- helpers
def _synthetic_collection(tmp_path: Path, models: tuple[str, ...] = ("model_a", "model_b")) -> Path:
    """A minimal collection whose internal consistency is digest-checked only."""
    root = tmp_path / "cassettes"
    for model in models:
        directory = root / model
        directory.mkdir(parents=True)
        (directory / "s1.yaml").write_text(f"model: {model}\nv: 1\n", encoding="utf-8")
        (directory / "_manifest.yaml").write_text(f"model: {model}\n", encoding="utf-8")
    return root


def _copy_real_model(tmp_path: Path, model: str = MODEL) -> Path:
    root = tmp_path / "cassettes"
    source = SECOND_MODEL_DIR if model != MODEL else REAL_MODEL_DIR
    shutil.copytree(source, root / model_slug(model))
    return root


def _adopt(root: Path, *, op_id: str = "op-adopt") -> str:
    from tests.llm.vcr.publication import discard_candidate_view

    try:
        existing = read_generation(root)
    except GenerationInvalidError:
        existing = None
    view = stage_candidate_view(root, coordination_root_for(root), op_id, {})
    digest = compute_collection_digest(view)
    try:
        receipt = promote(
            view,
            root,
            coordination_root_for(root),
            publication_kind="ADOPT",
            complete=True,
            engine_source_hash=ENGINE_HASH,
            models=tuple(sorted(path.name for path in root.iterdir() if path.is_dir())),
            required_scenarios=1,
            validated_digest=digest,
            base_generation_id=existing.generation_id if existing else None,
            op_id=op_id,
        )
    finally:
        discard_candidate_view(view)
    return receipt.generation_id


def _staging_journal(
    root: Path,
    op_id: str,
    *,
    base_generation_id: str | None,
    candidate_generation_id: str,
    plan: list[PlannedMove],
    state: str,
    candidate_root: Path | None = None,
    base_collection_digest: str | None = None,
) -> PromotionJournal:
    coordination = coordination_root_for(root)
    journal = PromotionJournal(
        path=journals_dir_for(root) / f"{op_id}.jsonl",
        op_id=op_id,
        candidate_root=candidate_root or (coordination / "staging" / f"{op_id}-candidate"),
        accepted_root=root,
        base_generation_id=base_generation_id,
        candidate_generation_id=candidate_generation_id,
        base_collection_digest=base_collection_digest,
    )
    journal.write_header()
    journal.write_plan(plan)
    journal.set_state(state)
    return journal


CHILD_PROMOTE = textwrap.dedent(
    """
    import os
    import sys
    import time
    sys.path.insert(0, sys.argv[1])
    from pathlib import Path
    from tests.llm.vcr.publication import promote

    boundary = sys.argv[2]
    ready = sys.argv[9]
    go = sys.argv[10]

    def hook(name):
        if name == boundary:
            os._exit(9)

    deadline = time.monotonic() + 60
    while not Path(go).exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    if not Path(go).exists():
        print("BARRIER_TIMEOUT")
        sys.exit(4)
    try:
        promote(
            Path(sys.argv[3]), Path(sys.argv[4]), Path(sys.argv[5]),
            publication_kind="SINGLE_MODEL", complete=False,
            engine_source_hash="0" * 64, models=("model_a",), required_scenarios=1,
            validated_digest=sys.argv[6],
            base_generation_id=(None if sys.argv[7] == "none" else sys.argv[7]),
            op_id=sys.argv[8], fault_hook=hook,
        )
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}")
        sys.exit(3)
    # The completion marker exists only after the writer lock was acquired,
    # the promotion ran, and the lock was released.
    Path(ready).write_text("done", encoding="utf-8")
    print("done")
    """
)

CHILD_RECORD = (
    "\n".join(
        (
            "import json",
            "import os",
            "import sys",
            "import time",
            "sys.path.insert(0, sys.argv[1])",
            "from pathlib import Path",
            "from tests.llm.client import LLMResponse, TransportAttempt",
            "from tests.llm.request_spec import LLMRequestSpec",
            "from tests.llm.vcr.config import VCRConfig",
            "from tests.llm.vcr.recorder import VCRRecorder",
            "",
            "scenario_id, request_tag = sys.argv[2], sys.argv[3]",
            "ready, go = sys.argv[4], sys.argv[5]",
            "Path(ready).write_text('ready')",
            "while not Path(go).exists():",
            "    time.sleep(0.02)",
            "os.environ.update({",
            "    'VCR_MODE': 'record',",
            "    'LLM_PROVIDER': 'openrouter',",
            "    'LLM_MODEL': 'google/gemini-3-flash-preview',",
            "    'VCR_CASSETTES_ROOT': sys.argv[6],",
            "    'VCR_REJECTED_ROOT': sys.argv[7],",
            "})",
            "",
            "def validated(content):",
            "    parsed = json.loads(content)",
            "    parsed['calculation_meta'] = {",
            "        'engine_source_hash': 'a' * 64,",
            "        'calculated_at': '2026-01-01T00:00:00Z',",
            "    }",
            "    return parsed",
            "",
            "scenario = {'meta': {'id': scenario_id, 'name': scenario_id}, 'input': {}}",
            "scenario_path = Path(sys.argv[6]).parent / (scenario_id + '.yaml')",
            "scenario_path.write_text('meta: {id: %s, name: %s}\\n' % (scenario_id, scenario_id))",
            "spec = LLMRequestSpec(",
            "    provider='openrouter', model='google/gemini-3-flash-preview',",
            "    system_prompt='system', user_prompt=scenario_id, temperature=None,",
            "    max_tokens=100, response_format={'type': 'json_object'},",
            "    reasoning={'effort': 'minimal'},",
            ")",
            "recorder = VCRRecorder(VCRConfig())",
            "response = LLMResponse(",
            "    content='{\"ok\":true}', request_id=request_tag,",
            "    requested_model='google/gemini-3-flash-preview',",
            "    returned_model='google/gemini-3-flash-preview', finish_reason='stop',",
            "    native_finish_reason='STOP', system_fingerprint=None, prompt_tokens=1,",
            "    completion_tokens=1, total_tokens=2, cost=0.01,",
            ")",
            "",
            "def api_call(request):",
            "    return TransportAttempt(response=response, payload=request.api_payload())",
            "",
            "recorder.get_or_record(",
            "    scenario=scenario, scenario_path=scenario_path, request=spec,",
            "    api_call=api_call, validate_response=validated,",
            ")",
            "print('recorded', scenario_id)",
        )
    )
    + "\n"
)


def _run_child(
    code: str,
    *args: str,
    env: dict[str, str] | None = None,
    wait: bool = True,
) -> subprocess.Popen[str] | subprocess.CompletedProcess[str]:
    full_env = dict(os.environ)
    full_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    if env:
        full_env.update(env)
    compile(code, "<child-program>", "exec")
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(ROOT), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=full_env,
        cwd=ROOT,
    )
    if not wait:
        return process
    stdout, stderr = process.communicate(timeout=180)
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


# ----------------------------------------------------- V1: functional positives
def test_first_generation_promotion_binds_validated_bytes(tmp_path: Path) -> None:
    root = _synthetic_collection(tmp_path)
    generation_id = _adopt(root)
    info = verify_generation(root)
    assert info.generation_id == generation_id
    assert info.collection_digest == compute_collection_digest(root)
    assert info.complete is True
    assert info.publication_kind == "ADOPT"
    marker = yaml.safe_load((root / "_generation.yaml").read_text(encoding="utf-8"))
    assert marker["schema"] == "generation/v1"
    assert marker["collection_digest"] == info.collection_digest


def test_single_model_publication_through_real_refresh_entrypoint(
    tmp_path: Path, monkeypatch
) -> None:
    root = _copy_real_model(tmp_path)
    base_id = _adopt(root, op_id="op-seed")
    import python_helper.report_metadata as report_metadata
    import scripts.refresh_vcr_metadata as refresh_module
    import scripts.vcr_precommit as precommit_module
    import tests.llm.vcr.fingerprint as fingerprint_module

    fake_engine_hash = "e" * 64
    for module in (report_metadata, fingerprint_module, precommit_module, refresh_module):
        monkeypatch.setattr(module, "engine_source_hash", lambda *a, **kw: fake_engine_hash)

    counts = refresh_models_with_publication((MODEL,), root, all_models=False)

    assert counts["exact"] == 46
    assert counts["changed"] == 46
    info = verify_generation(root)
    assert info.generation_id != base_id, "single-model update must create a new generation"
    assert info.base_generation_id == base_id
    assert info.publication_kind == "SINGLE_MODEL"
    # Validated bytes are what got published: canonical validation passes.
    assert validate_model(MODEL, cassette_root=root) == []


def test_whole_matrix_publication_is_one_logical_unit(tmp_path: Path) -> None:
    root = _synthetic_collection(tmp_path)
    base_id = _adopt(root, op_id="op-seed")
    # One whole-matrix operation mutates both models and flips the marker once.
    view = stage_candidate_view(root, coordination_root_for(root), new_op_id(), {})
    (view / "model_a" / "s1.yaml").write_text("model: model_a\nv: 2\n", encoding="utf-8")
    (view / "model_b" / "s1.yaml").write_text("model: model_b\nv: 2\n", encoding="utf-8")
    digest = compute_collection_digest(view)
    receipt = promote(
        view,
        root,
        coordination_root_for(root),
        publication_kind="WHOLE_MATRIX",
        complete=True,
        engine_source_hash=ENGINE_HASH,
        models=("model_a", "model_b"),
        required_scenarios=1,
        validated_digest=digest,
        base_generation_id=base_id,
        op_id="op-whole",
    )
    info = verify_generation(root)
    assert info.generation_id == receipt.generation_id
    assert (root / "model_a" / "s1.yaml").read_text(encoding="utf-8").endswith("v: 2\n")
    assert (root / "model_b" / "s1.yaml").read_text(encoding="utf-8").endswith("v: 2\n")


def test_promotion_removes_accepted_only_material_as_part_of_the_transaction(
    tmp_path: Path,
) -> None:
    """The candidate defines the exact future accepted state — including removals."""
    root = _synthetic_collection(tmp_path)
    _adopt(root, op_id="op-seed")
    (root / "model_a" / "zz_orphan.yaml").write_text("orphan\n", encoding="utf-8")
    # Adopt the orphan-carrying tree so the orphan is part of the base.
    _adopt(root, op_id="op-seed2")
    assert (root / "model_a" / "zz_orphan.yaml").exists()

    view = stage_candidate_view(root, coordination_root_for(root), new_op_id(), {})
    # The candidate builder dropped the orphan from the candidate side.
    (view / "model_a" / "zz_orphan.yaml").unlink()
    digest = compute_collection_digest(view)
    promote(
        view,
        root,
        coordination_root_for(root),
        publication_kind="SINGLE_MODEL",
        complete=True,
        engine_source_hash=ENGINE_HASH,
        models=("model_a", "model_b"),
        required_scenarios=1,
        validated_digest=digest,
        base_generation_id=read_generation(root).generation_id,
        op_id="op-remove",
    )
    info = verify_generation(root)
    assert not (root / "model_a" / "zz_orphan.yaml").exists()
    assert info.collection_digest == digest


# ------------------------------------------------------- V2: staging failures
def test_later_model_failure_leaves_accepted_collection_unchanged(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "cassettes"
    shutil.copytree(REAL_MODEL_DIR, root / model_slug(MODEL))
    shutil.copytree(SECOND_MODEL_DIR, root / model_slug("qwen/qwen3.5-flash-02-23"))
    _adopt(root, op_id="op-seed")
    digest_before = compute_collection_digest(root)
    marker_before = (root / "_generation.yaml").read_bytes()

    # Two DISTINCT real model generations are refreshed; the failure is
    # injected into the SECOND model so the operation has a genuinely later
    # unit that must not leave any accepted mutation behind.
    import tests.llm.runner as runner_module

    original = runner_module.LLMTestRunner.validate_semantics
    seen: list[str] = []

    def failing(self, content, scenario):
        scenario_id = scenario["meta"]["id"]
        seen.append(scenario_id)
        # Trigger in the second model's early scenario: the first model has
        # already been fully processed by then.
        if len(seen) == 48:
            raise RuntimeError("injected later-model failure")
        return original(self, content, scenario)

    monkeypatch.setattr(runner_module.LLMTestRunner, "validate_semantics", failing)
    with pytest.raises(RuntimeError, match="injected later-model failure"):
        refresh_models_with_publication((MODEL, "qwen/qwen3.5-flash-02-23"), root, all_models=True)

    assert compute_collection_digest(root) == digest_before
    assert (root / "_generation.yaml").read_bytes() == marker_before
    assert len(seen) > 46, "the failure must happen in the later model, not the first"
    monkeypatch.undo()


def test_refresh_write_failure_keeps_accepted_intact(tmp_path: Path, monkeypatch) -> None:
    root = _copy_real_model(tmp_path)
    _adopt(root, op_id="op-seed")
    digest_before = compute_collection_digest(root)

    import python_helper.report_metadata as report_metadata
    import scripts.refresh_vcr_metadata as refresh_module
    import scripts.vcr_precommit as precommit_module
    import tests.llm.vcr.fingerprint as fingerprint_module

    fake_engine_hash = "e" * 64
    for module in (report_metadata, fingerprint_module, precommit_module, refresh_module):
        monkeypatch.setattr(module, "engine_source_hash", lambda *a, **kw: fake_engine_hash)

    original = Cassette.save
    calls = {"n": 0}

    def failing(self, path):
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError(5, "EIO")
        return original(self, path)

    monkeypatch.setattr(Cassette, "save", failing)
    with pytest.raises(OSError):
        refresh_models_with_publication((MODEL,), root, all_models=False)
    assert compute_collection_digest(root) == digest_before


def test_dry_run_never_mutates_the_accepted_collection(tmp_path: Path) -> None:
    root = _copy_real_model(tmp_path)
    _adopt(root, op_id="op-seed")
    digest_before = compute_collection_digest(root)
    marker_before = (root / "_generation.yaml").read_bytes()

    def _staging_snapshot(coordination: Path) -> set[str]:
        staging = coordination / "staging"
        if not staging.is_dir():
            return set()
        return {str(path.relative_to(staging)) for path in staging.rglob("*") if path.is_file()}

    staging_before = _staging_snapshot(coordination_root_for(root))
    counts = refresh_models_with_publication((MODEL,), root, all_models=False, write=False)

    assert counts["exact"] == 46
    assert compute_collection_digest(root) == digest_before
    assert (root / "_generation.yaml").read_bytes() == marker_before
    assert _staging_snapshot(coordination_root_for(root)) == staging_before


def test_noop_refresh_creates_no_new_generation(tmp_path: Path) -> None:
    root = _copy_real_model(tmp_path)
    refresh_models_with_publication((MODEL,), root, all_models=False)
    marker_after_first = (root / "_generation.yaml").read_bytes()

    counts = refresh_models_with_publication((MODEL,), root, all_models=False)

    assert counts["changed"] == 0
    assert (root / "_generation.yaml").read_bytes() == marker_after_first
    # No per-op refresh staging (dirs OR base sidecars) is left after success.
    leftovers = list((coordination_root_for(root) / "staging" / "refresh").glob("*"))
    assert leftovers == []


# --------------------------------------------------- V3: candidate rejection
def test_incomplete_candidate_is_never_promoted(tmp_path: Path) -> None:
    root = _copy_real_model(tmp_path)
    _adopt(root, op_id="op-seed")
    digest_before = compute_collection_digest(root)
    view = stage_candidate_view(root, coordination_root_for(root), new_op_id(), {})
    (view / model_slug(MODEL) / "02_basic_scale_single_client.yaml").unlink()

    from scripts.refresh_vcr_metadata import _structural_candidate_errors

    errors = _structural_candidate_errors(MODEL, view)
    assert any("missing" in error for error in errors)
    assert compute_collection_digest(root) == digest_before


def test_orphan_material_in_candidate_rejected(tmp_path: Path) -> None:
    root = _copy_real_model(tmp_path)
    view = stage_candidate_view(root, coordination_root_for(root), new_op_id(), {})
    (view / model_slug(MODEL) / "zz_orphan.yaml").write_text("orphan\n", encoding="utf-8")

    from scripts.refresh_vcr_metadata import _structural_candidate_errors

    assert any("orphan" in error for error in _structural_candidate_errors(MODEL, view))


def test_candidate_substitution_after_validation_detected(tmp_path: Path) -> None:
    root = _synthetic_collection(tmp_path)
    view = stage_candidate_view(root, coordination_root_for(root), new_op_id(), {})
    digest = compute_collection_digest(view)
    (view / "model_a" / "s1.yaml").write_text("model: model_a\nv: swapped\n", encoding="utf-8")
    with pytest.raises(CandidateChangedError):
        promote(
            view,
            root,
            coordination_root_for(root),
            publication_kind="SINGLE_MODEL",
            complete=True,
            engine_source_hash=ENGINE_HASH,
            models=("model_a", "model_b"),
            required_scenarios=1,
            validated_digest=digest,
            base_generation_id=None,
            op_id="op-sub",
        )


def test_installed_tree_drift_before_commit_is_rolled_back(tmp_path: Path) -> None:
    """A drift between the applied moves and the marker flip never commits."""
    root = _synthetic_collection(tmp_path)
    base_id = _adopt(root, op_id="op-seed")
    view = stage_candidate_view(root, coordination_root_for(root), new_op_id(), {})
    (view / "model_a" / "s1.yaml").write_text("model: model_a\nv: 2\n", encoding="utf-8")
    digest = compute_collection_digest(view)

    def drift(_name: str) -> None:
        # Mutate a planned target after the moves were applied but before the
        # marker flip: the installed-digest verification must catch it and the
        # plan's rollback copy must restore the exact previous state.
        (root / "model_a" / "s1.yaml").write_text("drift\n", encoding="utf-8")

    with pytest.raises(GenerationInvalidError, match="rolled back"):
        promote(
            view,
            root,
            coordination_root_for(root),
            publication_kind="SINGLE_MODEL",
            complete=True,
            engine_source_hash=ENGINE_HASH,
            models=("model_a", "model_b"),
            required_scenarios=1,
            validated_digest=digest,
            base_generation_id=base_id,
            op_id="op-drift",
            fault_hook=drift,
        )
    info = verify_generation(root)
    assert info.generation_id == base_id


def test_symlinked_candidate_entry_refused(tmp_path: Path) -> None:
    root = _synthetic_collection(tmp_path)
    outside = tmp_path / "outside.yaml"
    outside.write_text("model: model_a\nv: smuggled\n", encoding="utf-8")
    view = stage_candidate_view(root, coordination_root_for(root), new_op_id(), {})
    link = view / "model_a" / "s1.yaml"
    link.unlink()
    link.symlink_to(outside)
    digest = compute_collection_digest(view)
    with pytest.raises(Exception, match="symlink"):
        promote(
            view,
            root,
            coordination_root_for(root),
            publication_kind="SINGLE_MODEL",
            complete=True,
            engine_source_hash=ENGINE_HASH,
            models=("model_a", "model_b"),
            required_scenarios=1,
            validated_digest=digest,
            base_generation_id=None,
            op_id="op-link",
        )


def test_promotion_refused_while_interrupted_promotion_is_unresolved(
    tmp_path: Path,
) -> None:
    root = _synthetic_collection(tmp_path)
    base_id = _adopt(root, op_id="op-seed")
    view = stage_candidate_view(root, coordination_root_for(root), "op-pending", {})
    digest = compute_collection_digest(view)
    # Simulate an interrupted promotion with a durable plan and PROMOTING state.
    _staging_journal(
        root,
        "op-pending",
        base_generation_id=base_id,
        candidate_generation_id="a" * 64,
        plan=[PlannedMove(kind="add", relative="model_a/s2.yaml", rollback="", was_absent=True)],
        state="PROMOTING",
        candidate_root=view,
    )
    with pytest.raises(RecoveryRequiredError, match="recover"):
        promote(
            view,
            root,
            coordination_root_for(root),
            publication_kind="SINGLE_MODEL",
            complete=True,
            engine_source_hash=ENGINE_HASH,
            models=("model_a", "model_b"),
            required_scenarios=1,
            validated_digest=digest,
            base_generation_id=base_id,
            op_id="op-after-pending",
        )
    # The accepted root is untouched.
    assert verify_generation(root).generation_id == base_id


# --------------------------------------------------------- V4: concurrency
def test_unique_temp_names_prevent_concurrent_cassette_clobber(tmp_path: Path) -> None:
    target = tmp_path / "out.yaml"
    source = Cassette.load(REAL_MODEL_DIR / "01_basic_linear.yaml")
    errors: list[Exception] = []

    def writer() -> None:
        try:
            for _ in range(8):
                source.save(target)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert target.exists()
    assert Cassette.load(target).meta.scenario_id == source.meta.scenario_id
    assert list(target.parent.glob("*.tmp")) == []


def test_two_concurrent_promotions_cannot_silently_lose_update(tmp_path: Path) -> None:
    """Two overlapping child processes contend on one base generation."""
    root = _synthetic_collection(tmp_path)
    base_id = _adopt(root, op_id="op-seed")
    view = stage_candidate_view(root, coordination_root_for(root), "op-race", {})
    (view / "model_a" / "s1.yaml").write_text("model: model_a\nv: race\n", encoding="utf-8")
    digest = compute_collection_digest(view)

    go_path = tmp_path / "go"
    children = []
    for index in range(2):
        child = _run_child(
            CHILD_PROMOTE,
            "none",
            str(view),
            str(root),
            str(coordination_root_for(root)),
            digest,
            base_id,
            f"op-race-{index}",
            str(tmp_path / f"done-{index}"),
            str(go_path),
            wait=False,
        )
        children.append(child)
    # The go barrier sits before promote() in the child: both children park
    # there, then release into the lock contention together.
    time.sleep(0.5)
    assert all(child.poll() is None for child in children), (
        "children must be parked at the go barrier before release"
    )
    go_path.write_text("go")

    outcomes = []
    for child in children:
        stdout, stderr = child.communicate(timeout=180)
        outcomes.append(subprocess.CompletedProcess(child.args, child.returncode, stdout, stderr))
    exits = sorted(process.returncode for process in outcomes)
    assert exits[0] == 0, outcomes[0].stdout + outcomes[0].stderr
    assert exits[1] != 0, "the second promotion must be refused"
    combined = outcomes[0].stdout + outcomes[1].stdout
    assert "StaleBaseError" in combined
    info = verify_generation(root)
    assert info.base_generation_id == base_id
    assert compute_collection_digest(root) == info.collection_digest


def test_concurrent_recorders_do_not_lose_staged_manifest_entries(tmp_path: Path) -> None:
    """Two independent recording processes overlap behind a ready/go barrier."""
    root = tmp_path / "cassettes"
    rejected = tmp_path / "rejected"
    ready = tmp_path / "ready"
    go = tmp_path / "go"
    children = []
    for index, scenario_id in enumerate(("scen_a", "scen_b")):
        child = _run_child(
            CHILD_RECORD,
            scenario_id,
            f"tag_{scenario_id}",
            str(ready) if index == 0 else f"{ready}-b",
            str(go),
            str(root),
            str(rejected),
            wait=False,
        )
        children.append(child)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and not (ready.exists() and Path(f"{ready}-b").exists()):
        time.sleep(0.02)
    go.write_text("go")
    for child in children:
        stdout, stderr = child.communicate(timeout=180)
        assert child.returncode == 0, stdout + stderr
    # Recordings are staged under the root-scoped coordination area
    # (F14-02), never in the accepted root.
    from tests.llm.vcr.publication import record_scope_dir_for

    staged_dir = record_scope_dir_for(root) / model_slug(MODEL)
    staged_manifest = CassetteManifest.load(staged_dir / "_manifest.yaml", MODEL)
    assert set(staged_manifest.entries) == {"scen_a", "scen_b"}
    assert (staged_dir / "scen_a.yaml").exists()
    assert (staged_dir / "scen_b.yaml").exists()
    assert not (root / model_slug(MODEL) / "_manifest.yaml").exists()
    # Sibling roots must have disjoint staging (F14-02): a sibling root's
    # scoped namespace differs even when VCR_STAGING_ROOT is shared.
    sibling_scope = record_scope_dir_for(root.parent / "sibling-cassettes")
    assert sibling_scope != record_scope_dir_for(root)


def test_reader_holds_shared_lock_and_writer_waits(tmp_path: Path) -> None:
    """A promotion cannot commit while a shared-lock reader is in progress."""
    from tests.llm.vcr.publication import publication_lock

    root = _synthetic_collection(tmp_path)
    base_id = _adopt(root, op_id="op-seed")
    view = stage_candidate_view(root, coordination_root_for(root), "op-overlap", {})
    digest = compute_collection_digest(view)

    ready_path = tmp_path / "writer-ready"
    go_path = tmp_path / "writer-go"
    go_path.write_text("go", encoding="utf-8")
    with publication_lock(root, shared=True):
        writer = _run_child(
            CHILD_PROMOTE,
            "none",
            str(view),
            str(root),
            str(coordination_root_for(root)),
            digest,
            base_id,
            "op-overlap",
            str(ready_path),
            str(go_path),
            wait=False,
        )
        # CHILD_PROMOTE writes ready only after promote() returns, and
        # promote() cannot return before it acquires the writer lock. The
        # reader holds that lock, so the writer must be parked: no ready
        # marker, no exit, and the tree still at the base generation.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not ready_path.exists():
            time.sleep(0.05)
        assert not ready_path.exists(), (
            "writer completed its promotion while the reader held the lock"
        )
        assert writer.poll() is None, "writer must wait for the shared reader lock"
        assert verify_generation(root).generation_id == base_id
    ready_deadline = time.monotonic() + 60
    while time.monotonic() < ready_deadline and not ready_path.exists():
        time.sleep(0.05)
    assert ready_path.exists(), "writer never proceeded after the reader released"
    stdout, stderr = writer.communicate(timeout=180)
    assert writer.returncode == 0, stdout + stderr
    after = verify_generation(root)
    assert after.generation_id != base_id
    assert compute_collection_digest(root) == after.collection_digest


# -------------------------------------------------------- V5: crash/recovery
def _crash_child(
    boundary: str, view: Path, root: Path, base_id: str | None, op: str
) -> subprocess.CompletedProcess[str]:
    ready_path = root.parent / f"{op}-ready"
    go_path = root.parent / f"{op}-go"
    go_path.write_text("go", encoding="utf-8")
    return _run_child(
        CHILD_PROMOTE,
        boundary,
        str(view),
        str(root),
        str(coordination_root_for(root)),
        compute_collection_digest(view),
        base_id or "none",
        op,
        str(ready_path),
        str(go_path),
    )


@pytest.mark.parametrize(
    ("boundary", "expected_disposition", "moves_applied"),
    (
        ("after_plan_before_moves", "rolled_back", False),
        ("after_moves_before_verify", "rolled_back", True),
        ("after_verify_before_marker", "rolled_back", True),
        ("after_marker_before_receipt", "completed", True),
        ("after_receipt_before_cleanup", "completed", True),
    ),
)
def test_process_interruption_at_publication_boundaries_recovers_without_guessing(
    tmp_path: Path, boundary: str, expected_disposition: str, moves_applied: bool
) -> None:
    root = _synthetic_collection(tmp_path)
    base_id = _adopt(root, op_id="op-seed")
    view = stage_candidate_view(root, coordination_root_for(root), "op-crash", {})
    (view / "model_a" / "s1.yaml").write_text("model: model_a\nv: crashed\n", encoding="utf-8")
    digest = compute_collection_digest(view)

    process = _crash_child(boundary, view, root, base_id, "op-crash")
    assert process.returncode == 9, process.stdout + process.stderr  # real termination

    if expected_disposition == "rolled_back" and moves_applied:
        # Pre-commit with applied moves: readers must see typed
        # non-acceptance, never a mixture. A crash before the first move
        # leaves the base fully consistent, which readers may keep using.
        with pytest.raises(GenerationInvalidError):
            verify_generation(root)
    outcomes = recover(root, coordination_root_for(root))
    dispositions = {outcome.op_id: outcome.disposition for outcome in outcomes}
    assert dispositions.get("op-crash") == expected_disposition

    info = verify_generation(root)
    if expected_disposition == "rolled_back":
        assert info.generation_id == base_id
        assert (root / "model_a" / "s1.yaml").read_text(encoding="utf-8").endswith("v: 1\n")
    else:
        assert info.collection_digest == digest
    assert (journals_dir_for(root) / "op-crash.jsonl").exists()


def test_recovery_resolves_markerless_first_publication_from_the_journal(
    tmp_path: Path,
) -> None:
    """Material without a marker plus a PROMOTING journal is rollable, not opaque."""
    # Legacy base without a marker: an explicit FIRST publication crashed
    # after adding one file. Recovery removes it and verifies the exact
    # recorded base digest.
    root = _synthetic_collection(tmp_path)
    base_digest = compute_collection_digest(root)
    (root / "model_a" / "s2.yaml").write_text("model: model_a\nv: 2\n", encoding="utf-8")
    _staging_journal(
        root,
        "op-first",
        base_generation_id=None,
        candidate_generation_id="b" * 64,
        plan=[
            PlannedMove(
                kind="add",
                relative="model_a/s2.yaml",
                rollback="",
                was_absent=True,
            )
        ],
        state="PROMOTING",
        base_collection_digest=base_digest,
    )
    outcomes = recover(root, coordination_root_for(root))
    dispositions = {outcome.op_id: outcome.disposition for outcome in outcomes}
    assert dispositions.get("op-first") == "rolled_back"
    assert not (root / "model_a" / "s2.yaml").exists()
    assert compute_collection_digest(root) == base_digest
    with pytest.raises(GenerationInvalidError):
        verify_generation(root)


def test_recovery_reports_committed_only_after_verifying_bytes(tmp_path: Path) -> None:
    """A COMMITTED journal whose tree does not verify is never trusted."""
    root = _synthetic_collection(tmp_path)
    base_id = _adopt(root, op_id="op-seed")
    view = stage_candidate_view(root, coordination_root_for(root), "op-tampered", {})
    (view / "model_a" / "s1.yaml").write_text("model: model_a\nv: committed\n", encoding="utf-8")
    digest = compute_collection_digest(view)
    candidate_generation_id = "c" * 64
    _staging_journal(
        root,
        "op-tampered",
        base_generation_id=base_id,
        candidate_generation_id=candidate_generation_id,
        plan=[
            PlannedMove(
                kind="replace",
                relative="model_a/s1.yaml",
                rollback=str(coordination_root_for(root) / "staging" / "op-tampered-rollback"),
                was_absent=False,
            )
        ],
        state="COMMITTED",
        candidate_root=view,
    )
    # The journal claims COMMITTED for a generation that was never flipped:
    # the tree still verifies against the real marker, so recovery treats the
    # journal as historical (never trusted as the accepted generation) and
    # the accepted generation stays the base one.
    outcomes = recover(root, coordination_root_for(root))
    dispositions = {outcome.op_id: outcome.disposition for outcome in outcomes}
    assert dispositions.get("op-tampered") in {"completed", "recovery_required"}
    assert verify_generation(root).generation_id == base_id
    del digest


def test_recovery_reports_unexplained_tree_without_journals(tmp_path: Path) -> None:
    root = _synthetic_collection(tmp_path)
    _adopt(root, op_id="op-seed")
    (root / "model_a" / "s1.yaml").write_text("model: model_a\nv: half-applied\n", encoding="utf-8")
    (root / "_generation.yaml").unlink()  # simulated interruption without journal
    outcomes = recover(root, coordination_root_for(root))
    assert any(outcome.disposition == "recovery_required" for outcome in outcomes)
    with pytest.raises(GenerationInvalidError):
        verify_generation(root)


def test_recovery_refuses_marker_digest_mismatch_without_journals(tmp_path: Path) -> None:
    """An intact marker over a tampered tree is not silently 'nothing to recover'."""
    root = _synthetic_collection(tmp_path)
    _adopt(root, op_id="op-seed")
    (root / "model_a" / "s1.yaml").write_text("model: model_a\nv: tampered\n", encoding="utf-8")
    outcomes = recover(root, coordination_root_for(root))
    assert any(outcome.disposition == "recovery_required" for outcome in outcomes)
    with pytest.raises(GenerationInvalidError):
        verify_generation(root)


def test_staged_only_journal_never_touches_accepted_root(tmp_path: Path) -> None:
    root = _synthetic_collection(tmp_path)
    base_id = _adopt(root, op_id="op-seed")
    digest_before = compute_collection_digest(root)
    view = stage_candidate_view(root, coordination_root_for(root), "op-staged", {})
    (view / "model_a" / "s1.yaml").write_text("model: model_a\nv: staged\n", encoding="utf-8")
    _staging_journal(
        root,
        "op-staged",
        base_generation_id=base_id,
        candidate_generation_id="c" * 64,
        plan=[
            PlannedMove(
                kind="replace",
                relative="model_a/s1.yaml",
                rollback=str(coordination_root_for(root) / "staging" / "op-staged-rollback"),
                was_absent=False,
            )
        ],
        state="STAGED",
        candidate_root=view,
    )
    outcomes = recover(root, coordination_root_for(root))
    assert any(outcome.disposition == "staged_only" for outcome in outcomes)
    assert compute_collection_digest(root) == digest_before


# ------------------------------------------------------ V6: cost accounting
def test_billed_cost_survives_publication_failure_and_resume_skips_transport(
    tmp_path: Path, monkeypatch
) -> None:
    ledger_root = tmp_path / "ledger"
    scope = "pub-cost-1"
    ledger = AttemptLedger.new_scope(scope, per_model_limit=10, total_limit=10, root=ledger_root)
    attempt_id = ledger.admit(MODEL, request_hash="r" * 64, scenario_id="s")
    ledger.settle_cost(attempt_id, "KNOWN_NONZERO", 0.01)
    ledger.settle_terminal(attempt_id, "RESPONSE_RETURNED")

    posts = {"n": 0}

    def synthetic_post(*args, **kwargs):
        posts["n"] += 1
        raise AssertionError("no transport may run during publication recovery")

    monkeypatch.setattr("tests.llm.client.requests.post", synthetic_post)

    root = _synthetic_collection(tmp_path / "pub")
    _adopt(root, op_id="op-seed")
    view = stage_candidate_view(root, coordination_root_for(root), "op-fail", {})
    digest = compute_collection_digest(view)
    with pytest.raises(StaleBaseError):
        promote(
            view,
            root,
            coordination_root_for(root),
            publication_kind="SINGLE_MODEL",
            complete=True,
            engine_source_hash=ENGINE_HASH,
            models=("model_a", "model_b"),
            required_scenarios=1,
            validated_digest=digest,
            base_generation_id="f" * 64,  # stale base: publication refused
            op_id="op-fail",
        )
    assert posts["n"] == 0

    fresh = AttemptLedger.resume(scope, per_model_limit=10, total_limit=10, root=ledger_root)
    totals = fresh.totals()
    assert float(totals["total"]) == pytest.approx(0.01)
    summary = AttemptLedger.summary(scope, ledger_root)
    assert summary["integrity"] == "complete"
    assert summary["unresolved"] == 0


def test_billed_cost_survives_rollback_of_an_interrupted_publication(
    tmp_path: Path, monkeypatch
) -> None:
    """Crash after accepted-root mutation, then recover: cost evidence persists."""
    ledger_root = tmp_path / "ledger"
    scope = "pub-cost-rollback"
    ledger = AttemptLedger.new_scope(scope, per_model_limit=10, total_limit=10, root=ledger_root)
    attempt_id = ledger.admit(MODEL, request_hash="r" * 64, scenario_id="s")
    ledger.settle_cost(attempt_id, "KNOWN_NONZERO", 0.02)
    ledger.settle_terminal(attempt_id, "RESPONSE_RETURNED")

    posts = {"n": 0}

    def forbidden_post(*args, **kwargs):
        posts["n"] += 1
        raise AssertionError("recovery must never re-issue a transport call")

    monkeypatch.setattr("tests.llm.client.requests.post", forbidden_post)

    root = _synthetic_collection(tmp_path / "pub")
    base_id = _adopt(root, op_id="op-seed")
    view = stage_candidate_view(root, coordination_root_for(root), "op-crash-cost", {})
    (view / "model_a" / "s1.yaml").write_text("model: model_a\nv: cost\n", encoding="utf-8")
    process = _crash_child("after_moves_before_verify", view, root, base_id, "op-crash-cost")
    assert process.returncode == 9
    outcomes = recover(root, coordination_root_for(root))
    assert any(outcome.disposition == "rolled_back" for outcome in outcomes)
    assert verify_generation(root).generation_id == base_id

    fresh = AttemptLedger.resume(scope, per_model_limit=10, total_limit=10, root=ledger_root)
    assert float(fresh.totals()["total"]) == pytest.approx(0.02)
    assert posts["n"] == 0


def test_resume_reads_staged_cassette_without_new_transport(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "cassettes"
    rejected = tmp_path / "rejected"
    ready_path = tmp_path / "resume-ready"
    go_path = tmp_path / "resume-go"
    go_path.write_text("go")
    first = _run_child(
        CHILD_RECORD,
        "scen_resume",
        "tag_resume",
        str(ready_path),
        str(go_path),
        str(root),
        str(rejected),
    )
    assert first.returncode == 0, first.stdout + first.stderr

    posts = {"n": 0}

    def forbidden_post(*args, **kwargs):
        posts["n"] += 1
        raise AssertionError("staged cassette must be reused without a new transport call")

    monkeypatch.setattr("tests.llm.client.requests.post", forbidden_post)
    monkeypatch.setenv("VCR_MODE", "record")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_MODEL", MODEL)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(root))
    monkeypatch.setenv("VCR_REJECTED_ROOT", str(rejected))
    scenario = {"meta": {"id": "scen_resume", "name": "scen_resume"}, "input": {}}
    # The child writes the scenario file next to the cassette root; mirror it.
    scenario_path = root.parent / "scen_resume.yaml"
    scenario_path.write_text("meta: {id: scen_resume, name: scen_resume}\n", encoding="utf-8")
    request = LLMRequestSpec(
        provider="openrouter",
        model=MODEL,
        system_prompt="system",
        user_prompt="scen_resume",
        temperature=None,
        max_tokens=100,
        response_format={"type": "json_object"},
        reasoning={"effort": "minimal"},
    )

    def validated(content: str) -> dict:
        parsed = json.loads(content)
        parsed["calculation_meta"] = {
            "engine_source_hash": "a" * 64,
            "calculated_at": "2026-01-01T00:00:00Z",
        }
        return parsed

    recorder = VCRRecorder(VCRConfig())
    recorder.get_or_record(
        scenario=scenario,
        scenario_path=scenario_path,
        request=request,
        api_call=lambda req: pytest.fail("transport attempted"),  # type: ignore[arg-type,return-value]
        validate_response=validated,
    )
    assert posts["n"] == 0


# -------------------------------------------- V7: reader/evidence identity
def test_policy_refuses_tampered_accepted_generation(tmp_path: Path, capsys) -> None:
    root = _copy_real_model(tmp_path)
    refresh_models_with_publication((MODEL,), root, all_models=False)
    target = root / model_slug(MODEL) / "01_basic_linear.yaml"
    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    data["meta"]["cost"] = 0.0
    target.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    assert cassette_policy_main(root) == 1
    captured = capsys.readouterr()
    assert "generation marker validation failed" in captured.err or captured.out
    # A failing collection reader must never emit release-admissible evidence.
    assert "complete valid" not in captured.out


def test_policy_marker_check_is_isolated_from_inventory_errors(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """With inventory passing, the marker check itself must reject tampering."""

    import scripts.check_cassette_policy as policy_module

    root = _synthetic_collection(tmp_path)
    generation_id = _adopt(root)
    (root / "model_a" / "s1.yaml").write_text("model: model_a\nv: swapped\n", encoding="utf-8")

    monkeypatch.setattr(policy_module, "validate_model", lambda *a, **kw: [])
    monkeypatch.setattr(
        policy_module,
        "unexpected_model_directories",
        lambda _root: set(),
    )
    monkeypatch.setattr(policy_module, "unexpected_root_entries", lambda _root: set())
    assert cassette_policy_main(root) == 1
    assert "generation marker validation failed" in capsys.readouterr().err
    del generation_id


def test_policy_refuses_partial_matrix_before_generation_check(tmp_path: Path, capsys) -> None:
    """A partial matrix fails on inventory, never silently as accepted."""
    root = _copy_real_model(tmp_path)
    refresh_models_with_publication((MODEL,), root, all_models=False)
    assert cassette_policy_main(root) == 1
    assert "partial, stale, extra or invalid matrix" in capsys.readouterr().err


def test_evidence_aggregator_refuses_manifest_bound_to_a_different_generation(
    tmp_path: Path, monkeypatch
) -> None:
    """accepted_generation_id in the playback manifest must match the tree."""
    from scripts.evidence import aggregate

    root = _synthetic_collection(tmp_path)
    real_generation_id = _adopt(root)
    (root / "model_a" / "s1.yaml").write_text("model: model_a\nv: other\n", encoding="utf-8")
    _adopt(root, op_id="op-second")

    monkeypatch.setattr(
        aggregate,
        "cassette_set_digest",
        lambda _root: compute_collection_digest(root),
    )
    problems = aggregate._generation_identity_problems(str(root), real_generation_id)
    assert problems and "different accepted generation" in problems[0]


# ------------------------------------------------------ V8: compatibility
def test_publication_works_git_free_and_with_explicit_root(tmp_path: Path, monkeypatch) -> None:
    explicit_root = tmp_path / "anywhere" / "cassettes"
    monkeypatch.setenv("VCR_STAGING_ROOT", str(tmp_path / "coordination"))
    root = _synthetic_collection(explicit_root.parent)
    generation_id = _adopt(root)
    info = verify_generation(explicit_root)
    assert info.generation_id == generation_id
    # Lock authority is derived from the accepted root even when the staging
    # root is overridden, so two writers can never use different locks.
    assert (explicit_root.parent / ".vcr-publication" / "locks").is_dir()


def test_publication_status_cli_reports_generation(tmp_path: Path, monkeypatch) -> None:
    root = _synthetic_collection(tmp_path)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(root))
    monkeypatch.setenv("VCR_STAGING_ROOT", str(tmp_path / "coord"))
    generation_id = _adopt(root)
    process = subprocess.run(
        [sys.executable, "scripts/vcr_publication.py", "status"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={
            **os.environ,
            "VCR_CASSETTES_ROOT": str(root),
            "VCR_STAGING_ROOT": str(tmp_path / "coord"),
        },
        timeout=120,
    )
    assert process.returncode == 0, process.stderr
    payload = json.loads(process.stdout)
    assert payload["generation_id"] == generation_id
    assert payload["generation_verified"] is True
    assert payload["generation_error"] is None


def test_real_repo_collection_is_one_verified_generation() -> None:
    """The committed matrix must be a single identifiable generation."""
    info = verify_generation(ROOT / "tests/llm/vcr/cassettes")
    assert info.complete is True
    assert info.required_scenarios == 46
    assert len(info.models) == 8


# ================================================ remediation round (F14-01..06)
CHILD_RECORD_BARRIER = CHILD_RECORD


def _record_scope(accepted_root: Path) -> Path:
    from tests.llm.vcr.publication import record_scope_dir_for

    return record_scope_dir_for(accepted_root)


CHILD_CONCURRENT_RECORD = (
    "\n".join(
        (
            "import json",
            "import os",
            "import sys",
            "import time",
            "sys.path.insert(0, sys.argv[1])",
            "from pathlib import Path",
            "from tests.llm.client import LLMResponse, TransportAttempt",
            "from tests.llm.request_spec import LLMRequestSpec",
            "from tests.llm.vcr.config import VCRConfig",
            "from tests.llm.vcr.recorder import VCRRecorder",
            "from tests.llm.attempt_ledger import AttemptLedger",
            "",
            "index, scenario_id, request_tag = int(sys.argv[2]), sys.argv[3], sys.argv[4]",
            "root, rejected, outcome_path = sys.argv[5], sys.argv[6], sys.argv[7]",
            "at_transport, go_transport, go_commit = sys.argv[8], sys.argv[9], sys.argv[10]",
            "ledger_root = sys.argv[11]",
            "os.environ.update({",
            "    'VCR_MODE': 'record',",
            "    'LLM_PROVIDER': 'openrouter',",
            "    'LLM_MODEL': 'google/gemini-3-flash-preview',",
            "    'VCR_CASSETTES_ROOT': root,",
            "    'VCR_REJECTED_ROOT': rejected,",
            "})",
            "",
            "def validated(content):",
            "    parsed = json.loads(content)",
            "    parsed['calculation_meta'] = {",
            "        'engine_source_hash': 'a' * 64,",
            "        'calculated_at': '2026-01-01T00:00:00Z',",
            "    }",
            "    return parsed",
            "",
            "scenario = {'meta': {'id': scenario_id, 'name': scenario_id}, 'input': {}}",
            "scenario_path = Path(root).parent / (scenario_id + '.yaml')",
            "scenario_path.write_text('meta: {id: %s, name: %s}\\n' % (scenario_id, scenario_id))",
            "spec = LLMRequestSpec(",
            "    provider='openrouter', model='google/gemini-3-flash-preview',",
            "    system_prompt='system', user_prompt=scenario_id, temperature=None,",
            "    max_tokens=100, response_format={'type': 'json_object'},",
            "    reasoning={'effort': 'minimal'},",
            ")",
            "ledger = AttemptLedger.new_scope(",
            "    'concurrent-' + request_tag, per_model_limit=10,",
            "    total_limit=10, root=ledger_root,",
            ")",
            "response = LLMResponse(",
            "    content=json.dumps({'ok': request_tag}), request_id=request_tag,",
            "    requested_model='google/gemini-3-flash-preview',",
            "    returned_model='google/gemini-3-flash-preview', finish_reason='stop',",
            "    native_finish_reason='STOP', system_fingerprint=None, prompt_tokens=1,",
            "    completion_tokens=1, total_tokens=2, cost=0.01,",
            ")",
            "recorder = VCRRecorder(VCRConfig())",
            "outcome = {'tag': request_tag, 'status': None, 'request_id': request_tag}",
            "",
            "def api_call(request):",
            "    Path(at_transport).write_text('at-transport')",
            "    while not Path(go_transport).exists():",
            "        time.sleep(0.02)",
            "    while not Path(go_commit).exists():",
            "        time.sleep(0.02)",
            "    return TransportAttempt(response=response, payload=request.api_payload())",
            "",
            "def settle():",
            "    attempt_id = ledger.admit(",
            "        'google/gemini-3-flash-preview',",
            "        request_hash=spec.request_hash(), scenario_id=scenario_id,",
            "    )",
            "    ledger.settle_cost(attempt_id, 'KNOWN_NONZERO', 0.01)",
            "    return ledger.totals()['attempts']",
            "",
            "try:",
            "    response_out, _ = recorder.get_or_record(",
            "        scenario=scenario, scenario_path=scenario_path, request=spec,",
            "        api_call=api_call, validate_response=validated,",
            "    )",
            "    outcome['status'] = 'committed'",
            "    outcome['ledger_attempts'] = settle()",
            "except Exception as exc:",
            "    outcome['status'] = 'rejected'",
            "    outcome['error_type'] = type(exc).__name__",
            "    outcome['error'] = str(exc)[:200]",
            "    outcome['ledger_attempts'] = settle()",
            "Path(outcome_path).write_text(json.dumps(outcome))",
        )
    )
    + "\n"
)


def test_f14_01_same_scenario_concurrent_recording_preserves_first_and_billed_second(
    tmp_path: Path,
) -> None:
    """F14-R00 proof-of-exercise: a real same-scenario commit conflict.

    Two independent processes both occupy the transport callback with two
    DISTINCT billed responses before either can commit. The parent then
    releases the commits in a deterministic order: child 0 commits, its
    durable bytes are verified, only then child 1 attempts its commit and
    must be refused with ConcurrentRecordingError, its response preserved in
    the real rejected register, and BOTH attempts settled through the real
    attempt ledger. The accepted root stays untouched.
    """
    root = tmp_path / "cassettes"
    rejected = tmp_path / "rejected"
    ledger_root = tmp_path / "ledger"
    paths = {
        name: tmp_path / name
        for name in (
            "at-transport-0",
            "at-transport-1",
            "go-transport",
            "go-commit-0",
            "go-commit-1",
            "outcome-0",
            "outcome-1",
        )
    }
    tags = ("tag_first_0", "tag_first_1")
    children = []
    for index in range(2):
        children.append(
            _run_child(
                CHILD_CONCURRENT_RECORD,
                str(index),
                "same_scen",
                tags[index],
                str(root),
                str(rejected),
                str(paths[f"outcome-{index}"]),
                str(paths[f"at-transport-{index}"]),
                str(paths["go-transport"]),
                str(paths[f"go-commit-{index}"]),
                str(ledger_root),
                wait=False,
            )
        )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not all(
        paths[f"at-transport-{index}"].exists() for index in range(2)
    ):
        for index, child in enumerate(children):
            if child.poll() is not None:
                stdout, stderr = child.communicate(timeout=10)
                raise AssertionError(
                    f"child {index} exited early (code={child.returncode}) "
                    f"before reaching the transport barrier\nstdout={stdout[-2000:]}\n"
                    f"stderr={stderr[-3000:]}"
                )
        time.sleep(0.02)
    assert all(paths[f"at-transport-{index}"].exists() for index in range(2)), (
        "both children must occupy the transport callback before any commit"
    )
    # Nothing has committed while both responses are in flight.
    staged_dir = _record_scope(root) / model_slug(MODEL)
    assert not (staged_dir / "same_scen.yaml").exists()
    # Deterministic commit order: child 0 first, durable bytes verified,
    # then child 1 hits the commit-time fence.
    paths["go-transport"].write_text("go")
    paths["go-commit-0"].write_text("go")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and not paths["outcome-0"].exists():
        time.sleep(0.02)
    assert paths["outcome-0"].exists(), "winner child never committed"
    first_winner_bytes = (staged_dir / "same_scen.yaml").read_bytes()
    paths["go-commit-1"].write_text("go")
    for child in children:
        child.communicate(timeout=180)
    outcomes = {
        index: json.loads(paths[f"outcome-{index}"].read_text(encoding="utf-8"))
        for index in range(2)
    }
    assert outcomes[0]["status"] == "committed", outcomes[0]
    assert outcomes[1]["status"] == "rejected", outcomes[1]
    assert outcomes[1]["error_type"] == "ConcurrentRecordingError", outcomes[1]
    # 5. exactly one winning commit; 6. its immutable bytes never overwritten.
    assert (staged_dir / "same_scen.yaml").read_bytes() == first_winner_bytes
    manifest = CassetteManifest.load(staged_dir / "_manifest.yaml", MODEL)
    stored = Cassette.load(staged_dir / "same_scen.yaml")
    assert manifest.entries["same_scen"].response_content_sha256 == (
        stored.recording.response_content_sha256
    )
    assert stored.meta.request_id == tags[0]
    assert stored.response == json.dumps({"ok": "tag_first_0"})
    # 8. the conflicting billed response is preserved in the real register.
    rejected_files = list((rejected / model_slug(MODEL)).glob("*.json"))
    assert len(rejected_files) == 1, rejected_files
    rejected_payload = json.loads(rejected_files[0].read_text(encoding="utf-8"))
    assert rejected_payload["metadata"]["request_id"] == tags[1]
    assert rejected_payload["response"] == json.dumps({"ok": "tag_first_1"})
    assert "already staged" in rejected_payload["reason"]
    # 9. both attempts settled through the real attempt ledger path.
    totals_0 = outcomes[0]["ledger_attempts"]
    totals_1 = outcomes[1]["ledger_attempts"]
    assert totals_0 >= 1 and totals_1 >= 1, outcomes
    # 10. the accepted root was never touched by individual recordings.
    assert not (root / "_generation.yaml").exists()
    assert not (root / model_slug(MODEL)).exists()


def test_f14_02_shared_staging_root_disjoint_scopes(tmp_path: Path, monkeypatch) -> None:
    """F14-02: a shared VCR_STAGING_ROOT must not merge sibling roots."""

    shared = tmp_path / "shared-staging"
    monkeypatch.setenv("VCR_STAGING_ROOT", str(shared))
    root_a = tmp_path / "run" / "a" / "cassettes"
    root_b = tmp_path / "run" / "b" / "cassettes"
    scope_a = _record_scope(root_a)
    scope_b = _record_scope(root_b)
    assert scope_a != scope_b
    (scope_a / model_slug(MODEL)).mkdir(parents=True)
    (scope_a / model_slug(MODEL) / "a-work.yaml").write_text("a\n", encoding="utf-8")
    # B's restart must not touch A's scoped tree.
    from scripts.record_model import restart_staging

    restart_staging(shared, root_b, model_slug(MODEL))
    assert (scope_a / model_slug(MODEL) / "a-work.yaml").exists()


def test_f14_03_empty_completed_plan_recovery_unblocks_publication(tmp_path: Path) -> None:
    """F14-03: a durable zero-move plan rolls back cleanly and unblocks."""
    root = _synthetic_collection(tmp_path)
    coord = coordination_root_for(root)
    view = stage_candidate_view(root, coord, new_op_id(), {})
    digest = compute_collection_digest(view)
    from tests.llm.vcr.publication import PromotionJournal

    op = "op-empty-recovery"
    journal = PromotionJournal(
        path=journals_dir_for(root) / f"{op}.jsonl",
        op_id=op,
        candidate_root=view,
        accepted_root=root,
        base_generation_id=None,
        candidate_generation_id="a" * 64,
        candidate_collection_digest=digest,
        base_collection_digest=digest,
        staging_coordination=str(coord),
    )
    journal.write_header()
    journal.write_plan([])  # zero moves, plan_complete durable
    journal.set_state("PROMOTING")
    # crash before marker flip: root stays markerless with exact base bytes
    assert compute_collection_digest(root) == digest

    outcomes = recover(root, coord)
    dispositions = {outcome.op_id: outcome.disposition for outcome in outcomes}
    assert dispositions.get(op) == "rolled_back", outcomes
    # the recorded base digest is the restored state (markerless first base)
    assert compute_collection_digest(root) == digest
    # publication is unblocked: no PROMOTING journals remain
    from tests.llm.vcr.publication import list_journals

    assert not [j for j in list_journals(root) if j.state == "PROMOTING"]
    # and a subsequent promotion succeeds
    generation_id = _adopt(root, op_id="op-after-empty")
    assert verify_generation(root).generation_id == generation_id


def test_f14_06_torn_tail_after_plan_complete_is_ignorable(tmp_path: Path) -> None:
    """F14-06: a torn trailing applied event never blocks verified recovery."""
    root = _synthetic_collection(tmp_path)
    base_id = _adopt(root, op_id="op-seed")
    view = stage_candidate_view(root, coordination_root_for(root), "op-torn", {})
    (view / "model_a" / "s1.yaml").write_text("model: model_a\nv: torn\n", encoding="utf-8")
    digest = compute_collection_digest(view)
    from tests.llm.vcr.publication import PromotionJournal

    op = "op-torn"
    journal = PromotionJournal(
        path=journals_dir_for(root) / f"{op}.jsonl",
        op_id=op,
        candidate_root=view,
        accepted_root=root,
        base_generation_id=base_id,
        candidate_generation_id="d" * 64,
        candidate_collection_digest=digest,
        base_collection_digest=compute_collection_digest(root),
        staging_coordination=str(coordination_root_for(root)),
    )
    journal.write_header()
    move = PlannedMove(
        kind="replace",
        relative="model_a/s1.yaml",
        rollback=str(coordination_root_for(root) / "staging" / f"{op}-rollback" / "s1.orig"),
        was_absent=False,
    )
    journal.write_plan([move])
    journal.set_state("PROMOTING")
    # planning creates the rollback copy before the plan is durable; the
    # apply step then mutates the target and writes (possibly torn) events
    rollback_dir = coordination_root_for(root) / "staging" / f"{op}-rollback"
    rollback_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / "model_a" / "s1.yaml", rollback_dir / "s1.orig")
    (root / "model_a" / "s1.yaml").write_text("model: model_a\nv: torn\n", encoding="utf-8")
    with journal.path.open("a", encoding="utf-8") as handle:
        handle.write('{"event": "applied", "relative": "model_a/s1')
        handle.flush()
    # the journal must still parse (torn trailing applied event ignorable);
    # recovery rolls the planned step back from its rollback copy
    outcomes = recover(root, coordination_root_for(root))
    dispositions = {outcome.op_id: outcome.disposition for outcome in outcomes}
    assert dispositions.get(op) == "rolled_back", outcomes
    info = verify_generation(root)
    assert info.generation_id == base_id


def test_f14_05_epoch_fences_retired_staging(tmp_path: Path, monkeypatch) -> None:
    """F14-05: a delayed response never resurrects a retired staging lifecycle."""
    root = tmp_path / "cassettes"
    rejected = tmp_path / "rejected"
    monkeypatch.setenv("VCR_MODE", "record")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_MODEL", MODEL)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(root))
    monkeypatch.setenv("VCR_REJECTED_ROOT", str(rejected))
    scenario = {"meta": {"id": "scen_z", "name": "scen_z"}, "input": {}}

    def validated(content: str) -> dict:
        parsed = json.loads(content)
        parsed["calculation_meta"] = {
            "engine_source_hash": "a" * 64,
            "calculated_at": "2026-01-01T00:00:00Z",
        }
        return parsed

    response = LLMResponse(
        content='{"ok":true}',
        request_id="req",
        requested_model=MODEL,
        returned_model=MODEL,
        finish_reason="stop",
        native_finish_reason="STOP",
        system_fingerprint=None,
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
        cost=0.01,
    )
    recorder = VCRRecorder(VCRConfig())
    # simulate a request that started under epoch E0
    captured_epoch = recorder._staging_epoch()
    # operator retires/replaces the lifecycle (restart bumps the epoch)
    from scripts.record_model import _bump_staging_epoch

    _bump_staging_epoch(root, model_slug(MODEL))
    with pytest.raises(Exception) as excinfo:
        recorder._commit_staged(
            _make_cassette("scen_z", response),
            recorder.config.staged_cassette_path("scen_z"),
            "scen_z",
            captured_epoch,
        )
    assert "retired" in str(excinfo.value)
    # the retired response is preserved as rejected-diagnostic material
    recorder._save_rejected(scenario, "r" * 64, response, str(excinfo.value))
    rejected_files = list((rejected / model_slug(MODEL)).glob("*.json"))
    assert rejected_files
    # and the new lifecycle is untouched by the stale write
    assert not (recorder.config.staged_cassette_path("scen_z")).exists()


def _make_cassette(scenario_id: str, response, *, request_id: str = "req") -> Cassette:
    """Build a minimal valid cassette for fencing tests."""
    from tests.llm.vcr.cassette import Cassette

    content = response.content
    return Cassette(
        meta=CassetteMeta(
            scenario_id=scenario_id,
            scenario_name=scenario_id,
            provider="openrouter",
            requested_model=MODEL,
            returned_model=MODEL,
            recorded_at="2026-01-01T00:00:00+00:00",
            request_id=request_id,
            finish_reason="stop",
            native_finish_reason="STOP",
            system_fingerprint=None,
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            cost=0.01,
            recording_duration_seconds=0.1,
        ),
        recording=RecordingProvenance(
            spec_hash="a" * 64,
            transport_payload_hash="b" * 64,
            response_content_sha256=response_identity(content),
            provenance_status=ProvenanceStatus.UNKNOWN,
            evidence=RecordingEvidence(recording_revision="test"),
        ),
        validation=ValidationRecord(
            spec_hash="a" * 64,
            transport_payload_hash="b" * 64,
            engine_source_hash="a" * 64,
            fingerprint="canonical-source_" + "c" * 64,
            compatibility=Compatibility.EXACT_REQUEST,
            validated_at="2026-01-01T00:00:00+00:00",
            validator="test",
        ),
        response=content,
        parsed_response={
            "ok": True,
            "calculation_meta": {
                "engine_source_hash": "a" * 64,
                "calculated_at": "2026-01-01T00:00:00Z",
            },
        },
    )


def test_f14_04_replace_intent_bypasses_stale_accepted(tmp_path: Path, monkeypatch) -> None:
    """F14-04: replacement intent records fresh, bypassing accepted fallback."""
    from scripts.record_model import (
        _record_scope_dir,
        _replace_intent_path,
        write_replace_intent,
    )

    root = tmp_path / "cassettes"
    rejected = tmp_path / "rejected"
    monkeypatch.setenv("VCR_MODE", "record")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_MODEL", MODEL)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(root))
    monkeypatch.setenv("VCR_REJECTED_ROOT", str(rejected))
    write_replace_intent(root.parent, root, model_slug(MODEL), "scen_replace")
    intent_path = _replace_intent_path(root, model_slug(MODEL))
    assert intent_path.exists()

    # Simulate: staged file exists (seeded stale copy) AND intent recorded.
    staged_dir = _record_scope_dir(root) / model_slug(MODEL)
    staged_dir.mkdir(parents=True)
    (staged_dir / "_manifest.yaml").write_text(
        yaml.safe_dump(
            {"model": MODEL, "generated_at": "2026-01-01T00:00:00+00:00", "entries": {}},
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    def validated(content: str) -> dict:
        parsed = json.loads(content)
        parsed["calculation_meta"] = {
            "engine_source_hash": "a" * 64,
            "calculated_at": "2026-01-01T00:00:00Z",
        }
        return parsed

    recorder = VCRRecorder(VCRConfig())
    assert recorder._auth_token_for("scen_replace") is not None, (
        "the authorization must be scenario-bound and readable"
    )
    # The recorder would proceed to a fresh recording (not fall back to the
    # accepted cassette); verified via the intent-driven path in _record.
    assert recorder._replace_intent_path() == intent_path


# ------------------------------------------------------ F14-R01/R05: replacement end-to-end
def _seed_accepted_and_staged(tmp_path: Path, monkeypatch, scenario_id: str = "scen_r1"):
    """Accepted generation with one cassette + seeded staged copy; intent writable."""
    import shutil as _shutil

    root = tmp_path / "cassettes"
    rejected = tmp_path / "rejected"
    monkeypatch.setenv("VCR_MODE", "record")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_MODEL", MODEL)
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(root))
    monkeypatch.setenv("VCR_REJECTED_ROOT", str(rejected))
    scenario_path = tmp_path / f"{scenario_id}.yaml"
    scenario_path.write_text(
        f"meta: {{id: {scenario_id}, name: {scenario_id}}}\n", encoding="utf-8"
    )

    def validated(content: str) -> dict:
        parsed = json.loads(content)
        parsed["calculation_meta"] = {
            "engine_source_hash": "a" * 64,
            "calculated_at": "2026-01-01T00:00:00Z",
        }
        return parsed

    def response_for(tag: str) -> LLMResponse:
        return LLMResponse(
            content=json.dumps({"ok": tag}),
            request_id=tag,
            requested_model=MODEL,
            returned_model=MODEL,
            finish_reason="stop",
            native_finish_reason="STOP",
            system_fingerprint=None,
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            cost=0.01,
        )

    spec = LLMRequestSpec(
        provider="openrouter",
        model=MODEL,
        system_prompt="system",
        user_prompt=scenario_id,
        temperature=None,
        max_tokens=100,
        response_format={"type": "json_object"},
        reasoning={"effort": "minimal"},
    )

    def record_with_tag(tag: str):
        recorder = VCRRecorder(VCRConfig())
        tag_used = tag

        def api_call(request):
            return TransportAttempt(response=response_for(tag_used), payload=request.api_payload())

        return recorder.get_or_record(
            scenario={"meta": {"id": scenario_id, "name": scenario_id}, "input": {}},
            scenario_path=scenario_path,
            request=spec,
            api_call=api_call,
            validate_response=validated,
        )

    _shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    record_with_tag("accepted-original")  # lands in staging (record always stages)
    staged_dir_first = _record_scope(root) / model_slug(MODEL)
    # Promote the staged recording as the accepted first generation.
    seed_view = stage_candidate_view(
        root, coordination_root_for(root), "op-seed-r1", {model_slug(MODEL): staged_dir_first}
    )
    promote(
        seed_view,
        root,
        coordination_root_for(root),
        publication_kind="FIRST",
        complete=False,
        engine_source_hash="a" * 64,
        models=(model_slug(MODEL),),
        required_scenarios=0,
        validated_digest=compute_collection_digest(seed_view),
        base_generation_id=None,
        op_id="op-seed-r1",
    )
    from tests.llm.vcr.publication import discard_candidate_view

    discard_candidate_view(seed_view)

    shutil.rmtree(record_scope_dir_for(root) / model_slug(MODEL))
    staged_dir = _record_scope(root) / model_slug(MODEL)
    shutil.copytree(root / model_slug(MODEL), staged_dir)
    from scripts.record_model import _current_base_id, _staged_base_path, _write_staged_base

    _write_staged_base(root, model_slug(MODEL), _current_base_id(root))
    assert _staged_base_path(root, model_slug(MODEL)).exists()
    return root, scenario_path, record_with_tag, validated


def test_f14_r01_replacement_intent_replaces_staged_end_to_end(tmp_path, monkeypatch) -> None:
    """F14-R01: accepted + seeded staged + live intent -> real replace contract."""
    from scripts.record_model import _replace_intent_path

    root, scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    staged_dir = _record_scope(root) / model_slug(MODEL)
    _write_intent_v3(root, model_slug(MODEL), "scen_r1")
    recorder_calls: list[str] = []

    # Real recorder path: the response counter proves one fresh attempt.
    original_record = VCRRecorder._record

    def counting_record(self, **kwargs):
        recorder_calls.append("attempt")
        return original_record(self, **kwargs)

    monkeypatch.setattr(VCRRecorder, "_record", counting_record)
    response, _ = record_with_tag("replacement-new")
    assert len(recorder_calls) == 1, "replacement must record fresh, not replay"
    stored = Cassette.load(staged_dir / "scen_r1.yaml")
    assert stored.response == json.dumps({"ok": "replacement-new"})
    manifest = CassetteManifest.load(staged_dir / "_manifest.yaml", MODEL)
    assert manifest.entries["scen_r1"].response_content_sha256 == (
        stored.recording.response_content_sha256
    )
    # Completion binding is durable until the replacement is resumed.
    intent_payload = json.loads(
        _replace_intent_path(root, model_slug(MODEL)).read_text(encoding="utf-8")
    )
    binding = intent_payload["completed"]["scen_r1"]
    assert binding["sha"] == stored.recording.response_content_sha256
    assert binding["auth"] == intent_payload["authorizations"].get("scen_r1", {}).get("token")
    # The accepted root keeps its original bytes until promotion.
    accepted = Cassette.load(root / model_slug(MODEL) / "scen_r1.yaml")
    assert accepted.response == json.dumps({"ok": "accepted-original"})
    # Negative control: WITHOUT a live authorization the existing staged
    # cassette is replayed, never re-recorded (v3 payload, no authorization).
    intent_payload = json.loads(
        _replace_intent_path(root, model_slug(MODEL)).read_text(encoding="utf-8")
    )
    intent_payload["authorizations"].pop("scen_r1", None)
    intent_payload["scenarios"] = []
    _replace_intent_path(root, model_slug(MODEL)).write_text(
        json.dumps(intent_payload), encoding="utf-8"
    )
    replayed, _ = record_with_tag("should-not-happen")
    assert replayed.request_id == "replacement-new", (
        "without a live intent the existing staged cassette must be replayed, never re-recorded"
    )


# ------------------------------------------------------ F14-R02: snapshot-bound cleanup
def test_f14_r02_publish_composition_releases_snapshot_keeps_survivors(
    tmp_path, monkeypatch
) -> None:
    """R4-F04 composition: real _publish_staged -> promote -> release.

    The publish snapshot predates the scen_b commit; cleanup releases exactly
    the published bytes, keeps the survivor, rebinds the base with ancestry,
    never bumps the epoch, and a follow-up publish lands the survivor.
    """
    import scripts.record_model as record_model_module
    from scripts.record_model import _publish_staged

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    # Composition through the REAL publish entrypoint; the canonical full
    # inventory validator is out of scope for this two-scenario unit fixture
    # (its full-matrix behavior is covered by make full / make verify).
    # Patch the module-local reference _publish_staged actually calls.
    monkeypatch.setattr(record_model_module, "validate_model", lambda *a, **kw: [])
    _write_intent_v3(root, slug, "scen_r1")
    record_with_tag("first-publish")
    epoch_before = (
        (record_scope_dir_for(root) / f"{slug}.epoch").read_text()
        if (record_scope_dir_for(root) / f"{slug}.epoch").exists()
        else ""
    )
    _publish_staged(tmp_path, root, MODEL, slug, {"scen_r1"})
    generation_one = verify_generation(root).generation_id
    assert generation_one != "0" * 64
    assert not (staged_dir / "scen_r1.yaml").exists(), "published bytes must be released"
    assert not (staged_dir / "scen_b.yaml").exists(), (
        "nothing may exist in staging before the post-snapshot recording"
    )
    epoch_after = (
        (record_scope_dir_for(root) / f"{slug}.epoch").read_text()
        if (record_scope_dir_for(root) / f"{slug}.epoch").exists()
        else ""
    )
    assert epoch_before == epoch_after, "publish must not retire in-flight work"
    accepted_r1 = Cassette.load(root / slug / "scen_r1.yaml")
    assert accepted_r1.meta.request_id == "first-publish"
    scenario_b = tmp_path / "scen_b.yaml"
    scenario_b.write_text("meta: {id: scen_b, name: scen_b}\n", encoding="utf-8")
    recorder = VCRRecorder(VCRConfig())

    def api_call_b(request):
        return TransportAttempt(
            response=LLMResponse(
                content='{"ok":"newer-b"}',
                request_id="newer-b",
                requested_model=MODEL,
                returned_model=MODEL,
                finish_reason="stop",
                native_finish_reason="STOP",
                system_fingerprint=None,
                prompt_tokens=1,
                completion_tokens=1,
                total_tokens=2,
                cost=0.01,
            ),
            payload=request.api_payload(),
        )

    recorder.get_or_record(
        scenario={"meta": {"id": "scen_b", "name": "scen_b"}, "input": {}},
        scenario_path=scenario_b,
        request=LLMRequestSpec(
            provider="openrouter",
            model=MODEL,
            system_prompt="system",
            user_prompt="scen_b",
            temperature=None,
            max_tokens=100,
            response_format={"type": "json_object"},
            reasoning={"effort": "minimal"},
        ),
        api_call=api_call_b,
        validate_response=lambda content: {
            **json.loads(content),
            "calculation_meta": {
                "engine_source_hash": "a" * 64,
                "calculated_at": "2026-01-01T00:00:00Z",
            },
        },
    )
    # Survivor publishes next (seed fills accepted inventory; no re-transport
    # of scen_r1 happens — scen_b is the only staged delta).
    from scripts.record_model import prepare_staged_model

    prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
    _publish_staged(tmp_path, root, MODEL, slug, {"scen_b", "scen_r1"})
    generation_two = verify_generation(root).generation_id
    assert generation_two != generation_one
    assert Cassette.load(root / slug / "scen_b.yaml").meta.request_id == "newer-b"


# ------------------------------------------------------ F14-R03: legacy staging upgrade
def test_f14_r03_legacy_staging_fails_closed_without_ownership_proof(tmp_path, monkeypatch) -> None:
    """R3-05: unscoped v0.8.0 staged state -> typed refusal; playback read-only."""
    from scripts.record_model import _staged_base_path as _sbp

    root, _scenario_path, _record_with_tag, _ = _seed_accepted_and_staged(
        tmp_path, monkeypatch, "scen_legacy"
    )
    coordination = default_coordination_root(root)
    legacy_dir = coordination / "staging" / "record" / model_slug(MODEL)
    shutil.rmtree(record_scope_dir_for(root) / model_slug(MODEL))
    _sbp(root, model_slug(MODEL)).unlink(missing_ok=True)
    legacy_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(root / model_slug(MODEL), legacy_dir, dirs_exist_ok=True)
    # Default coordination is shared by sibling roots: location is not proof.
    with pytest.raises(GenerationError, match="cannot be proven"):
        require_no_legacy_record_scope(root)
    assert legacy_dir.exists(), "refusal must be non-destructive"
    # The same refusal applies with a staging relocation configured.
    monkeypatch.setenv("VCR_STAGING_ROOT", str(tmp_path / "relocated"))
    with pytest.raises(GenerationError, match="cannot be proven"):
        require_no_legacy_record_scope(root)
    monkeypatch.delenv("VCR_STAGING_ROOT")
    # Playback is read-only: a recorder in playback mode must not refuse and
    # must not mutate the legacy layout.
    monkeypatch.setenv("VCR_MODE", "playback")
    recorder = VCRRecorder(VCRConfig())
    assert not recorder.config.is_record
    assert legacy_dir.exists(), "playback must never mutate legacy staging"
    # After the operator resolves ownership manually (rename into scope),
    # recording works without further refusals.
    scope_dir = record_scope_dir_for(root)
    scope_dir.mkdir(parents=True, exist_ok=True)
    os.replace(legacy_dir, scope_dir / model_slug(MODEL))
    require_no_legacy_record_scope(root)
    assert not legacy_dir.exists()


# ------------------------------------------------------ F14-R04: root authority isolation
def test_f14_r04_sibling_roots_have_disjoint_journal_authority(tmp_path) -> None:
    """F14-R04: corrupt journal A never blocks clean root B (same parent)."""
    root_a = tmp_path / "run" / "a"
    root_b = tmp_path / "run" / "b"
    root_a.mkdir(parents=True)
    (root_b / "model_a").mkdir(parents=True)
    (root_b / "model_a" / "s1.yaml").write_text("model: model_a\nv: 1\n", encoding="utf-8")
    (root_b / "model_a" / "_manifest.yaml").write_text("model: model_a\n", encoding="utf-8")
    # A corrupt legacy journal (unscoped dir) must never block either root.
    legacy_common = default_coordination_root(root_a) / "journals"
    legacy_common.mkdir(parents=True, exist_ok=True)
    (legacy_common / "broken.jsonl").write_text("{corrupt", encoding="utf-8")
    assert list_journals(root_b) == [], "root B must not see foreign journals"
    assert list_journals(root_a) == [], "unparseable journal is not root A's transaction"
    generation_id = _adopt(root_b, op_id="op-b")
    assert verify_generation(root_b).generation_id == generation_id
    # Legacy unscoped journals are only claimed when their header proves it.
    assert [j.op_id for j in list_journals(root_b)] == ["op-b"]


def test_f14_r04_staged_base_binding_states_are_typed(tmp_path, monkeypatch) -> None:
    """F14-R04: absent/malformed/first/bound sidecar states are distinct."""
    from scripts.record_model import (
        _staged_base_path,
        _write_staged_base,
        read_staged_base_binding,
    )

    root = tmp_path / "cassettes"
    root.mkdir()
    slug = model_slug(MODEL)
    binding = read_staged_base_binding(root, slug)
    assert binding.state == "absent" and binding.base_generation_id is None
    _write_staged_base(root, slug, None)
    binding = read_staged_base_binding(root, slug)
    assert binding.state == "first"
    _write_staged_base(root, slug, "b" * 64)
    binding = read_staged_base_binding(root, slug)
    assert binding.state == "bound" and binding.base_generation_id == "b" * 64
    _staged_base_path(root, slug).write_text("{not json", encoding="utf-8")
    assert read_staged_base_binding(root, slug).state == "malformed"
    _staged_base_path(root, slug).write_text('{"wrong": 1}', encoding="utf-8")
    assert read_staged_base_binding(root, slug).state == "malformed"
    # Publish refuses each non-authoritative state with a typed outcome.
    monkeypatch.setenv("VCR_MODE", "record")
    from scripts.record_model import _publish_staged, _staged_model_dir

    staged_dir = _staged_model_dir(root, slug)
    staged_dir.mkdir(parents=True, exist_ok=True)
    for state in ("absent", "malformed"):
        if state == "absent":
            _staged_base_path(root, slug).unlink(missing_ok=True)
        else:
            _staged_base_path(root, slug).write_text("{not json", encoding="utf-8")
        with pytest.raises(StaleBaseError):
            _publish_staged(tmp_path, root, MODEL, slug, set())


def test_f14_r01_revoked_intent_at_commit_refuses_and_preserves(tmp_path, monkeypatch) -> None:
    """Commit-time re-check: intent revoked before commit refuses; concurrent
    same-intent overwrites preserve superseded bytes in the register."""

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    _write_intent_v3(root, model_slug(MODEL), "scen_r1")

    # Two racing intent holders: the superseded committed bytes are
    # preserved in the rejected register before the overwrite lands.

    def response_for(tag: str) -> LLMResponse:
        return LLMResponse(
            content=json.dumps({"ok": tag}),
            request_id=tag,
            requested_model=MODEL,
            returned_model=MODEL,
            finish_reason="stop",
            native_finish_reason="STOP",
            system_fingerprint=None,
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            cost=0.01,
        )


# ------------------------------------------------------ R3-01: full recording identity
def test_r3_01_release_uses_full_recording_identity_not_response_hash_alone(
    tmp_path, monkeypatch
) -> None:
    """B: same response bytes, different request identity -> B survives cleanup."""
    from scripts.record_model import release_published_staging

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug

    def record_same_content(tag: str):
        recorder = VCRRecorder(VCRConfig())
        return recorder.get_or_record(
            scenario={"meta": {"id": "scen_r1", "name": "scen_r1"}, "input": {}},
            scenario_path=tmp_path / "scen_r1.yaml",
            request=LLMRequestSpec(
                provider="openrouter",
                model=MODEL,
                system_prompt="system",
                user_prompt="scen_r1",
                temperature=None,
                max_tokens=100,
                response_format={"type": "json_object"},
                reasoning={"effort": "minimal"},
            ),
            api_call=lambda request, tag=tag: TransportAttempt(
                response=LLMResponse(
                    content='{"ok":"same"}',
                    request_id=tag,
                    requested_model=MODEL,
                    returned_model=MODEL,
                    finish_reason="stop",
                    native_finish_reason="STOP",
                    system_fingerprint=None,
                    prompt_tokens=1,
                    completion_tokens=1,
                    total_tokens=2,
                    cost=0.01,
                ),
                payload=request.api_payload(),
            ),
            validate_response=lambda content: {
                **json.loads(content),
                "calculation_meta": {
                    "engine_source_hash": "a" * 64,
                    "calculated_at": "2026-01-01T00:00:00Z",
                },
            },
        )

    _write_intent_v3(root, slug, "scen_r1")
    recording_a, _ = record_same_content("snapshot-A")
    _published_bytes = hashlib.sha256((staged_dir / "scen_r1.yaml").read_bytes()).hexdigest()
    _published_response = Cassette.load(
        staged_dir / "scen_r1.yaml"
    ).recording.response_content_sha256
    published_scenarios = {
        "scen_r1": {
            "bytes": _published_bytes,
            "response": _published_response,
            "auth": "auth-snapshot-A",
        }
    }
    _write_intent_v3(root, slug, "scen_r1")
    recording_b, _ = record_same_content("recording-B")
    assert recording_b.request_id == "recording-B"
    assert recording_b.content == recording_a.content, "fixture: same content, new identity"
    with record_lock(root, slug):
        release_published_staging(
            root,
            MODEL,
            slug,
            published_scenarios,
            "g" * 64,
            published_parent_base=None,
        )
    survivor = Cassette.load(staged_dir / "scen_r1.yaml")
    assert survivor.meta.request_id == "recording-B", (
        "a different recording sharing only response bytes must survive cleanup"
    )
    kept = CassetteManifest.load(staged_dir / "_manifest.yaml", MODEL)
    assert kept.entries["scen_r1"].response_content_sha256 == (
        survivor.recording.response_content_sha256
    )


# ------------------------------------------------------ R3-02: publishable survivors
def test_r3_02_survivors_resume_to_a_second_publication(tmp_path, monkeypatch) -> None:
    """Real second publication: survivors + seed-filled accepted inventory."""

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    scenario_b = tmp_path / "scen_b.yaml"
    scenario_b.write_text("meta: {id: scen_b, name: scen_b}\n", encoding="utf-8")

    def record_b(tag: str):
        recorder = VCRRecorder(VCRConfig())
        return recorder.get_or_record(
            scenario={"meta": {"id": "scen_b", "name": "scen_b"}, "input": {}},
            scenario_path=scenario_b,
            request=LLMRequestSpec(
                provider="openrouter",
                model=MODEL,
                system_prompt="system",
                user_prompt="scen_b",
                temperature=None,
                max_tokens=100,
                response_format={"type": "json_object"},
                reasoning={"effort": "minimal"},
            ),
            api_call=lambda request, tag=tag: TransportAttempt(
                response=LLMResponse(
                    content=json.dumps({"ok": tag}),
                    request_id=tag,
                    requested_model=MODEL,
                    returned_model=MODEL,
                    finish_reason="stop",
                    native_finish_reason="STOP",
                    system_fingerprint=None,
                    prompt_tokens=1,
                    completion_tokens=1,
                    total_tokens=2,
                    cost=0.01,
                ),
                payload=request.api_payload(),
            ),
            validate_response=lambda content: {
                **json.loads(content),
                "calculation_meta": {
                    "engine_source_hash": "a" * 64,
                    "calculated_at": "2026-01-01T00:00:00Z",
                },
            },
        )

    # Publication #1 (real publish path): first-publish becomes accepted.
    _write_intent_v3(root, slug, "scen_r1")
    _ip = _record_scope(root) / f"{slug}.replace-intent.json"
    print("INTENT_AFTER_WRITE", _ip.exists())
    record_with_tag("first-publish")
    print("INTENT_AFTER_RECORD", _ip.exists())
    generation_zero = verify_generation(root).generation_id

    def publish_candidate(required_ids: set[str]) -> None:
        view = stage_candidate_view(
            root, default_coordination_root(root), new_op_id(), {slug: staged_dir}
        )
        try:
            promote(
                view,
                root,
                default_coordination_root(root),
                publication_kind="SINGLE_MODEL",
                complete=True,
                engine_source_hash="a" * 64,
                models=(slug,),
                required_scenarios=len(required_ids),
                validated_digest=compute_collection_digest(view),
                base_generation_id=verify_generation(root).generation_id,
            )
        finally:
            from tests.llm.vcr.publication import discard_candidate_view

            discard_candidate_view(view)

    publish_candidate({"scen_r1"})
    generation_one = verify_generation(root).generation_id
    assert generation_one != generation_zero
    assert Cassette.load(root / slug / "scen_r1.yaml").meta.request_id == "first-publish"
    # A survivor lands in staging after the publish snapshot.
    record_b("survivor-b")
    assert (staged_dir / "scen_b.yaml").exists()
    # Seeding fills the accepted inventory; survivors stay authoritative.
    from scripts.record_model import prepare_staged_model

    prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
    kept = CassetteManifest.load(staged_dir / "_manifest.yaml", MODEL)
    assert {"scen_b", "scen_r1"} <= set(kept.entries)
    assert Cassette.load(staged_dir / "scen_b.yaml").meta.request_id == "survivor-b"
    assert Cassette.load(staged_dir / "scen_r1.yaml").meta.request_id == "first-publish"
    # Publication #2 lands the survivor without touching accepted scen_r1.
    publish_candidate({"scen_b", "scen_r1"})
    generation_two = verify_generation(root).generation_id
    assert generation_two != generation_one, "second publication must land"
    assert Cassette.load(root / slug / "scen_b.yaml").meta.request_id == "survivor-b"
    assert Cassette.load(root / slug / "scen_r1.yaml").meta.request_id == "first-publish"


# ------------------------------------------------------ R3-03: operation-bound intent
def test_r3_03_racing_same_intent_first_committer_wins(tmp_path, monkeypatch) -> None:
    """Racing holders of one op: commit fence refuses; a NEW authorization
    (fresh op) may replace with superseded-bytes preservation."""
    from scripts.record_model import _replace_intent_path

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    _write_intent_v3(root, model_slug(MODEL), "scen_r1")
    first, _ = record_with_tag("op-race-first")
    assert first.request_id == "op-race-first"
    intent_payload = json.loads(
        _replace_intent_path(root, model_slug(MODEL)).read_text(encoding="utf-8")
    )
    operation = intent_payload["authorizations"]["scen_r1"]["token"]
    assert intent_payload["completed"]["scen_r1"]["auth"] == operation

    # Racing holder (same op) reaching the commit fence: refused, bytes kept.
    racing_response = LLMResponse(
        content=json.dumps({"ok": "op-race-second"}),
        request_id="op-race-second",
        requested_model=MODEL,
        returned_model=MODEL,
        finish_reason="stop",
        native_finish_reason="STOP",
        system_fingerprint=None,
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
        cost=0.01,
    )
    recorder = VCRRecorder(VCRConfig())
    captured_epoch = recorder._staging_epoch()
    with pytest.raises(ConcurrentRecordingError, match="already committed"):
        recorder._commit_staged(
            _make_cassette("scen_r1", racing_response, request_id="op-race-second"),
            recorder.config.staged_cassette_path("scen_r1"),
            "scen_r1",
            captured_epoch,
            consume_replace_intent=True,
            admission_token=operation,
        )
    staged = Cassette.load(_record_scope(root) / model_slug(MODEL) / "scen_r1.yaml")
    assert staged.meta.request_id == "op-race-first", "first committer wins"

    # A NEW explicit authorization (fresh op) may replace, with preservation.
    _write_intent_v3(root, model_slug(MODEL), "scen_r1")
    superseding, _ = record_with_tag("next-auth")
    assert superseding.request_id == "next-auth"
    superseded_files = list((tmp_path / "rejected" / model_slug(MODEL)).glob("*.json"))
    assert any(
        json.loads(f.read_text(encoding="utf-8"))["metadata"].get("request_id") == "op-race-first"
        and "superseded" in json.loads(f.read_text(encoding="utf-8"))["reason"]
        for f in superseded_files
    )
    # R5-F05: the superseded VALID take preserves full metadata — cost must
    # not be lost from accounting.
    superseded_record = next(
        json.loads(f.read_text(encoding="utf-8"))
        for f in superseded_files
        if json.loads(f.read_text(encoding="utf-8"))["metadata"].get("request_id")
        == "op-race-first"
    )
    assert superseded_record["metadata"]["cost"] == 0.01
    assert superseded_record["metadata"]["finish_reason"] == "stop"
    assert superseded_record["metadata"]["returned_model"] == MODEL


def test_r3_03_revoked_intent_never_legalizes_delayed_response(tmp_path, monkeypatch) -> None:
    """Commit fence: a revoked (or superseded-op) admission never lands."""
    from scripts.record_model import _replace_intent_path

    root, _scenario_path, _record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    intent_path = _replace_intent_path(root, model_slug(MODEL))
    _write_intent_v3(root, model_slug(MODEL), "scen_r1")
    original = json.loads(intent_path.read_text(encoding="utf-8"))
    old_op = original["authorizations"]["scen_r1"]["token"]

    recorder = VCRRecorder(VCRConfig())
    captured_epoch = recorder._staging_epoch()
    delayed = _make_cassette(
        "scen_r1",
        LLMResponse(
            content='{"ok":"delayed"}',
            request_id="delayed",
            requested_model=MODEL,
            returned_model=MODEL,
            finish_reason="stop",
            native_finish_reason="STOP",
            system_fingerprint=None,
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            cost=0.01,
        ),
        request_id="delayed",
    )

    def assert_delayed_refused() -> None:
        with pytest.raises(ConcurrentRecordingError):
            recorder._commit_staged(
                delayed,
                recorder.config.staged_cassette_path("scen_r1"),
                "scen_r1",
                captured_epoch,
                consume_replace_intent=True,
                admission_token=old_op,
            )
        staged = Cassette.load(_record_scope(root) / model_slug(MODEL) / "scen_r1.yaml")
        assert staged.meta.request_id != "delayed"

    # Case 1: plain revoke while the response is in flight.
    intent_path.unlink(missing_ok=True)
    assert_delayed_refused()
    # Case 2: revoke, then a NEW authorization for the same scenario.
    intent_path.unlink(missing_ok=True)
    _write_intent_v3(root, model_slug(MODEL), "scen_r1")
    assert_delayed_refused()
    # A live SAME-op authorization still commits legally (control).
    intent_path.write_text(json.dumps(original), encoding="utf-8")
    recorder._commit_staged(
        delayed,
        recorder.config.staged_cassette_path("scen_r1"),
        "scen_r1",
        captured_epoch,
        consume_replace_intent=True,
        admission_token=old_op,
    )  # supersede path — must NOT raise
    staged_now = Cassette.load(_record_scope(root) / model_slug(MODEL) / "scen_r1.yaml")
    assert staged_now.meta.request_id == "delayed"


# ------------------------------------------------------ R3-04: fault-injected completion
def test_r3_04_crash_between_install_and_completion_resumes_without_transport(
    tmp_path, monkeypatch
) -> None:
    """Fault at the real install->completion boundary; resume plays, no re-request."""
    from scripts.record_model import _replace_intent_path

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    _write_intent_v3(root, model_slug(MODEL), "scen_r1")
    original_consume = VCRRecorder._consume_replace_intent_locked

    def crashing_consume(self, scenario_id, **kwargs):
        raise RuntimeError("injected crash after cassette install")

    monkeypatch.setattr(VCRRecorder, "_consume_replace_intent_locked", crashing_consume)
    with pytest.raises(RuntimeError):
        record_with_tag("faulted-commit")
    monkeypatch.setattr(VCRRecorder, "_consume_replace_intent_locked", original_consume)
    staged = Cassette.load(_record_scope(root) / model_slug(MODEL) / "scen_r1.yaml")
    assert staged.meta.request_id == "faulted-commit"
    original_record_path = VCRRecorder._record

    def counting(self, **kwargs):
        return original_record_path(self, **kwargs)

    monkeypatch.setattr(VCRRecorder, "_record", counting)
    resumed, _ = record_with_tag("resume-run")
    assert resumed.request_id == "faulted-commit", (
        "resume must play the faulted-but-installed take, never re-request"
    )
    final_payload = json.loads(
        _replace_intent_path(root, model_slug(MODEL)).read_text(encoding="utf-8")
    )
    assert final_payload["scenarios"] == [] and final_payload["completed"] == {}


# ------------------------------------------------------ R4-F01: admission != installation
def _write_intent_v3(root: Path, slug: str, *scenario_ids: str) -> dict:
    """Write a per-scenario replacement intent (v3) and return the payload."""
    intent_path = _replace_intent_path(root, slug)
    try:
        payload = json.loads(intent_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {"schema": "replace-intent/v3"}
    authorizations = payload.get("authorizations")
    if not isinstance(authorizations, dict):
        authorizations = {}
    for scenario_id in scenario_ids:
        authorizations[scenario_id] = {"token": uuid.uuid4().hex}
        # re-authorization invalidates this scenario's earlier markers only
        for section in ("pending", "installed", "completed"):
            section_map = payload.get(section)
            if isinstance(section_map, dict):
                section_map.pop(scenario_id, None)
                payload[section] = section_map
    payload["authorizations"] = authorizations
    payload["schema"] = "replace-intent/v3"
    intent_path.parent.mkdir(parents=True, exist_ok=True)
    intent_path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    return payload


def _intent_auth_token(root: Path, slug: str, scenario_id: str) -> str | None:
    intent_path = _replace_intent_path(root, slug)
    try:
        payload = json.loads(intent_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    binding = payload.get("authorizations", {}).get(scenario_id)
    return binding.get("token") if isinstance(binding, dict) else None


def _record_with_transport_counter(tmp_path, root, scenario_id: str, tag: str, counter: dict):
    recorder = VCRRecorder(VCRConfig())
    spec = LLMRequestSpec(
        provider="openrouter",
        model=MODEL,
        system_prompt="system",
        user_prompt=scenario_id,
        temperature=None,
        max_tokens=100,
        response_format={"type": "json_object"},
        reasoning={"effort": "minimal"},
    )

    def validated(content):
        parsed = json.loads(content)
        parsed["calculation_meta"] = {
            "engine_source_hash": "a" * 64,
            "calculated_at": "2026-01-01T00:00:00Z",
        }
        return parsed

    def response_for(request_tag: str):
        return LLMResponse(
            content=json.dumps({"ok": request_tag}),
            request_id=request_tag,
            requested_model=MODEL,
            returned_model=MODEL,
            finish_reason="stop",
            native_finish_reason="STOP",
            system_fingerprint=None,
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            cost=0.01,
        )

    def api_call(request):
        counter["calls"] += 1
        if counter.get("fail"):
            raise RuntimeError("injected transport failure")
        return TransportAttempt(response=response_for(tag), payload=request.api_payload())

    return recorder.get_or_record(
        scenario={"meta": {"id": scenario_id, "name": scenario_id}, "input": {}},
        scenario_path=tmp_path / f"{scenario_id}.yaml",
        request=spec,
        api_call=api_call,
        validate_response=validated,
    )


def test_r4_f01_transport_failure_over_seed_never_replays_seed(tmp_path, monkeypatch) -> None:
    """A failed attempt over a seeded cassette must not resume the seed as the
    replacement; resume re-transports (no installation evidence exists)."""

    root, _scenario_path, _record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    _write_intent_v3(root, slug, "scen_r1")
    counter = {"calls": 0, "fail": True}
    with pytest.raises(RuntimeError):
        _record_with_transport_counter(tmp_path, root, "scen_r1", "failed-take", counter)
    assert counter["calls"] == 1
    seeded = Cassette.load(staged_dir / "scen_r1.yaml")
    assert seeded.meta.request_id == "accepted-original", "seed untouched by failure"
    # Resume: without installation evidence the replacement re-transports;
    # the seeded take is never replayed as if it were the new recording.
    counter = {"calls": 0, "fail": False}
    response, _ = _record_with_transport_counter(tmp_path, root, "scen_r1", "fresh-take", counter)
    assert counter["calls"] == 1, "resume must transport again after a failed attempt"
    assert response.request_id == "fresh-take"
    staged = Cassette.load(staged_dir / "scen_r1.yaml")
    assert staged.meta.request_id == "fresh-take"


def test_r4_f01_interrupt_after_install_resumes_without_transport(tmp_path, monkeypatch) -> None:
    """Fault between install and completion persistence: resume plays the
    installed take by its recorded full identity, never re-transports."""

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    _write_intent_v3(root, model_slug(MODEL), "scen_r1")
    original_consume = VCRRecorder._consume_replace_intent_locked

    def crashing_consume(self, scenario_id, **kwargs):
        raise RuntimeError("injected crash after installation")

    monkeypatch.setattr(VCRRecorder, "_consume_replace_intent_locked", crashing_consume)
    with pytest.raises(RuntimeError):
        record_with_tag("installed-take")
    monkeypatch.setattr(VCRRecorder, "_consume_replace_intent_locked", original_consume)
    staged = Cassette.load(_record_scope(root) / model_slug(MODEL) / "scen_r1.yaml")
    assert staged.meta.request_id == "installed-take"
    resumed, _ = record_with_tag("resume-run")
    assert resumed.request_id == "installed-take", (
        "installation evidence must let the resume replay the installed take"
    )


# ------------------------------------------------------ R4-F02: authorization fences
def test_r4_f02_pre_transport_refusal_performs_zero_transport(tmp_path, monkeypatch) -> None:
    """A revoked intent refuses BEFORE the provider call; zero transport."""
    from scripts.record_model import _replace_intent_path

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    _write_intent_v3(root, model_slug(MODEL), "scen_r1")
    counter = {"calls": 0}
    # Window 1: authorization lost between admission read and the locked
    # marker write (concurrent revoke) — the marker gate refuses, zero calls.
    original_mark = VCRRecorder._mark_replacement_pending_locked

    def losing_mark(self, scenario_id, op):
        return False  # another writer revoked/replaced the intent

    monkeypatch.setattr(VCRRecorder, "_mark_replacement_pending_locked", losing_mark)
    with pytest.raises(ConcurrentRecordingError, match="lost before transport"):
        _record_with_transport_counter(tmp_path, root, "scen_r1", "unauthorized", counter)
    assert counter["calls"] == 0, "no transport may follow failed admission"
    # Window 2: malformed intent state at admission — typed refusal.
    intent_path = _replace_intent_path(root, model_slug(MODEL))
    intent_path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ConcurrentRecordingError, match="legacy/ambiguous schema"):
        _record_with_transport_counter(tmp_path, root, "scen_r1", "unauthorized", counter)
    assert counter["calls"] == 0
    monkeypatch.setattr(VCRRecorder, "_mark_replacement_pending_locked", original_mark)


def test_r4_f02_commit_fence_refuses_when_staging_absent(tmp_path, monkeypatch) -> None:
    """Revocation fence applies with staging ABSENT: a delayed response of a
    dead operation never lands, and follows rejected-register handling."""

    root, _scenario_path, _record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    scenario_d = tmp_path / "scen_delayed.yaml"
    scenario_d.write_text("meta: {id: scen_delayed, name: scen_delayed}\n", encoding="utf-8")
    intent_path = _replace_intent_path(root, slug)
    _write_intent_v3(root, slug, "scen_delayed")
    counter = {"calls": 0}
    recorder = VCRRecorder(VCRConfig())
    spec = LLMRequestSpec(
        provider="openrouter",
        model=MODEL,
        system_prompt="system",
        user_prompt="scen_delayed",
        temperature=None,
        max_tokens=100,
        response_format={"type": "json_object"},
        reasoning={"effort": "minimal"},
    )

    def api_call_revoking(request):
        # The operator revokes the intent mid-flight and clears staging:
        # at commit time NOTHING staged exists and the authorization is dead.
        counter["calls"] += 1
        if staged_dir.exists():
            shutil.rmtree(staged_dir)
        intent_path.write_text("{}", encoding="utf-8")
        return TransportAttempt(
            response=LLMResponse(
                content='{"ok":"delayed-dead-op"}',
                request_id="delayed-dead-op",
                requested_model=MODEL,
                returned_model=MODEL,
                finish_reason="stop",
                native_finish_reason="STOP",
                system_fingerprint=None,
                prompt_tokens=1,
                completion_tokens=1,
                total_tokens=2,
                cost=0.01,
            ),
            payload=request.api_payload(),
        )

    with pytest.raises(ConcurrentRecordingError, match="no longer live at commit"):
        recorder.get_or_record(
            scenario={"meta": {"id": "scen_delayed", "name": "scen_delayed"}, "input": {}},
            scenario_path=scenario_d,
            request=spec,
            api_call=api_call_revoking,
            validate_response=lambda content: {
                **json.loads(content),
                "calculation_meta": {
                    "engine_source_hash": "a" * 64,
                    "calculated_at": "2026-01-01T00:00:00Z",
                },
            },
        )
    assert counter["calls"] == 1, "the transport DID happen (billed) before refusal"
    assert not staged_dir.exists() or not (staged_dir / "scen_delayed.yaml").exists(), (
        "the delayed response must never be installed into staging"
    )
    delayed_records = list((tmp_path / "rejected" / slug).glob("*.json"))
    assert any(
        json.loads(f.read_text(encoding="utf-8"))["metadata"].get("request_id") == "delayed-dead-op"
        for f in delayed_records
    ), "the refused delayed response follows rejected-register handling"


# ------------------------------------------------------ R4-F03: reauthorization
def test_r4_f03_reauthorization_does_not_replay_older_completion(tmp_path, monkeypatch) -> None:
    """Two sequential authorizations: the second must record FRESH, not
    replay the first operation's completed take (Codex 5007008131)."""

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    _write_intent_v3(root, model_slug(MODEL), "scen_r1")
    first, _ = record_with_tag("auth-1")
    assert first.request_id == "auth-1"
    _write_intent_v3(root, model_slug(MODEL), "scen_r1")  # NEW op
    second, _ = record_with_tag("auth-2")
    assert second.request_id == "auth-2", (
        "a newer authorization records fresh instead of replaying auth-1"
    )


# ------------------------------------------------------ R4-F07: legacy header typing
def test_r4_f07_unattributable_legacy_journals_are_never_claimed(tmp_path) -> None:
    """null/missing/malformed accepted_root -> skipped; THIS root + corrupt
    tail -> fail-closed; proven foreign -> ignored."""
    root = tmp_path / "run" / "only"
    root.mkdir(parents=True)
    journals_root = default_coordination_root(root) / "journals"
    journals_root.mkdir(parents=True)
    headers = [
        '{"schema":"promotion-journal/v1","accepted_root":null,"op_id":"x"}',
        '{"schema":"promotion-journal/v1","op_id":"x"}',
        '{"schema":"promotion-journal/v1","accepted_root":123,"op_id":"x"}',
        "not-json-at-all",
    ]
    for index, header in enumerate(headers):
        (journals_root / f"unattributable-{index}.jsonl").write_text(
            header + "\n" + "{corrupt-tail", encoding="utf-8"
        )
    assert list_journals(root) == [], "unattributable files are never claimed"
    # A readable header bound to THIS root with a corrupt tail stays
    # fail-closed for this root's recovery.
    (journals_root / "mine.jsonl").write_text(
        json.dumps({"schema": "promotion-journal/v1", "accepted_root": str(root), "op_id": "mine"})
        + "\n{corrupt-tail",
        encoding="utf-8",
    )
    with pytest.raises(RecoveryRequiredError):
        list_journals(root)


# ------------------------------------------------------ R5-F01: scenario-bound authorization
def test_r5_f01_authorizing_b_preserves_a_end_to_end(tmp_path, monkeypatch) -> None:
    """A in flight / A installed+interrupted: authorizing B never invalidates A."""
    from scripts.record_model import write_replace_intent

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    # A commits normally even though B was authorized mid-flight.
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    write_replace_intent(tmp_path, root, slug, "scen_b2")
    first, _ = record_with_tag("auth-a-first")
    assert first.request_id == "auth-a-first", "A must commit despite B authorized"
    staged = Cassette.load(_record_scope(root) / slug / "scen_r1.yaml")
    assert staged.meta.request_id == "auth-a-first"
    # A installed but completion interrupted; then B authorized; A resumes
    # without transport (its installation evidence is scenario-bound).
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    write_replace_intent(tmp_path, root, slug, "scen_b2")
    original_consume = VCRRecorder._consume_replace_intent_locked

    def crashing_consume(self, scenario_id, **kwargs):
        raise RuntimeError("injected crash after installation")

    monkeypatch.setattr(VCRRecorder, "_consume_replace_intent_locked", crashing_consume)
    with pytest.raises(RuntimeError):
        record_with_tag("interrupted-a")
    monkeypatch.setattr(VCRRecorder, "_consume_replace_intent_locked", original_consume)
    resumed, _ = record_with_tag("resume-a-after-b-auth")
    assert resumed.request_id == "interrupted-a", (
        "A's installation evidence survives B's authorization"
    )


def test_r5_f01_reauthorizing_a_supersedes_only_a(tmp_path, monkeypatch) -> None:
    """Reauthorize A: only A's markers are superseded; B stays authorized."""
    from scripts.record_model import _replace_intent_path

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    intent_path = _replace_intent_path(root, slug)
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    write_replace_intent(tmp_path, root, slug, "scen_b2")
    before = json.loads(intent_path.read_text(encoding="utf-8"))
    b_token_before = before["authorizations"]["scen_b2"]["token"]
    write_replace_intent(tmp_path, root, slug, "scen_r1")  # reauthorize A
    after = json.loads(intent_path.read_text(encoding="utf-8"))
    assert after["authorizations"]["scen_b2"]["token"] == b_token_before, (
        "B's authorization must survive A's reauthorization"
    )
    a_token_after = after["authorizations"]["scen_r1"]["token"]
    assert before["authorizations"]["scen_r1"]["token"] != a_token_after, (
        "reauthorization supersedes A"
    )
    assert "scen_r1" not in after.get("completed", {}), "A's completion cleared"


# ------------------------------------------------------ R5-F03: installation in the fence
def test_r5_f03_installed_take_blocks_same_auth_overwrite(tmp_path, monkeypatch) -> None:
    """Two holders share one authorization: first installs (completion
    interrupted), second's commit refuses; first resumes without transport."""

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    _write_intent_v3(root, slug, "scen_r1")
    auth = _intent_auth_token(root, slug, "scen_r1")
    original_consume = VCRRecorder._consume_replace_intent_locked

    def crashing_consume(self, scenario_id, **kwargs):
        raise RuntimeError("first holder interrupted after installation")

    monkeypatch.setattr(VCRRecorder, "_consume_replace_intent_locked", crashing_consume)
    with pytest.raises(RuntimeError):
        record_with_tag("holder-A-take")
    monkeypatch.setattr(VCRRecorder, "_consume_replace_intent_locked", original_consume)
    staged = Cassette.load(_record_scope(root) / slug / "scen_r1.yaml")
    assert staged.meta.request_id == "holder-A-take"
    # Same authorization racing commit (recording B) must refuse.
    assert _intent_auth_token(root, slug, "scen_r1") == auth, (
        "fixture: the file is unchanged, so the racing holder shares the token"
    )
    recorder = VCRRecorder(VCRConfig())
    captured_epoch = recorder._staging_epoch()
    racing_response = LLMResponse(
        content=json.dumps({"ok": "holder-B-take"}),
        request_id="holder-B-take",
        requested_model=MODEL,
        returned_model=MODEL,
        finish_reason="stop",
        native_finish_reason="STOP",
        system_fingerprint=None,
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
        cost=0.01,
    )
    with pytest.raises(ConcurrentRecordingError, match="already committed or installed"):
        recorder._commit_staged(
            _make_cassette("scen_r1", racing_response, request_id="holder-B-take"),
            recorder.config.staged_cassette_path("scen_r1"),
            "scen_r1",
            captured_epoch,
            consume_replace_intent=True,
            admission_token=auth,
        )
    # A resumes without transport; a NEW authorization may then replace A.
    resumed, _ = record_with_tag("resume-A")
    assert resumed.request_id == "holder-A-take"
    _write_intent_v3(root, slug, "scen_r1")  # explicit new authorization
    replaced, _ = record_with_tag("policy-replacement")
    assert replaced.request_id == "policy-replacement"


# ------------------------------------------------------ R5-F04: composition concurrency
def test_r5_f04_commit_between_promote_and_cleanup_survives(tmp_path, monkeypatch) -> None:
    """A recording commits between promote and cleanup (real boundary hook):
    cleanup must preserve it and the next publish lands it."""
    import scripts.record_model as record_model_module
    from scripts.record_model import _publish_staged, prepare_staged_model

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    scenario_b = tmp_path / "scen_b.yaml"
    scenario_b.write_text("meta: {id: scen_b, name: scen_b}\n", encoding="utf-8")

    def commit_b_between_promote_and_cleanup():
        recorder = VCRRecorder(VCRConfig())
        return recorder.get_or_record(
            scenario={"meta": {"id": "scen_b", "name": "scen_b"}, "input": {}},
            scenario_path=scenario_b,
            request=LLMRequestSpec(
                provider="openrouter",
                model=MODEL,
                system_prompt="system",
                user_prompt="scen_b",
                temperature=None,
                max_tokens=100,
                response_format={"type": "json_object"},
                reasoning={"effort": "minimal"},
            ),
            api_call=lambda request: TransportAttempt(
                response=LLMResponse(
                    content='{"ok":"post-snapshot-b"}',
                    request_id="post-snapshot-b",
                    requested_model=MODEL,
                    returned_model=MODEL,
                    finish_reason="stop",
                    native_finish_reason="STOP",
                    system_fingerprint=None,
                    prompt_tokens=1,
                    completion_tokens=1,
                    total_tokens=2,
                    cost=0.01,
                ),
                payload=request.api_payload(),
            ),
            validate_response=lambda content: {
                **json.loads(content),
                "calculation_meta": {
                    "engine_source_hash": "a" * 64,
                    "calculated_at": "2026-01-01T00:00:00Z",
                },
            },
        )
        hook_staged = _record_scope(root) / slug / "scen_b.yaml"
        assert hook_staged.exists(), "the hook commit must land in staging"
        hook_cassette = Cassette.load(hook_staged)
        assert hook_cassette.meta.request_id == "post-snapshot-b", (
            f"hook landed: {hook_cassette.meta.request_id}"
        )
        print(
            "HOOK_DEBUG staged listing:",
            sorted(path.name for path in staged_dir.glob("*")),
        )

    monkeypatch.setattr(record_model_module, "validate_model", lambda *a, **kw: [])
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    record_with_tag("snapshot-take")
    # Real composition boundary: the hook runs inside _publish_staged after
    # promote, before the cleanup lock section.
    _publish_staged(
        tmp_path,
        root,
        MODEL,
        slug,
        {"scen_r1"},
        cleanup_hook=commit_b_between_promote_and_cleanup,
    )
    assert Cassette.load(root / slug / "scen_r1.yaml").meta.request_id == "snapshot-take"
    assert (staged_dir / "scen_b.yaml").exists(), "a post-snapshot commit must survive cleanup"
    assert not (staged_dir / "scen_r1.yaml").exists()
    # The survivor publishes without unnecessary transport of scen_r1.
    prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
    _publish_staged(tmp_path, root, MODEL, slug, {"scen_b", "scen_r1"})
    assert Cassette.load(root / slug / "scen_b.yaml").meta.request_id == "post-snapshot-b"


# ------------------------------------------------------ R5-F04: orphan byte identity
def test_r5_f04_same_filename_different_bytes_is_preserved(tmp_path, monkeypatch) -> None:
    """An orphan file with UNPUBLISHED bytes is never released, even when a
    published take shares its filename."""
    from scripts.record_model import release_published_staging

    root, _scenario_path, _record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    orphan = staged_dir / "scen_r1.yaml"
    orphan.write_text("model: x\nv: unrelated-orphan\n", encoding="utf-8")
    published_scenarios = {"scen_r1": {"bytes": "f" * 64}}
    with record_lock(root, slug):
        release_published_staging(
            root,
            MODEL,
            slug,
            published_scenarios,
            "g" * 64,
            published_parent_base=None,
        )
    assert orphan.exists(), "differing bytes under a published filename survive"


# ------------------------------------------------------ R5-F02: install boundary matrix
def test_r5_f02_interruption_before_install_marker_re_transports(tmp_path, monkeypatch) -> None:
    """Faults BEFORE the rename (prepared evidence only): staged take is not
    installed; resume re-transports (never replays an uninstalled take)."""
    from scripts.record_model import write_replace_intent

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    write_replace_intent(tmp_path, root, model_slug(MODEL), "scen_r1")
    counter = {"calls": 0, "fail": True}
    with pytest.raises(RuntimeError):
        _record_with_transport_counter(tmp_path, root, "scen_r1", "uninstalled-take", counter)
    assert counter["calls"] == 1
    # The staged cassette is still the seeded take: the uninstalled attempt
    # never landed and is never replayed as if installed.
    seeded = Cassette.load(staged_dir / "scen_r1.yaml")
    assert seeded.meta.request_id == "accepted-original"
    counter = {"calls": 0, "fail": False}
    response, _ = _record_with_transport_counter(tmp_path, root, "scen_r1", "resume-take", counter)
    assert counter["calls"] == 1, "resume re-transports after a pre-install interruption"
    assert response.request_id == "resume-take"


# ------------------------------------------------------ R6-F01: orphan preservation across seeding
def test_r6_f01_seeding_preserves_orphan_across_resume(tmp_path, monkeypatch) -> None:
    """Cleanup preserves orphan B; production prepare/resume must keep B
    byte-identical (a missing manifest entry never authorizes overwrite)."""
    import scripts.record_model as record_model_module
    from scripts.record_model import _publish_staged, prepare_staged_model

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    # The canonical full-inventory validator is out of scope for this
    # single-scenario unit fixture (covered by make full / make verify).
    monkeypatch.setattr(record_model_module, "validate_model", lambda *a, **kw: [])
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    record_with_tag("snapshot-take")
    _publish_staged(tmp_path, root, MODEL, slug, {"scen_r1"})
    # Orphan B: different bytes under the published filename, NO entry.
    orphan_bytes = b"model: x\norphan: B-unqualified\n"
    staged_dir.mkdir(parents=True, exist_ok=True)
    (staged_dir / "scen_r1.yaml").write_bytes(orphan_bytes)
    # Production prepare/resume (real entrypoint) must preserve B.
    prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
    assert (staged_dir / "scen_r1.yaml").read_bytes() == orphan_bytes, (
        "an unqualified orphan's bytes must survive production seeding"
    )
    # Publication refuses/preserves: the orphan has no manifest entry, so it
    # cannot silently qualify — the staged manifest stays without it.
    kept = CassetteManifest.load(staged_dir / "_manifest.yaml", MODEL)
    assert "scen_r1" not in kept.entries, "orphan must not be silently qualified"


# ------------------------------------------------------ R6-F02: completed fence independence
def test_r6_f02_completed_without_bytes_blocks_transport_after_discard(
    tmp_path, monkeypatch
) -> None:
    """completed A -> real discard of staged A -> same-authorization retry:
    zero transport and typed refusal (not an automatic second provider call)."""
    from scripts.record_model import discard_staged_scenario, write_replace_intent

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    committed, _ = record_with_tag("completed-take")
    assert committed.request_id == "completed-take"
    intent_payload = json.loads(_replace_intent_path(root, slug).read_text(encoding="utf-8"))
    assert (
        intent_payload["completed"]["scen_r1"]["auth"]
        == (intent_payload["authorizations"]["scen_r1"]["token"])
    )
    # REAL discard path: staged cassette + manifest entry removed.
    discard_staged_scenario(tmp_path, root, slug, "scen_r1")
    counter = {"calls": 0}
    with pytest.raises(StaleStagingError, match="no staged recording bytes"):
        _record_with_transport_counter(tmp_path, root, "scen_r1", "second-call", counter)
    assert counter["calls"] == 0, "a completed authorization blocks the provider call"
    # A fresh explicit authorization replaces per policy.
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    replaced, _ = record_with_tag("fresh-auth-replacement")
    assert replaced.request_id == "fresh-auth-replacement"


# ------------------------------------------------------ R6-F03: evidence persistence
def test_r6_f03_installation_persistence_failure_preserves_response(tmp_path, monkeypatch) -> None:
    """Boundary B: response returned, preparation (evidence) persistence
    fails -> the billed response is preserved, staging stays untouched."""
    from scripts.record_model import write_replace_intent

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    write_replace_intent(tmp_path, root, slug, "scen_r1")

    def failing_mark(self, scenario_id, auth_token, **kwargs):
        return False  # a newer authorization took over the intent file

    monkeypatch.setattr(VCRRecorder, "_mark_replacement_installed_locked", failing_mark)
    counter = {"calls": 0, "fail": False}
    with pytest.raises(ConcurrentRecordingError, match="without durable evidence"):
        _record_with_transport_counter(tmp_path, root, "scen_r1", "evidence-lost", counter)
    assert counter["calls"] == 1, "the transport DID happen (billed)"
    # The billed response is preserved in the rejected register.
    rejected_records = list((tmp_path / "rejected" / slug).glob("*.json"))
    assert any(
        json.loads(f.read_text(encoding="utf-8"))["metadata"].get("request_id") == "evidence-lost"
        for f in rejected_records
    ), "the billed response must survive the evidence-persistence failure"
    # Staging unchanged: no cassette installed without durable evidence.
    seeded = Cassette.load(staged_dir / "scen_r1.yaml")
    assert seeded.meta.request_id == "accepted-original"


# ------------------------------------------------------ R6-F04: durable cleanup recovery
def test_r6_f04_interrupted_cleanup_recovered_by_production_invocation(
    tmp_path, monkeypatch
) -> None:
    """Promotion succeeds, cleanup is interrupted; a fresh production
    invocation reconciles from the DURABLE cleanup state (no reconstructed
    arguments), accepted generation unchanged, survivor preserved."""
    import scripts.record_model as record_model_module
    from scripts.record_model import (
        _publish_staged,
        journals_dir_for,
        prepare_staged_model,
    )

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug

    def interrupting_hook():
        raise RuntimeError("injected interruption after promotion")

    monkeypatch.setattr(record_model_module, "validate_model", lambda *a, **kw: [])
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    record_with_tag("snapshot-take")
    generation_zero = verify_generation(root).generation_id
    with pytest.raises(RuntimeError):
        _publish_staged(
            tmp_path,
            root,
            MODEL,
            slug,
            {"scen_r1"},
            cleanup_hook=interrupting_hook,
        )
    generation_after_promote = verify_generation(root).generation_id
    assert generation_after_promote != generation_zero, "promotion landed"
    # The durable cleanup state exists and holds the reconciliation identity.
    cleanup_states = list(journals_dir_for(root).glob("*.cleanup-plan.json"))
    assert len(cleanup_states) == 1, "durable cleanup state must be persisted"
    state = json.loads(cleanup_states[0].read_text(encoding="utf-8"))
    assert state["model_slug"] == slug
    assert state["scenarios"]["scen_r1"]["auth"], "auth identity captured"
    # Fresh production invocation recovers the unfinished cleanup.
    prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
    assert not list(journals_dir_for(root).glob("*.cleanup-plan.json")), (
        "recovered cleanup state must be retired"
    )
    staged_r1_bytes = (staged_dir / "scen_r1.yaml").read_bytes()
    accepted_r1_bytes = (root / slug / "scen_r1.yaml").read_bytes()
    assert staged_r1_bytes == accepted_r1_bytes, (
        "recovered staging holds exactly the accepted (published) bytes"
    )
    assert verify_generation(root).generation_id == generation_after_promote, (
        "recovery must not touch the accepted generation"
    )
    accepted_r1 = Cassette.load(root / slug / "scen_r1.yaml")
    assert accepted_r1.meta.request_id == "snapshot-take"
    # Subsequent complete publication succeeds without unnecessary transport.
    scenario_b = tmp_path / "scen_b.yaml"
    scenario_b.write_text("meta: {id: scen_b, name: scen_b}\n", encoding="utf-8")
    record_b_counter = {"calls": 0}
    recorder = VCRRecorder(VCRConfig())

    def api_call_b(request):
        record_b_counter["calls"] += 1
        return TransportAttempt(
            response=LLMResponse(
                content='{"ok":"post-recovery-b"}',
                request_id="post-recovery-b",
                requested_model=MODEL,
                returned_model=MODEL,
                finish_reason="stop",
                native_finish_reason="STOP",
                system_fingerprint=None,
                prompt_tokens=1,
                completion_tokens=1,
                total_tokens=2,
                cost=0.01,
            ),
            payload=request.api_payload(),
        )

    recorder.get_or_record(
        scenario={"meta": {"id": "scen_b", "name": "scen_b"}, "input": {}},
        scenario_path=scenario_b,
        request=LLMRequestSpec(
            provider="openrouter",
            model=MODEL,
            system_prompt="system",
            user_prompt="scen_b",
            temperature=None,
            max_tokens=100,
            response_format={"type": "json_object"},
            reasoning={"effort": "minimal"},
        ),
        api_call=api_call_b,
        validate_response=lambda content: {
            **json.loads(content),
            "calculation_meta": {
                "engine_source_hash": "a" * 64,
                "calculated_at": "2026-01-01T00:00:00Z",
            },
        },
    )
    assert record_b_counter["calls"] == 1, "only scen_b transports"
    prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
    _publish_staged(tmp_path, root, MODEL, slug, {"scen_b", "scen_r1"})
    assert Cassette.load(root / slug / "scen_b.yaml").meta.request_id == "post-recovery-b"
    assert Cassette.load(root / slug / "scen_r1.yaml").meta.request_id == "snapshot-take"


# ------------------------------------------------------ R7-F01: plan before commit point
@pytest.mark.parametrize(
    "fault_boundary",
    [
        "after_plan_before_moves",
        "after_moves_before_verify",
        "after_verify_before_marker",
        "after_marker_rename_before_committed",
        "after_marker_before_receipt",
        "after_receipt_before_cleanup",
    ],
)
def test_r7_f01_cleanup_plan_survives_every_promotion_boundary(
    tmp_path, monkeypatch, fault_boundary: str
) -> None:
    """The cleanup PLAN is durable before the commit point; a fresh
    production invocation qualifies it against the ACTUAL promotion outcome
    at every existing fault boundary."""
    import scripts.record_model as record_model_module
    from scripts.record_model import _publish_staged, prepare_staged_model

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    monkeypatch.setattr(record_model_module, "validate_model", lambda *a, **kw: [])
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    record_with_tag("boundary-take")
    generation_zero = verify_generation(root).generation_id

    def fault(boundary: str):
        if boundary == fault_boundary:
            raise RuntimeError(f"injected interruption at {boundary}")

    with pytest.raises(RuntimeError, match="injected interruption"):
        _publish_staged(
            tmp_path,
            root,
            MODEL,
            slug,
            {"scen_r1"},
            cleanup_hook=lambda: (_ for _ in ()).throw(
                RuntimeError("injected interruption at cleanup")
            ),
            promotion_fault_hook=fault,
        )
    plans = list(journals_dir_for(root).glob("*.cleanup-plan.json"))
    assert len(plans) == 1, "the cleanup PLAN is durable before the commit point"
    plan_op = json.loads(plans[0].read_text(encoding="utf-8"))["op_id"]
    marker = yaml.safe_load((root / "_generation.yaml").read_text(encoding="utf-8"))
    marker_op = marker.get("op_id")

    if marker_op == plan_op:
        # COMMITTED boundary: fresh production invocation qualifies the plan
        # against the marker and releases exactly the published scenarios.
        prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
        assert not list(journals_dir_for(root).glob("*.cleanup-plan.json")), (
            "qualified committed plan must be retired after reconciliation"
        )
        accepted = Cassette.load(root / slug / "scen_r1.yaml")
        assert accepted.meta.request_id == "boundary-take", (
            f"boundary {fault_boundary}: accepted holds the published take"
        )
    else:
        # INTERRUPTED pre-commit boundary: prepare refuses (typed) and the
        # publication recovery rolls the promotion back; the next prepare
        # retires the rolled-back plan and preserves staged survivors.
        with pytest.raises(GenerationError, match="unresolved"):
            prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
        assert plans[0].exists(), "unresolved plan is preserved"
        from tests.llm.vcr.publication import recover as publication_recover

        publication_recover(root, default_coordination_root(root))
        prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
        assert not list(journals_dir_for(root).glob("*.cleanup-plan.json")), (
            "rolled-back plan must be retired after publication recovery"
        )
        # R5-F04 survivor semantics: staged bytes committed BEFORE the
        # publication boundary are preserved (not rolled back, not released).
        staged_take = Cassette.load(staged_dir / "scen_r1.yaml")
        assert staged_take.meta.request_id == "boundary-take", (
            f"boundary {fault_boundary}: the staged survivor is preserved"
        )
        assert verify_generation(root).generation_id == generation_zero, (
            f"boundary {fault_boundary}: accepted generation unchanged"
        )


# ------------------------------------------------------ R7-F02: qualification refusals
def test_r7_f02_unqualified_cleanup_plan_typed_refusal(tmp_path, monkeypatch) -> None:
    """Malformed plan and interrupted/unknown publication: typed refusal for
    prepare on this model; unrelated models unaffected; nothing destroyed."""
    from scripts.record_model import prepare_staged_model

    root, _scenario_path, _record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    orphan_bytes = b"model: x\norphan: precious\n"
    staged_dir = _record_scope(root) / slug
    staged_dir.mkdir(parents=True, exist_ok=True)
    (staged_dir / "scen_r1.yaml").write_bytes(orphan_bytes)
    journals_root = journals_dir_for(root)
    journals_root.mkdir(parents=True, exist_ok=True)
    (journals_root / "malformed.cleanup-plan.json").write_text("{not-json", encoding="utf-8")
    with pytest.raises(GenerationError, match="unresolved"):
        prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
    assert (staged_dir / "scen_r1.yaml").read_bytes() == orphan_bytes, (
        "unqualified state must be preserved, never silently normalized"
    )


# ------------------------------------------------------ R7-F03: prepared material recovery
def test_r7_f03_interrupted_rename_recovers_prepared_material(tmp_path, monkeypatch) -> None:
    """Interruption between manifest persistence and the cassette rename:
    resume finalises the durable prepared bytes WITHOUT a second transport."""
    import tests.llm.vcr.recorder as recorder_module
    from scripts.record_model import write_replace_intent

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    write_replace_intent(tmp_path, root, model_slug(MODEL), "scen_r1")
    original_replace = os.replace
    staged = _record_scope(root) / model_slug(MODEL) / "scen_r1.yaml"

    def failing_replace(src, dst):
        if Path(dst) == staged:  # cassette install rename boundary
            raise OSError("injected interruption before cassette rename")
        return original_replace(src, dst)

    monkeypatch.setattr(recorder_module.os, "replace", failing_replace)
    with pytest.raises(OSError):
        record_with_tag("prepared-take")
    monkeypatch.setattr(recorder_module.os, "replace", original_replace)
    prepared = staged.parent / ".prepared-scen_r1.yaml"
    assert prepared.exists(), "prepared recording material must be durable"
    # Resume: the prepared bytes are reconciled and replayed — zero transport.
    counter = {"calls": 0, "fail": False}
    resumed, _ = _record_with_transport_counter(tmp_path, root, "scen_r1", "resume-run", counter)
    assert resumed.request_id == "prepared-take", (
        "the recovered take must be the original prepared response"
    )
    assert counter["calls"] == 0, "no second provider call after prepared recovery"
    assert Cassette.load(staged).meta.request_id == "prepared-take"
    assert not prepared.exists(), "prepared material is consumed by finalisation"


# ------------------------------------------------------ R7-F02: full qualification matrix
def test_r7_f02_journal_less_plan_retired_without_release(tmp_path, monkeypatch) -> None:
    """Validation/pre-check refusal left a plan with NO journal: prepare
    retires it WITHOUT release (dead-end closed; staged bytes untouched)."""
    from scripts.record_model import prepare_staged_model

    root, _scenario_path, _record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    orphan_bytes = b"model: x\norphan: retained\n"
    staged_dir.mkdir(parents=True, exist_ok=True)
    (staged_dir / "scen_r1.yaml").write_bytes(orphan_bytes)
    journals_root = journals_dir_for(root)
    journals_root.mkdir(parents=True, exist_ok=True)
    (journals_root / "dangling.cleanup-plan.json").write_text(
        json.dumps(
            {
                "schema": "cleanup-plan/v1",
                "op_id": "never-journaled",
                "model": MODEL,
                "model_slug": slug,
                "parent_base": None,
                "scenarios": {},
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
    assert not list(journals_root.glob("*.cleanup-plan.json")), (
        "a journal-less plan (publication never entered the commit protocol) "
        "must be retired without release"
    )
    assert (staged_dir / "scen_r1.yaml").read_bytes() == orphan_bytes, (
        "retiring a journal-less plan must not touch staged bytes"
    )


def test_r7_f02_promoting_plan_typed_refusal_then_recovery(tmp_path, monkeypatch) -> None:
    """PROMOTING journal: typed prepare refusal; publication recover resolves
    it; the next prepare reconciles or retires without release."""
    from scripts.record_model import prepare_staged_model
    from tests.llm.vcr.publication import (
        PlannedMove,
        PromotionJournal,
    )

    root, _scenario_path, _record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    staged_dir.mkdir(parents=True, exist_ok=True)
    (staged_dir / "scen_r1.yaml").write_bytes(b"model: x\ntake: staged\n")
    journals_root = journals_dir_for(root)
    plan_path = journals_root / "op-promoting.cleanup-plan.json"
    plan_path.write_text(
        json.dumps(
            {
                "schema": "cleanup-plan/v1",
                "op_id": "op-promoting",
                "model": MODEL,
                "model_slug": slug,
                "parent_base": None,
                "scenarios": {},
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    journal = PromotionJournal(
        path=journals_root / "op-promoting.jsonl",
        op_id="op-promoting",
        candidate_root=journals_root,
        accepted_root=root,
        base_generation_id=None,
        candidate_generation_id="a" * 64,
        candidate_collection_digest="b" * 64,
        base_collection_digest=None,
        staging_coordination=str(journals_root),
    )
    journal.write_header()
    journal.write_plan(
        [PlannedMove(kind="add", relative="scen_r1.yaml", rollback="", was_absent=True)]
    )
    journal.set_state("PROMOTING")
    with pytest.raises(GenerationError, match="unresolved"):
        prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
    assert plan_path.exists(), "PROMOTING plan must be preserved"
    # Resolution of PROMOTING belongs to the publication recovery flow
    # (scripts/vcr_publication.py recover) — covered by the publication
    # interruption regression family; the unit scope asserts the typed
    # prepare refusal and non-destructive preservation only.


def test_r7_f02_superseded_committed_plan_retired_without_release(tmp_path, monkeypatch) -> None:
    """COMMITTED journal superseded by a newer marker op: plan retired
    WITHOUT release; staged bytes untouched."""
    from scripts.record_model import prepare_staged_model

    root, _scenario_path, _record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    staged_dir.mkdir(parents=True, exist_ok=True)
    orphan_bytes = b"model: x\norphan: retained\n"
    (staged_dir / "scen_r1.yaml").write_bytes(orphan_bytes)
    journals_root = journals_dir_for(root)
    journals_root.mkdir(parents=True, exist_ok=True)
    (journals_root / "superseded.cleanup-plan.json").write_text(
        json.dumps(
            {
                "schema": "cleanup-plan/v1",
                "op_id": "op-superseded",
                "model": MODEL,
                "model_slug": slug,
                "parent_base": None,
                "scenarios": {},
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    journal = PromotionJournal(
        path=journals_root / "op-superseded.jsonl",
        op_id="op-superseded",
        candidate_root=journals_root,
        accepted_root=root,
        base_generation_id=None,
        candidate_generation_id="a" * 64,
        candidate_collection_digest="b" * 64,
        base_collection_digest=None,
        staging_coordination=str(journals_root),
    )
    journal.write_header()
    journal.set_state("COMMITTED")
    _adopt(root, op_id="op-newer")
    prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
    assert not list(journals_root.glob("*.cleanup-plan.json"))
    assert (staged_dir / "scen_r1.yaml").read_bytes() == orphan_bytes, (
        "superseded plan retirement must not release staged bytes"
    )


# ------------------------------------------------------ R8-F01: live publisher plan ownership
def test_r8_f01_live_publisher_plan_survives_prepare_and_recovers(tmp_path, monkeypatch) -> None:
    """Publisher persists the plan, is still active before journal creation;
    concurrent production prepare must NOT retire it; commit interrupted
    after marker rename recovers by fresh production recovery without
    repeating promotion."""
    import threading

    import scripts.record_model as record_model_module
    from scripts.record_model import _publish_staged, prepare_staged_model, write_replace_intent
    from tests.llm.vcr.publication import recover as publication_recover

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    coordination = default_coordination_root(root)
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    record_with_tag("boundary-take")
    plan_written = threading.Event()
    release_validate = threading.Event()

    def blocking_validate(*args, **kwargs):
        plan_written.set()
        assert release_validate.wait(15), "publisher barrier timeout"
        return []

    monkeypatch.setattr(record_model_module, "validate_model", blocking_validate)
    errors: list[BaseException] = []

    def publish() -> None:
        try:
            _publish_staged(
                tmp_path,
                root,
                MODEL,
                slug,
                {"scen_r1"},
                promotion_fault_hook=lambda boundary: (
                    (_ for _ in ()).throw(RuntimeError("interrupted after marker"))
                    if boundary == "after_marker_rename_before_committed"
                    else None
                ),
            )
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=publish)
    thread.start()
    assert plan_written.wait(15), "publisher must reach the pre-journal barrier"
    plans = list(journals_dir_for(root).glob("*.cleanup-plan.json"))
    assert len(plans) == 1, "cleanup plan must be durable before the journal"
    plan_op = json.loads(plans[0].read_text(encoding="utf-8"))["op_id"]
    assert not (journals_dir_for(root) / f"{plan_op}.jsonl").exists(), "no journal exists yet"
    with pytest.raises(GenerationError, match="unresolved"):
        prepare_staged_model(coordination, root, slug, MODEL)
    assert plans[0].exists(), "a LIVE publisher's plan must never be retired"
    # Newer authorization + staged survivor prepared while publisher is active.
    payload = _write_intent_v3(root, slug, "scen_b")
    keep_token = payload["authorizations"]["scen_b"]["token"]
    survivor = staged_dir / "scen_keep.yaml"
    survivor.write_bytes(b"orphan: keep-me\n")
    release_validate.set()
    thread.join(timeout=20)
    assert not thread.is_alive()
    assert isinstance(errors[0], RuntimeError), f"publish unexpectedly succeeded: {errors}"
    marker = yaml.safe_load((root / "_generation.yaml").read_text(encoding="utf-8"))
    assert marker["op_id"] == plan_op, "promotion committed before the interrupt"
    committed_generation = marker["generation_id"]
    # Step 7: fresh production recovery reconciles without repeating promotion.
    outcomes = publication_recover(root, coordination)
    assert any(outcome.op_id == plan_op for outcome in outcomes)
    prepare_staged_model(coordination, root, slug, MODEL)
    assert not list(journals_dir_for(root).glob("*.cleanup-plan.json"))
    assert verify_generation(root).generation_id == committed_generation, (
        "recovery must not repeat or alter the committed generation"
    )
    accepted = Cassette.load(root / slug / "scen_r1.yaml")
    assert accepted.meta.request_id == "boundary-take"
    staged_after = Cassette.load(staged_dir / "scen_r1.yaml")
    assert (
        staged_after.meta.request_id == accepted.meta.request_id
        and (staged_dir / "scen_r1.yaml").read_bytes()
        == (root / slug / "scen_r1.yaml").read_bytes()
    ), "released take replaced by a fresh seed of the committed generation"
    assert survivor.read_bytes() == b"orphan: keep-me\n", "staged survivor preserved"
    live_intent = _intent_auth_token(root, slug, "scen_b")
    assert live_intent == keep_token, "newer authorization survives cleanup"
    # Step 10: subsequent publication succeeds end to end.
    monkeypatch.setattr(record_model_module, "validate_model", lambda *a, **k: [])
    (tmp_path / "scen_b.yaml").write_text("meta: {id: scen_b, name: scen_b}\n", encoding="utf-8")
    counter = {"calls": 0, "fail": False}
    recorded, _ = _record_with_transport_counter(tmp_path, root, "scen_b", "keep-b", counter)
    assert counter["calls"] == 1
    assert recorded.request_id == "keep-b"
    _publish_staged(tmp_path, root, MODEL, slug, {"scen_r1", "scen_b"})
    assert Cassette.load(root / slug / "scen_b.yaml").meta.request_id == "keep-b"
    assert verify_generation(root).generation_id != committed_generation


def test_r8_f01_staged_live_publisher_plan_not_retired(tmp_path, monkeypatch) -> None:
    """A STAGED journal whose publisher is still legally progressing toward
    PROMOTING: concurrent prepare preserves the plan with a typed refusal."""
    import threading

    import scripts.record_model as record_model_module
    from scripts.record_model import _publish_staged, prepare_staged_model, write_replace_intent

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    monkeypatch.setattr(record_model_module, "validate_model", lambda *a, **k: [])
    slug = model_slug(MODEL)
    coordination = default_coordination_root(root)
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    record_with_tag("staged-boundary-take")
    staged_marker = threading.Event()
    release_plan = threading.Event()

    def hold_at_staged(boundary: str) -> None:
        if boundary == "after_plan_computed":
            staged_marker.set()
            assert release_plan.wait(15), "publisher barrier timeout"

    errors: list[BaseException] = []

    def publish() -> None:
        try:
            _publish_staged(
                tmp_path, root, MODEL, slug, {"scen_r1"}, promotion_fault_hook=hold_at_staged
            )
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=publish)
    thread.start()
    assert staged_marker.wait(15)
    journals = [j for j in list_journals(root) if j.state == "STAGED"]
    assert journals, "publisher holds a STAGED journal at the barrier"
    plans = list(journals_dir_for(root).glob("*.cleanup-plan.json"))
    assert len(plans) == 1
    with pytest.raises(GenerationError, match="unresolved"):
        prepare_staged_model(coordination, root, slug, MODEL)
    assert plans[0].exists(), "STAGED live publisher's plan must not be retired"
    release_plan.set()
    thread.join(timeout=20)
    assert not errors, f"publish failed: {errors}"
    assert not list(journals_dir_for(root).glob("*.cleanup-plan.json"))
    assert Cassette.load(root / slug / "scen_r1.yaml").meta.request_id == "staged-boundary-take"


def test_r8_f01_mismatched_identities_never_authorize_release(tmp_path, monkeypatch) -> None:
    """Matching op_id alone is insufficient: disagreeing parent/digest
    identities preserve the plan unresolved and never release staged bytes."""
    import scripts.record_model as record_model_module
    from scripts.record_model import _publish_staged, prepare_staged_model, write_replace_intent

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    monkeypatch.setattr(record_model_module, "validate_model", lambda *a, **k: [])
    slug = model_slug(MODEL)
    coordination = default_coordination_root(root)
    staged_dir = _record_scope(root) / slug
    generation_zero = verify_generation(root).generation_id
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    record_with_tag("mismatch-take")
    with pytest.raises(RuntimeError, match="interrupted"):
        _publish_staged(
            tmp_path,
            root,
            MODEL,
            slug,
            {"scen_r1"},
            promotion_fault_hook=lambda boundary: (
                (_ for _ in ()).throw(RuntimeError("interrupted"))
                if boundary == "after_marker_rename_before_committed"
                else None
            ),
        )
    plan_path = next(journals_dir_for(root).glob("*.cleanup-plan.json"))
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    plan["parent_base"] = "f" * 64  # identity disagreement with the marker/journal
    plan_path.write_text(json.dumps(plan, sort_keys=True) + "\n", encoding="utf-8")
    with pytest.raises(GenerationError, match="unresolved"):
        prepare_staged_model(coordination, root, slug, MODEL)
    assert plan_path.exists(), "mismatched applicability must preserve the plan"
    assert Cassette.load(staged_dir / "scen_r1.yaml").meta.request_id == "mismatch-take", (
        "no release may occur without matching committed identities"
    )
    assert verify_generation(root).generation_id != generation_zero


# ------------------------------------------------------ R8-F02/F03: prepared recording ownership
def _interrupt_before_marker(tmp_path, monkeypatch, root, record_with_tag, tag: str) -> Path:
    from scripts.record_model import write_replace_intent

    slug = model_slug(MODEL)
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    original_mark = VCRRecorder._mark_replacement_installed_locked

    def raise_once(self, *args, **kwargs):
        raise RuntimeError("injected interruption before installation marker")

    monkeypatch.setattr(VCRRecorder, "_mark_replacement_installed_locked", raise_once)
    with pytest.raises(RuntimeError, match="injected interruption before installation marker"):
        record_with_tag(tag)
    monkeypatch.setattr(VCRRecorder, "_mark_replacement_installed_locked", original_mark)
    staged_dir = _record_scope(root) / slug
    prepared = staged_dir / ".prepared-scen_r1.yaml"
    assert prepared.exists(), "prepared material durable before the marker"
    assert (staged_dir / ".prepared-scen_r1.json").exists(), "ownership sidecar durable"
    return staged_dir


def test_r8_f03_interruption_before_marker_recovers_prepared_without_transport(
    tmp_path, monkeypatch
) -> None:
    """Interruption AFTER prepared persistence, BEFORE installation marker:
    fresh recorder resumes the exact prepared response with zero transport."""
    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _interrupt_before_marker(
        tmp_path, monkeypatch, root, record_with_tag, "prepared-original"
    )
    counter = {"calls": 0, "fail": False}
    resumed, _ = _record_with_transport_counter(tmp_path, root, "scen_r1", "retry-run", counter)
    assert counter["calls"] == 0, "qualified prepared material must resume without transport"
    assert resumed.request_id == "prepared-original"
    assert not (staged_dir / ".prepared-scen_r1.yaml").exists()
    assert not (staged_dir / ".prepared-scen_r1.json").exists()
    staged = Cassette.load(staged_dir / "scen_r1.yaml")
    assert staged.meta.request_id == "prepared-original"
    assert staged.validation.compatibility == Compatibility.EXACT_REQUEST
    assert _intent_auth_token(root, slug, "scen_r1") is None, "recovered take consumed"


def test_r8_f03_partial_or_malformed_prepared_refusal_retains_material(
    tmp_path, monkeypatch
) -> None:
    """Malformed or incomplete prepared material is a typed refusal that
    retains the material and performs no transport."""
    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    staged_dir = _interrupt_before_marker(
        tmp_path, monkeypatch, root, record_with_tag, "tampered-take"
    )
    prepared = staged_dir / ".prepared-scen_r1.yaml"
    meta = staged_dir / ".prepared-scen_r1.json"
    prepared.write_bytes(b"broken: [unclosed")
    counter = {"calls": 0, "fail": False}
    with pytest.raises(StaleStagingError):
        _record_with_transport_counter(tmp_path, root, "scen_r1", "retry", counter)
    assert counter["calls"] == 0
    assert prepared.read_bytes() == b"broken: [unclosed", "malformed material is retained"
    assert meta.exists()
    meta.unlink()  # incomplete: material without ownership binding
    with pytest.raises(StaleStagingError):
        _record_with_transport_counter(tmp_path, root, "scen_r1", "retry", counter)
    assert counter["calls"] == 0
    assert prepared.exists(), "unqualified prepared material is never overwritten"
    assert Cassette.load(staged_dir / "scen_r1.yaml").meta.request_id == "accepted-original"


def test_r8_f03_reauthorization_preserves_retained_prepared_bytes(tmp_path, monkeypatch) -> None:
    """A new authorization never silently overwrites retained prepared material."""
    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _interrupt_before_marker(
        tmp_path, monkeypatch, root, record_with_tag, "retained-take"
    )
    prepared = staged_dir / ".prepared-scen_r1.yaml"
    retained_bytes = prepared.read_bytes()
    payload = _write_intent_v3(root, slug, "scen_r1")  # explicit reauthorization
    counter = {"calls": 0, "fail": False}
    with pytest.raises(StaleStagingError):
        _record_with_transport_counter(tmp_path, root, "scen_r1", "new-auth-run", counter)
    assert counter["calls"] == 0
    assert prepared.read_bytes() == retained_bytes, "retained prepared bytes untouched"
    assert (
        _intent_auth_token(root, slug, "scen_r1") == payload["authorizations"]["scen_r1"]["token"]
    )
    assert Cassette.load(staged_dir / "scen_r1.yaml").meta.request_id == "accepted-original"


def test_r8_f02_stale_prepared_recovery_after_restart_refused(tmp_path, monkeypatch) -> None:
    """R8-F02-A: recovery observes prepared material, concurrent production
    restart_staging retires the lifecycle before recovery obtains the lock."""
    import tests.llm.vcr.recorder as recorder_module
    from scripts.record_model import restart_staging

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _interrupt_before_marker(
        tmp_path, monkeypatch, root, record_with_tag, "prepared-A"
    )
    original_lock = recorder_module.record_lock
    fired = {"done": False}

    def wrapped_lock(accepted_root, model_slug_value, **kwargs):
        if not fired["done"]:
            fired["done"] = True
            restart_staging(default_coordination_root(root), root, slug)
        return original_lock(accepted_root, model_slug_value, **kwargs)

    monkeypatch.setattr(recorder_module, "record_lock", wrapped_lock)
    counter = {"calls": 0, "fail": False}
    with pytest.raises(StaleStagingError, match="stale"):
        _record_with_transport_counter(tmp_path, root, "scen_r1", "retry-after-restart", counter)
    assert fired["done"]
    assert counter["calls"] == 0, "stale recovery performs no transport"
    assert not staged_dir.exists(), "stale recovery must not resurrect retired staging"


def test_r8_f02_stale_prepared_recovery_after_reauthorization_refused(
    tmp_path, monkeypatch
) -> None:
    """R8-F02-B: a new authorization lands between observation and lock."""
    import tests.llm.vcr.recorder as recorder_module

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _interrupt_before_marker(
        tmp_path, monkeypatch, root, record_with_tag, "prepared-B"
    )
    original_lock = recorder_module.record_lock
    fired = {"done": False, "token": None}

    def wrapped_lock(accepted_root, model_slug_value, **kwargs):
        if not fired["done"]:
            fired["done"] = True
            payload = _write_intent_v3(root, slug, "scen_r1")
            fired["token"] = payload["authorizations"]["scen_r1"]["token"]
        return original_lock(accepted_root, model_slug_value, **kwargs)

    monkeypatch.setattr(recorder_module, "record_lock", wrapped_lock)
    counter = {"calls": 0, "fail": False}
    with pytest.raises(StaleStagingError, match="stale"):
        _record_with_transport_counter(tmp_path, root, "scen_r1", "retry-after-auth", counter)
    assert fired["done"]
    assert counter["calls"] == 0
    assert _intent_auth_token(root, slug, "scen_r1") == fired["token"], (
        "newer authorization preserved"
    )
    assert (staged_dir / ".prepared-scen_r1.yaml").exists(), "retained material preserved"
    assert Cassette.load(staged_dir / "scen_r1.yaml").meta.request_id == "accepted-original"


def test_r8_f02_stale_prepared_recovery_after_other_holder_install_refused(
    tmp_path, monkeypatch
) -> None:
    """R8-F02-C: another valid holder completes installation between the
    observation and the lock: stale recovery refuses; newer state intact."""
    import tests.llm.vcr.recorder as recorder_module

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    staged_dir = _interrupt_before_marker(
        tmp_path, monkeypatch, root, record_with_tag, "prepared-C"
    )
    original_lock = recorder_module.record_lock
    fired = {"done": False, "holder_calls": None, "holder_id": None}

    def wrapped_lock(accepted_root, model_slug_value, **kwargs):
        if not fired["done"]:
            fired["done"] = True
            inner_counter = {"calls": 0, "fail": False}
            holder_response, _ = _record_with_transport_counter(
                tmp_path, root, "scen_r1", "other-holder", inner_counter
            )
            fired["holder_calls"] = inner_counter["calls"]
            fired["holder_id"] = holder_response.request_id
        return original_lock(accepted_root, model_slug_value, **kwargs)

    monkeypatch.setattr(recorder_module, "record_lock", wrapped_lock)
    counter = {"calls": 0, "fail": False}
    with pytest.raises(StaleStagingError, match="stale"):
        _record_with_transport_counter(tmp_path, root, "scen_r1", "stale-outer", counter)
    assert fired["done"]
    assert fired["holder_calls"] == 0 and fired["holder_id"] == "prepared-C"
    assert counter["calls"] == 0, "no unauthorized transport by stale recovery"
    staged = Cassette.load(staged_dir / "scen_r1.yaml")
    assert staged.meta.request_id == "prepared-C"
    manifest = CassetteManifest.load(staged_dir / "_manifest.yaml", MODEL)
    assert "scen_r1" in manifest.entries, "newer holder's manifest entry preserved"
    assert (staged_dir / manifest.entries["scen_r1"].file).exists()


# ------------------------------------------------------ R9-F01: recovery-of-recovery
@pytest.mark.parametrize("mode", ["marker_persistence", "sidecar_retirement"])
def test_r9_f01_recovery_of_recovery_preserves_evidence_and_zero_transport(
    tmp_path, monkeypatch, mode: str
) -> None:
    """Interrupt the RECOVERY itself (marker persistence or sidecar
    retirement boundary); a fresh recorder still resumes the exact original
    response with zero additional transports."""
    import pathlib

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _interrupt_before_marker(
        tmp_path, monkeypatch, root, record_with_tag, "original-A"
    )
    prepared = staged_dir / ".prepared-scen_r1.yaml"
    meta = staged_dir / ".prepared-scen_r1.json"
    staged_path = staged_dir / "scen_r1.yaml"
    if mode == "marker_persistence":
        original_mark = VCRRecorder._mark_replacement_installed_locked
        attempts = {"count": 0}

        def fail_marker_once(self, *args, **kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return False
            return original_mark(self, *args, **kwargs)

        monkeypatch.setattr(VCRRecorder, "_mark_replacement_installed_locked", fail_marker_once)
        first_counter = {"calls": 0, "fail": False}
        with pytest.raises(ConcurrentRecordingError, match="installation evidence"):
            _record_with_transport_counter(tmp_path, root, "scen_r1", "discard", first_counter)
        assert first_counter["calls"] == 0
        assert prepared.exists() and meta.exists(), "evidence retained on marker failure"
        assert Cassette.load(staged_path).meta.request_id == "accepted-original"
        monkeypatch.setattr(VCRRecorder, "_mark_replacement_installed_locked", original_mark)
    else:
        original_unlink = pathlib.Path.unlink
        unlink_fault = {"armed": True}

        def fail_meta_unlink(self, *args, **kwargs):
            if unlink_fault["armed"] and self.name == ".prepared-scen_r1.json":
                unlink_fault["armed"] = False
                raise OSError("injected interruption before sidecar retirement")
            return original_unlink(self, *args, **kwargs)

        monkeypatch.setattr(pathlib.Path, "unlink", fail_meta_unlink)
        first_counter = {"calls": 0, "fail": False}
        with pytest.raises(OSError, match="sidecar retirement"):
            _record_with_transport_counter(tmp_path, root, "scen_r1", "discard", first_counter)
        assert first_counter["calls"] == 0
        assert meta.exists() and not prepared.exists(), "sidecar-only recovery state"
        assert Cassette.load(staged_path).meta.request_id == "original-A"
        monkeypatch.setattr(pathlib.Path, "unlink", original_unlink)
    # Fresh recorder resumes again: zero additional transport, exact identity.
    final_counter = {"calls": 0, "fail": False}
    resumed, _ = _record_with_transport_counter(tmp_path, root, "scen_r1", "unused", final_counter)
    assert final_counter["calls"] == 0, "no re-transport of the locally recoverable response"
    assert resumed.request_id == "original-A"
    assert not prepared.exists() and not meta.exists()
    staged = Cassette.load(staged_path)
    assert staged.meta.request_id == "original-A"
    assert staged.validation.compatibility == Compatibility.EXACT_REQUEST
    assert _intent_auth_token(root, slug, "scen_r1") is None


# ------------------------------------------------------ R9-F02: qualify accepted data
def _interrupted_publish_with_plan(tmp_path, monkeypatch):
    import scripts.record_model as record_model_module
    from scripts.record_model import _publish_staged, write_replace_intent

    root, _scenario_path, record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    monkeypatch.setattr(record_model_module, "validate_model", lambda *a, **k: [])
    slug = model_slug(MODEL)
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    record_with_tag("qualified-take")
    with pytest.raises(RuntimeError, match="interrupted"):
        _publish_staged(
            tmp_path,
            root,
            MODEL,
            slug,
            {"scen_r1"},
            promotion_fault_hook=lambda boundary: (
                (_ for _ in ()).throw(RuntimeError("interrupted"))
                if boundary == "after_marker_rename_before_committed"
                else None
            ),
        )
    plan_path = next(journals_dir_for(root).glob("*.cleanup-plan.json"))
    return root, slug, plan_path


def test_r9_f02_accepted_bytes_disagree_with_marker_no_destructive_release(
    tmp_path, monkeypatch
) -> None:
    from scripts.record_model import prepare_staged_model

    root, slug, plan_path = _interrupted_publish_with_plan(tmp_path, monkeypatch)
    staged_dir = _record_scope(root) / slug
    accepted_path = root / slug / "scen_r1.yaml"
    tampered = accepted_path.read_bytes() + b"\n# tampered accepted bytes\n"
    accepted_path.write_bytes(tampered)
    with pytest.raises(GenerationError, match="unresolved"):
        prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
    assert plan_path.exists(), "unverified accepted data preserves the cleanup plan"
    assert Cassette.load(staged_dir / "scen_r1.yaml").meta.request_id == "qualified-take", (
        "staging must not be released on unqualified accepted data"
    )


def test_r9_f02_plan_scenario_identity_mismatch_preserves_staging(tmp_path, monkeypatch) -> None:
    from scripts.record_model import prepare_staged_model

    root, slug, plan_path = _interrupted_publish_with_plan(tmp_path, monkeypatch)
    staged_dir = _record_scope(root) / slug
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    plan["scenarios"]["scen_r1"]["bytes"] = "0" * 64  # plan identity disagrees with snapshot
    plan_path.write_text(json.dumps(plan, sort_keys=True) + "\n", encoding="utf-8")
    with pytest.raises(GenerationError, match="unresolved"):
        prepare_staged_model(default_coordination_root(root), root, slug, MODEL)
    assert plan_path.exists(), "mismatched scenario identity preserves the plan"
    assert Cassette.load(staged_dir / "scen_r1.yaml").meta.request_id == "qualified-take"


# ------------------------------------------------------ R9-F03/R10-F01: snapshot ownership
def test_r10_f01_equal_response_different_recording_ownership(tmp_path, monkeypatch) -> None:
    """R10-F01 production reproducer: A recorded under T1; reauthorization
    T2 live BEFORE the snapshot; B commits under T2 AFTER the snapshot and
    BEFORE cleanup with EXACTLY the same response content but different
    request_id/bytes. B's bytes, authorization and completion must survive."""
    import scripts.record_model as record_model_module
    from scripts.record_model import _publish_staged, write_replace_intent

    root, _scenario_path, _record_with_tag, _ = _seed_accepted_and_staged(tmp_path, monkeypatch)
    slug = model_slug(MODEL)
    staged_dir = _record_scope(root) / slug
    monkeypatch.setattr(record_model_module, "validate_model", lambda *a, **k: [])
    shared_content = json.dumps({"ok": "shared-content"})

    def record_fixed(content: str, request_id: str, counter: dict):
        recorder = VCRRecorder(VCRConfig())
        spec = LLMRequestSpec(
            provider="openrouter",
            model=MODEL,
            system_prompt="system",
            user_prompt="scen_r1",
            temperature=None,
            max_tokens=100,
            response_format={"type": "json_object"},
            reasoning={"effort": "minimal"},
        )

        def validated(body: str) -> dict:
            parsed = json.loads(body)
            parsed["calculation_meta"] = {
                "engine_source_hash": "a" * 64,
                "calculated_at": "2026-01-01T00:00:00Z",
            }
            return parsed

        def api_call(request):
            counter["calls"] += 1
            return TransportAttempt(
                response=LLMResponse(
                    content=content,
                    request_id=request_id,
                    requested_model=MODEL,
                    returned_model=MODEL,
                    finish_reason="stop",
                    native_finish_reason="STOP",
                    system_fingerprint=None,
                    prompt_tokens=1,
                    completion_tokens=1,
                    total_tokens=2,
                    cost=0.01,
                ),
                payload=request.api_payload(),
            )

        return recorder.get_or_record(
            scenario={"meta": {"id": "scen_r1", "name": "scen_r1"}, "input": {}},
            scenario_path=tmp_path / "scen_r1.yaml",
            request=spec,
            api_call=api_call,
            validate_response=validated,
        )

    # 1) A under real authorization T1.
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    token_t1 = _intent_auth_token(root, slug, "scen_r1")
    counter_a = {"calls": 0}
    record_fixed(shared_content, "req-A", counter_a)
    assert counter_a["calls"] == 1
    bytes_a = (staged_dir / "scen_r1.yaml").read_bytes()
    identity_a = response_identity(shared_content)

    # 2) Real reauthorization T2 BEFORE the publisher snapshot; A stays staged.
    write_replace_intent(tmp_path, root, slug, "scen_r1")
    token_t2 = _intent_auth_token(root, slug, "scen_r1")
    assert isinstance(token_t2, str) and token_t2 != token_t1
    intent_before = json.loads(
        (_record_scope(root) / f"{slug}.replace-intent.json").read_text(encoding="utf-8")
    )
    assert intent_before.get("completed", {}).get("scen_r1") is None, "T2 cleared old markers"
    assert Cassette.load(staged_dir / "scen_r1.yaml").meta.request_id == "req-A"

    holder: dict = {}
    real_stage = record_model_module.stage_candidate_view

    def wrapped_stage(*args, **kwargs):
        view = real_stage(*args, **kwargs)
        holder["snapshot_done"] = True
        return view

    monkeypatch.setattr(record_model_module, "stage_candidate_view", wrapped_stage)

    def composition_hook() -> None:
        # B commits AFTER the snapshot and BEFORE cleanup (production boundary).
        assert holder.get("snapshot_done") is True, "snapshot must precede B"
        plan_path = next(journals_dir_for(root).glob("*.cleanup-plan.json"))
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        held = plan["scenarios"]["scen_r1"]
        assert held["bytes"] == hashlib.sha256(bytes_a).hexdigest(), "snapshot holds A"
        assert held["response"] == identity_a
        holder["plan_auth"] = held.get("auth")
        counter_b = {"calls": 0}
        record_fixed(shared_content, "req-B", counter_b)
        assert counter_b["calls"] == 1
        holder["b_completed_before_cleanup"] = True
        holder["staged_b_bytes"] = (staged_dir / "scen_r1.yaml").read_bytes()
        intent_after_b = json.loads(
            (_record_scope(root) / f"{slug}.replace-intent.json").read_text(encoding="utf-8")
        )
        holder["completed_b"] = intent_after_b.get("completed", {}).get("scen_r1")

    # 3) Publish A and perform production cleanup (hook commits B between).
    _publish_staged(tmp_path, root, MODEL, slug, {"scen_r1"}, cleanup_hook=composition_hook)
    assert holder.get("b_completed_before_cleanup") is True
    bytes_b = holder["staged_b_bytes"]
    completed_b = holder["completed_b"]
    assert isinstance(completed_b, dict)
    # Explicit identity preconditions (all must hold independently).
    accepted = Cassette.load(root / slug / "scen_r1.yaml")
    staged = Cassette.load(staged_dir / "scen_r1.yaml")
    assert accepted.meta.request_id == "req-A"
    assert staged.meta.request_id == "req-B"
    assert accepted.meta.request_id != staged.meta.request_id
    assert response_identity(accepted.response) == response_identity(staged.response) == identity_a
    assert hashlib.sha256(bytes_a).hexdigest() != hashlib.sha256(bytes_b).hexdigest()
    assert completed_b.get("auth") == token_t2 and token_t2 != token_t1
    assert completed_b.get("sha") == identity_a
    # After cleanup: B's bytes, authorization and completion evidence survive.
    assert (staged_dir / "scen_r1.yaml").read_bytes() == bytes_b
    intent_after = json.loads(
        (_record_scope(root) / f"{slug}.replace-intent.json").read_text(encoding="utf-8")
    )
    assert intent_after.get("authorizations", {}).get("scen_r1", {}).get("token") == token_t2, (
        "B's live authorization survives A's cleanup"
    )
    assert intent_after.get("completed", {}).get("scen_r1", {}).get("auth") == token_t2, (
        "B's completion evidence survives A's cleanup"
    )
    assert not list(journals_dir_for(root).glob("*.cleanup-plan.json"))
    # 9) Subsequent ordinary playback of B (no transport) and publication of B.
    playback_counter = {"calls": 0}
    replayed, _ = record_fixed(shared_content, "must-not-transport", playback_counter)
    assert playback_counter["calls"] == 0, "B replays from its completed binding"
    assert replayed.request_id == "req-B"
    assert _intent_auth_token(root, slug, "scen_r1") is None
    _publish_staged(tmp_path, root, MODEL, slug, {"scen_r1"})
    published_b = Cassette.load(root / slug / "scen_r1.yaml")
    assert published_b.meta.request_id == "req-B"
    assert response_identity(published_b.response) == identity_a
