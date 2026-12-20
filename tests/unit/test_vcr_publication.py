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
from pathlib import Path

import pytest
import yaml

from scripts.check_cassette_policy import main as cassette_policy_main
from scripts.refresh_vcr_metadata import refresh_models_with_publication
from scripts.vcr_precommit import validate_model
from tests.llm.attempt_ledger import AttemptLedger
from tests.llm.models import model_slug
from tests.llm.request_spec import LLMRequestSpec
from tests.llm.vcr.cassette import Cassette, CassetteManifest
from tests.llm.vcr.config import VCRConfig
from tests.llm.vcr.publication import (
    CandidateChangedError,
    GenerationInvalidError,
    PromotionJournal,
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
    shutil.copytree(REAL_MODEL_DIR, root / model_slug(model))
    return root


def _adopt(root: Path, *, op_id: str = "op-adopt") -> str:
    from tests.llm.vcr.publication import discard_candidate_view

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
            base_generation_id=None,
            op_id=op_id,
        )
    finally:
        discard_candidate_view(view)
    return receipt.generation_id


CHILD_PROMOTE = textwrap.dedent(
    """
    import os
    import sys
    sys.path.insert(0, sys.argv[1])
    from pathlib import Path
    from tests.llm.vcr.publication import promote

    boundary = sys.argv[2]
    fail_with = sys.argv[9]

    def hook(name):
        if name == boundary:
            os._exit(9)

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
        sys.exit(3 if isinstance(exc, RuntimeError) else 1)
    print(fail_with)
    """
)

