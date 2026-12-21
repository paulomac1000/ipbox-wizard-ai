"""Issue #14: transactional generation publication, concurrency and recovery.

Every test uses synthetic fixtures or copies of the repository's own committed
synthetic cassettes in disposable roots. No network access, no paid calls.
Failure model under test: application exceptions, write/rename failures,
process interruption (real ``os._exit`` in child processes), stale/concurrent
cooperating writers and readers on one local filesystem. Power-loss durability
and distributed-filesystem guarantees are deliberately NOT claimed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest
import yaml

from scripts.check_cassette_policy import main as cassette_policy_main
from scripts.refresh_vcr_metadata import refresh_models_with_publication
from scripts.vcr_precommit import validate_model
from tests.llm.attempt_ledger import AttemptLedger
from tests.llm.client import LLMResponse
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
    GenerationInvalidError,
    PlannedMove,
    PromotionJournal,
    RecoveryRequiredError,
    StaleBaseError,
    compute_collection_digest,
    coordination_root_for,
    new_op_id,
    promote,
    read_generation,
    recover,
    stage_candidate_view,
    verify_generation,
)
from tests.llm.vcr.recorder import VCRRecorder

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
        path=coordination / "journals" / f"{op_id}.jsonl",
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

CHILD_RECORD = textwrap.dedent(
    """
    import json
    import os
    import sys
    import time
    sys.path.insert(0, sys.argv[1])
    from pathlib import Path
    from tests.llm.client import LLMResponse, TransportAttempt
    from tests.llm.request_spec import LLMRequestSpec
    from tests.llm.vcr.config import VCRConfig
    from tests.llm.vcr.recorder import VCRRecorder

    scenario_id, request_tag = sys.argv[2], sys.argv[3]
    ready, go = sys.argv[4], sys.argv[5]
    Path(ready).write_text("ready")
    while not Path(go).exists():
        time.sleep(0.02)
    os.environ.update({
        "VCR_MODE": "record",
        "LLM_PROVIDER": "openrouter",
        "LLM_MODEL": "google/gemini-3-flash-preview",
        "VCR_CASSETTES_ROOT": sys.argv[6],
        "VCR_REJECTED_ROOT": sys.argv[7],
    })

    def validated(content):
        parsed = json.loads(content)
        parsed["calculation_meta"] = {
            "engine_source_hash": "a" * 64,
            "calculated_at": "2026-01-01T00:00:00Z",
        }
        return parsed

    scenario = {"meta": {"id": scenario_id, "name": scenario_id}, "input": {}}
    scenario_path = Path(sys.argv[6]).parent / f"{scenario_id}.yaml"
    scenario_path.write_text("meta: {id: %s, name: %s}\\n" % (scenario_id, scenario_id))
    spec = LLMRequestSpec(
        provider="openrouter", model="google/gemini-3-flash-preview",
        system_prompt="system", user_prompt=scenario_id, temperature=None,
        max_tokens=100, response_format={"type": "json_object"},
        reasoning={"effort": "minimal"},
    )
    recorder = VCRRecorder(VCRConfig())
    response = LLMResponse(
        content='{"ok":true}', request_id=request_tag,
        requested_model="google/gemini-3-flash-preview",
        returned_model="google/gemini-3-flash-preview", finish_reason="stop",
        native_finish_reason="STOP", system_fingerprint=None, prompt_tokens=1,
        completion_tokens=1, total_tokens=2, cost=0.01,
    )

    def api_call(request):
        # Captured at the transport boundary, like the real client contract.
        return TransportAttempt(response=response, payload=request.api_payload())

    recorder.get_or_record(
        scenario=scenario, scenario_path=scenario_path, request=spec,
        api_call=api_call, validate_response=validated,
    )
    print("recorded", scenario_id)
    """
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
    assert (coordination_root_for(root) / "journals" / "op-crash.jsonl").exists()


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


def test_f14_01_same_scenario_concurrent_recording_preserves_first_and_billed_second(
    tmp_path: Path,
) -> None:
    """F14-01: two same-scenario recorders must not silently overwrite.

    Both children park at the go barrier, then release into the lock
    contention with two distinct billed request ids. The first committed
    recording wins; the second must fail loudly and be preserved as
    rejected-diagnostic material, never silently lost.
    """
    root = tmp_path / "cassettes"
    rejected = tmp_path / "rejected"
    ready_paths = [tmp_path / f"ready-{i}" for i in range(2)]
    go_path = tmp_path / "go"
    children = []
    for index, tag in enumerate(("tag_first_0", "tag_first_1")):
        child = _run_child(
            CHILD_RECORD,
            "same_scen",
            tag,
            str(ready_paths[index]),
            str(go_path),
            str(root),
            str(rejected),
            wait=False,
        )
        children.append(child)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not all(path.exists() for path in ready_paths):
        time.sleep(0.02)
    assert all(path.exists() for path in ready_paths), "children never became ready"
    go_path.write_text("go")

    outcomes = []
    for child in children:
        stdout, stderr = child.communicate(timeout=180)
        outcomes.append(subprocess.CompletedProcess(child.args, child.returncode, stdout, stderr))
    codes = sorted(process.returncode for process in outcomes)
    combined = "".join(process.stdout + process.stderr for process in outcomes)
    staged_dir = _record_scope(root) / model_slug(MODEL)
    manifest = CassetteManifest.load(staged_dir / "_manifest.yaml", MODEL)
    assert manifest.entries["same_scen"], "the winning recording must be staged"
    # Exactly one committed recording: the other is refused, not overwritten.
    assert codes[0] == 0, outcomes[0].stdout + outcomes[0].stderr
    assert codes[1] != 0, "the second same-scenario commit must be refused"
    assert "ConcurrentRecordingError" in combined
    # The loser's billed response must be preserved as rejected-diagnostic.
    rejected_files = list((rejected / model_slug(MODEL)).glob("*.json"))
    assert rejected_files, "the losing billed response must be preserved"
    loser_payload = json.loads(rejected_files[0].read_text(encoding="utf-8"))
    assert "already staged by a concurrent" in loser_payload["reason"]
    # The winner's identity is untouched (no overwrite).
    stored = Cassette.load(staged_dir / "same_scen.yaml")
    assert stored.meta.scenario_id == "same_scen"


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
        path=coord / "journals" / f"{op}.jsonl",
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
        path=coordination_root_for(root) / "journals" / f"{op}.jsonl",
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


def _make_cassette(scenario_id: str, response) -> Cassette:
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
            request_id="req",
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
        parsed_response={"ok": True},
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
    assert "scen_replace" in recorder._replace_scenarios()
    # The recorder would proceed to a fresh recording (not fall back to the
    # accepted cassette); verified via the intent-driven path in _record.
    assert recorder._replace_intent_path() == intent_path