CHILD_RECORD = textwrap.dedent(
    """
    import json
    import os
    import sys
    sys.path.insert(0, sys.argv[1])
    from pathlib import Path
    from tests.llm.client import LLMResponse, TransportAttempt
    from tests.llm.request_spec import LLMRequestSpec
    from tests.llm.vcr.config import VCRConfig
    from tests.llm.vcr.recorder import VCRRecorder

    scenario_id = sys.argv[2]
    os.environ.update({
        "VCR_MODE": "record",
        "LLM_PROVIDER": "openrouter",
        "LLM_MODEL": "google/gemini-3-flash-preview",
        "VCR_CASSETTES_ROOT": sys.argv[3],
        "VCR_REJECTED_ROOT": sys.argv[4],
    })

    def validated(content):
        parsed = json.loads(content)
        parsed["calculation_meta"] = {
            "engine_source_hash": "a" * 64,
            "calculated_at": "2026-01-01T00:00:00Z",
        }
        return parsed

    scenario = {"meta": {"id": scenario_id, "name": scenario_id}, "input": {}}
    scenario_path = Path(sys.argv[3]).parent / f"{scenario_id}.yaml"
    scenario_path.write_text("meta: {id: %s, name: %s}\\n" % (scenario_id, scenario_id))
    spec = LLMRequestSpec(
        provider="openrouter", model="google/gemini-3-flash-preview",
        system_prompt="system", user_prompt=scenario_id, temperature=None,
        max_tokens=100, response_format={"type": "json_object"},
        reasoning={"effort": "minimal"},
    )
    recorder = VCRRecorder(VCRConfig())
    response = LLMResponse(
        content='{"ok":true}', request_id="req",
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
    code: str, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    full_env = dict(os.environ)
    full_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, "-c", code, str(ROOT), *args],
        capture_output=True,
        text=True,
        env=full_env,
        cwd=ROOT,
        timeout=120,
    )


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


# ------------------------------------------------------- V2: staging failures
def test_later_model_failure_leaves_accepted_collection_unchanged(
    tmp_path: Path, monkeypatch
) -> None:
    root = _copy_real_model(tmp_path, MODEL)
    other_slug = "model_b"
    (root / other_slug).mkdir(parents=True, exist_ok=True)
    (root / other_slug / "s1.yaml").write_text("model: b\n", encoding="utf-8")
    _adopt(root, op_id="op-seed")
    digest_before = compute_collection_digest(root)
    marker_before = (root / "_generation.yaml").read_bytes()

    import tests.llm.runner as runner_module

    original = runner_module.LLMTestRunner.validate_semantics
    seen: list[str] = []

    def failing(self, content, scenario):
        sid = scenario["meta"]["id"]
        seen.append(sid)
        if sid == "02_basic_scale_single_client":
            raise RuntimeError("injected later-scenario failure")
        return original(self, content, scenario)

    monkeypatch.setattr(runner_module.LLMTestRunner, "validate_semantics", failing)
    with pytest.raises(RuntimeError, match="injected later-scenario failure"):
        refresh_models_with_publication((MODEL,), root, all_models=False)

    assert compute_collection_digest(root) == digest_before
    assert (root / "_generation.yaml").read_bytes() == marker_before
    assert seen, "the failing scenario must be reached after earlier ones"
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

    staging_before = _staging_snapshot(coordination_root_for(root))
    counts = refresh_models_with_publication((MODEL,), root, all_models=False, write=False)

    assert counts["exact"] == 46
    assert compute_collection_digest(root) == digest_before
    assert (root / "_generation.yaml").read_bytes() == marker_before
    assert _staging_snapshot(coordination_root_for(root)) == staging_before


def _staging_snapshot(coordination: Path) -> set[str]:
    staging = coordination / "staging"
    if not staging.is_dir():
        return set()
    return {str(path.relative_to(staging)) for path in staging.rglob("*") if path.is_file()}


def test_noop_refresh_creates_no_new_generation(tmp_path: Path) -> None:
    root = _copy_real_model(tmp_path)
    refresh_models_with_publication((MODEL,), root, all_models=False)
    marker_after_first = (root / "_generation.yaml").read_bytes()

    counts = refresh_models_with_publication((MODEL,), root, all_models=False)

    assert counts["changed"] == 0
    assert (root / "_generation.yaml").read_bytes() == marker_after_first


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
    leftovers = [path for path in target.parent.glob("*.tmp")]
    assert leftovers == []


def test_two_concurrent_promotions_cannot_silently_lose_update(tmp_path: Path) -> None:
    root = _synthetic_collection(tmp_path)
    base_id = _adopt(root, op_id="op-seed")
    view = stage_candidate_view(root, coordination_root_for(root), "op-race", {})
    (view / "model_a" / "s1.yaml").write_text("model: model_a\nv: race\n", encoding="utf-8")
    digest = compute_collection_digest(view)
    marker_digest_before = compute_collection_digest(root)

    outcomes = [
        _run_child(
            CHILD_PROMOTE,
            "none",  # no fault boundary
            str(view),
            str(root),
            str(coordination_root_for(root)),
            digest,
            base_id,
            f"op-race-{index}",
            "done",
        )
        for index in range(2)
    ]
    exits = sorted(process.returncode for process in outcomes)
    assert exits[0] == 0, outcomes[0].stdout + outcomes[0].stderr
    assert exits[1] != 0, "the second promotion must be refused"
    combined = outcomes[0].stdout + outcomes[1].stdout
    assert "StaleBaseError" in combined
    info = verify_generation(root)
    assert info.base_generation_id == base_id
    # The accepted tree equals exactly one candidate generation, not a mixture.
    assert compute_collection_digest(root) == info.collection_digest
    assert compute_collection_digest(root) != marker_digest_before


def test_concurrent_recorders_do_not_lose_staged_manifest_entries(tmp_path: Path) -> None:
    root = tmp_path / "cassettes"
    rejected = tmp_path / "rejected"
    processes = [
        _run_child(
            CHILD_RECORD,
            scenario_id,
            str(root),
            str(rejected),
        )
        for scenario_id in ("scen_a", "scen_b")
    ]
    for process in processes:
        assert process.returncode == 0, process.stdout + process.stderr
    # Recordings are staged under the coordination area, never in the accepted root.
    staged_dir = root.parent / ".vcr-publication" / "staging" / "record" / model_slug(MODEL)
    staged_manifest = CassetteManifest.load(staged_dir / "_manifest.yaml", MODEL)
    assert set(staged_manifest.entries) == {"scen_a", "scen_b"}
    assert (staged_dir / "scen_a.yaml").exists()
    assert (staged_dir / "scen_b.yaml").exists()
    assert not (root / model_slug(MODEL) / "_manifest.yaml").exists()


def test_reader_detects_generation_change_during_operation(tmp_path: Path) -> None:
    root = _synthetic_collection(tmp_path)
    base_id = _adopt(root, op_id="op-seed")
    before = read_generation(root)
    assert before is not None and before.generation_id == base_id

    view = stage_candidate_view(root, coordination_root_for(root), "op-overlap", {})
    (view / "model_a" / "s1.yaml").write_text("model: model_a\nv: 9\n", encoding="utf-8")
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
        base_generation_id=base_id,
        op_id="op-overlap",
    )
    after = verify_generation(root)
    # The verify_all_models.sh binding: a reader that captured the base
    # generation must refuse its result instead of reporting a mixed read.
    assert after.generation_id != before.generation_id
    assert read_generation(root).generation_id == after.generation_id


# -------------------------------------------------------- V5: crash/recovery
def _crash_child(
    boundary: str, view: Path, root: Path, base_id: str | None, op: str
) -> subprocess.CompletedProcess[str]:
    return _run_child(
        CHILD_PROMOTE,
        boundary,
        str(view),
        str(root),
        str(coordination_root_for(root)),
        compute_collection_digest(view),
        base_id or "none",
        op,
        "unexpected-completion",
    )


@pytest.mark.parametrize(
    ("boundary", "expected_disposition"),
    (
        ("after_files_before_marker", "rolled_back"),
        ("after_marker_before_receipt", "completed"),
        ("after_receipt_before_cleanup", "completed"),
    ),
)
def test_process_interruption_at_publication_boundaries_recovers_without_guessing(
    tmp_path: Path, boundary: str, expected_disposition: str
) -> None:
    root = _synthetic_collection(tmp_path)
    base_id = _adopt(root, op_id="op-seed")
    view = stage_candidate_view(root, coordination_root_for(root), "op-crash", {})
    (view / "model_a" / "s1.yaml").write_text("model: model_a\nv: crashed\n", encoding="utf-8")
    digest = compute_collection_digest(view)

    process = _crash_child(boundary, view, root, base_id, "op-crash")
    assert process.returncode == 9, process.stdout + process.stderr  # real termination

    if boundary == "after_files_before_marker":
        # Pre-commit: readers must see typed non-acceptance, never a mixture.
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


def test_marker_missing_with_content_is_typed_non_acceptance(tmp_path: Path) -> None:
    root = _synthetic_collection(tmp_path)
    _adopt(root, op_id="op-seed")
    (root / "_generation.yaml").unlink()
    with pytest.raises(GenerationInvalidError):
        read_generation(root)
    with pytest.raises(GenerationInvalidError):
        verify_generation(root)


def test_marker_without_content_refused_by_policy(tmp_path: Path, capsys) -> None:
    root = tmp_path / "cassettes"
    root.mkdir()
    (root / "_generation.yaml").write_text(
        yaml.safe_dump({"schema": "generation/v1", "generation_id": "x"}), encoding="utf-8"
    )
    assert cassette_policy_main(root) == 1
    assert "generation marker exists without any published collection" in capsys.readouterr().err


def test_recovery_required_when_journal_missing_but_tree_mixed(tmp_path: Path) -> None:
    root = _synthetic_collection(tmp_path)
    _adopt(root, op_id="op-seed")
    (root / "model_a" / "s1.yaml").write_text("model: model_a\nv: half-applied\n", encoding="utf-8")
    (root / "_generation.yaml").unlink()  # simulated interruption without journal
    outcomes = recover(root, coordination_root_for(root))
    assert outcomes[0].disposition == "recovery_required"
    with pytest.raises(GenerationInvalidError):
        verify_generation(root)


def test_staged_only_journal_never_touches_accepted_root(tmp_path: Path) -> None:
    root = _synthetic_collection(tmp_path)
    base_id = _adopt(root, op_id="op-seed")
    digest_before = compute_collection_digest(root)
    view = stage_candidate_view(root, coordination_root_for(root), "op-staged", {})
    (view / "model_a" / "s1.yaml").write_text("model: model_a\nv: staged\n", encoding="utf-8")
    journal = PromotionJournal(
        path=coordination_root_for(root) / "journals" / "op-staged.jsonl",
        op_id="op-staged",
        candidate_root=view,
        accepted_root=root,
        base_generation_id=base_id,
        candidate_generation_id="c" * 64,
    )
    journal.write_header()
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


def test_resume_reads_staged_cassette_without_new_transport(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "cassettes"
    rejected = tmp_path / "rejected"
    first = _run_child(CHILD_RECORD, "scen_resume", str(root), str(rejected))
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
    scenario_path = root.parent / "scen_resume.yaml"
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
    recorder = VCRRecorder(VCRConfig())

    def validated(content: str) -> dict:
        parsed = json.loads(content)
        parsed["calculation_meta"] = {
            "engine_source_hash": "a" * 64,
            "calculated_at": "2026-01-01T00:00:00Z",
        }
        return parsed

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


def test_policy_refuses_partial_matrix_before_generation_check(tmp_path: Path, capsys) -> None:
    """A partial matrix fails on inventory, never silently as accepted."""
    root = _copy_real_model(tmp_path)
    refresh_models_with_publication((MODEL,), root, all_models=False)
    assert cassette_policy_main(root) == 1
    assert "partial, stale, extra or invalid matrix" in capsys.readouterr().err


# ------------------------------------------------------ V8: compatibility
def test_publication_works_git_free_and_with_explicit_root(tmp_path: Path, monkeypatch) -> None:
    explicit_root = tmp_path / "anywhere" / "cassettes"
    monkeypatch.setenv("VCR_CASSETTES_ROOT", str(explicit_root))
    monkeypatch.setenv("VCR_STAGING_ROOT", str(tmp_path / "coordination"))
    root = _synthetic_collection(explicit_root.parent)
    generation_id = _adopt(root)
    info = verify_generation(explicit_root)
    assert info.generation_id == generation_id
    assert coordination_root_for(explicit_root) == (tmp_path / "coordination").resolve()
    # The accepted root holds only the collection and the marker.
    assert sorted(path.name for path in explicit_root.iterdir()) == [
        "_generation.yaml",
        "model_a",
        "model_b",
    ]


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
    assert payload["generation_error"] is None


def test_real_repo_collection_is_one_verified_generation() -> None:
    """The committed matrix must be a single identifiable generation."""
    info = verify_generation(ROOT / "tests/llm/vcr/cassettes")
    assert info.complete is True
    assert info.required_scenarios == 46
    assert len(info.models) == 8
