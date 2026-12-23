#!/usr/bin/env python3
"""Resumable one-scenario cassette recording with per-model and whole-run guards."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCENARIO_DIR = ROOT / "tests/llm/scenarios"
DEFAULT_CASSETTE_ROOT = ROOT / "tests/llm/vcr/cassettes"
CASSETTE_ROOT = DEFAULT_CASSETTE_ROOT
PAID_RUN_CONFIRMATION = "RUN_PAID_BENCHMARK"
sys.path.insert(0, str(ROOT))

from dataclasses import dataclass  # noqa: E402
from typing import Any  # noqa: E402

from python_helper.report_metadata import engine_source_hash  # noqa: E402
from scripts.local_env import load_local_env  # noqa: E402
from scripts.vcr_paths import resolve_rejected_root  # noqa: E402
from scripts.vcr_precommit import validate_model  # noqa: E402
from tests.llm.attempt_ledger import (  # noqa: E402
    LEDGER_ROOT_ENV,
    SCOPE_ENV,
    AttemptLedger,
    BudgetBlockedError,
    LedgerError,
    UnknownCostBlockedError,
    resolve_ledger_root,
)
from tests.llm.models import BENCHMARK_MODELS, get_model_profile, model_slug  # noqa: E402
from tests.llm.vcr.cassette import CassetteManifest  # noqa: E402
from tests.llm.vcr.publication import (  # noqa: E402
    GenerationError,
    GenerationInvalidError,
    LockUnavailableError,
    StaleBaseError,
    atomic_write_text,
    collection_completeness,
    compute_collection_digest,
    coordination_root_for,
    discard_candidate_view,
    journals_dir_for,
    list_journals,
    new_op_id,
    promote,
    publication_lock,
    read_generation,
    record_lock,
    record_scope_dir_for,
    require_no_legacy_record_scope,
    stage_candidate_view,
    verify_generation,
)


def slug(model: str) -> str:
    return model_slug(model)


def _absolute_storage_path(value: str | Path, *, name: str) -> Path:
    """Resolve one non-empty recording path before crossing a cwd boundary."""
    raw = str(value)
    if not raw.strip():
        raise ValueError(f"{name} must not be empty")
    return Path(raw).expanduser().resolve(strict=False)


def _cassette_root() -> Path:
    """Resolve the cassette root after local environment settings are loaded."""
    compatibility_override = Path(CASSETTE_ROOT)
    if compatibility_override != DEFAULT_CASSETTE_ROOT:
        return _absolute_storage_path(
            compatibility_override,
            name="VCR_CASSETTES_ROOT",
        )

    raw = os.environ.get("VCR_CASSETTES_ROOT")
    if raw is not None:
        return _absolute_storage_path(raw, name="VCR_CASSETTES_ROOT")
    return DEFAULT_CASSETTE_ROOT.resolve(strict=False)


def _rejected_root(environ: Mapping[str, str]) -> Path:
    """Resolve rejected-attempt storage to the same absolute path in parent and child."""
    return resolve_rejected_root(environ=environ)


def run(command: list[str], env: dict[str, str]) -> int:
    print("+", " ".join(command), flush=True)
    return subprocess.run(command, cwd=ROOT, env=env, check=False).returncode


def _finite_nonnegative(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{name} must be a finite non-negative number")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return number


def _finite_positive(name: str, value: object) -> float:
    number = _finite_nonnegative(name, value)
    if number <= 0:
        raise ValueError(f"{name} must be a finite number greater than zero")
    return number


def _require_paid_confirmation(parser: argparse.ArgumentParser) -> None:
    confirmation = os.environ.get("LLM_PAID_RUN_CONFIRMATION")
    if confirmation != PAID_RUN_CONFIRMATION:
        parser.error(
            "paid recording requires an explicit process-level acknowledgement: "
            f"LLM_PAID_RUN_CONFIRMATION={PAID_RUN_CONFIRMATION}"
        )


def _manifest_cost(manifest: Path, model: str) -> float:
    loaded = CassetteManifest.load(manifest, model)
    return sum(entry.cost for entry in loaded.entries.values())


def recorded_cost(model_dir: Path, model: str) -> float:
    """Return the accepted cost represented by one model manifest."""
    return _manifest_cost(model_dir / "_manifest.yaml", model)


def _cost_from_mapping(value: object, *, source: Path) -> float:
    try:
        return _finite_nonnegative(f"cost in {source}", value)
    except ValueError as exc:
        raise ValueError(f"invalid paid-cost metadata: {exc}") from exc


def accepted_cost_since(cassette_root: Path, *, since: float, model: str | None = None) -> float:
    """Count accepted paid calls written during the current recording session."""
    return _cost_since(cassette_root, since=since, model=model)


def staged_cost_since(
    staging_record_root: Path, *, since: float, model: str | None = None
) -> float:
    """Count staged (not yet accepted) paid calls written during this session."""
    return _cost_since(staging_record_root, since=since, model=model)


def _cost_since(root: Path, *, since: float, model: str | None = None) -> float:
    roots = [root / model] if model else list(root.glob("*"))
    total = 0.0
    for directory in roots:
        if not directory.is_dir():
            continue
        for path in directory.glob("*.yaml"):
            if path.name == "_manifest.yaml" or path.stat().st_mtime < since:
                continue
            try:
                payload = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError) as exc:
                raise ValueError(f"cannot read accepted cost from {path}: {exc}") from exc
            if not isinstance(payload, dict) or not isinstance(payload.get("meta"), dict):
                raise ValueError(f"accepted cassette {path} has no meta mapping")
            total += _cost_from_mapping(payload["meta"].get("cost"), source=path)
            total = _finite_nonnegative("accepted session cost", total)
    return total


def rejected_cost_since(rejected_root: Path, *, since: float, model: str | None = None) -> float:
    """Count rejected but billed calls written during the current recording session."""
    root = rejected_root / model if model else rejected_root
    total = 0.0
    if not root.exists():
        return total
    for path in root.rglob("*.json"):
        if path.stat().st_mtime < since:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot read rejected cost from {path}: {exc}") from exc
        metadata = payload.get("metadata") if isinstance(payload, dict) else None
        if not isinstance(metadata, dict):
            raise ValueError(f"rejected response {path} has no metadata mapping")
        total += _cost_from_mapping(metadata.get("cost"), source=path)
        total = _finite_nonnegative("rejected session cost", total)
    return total


def paid_cost_since(
    cassette_root: Path,
    rejected_root: Path,
    *,
    since: float,
    model: str | None = None,
    staging_record_root: Path | None = None,
) -> float:
    """Return accepted plus staged plus rejected billed cost for this session.

    Staged cassettes already represent billed calls; they are never counted
    twice when the same session later publishes them (publication copies the
    staged bytes without changing cost).
    """
    accepted = accepted_cost_since(cassette_root, since=since, model=model)
    staged = (
        staged_cost_since(staging_record_root, since=since, model=model)
        if staging_record_root is not None
        else 0.0
    )
    rejected = rejected_cost_since(rejected_root, since=since, model=model)
    return _finite_nonnegative("whole session cost", accepted + staged + rejected)


def _read_replace_scenarios(cassette_root: Path, model_slug_value: str) -> set[str]:
    """Scenarios with a live replacement authorization (intent v3)."""
    intent_path = _replace_intent_path(cassette_root, model_slug_value)
    try:
        payload = json.loads(intent_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    authorizations = payload.get("authorizations")
    if not isinstance(authorizations, dict):
        return set()
    return {
        str(scenario_id)
        for scenario_id, binding in authorizations.items()
        if isinstance(binding, dict) and binding.get("token")
    }


def _record_scope_dir(cassette_root: Path) -> Path:
    """Recording namespace scoped to THIS accepted root (#14/F14-02).

    Sibling roots sharing one ``VCR_STAGING_ROOT`` get disjoint staging,
    sidecars and intents; journals/locks stay under their own root-scoped
    authority.
    """
    return record_scope_dir_for(cassette_root)


def _staging_epoch_path(cassette_root: Path, model_slug_value: str) -> Path:
    return _record_scope_dir(cassette_root) / f"{model_slug_value}.epoch"


def _bump_staging_epoch(cassette_root: Path, model_slug_value: str) -> str:
    """Fence in-flight recordings out of a retired/replaced lifecycle.

    The epoch file lives OUTSIDE the removable staged directory, so deleting
    the staged tree can never reset the fence. The new value fences older
    in-flight responses: they are routed to the rejected register instead of
    resurrecting retired staging or overwriting the successor.
    """
    epoch_path = _staging_epoch_path(cassette_root, model_slug_value)
    epoch = f"{time.time_ns():024d}-{os.getpid()}"
    epoch_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(epoch_path, epoch + "\n")
    return epoch


def _staged_model_dir(cassette_root: Path, model_slug_value: str) -> Path:
    return _record_scope_dir(cassette_root) / model_slug_value


def _current_base_id(cassette_root: Path) -> str | None:
    """Return the accepted generation id, tolerating legacy pre-marker roots."""
    try:
        base = read_generation(cassette_root)
    except GenerationInvalidError:
        return None
    return base.generation_id if base is not None else None


def _staged_base_path(cassette_root: Path, model_slug_value: str) -> Path:
    return _record_scope_dir(cassette_root) / f"{model_slug_value}.base.json"


def _replace_intent_path(cassette_root: Path, model_slug_value: str) -> Path:
    return _record_scope_dir(cassette_root) / f"{model_slug_value}.replace-intent.json"


def write_replace_intent(
    coordination: Path, cassette_root: Path, model_slug_value: str, scenario_id: str
) -> int:
    """Authorize a replacement for EXACTLY one scenario (R5-F01).

    The authorization token is scenario-specific: authorizing scenario B
    never invalidates scenario A's in-flight operation, installed take or
    completion. Re-authorizing the SAME scenario supersedes only its own
    earlier authorization (pending/installed/completed markers cleared).
    """
    scenario_id = _validated_scenario_id(scenario_id)
    intent_path = _replace_intent_path(cassette_root, model_slug_value)
    with record_lock(cassette_root, model_slug_value):
        try:
            payload = json.loads(intent_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {"schema": "replace-intent/v3"}
        if not isinstance(payload, dict):
            payload = {"schema": "replace-intent/v3"}
        authorizations = payload.get("authorizations")
        if not isinstance(authorizations, dict):
            authorizations = {}
        authorizations[scenario_id] = {"token": uuid.uuid4().hex}
        payload["authorizations"] = authorizations
        payload["schema"] = "replace-intent/v3"
        # re-authorization supersedes ONLY this scenario's earlier markers
        for section in ("pending", "installed", "completed"):
            section_map = payload.get(section)
            if isinstance(section_map, dict) and scenario_id in section_map:
                del section_map[scenario_id]
                payload[section] = section_map
        atomic_write_text(intent_path, json.dumps(payload, sort_keys=True) + "\n")
    print(f"replacement intent recorded for staged scenario {scenario_id}")
    return 0


def _write_staged_base(cassette_root: Path, model_slug_value: str, base_id: str | None) -> None:
    payload = {"base_generation_id": base_id, "recorded_at": datetime.now(UTC).isoformat()}
    atomic_write_text(
        _staged_base_path(cassette_root, model_slug_value),
        json.dumps(payload, sort_keys=True) + "\n",
    )


@dataclass(frozen=True)
class StagedBaseBinding:
    """Typed staged-base sidecar state (F14-R04).

    ``absent`` and ``malformed`` are never equivalent to an explicit
    ``first`` record: only a durably written binding may authorise a
    publication.
    """

    state: str  # absent | first | bound | malformed
    base_generation_id: str | None
    path: Path


def read_staged_base_binding(cassette_root: Path, model_slug_value: str) -> StagedBaseBinding:
    path = _staged_base_path(cassette_root, model_slug_value)
    if not path.exists():
        return StagedBaseBinding("absent", None, path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return StagedBaseBinding("malformed", None, path)
    if not isinstance(payload, dict) or "base_generation_id" not in payload:
        return StagedBaseBinding("malformed", None, path)
    base_id = payload["base_generation_id"]
    if base_id is None:
        return StagedBaseBinding("first", None, path)
    if isinstance(base_id, str) and base_id:
        return StagedBaseBinding("bound", base_id, path)
    return StagedBaseBinding("malformed", None, path)


def prepare_staged_model(
    coordination: Path,
    cassette_root: Path,
    model_slug_value: str,
    model: str,
) -> Path:
    """Initialize (or resume) the staged candidate directory for one model.

    Seeding copies the accepted model generation and records the base
    generation identity;     manifest entries without a cassette file are
    dropped, so the documented delete-and-re-record repair queues the
    scenario for recording instead of blocking the recorder.
    """
    # R3-05: unqualified legacy staged state fails closed, never moves.
    require_no_legacy_record_scope(cassette_root)
    # R6-F04/R7-F02: reconcile interrupted publication cleanups BEFORE
    # seeding, so the resumed staged state reflects released published
    # bytes. An unresolved (interrupted/unknown) plan for THIS model is a
    # typed refusal — the operator must qualify it via the publication
    # recovery first; unrelated models are not blocked.
    _reconciled, unresolved_models = recover_pending_cleanups(cassette_root, model_slug_value)
    if model_slug_value in unresolved_models:
        raise GenerationError(
            f"an interrupted/unknown publication cleanup plan is unresolved "
            f"for {model_slug_value}; qualify it with "
            "scripts/vcr_publication.py recover (or resolve the plan "
            "explicitly) before recording — unrelated models are unaffected"
        )
    # Seeding is part of the staging lifecycle: under the exclusive model
    # lock so it cannot race a concurrent recorder's staged writes.
    with record_lock(cassette_root, model_slug_value):
        return _seed_staged_model_locked(coordination, cassette_root, model_slug_value, model)


def _seed_staged_model_locked(
    coordination: Path,
    cassette_root: Path,
    model_slug_value: str,
    model: str,
) -> Path:
    staged = _staged_model_dir(cassette_root, model_slug_value)
    has_work = False
    if staged.is_dir():
        has_work = (staged / "_manifest.yaml").exists() or any(
            path.name != "_manifest.yaml" for path in staged.glob("*.yaml")
        )
    if has_work:
        # R3-02: survivors stay authoritative, but the accepted inventory
        # still fills gaps so the staged candidate can become a complete,
        # publishable generation without any transport.
        accepted = cassette_root / model_slug_value
        staged_manifest_path = staged / "_manifest.yaml"
        if accepted.is_dir() and (accepted / "_manifest.yaml").exists():
            accepted_manifest = CassetteManifest.load(accepted / "_manifest.yaml", model)
            manifest = (
                CassetteManifest.load(staged_manifest_path, model)
                if staged_manifest_path.exists()
                else CassetteManifest(model=model)
            )
            filled = 0
            preserved_orphans: list[str] = []
            for scenario_id, entry in accepted_manifest.entries.items():
                if scenario_id in manifest.entries:
                    continue
                target = staged / entry.file
                if target.exists():
                    # R6-F01: an existing file WITHOUT a manifest entry is
                    # retained paid material (an unqualified orphan). Its
                    # bytes must never be overwritten merely because its
                    # manifest entry is missing — the orphan stays and the
                    # typed recovery outcome is reported to the operator.
                    preserved_orphans.append(entry.file)
                    continue
                source = accepted / entry.file
                if not source.exists():
                    continue
                shutil.copy2(source, target)
                manifest.entries[scenario_id] = entry
                filled += 1
            if filled:
                manifest.save(staged_manifest_path)
                print(
                    f"staged candidate filled {filled} missing accepted "
                    "scenario(s); survivors preserved",
                    flush=True,
                )
            if preserved_orphans:
                print(
                    "R6-F01 preserved orphan staged file(s) with no manifest "
                    f"entry: {', '.join(sorted(preserved_orphans))}. They are "
                    "retained paid recording material; reconcile them "
                    "explicitly (verify identity, then add manifest entries "
                    "or discard deliberately) before publication.",
                    flush=True,
                )
        return staged
    if not staged.exists():
        _bump_staging_epoch(cassette_root, model_slug_value)
    staged.mkdir(parents=True, exist_ok=True)
    _write_staged_base(cassette_root, model_slug_value, _current_base_id(cassette_root))
    accepted = cassette_root / model_slug_value
    if accepted.is_dir():
        # F14-R03: seeding must preserve already-scoped staged work (e.g.
        # migrated v0.8.0 recordings): accepted bytes fill gaps only, the
        # staged manifest keeps its extra entries and stays authoritative.
        for accepted_path in accepted.iterdir():
            target = staged / accepted_path.name
            if accepted_path.name == "_manifest.yaml" or target.exists():
                continue
            if accepted_path.is_dir():
                shutil.copytree(accepted_path, target)
            else:
                shutil.copy2(accepted_path, target)
        staged_manifest_path = staged / "_manifest.yaml"
        if not staged_manifest_path.exists() and (accepted / "_manifest.yaml").exists():
            shutil.copy2(accepted / "_manifest.yaml", staged_manifest_path)
        if staged_manifest_path.exists():
            manifest = CassetteManifest.load(staged_manifest_path, model)
            dropped = [
                scenario_id
                for scenario_id in manifest.entries
                if not (staged / f"{scenario_id}.yaml").exists()
            ]
            for scenario_id in dropped:
                del manifest.entries[scenario_id]
            if dropped:
                manifest.save(staged_manifest_path)
                print(
                    f"staged manifest dropped {len(dropped)} entry/entries without a "
                    "cassette file; they will be re-recorded",
                    flush=True,
                )
    return staged


def _validated_scenario_id(scenario_id: str) -> str:
    """Refuse anything that is not one safe path component."""
    if (
        not scenario_id
        or scenario_id in {".", ".."}
        or "/" in scenario_id
        or "\\" in scenario_id
        or Path(scenario_id).name != scenario_id
    ):
        raise ValueError(f"scenario id must be one safe path component: {scenario_id!r}")
    return scenario_id


def discard_staged_scenario(
    coordination: Path, cassette_root: Path, model_slug_value: str, scenario_id: str
) -> int:
    scenario_id = _validated_scenario_id(scenario_id)
    staged = _staged_model_dir(cassette_root, model_slug_value)
    if not staged.is_dir():
        print(f"no staged candidate directory for {model_slug_value}", file=sys.stderr)
        return 1
    cassette = staged / f"{scenario_id}.yaml"
    manifest_path = staged / "_manifest.yaml"
    if not cassette.exists() and not manifest_path.exists():
        print(
            f"nothing staged for scenario {scenario_id!r}; nothing to discard",
            file=sys.stderr,
        )
        return 1
    # Exclusive model lock: discard never races a recording or a publication.
    with record_lock(cassette_root, model_slug_value):
        if cassette.exists():
            cassette.unlink()
        if manifest_path.exists():
            manifest = CassetteManifest.load(manifest_path, _model_from_manifest(manifest_path))
            if scenario_id in manifest.entries:
                del manifest.entries[scenario_id]
                manifest.save(manifest_path)
    print(f"discarded staged scenario {scenario_id}")
    return 0


def _model_from_manifest(manifest_path: Path) -> str:
    payload = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("model"), str):
        raise ValueError(f"staged manifest {manifest_path} has no model field")
    return str(payload["model"])


def restart_staging(coordination: Path, cassette_root: Path, model_slug_value: str) -> int:
    staged = _staged_model_dir(cassette_root, model_slug_value)
    # R3-05: unqualified legacy staged state fails closed, never moves.
    require_no_legacy_record_scope(cassette_root)
    # Exclusive model lock: restart never races a recording or a publication.
    with record_lock(cassette_root, model_slug_value):
        # Epoch bump BEFORE delete: a kill between bump and delete still
        # fences in-flight recordings out of the retired lifecycle.
        _bump_staging_epoch(cassette_root, model_slug_value)
        if staged.is_dir():
            shutil.rmtree(staged)
            print(f"removed staged candidate directory {staged}")
        else:
            print(f"no staged candidate directory for {model_slug_value}")
        _staged_base_path(cassette_root, model_slug_value).unlink(missing_ok=True)
        _replace_intent_path(cassette_root, model_slug_value).unlink(missing_ok=True)
    return 0


def _published_snapshot_problems(
    cassette_root: Path,
    model: str,
    model_slug_value: str,
    published_scenarios: dict[str, dict[str, str]],
) -> list[str]:
    """Qualify the ACTUAL accepted data + plan identities (R9-F02).

    ``verify_generation`` recomputes the accepted collection digest (not just
    the marker structure) and every planned scenario's bytes/response
    identity must correspond to the real committed snapshot before any
    destructive release.
    """
    try:
        verify_generation(cassette_root)
    except GenerationInvalidError as exc:
        return [f"accepted generation fails verification: {exc}"]
    manifest_path = cassette_root / model_slug_value / "_manifest.yaml"
    if not manifest_path.exists():
        return ["accepted model manifest is missing"]
    try:
        manifest = CassetteManifest.load(manifest_path, model)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return [f"accepted model manifest is unreadable: {exc}"]
    problems: list[str] = []
    for scenario_id, identity in sorted(published_scenarios.items()):
        entry = manifest.entries.get(scenario_id)
        if entry is None:
            problems.append(f"scenario {scenario_id} is absent from the accepted manifest")
            continue
        file_path = cassette_root / model_slug_value / entry.file
        if not file_path.exists():
            problems.append(f"scenario {scenario_id} cassette file is absent")
            continue
        actual_bytes = hashlib.sha256(file_path.read_bytes()).hexdigest()
        if actual_bytes != identity.get("bytes"):
            problems.append(f"scenario {scenario_id} accepted bytes disagree with the plan")
        if entry.response_content_sha256 != identity.get("response"):
            problems.append(f"scenario {scenario_id} accepted response identity disagrees")
    return problems


def recover_pending_cleanups(
    cassette_root: Path, model_slug_value: str | None = None
) -> tuple[int, set[str]]:
    """Qualify and reconcile publication cleanup plans (R7-F01/F02, R8-F01).

    The cleanup plan is persisted while the publisher holds the root
    publication lock and remains protected until its outcome is reconciled.
    Observing the plan therefore happens under NON-BLOCKING acquisition of
    that same publication lock: a held lock means a cooperating publisher
    (or recovery) is live, so every plan is preserved, never retired — the
    absence of a journal does not prove that the owner has stopped. The
    flock authority is qualified liveness; no PID/age heuristic is used.

    With the lock free (no live publisher) qualification uses the actual
    committed operation and its identities:

    - valid marker ``op_id == plan.op_id`` → reconcile only when the journal
      is COMMITTED (or PROMOTING interrupted after the marker commit point)
      AND marker/base/digest/generation identities match the plan and
      journal; any disagreement preserves the plan unresolved;
    - journal ``STAGED``/``ROLLED_BACK`` → provably never landed → retire
      WITHOUT release; no journal (dead publisher before commit protocol)
      → abandoned pre-commit → retire WITHOUT release unless the marker is
      invalid (an unreadable marker is never proof of anything);
    - journal ``COMMITTED`` with a newer valid marker op → superseded →
      retire WITHOUT release;
    - journal ``PROMOTING``, invalid generation marker, inconsistent
      state, malformed/unreadable plan → preserved + unresolved for the
      owning model (typed prepare refusal).

    Unresolved state is never cleared because another plan for the same
    model was reconciled. Returns ``(reconciled_count, unresolved_slugs)``.
    """
    journals_root = journals_dir_for(cassette_root)
    if not journals_root.is_dir():
        return 0, set()
    plan_paths = sorted(journals_root.glob("*.cleanup-plan.json"))
    if not plan_paths:
        return 0, set()
    unresolved: set[str] = set()

    def _plan_slug(plan_path: Path) -> str | None:
        try:
            payload = json.loads(plan_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        slug = payload.get("model_slug") if isinstance(payload, dict) else None
        return slug if isinstance(slug, str) else None

    lock = publication_lock(cassette_root, timeout=0)
    try:
        lock.__enter__()
    except LockUnavailableError:
        # A live cooperating writer (publisher or publication recovery) owns
        # the outcome; never retire its plan.
        for plan_path in plan_paths:
            slug = _plan_slug(plan_path)
            if slug is not None:
                unresolved.add(slug)
            elif model_slug_value is not None:
                unresolved.add(model_slug_value)
        return 0, unresolved
    try:
        try:
            marker = read_generation(cassette_root)
            marker_state = "valid" if marker is not None else "absent"
        except GenerationInvalidError:
            marker = None
            marker_state = "invalid"
        verified_marker = None
        if marker_state == "valid":
            try:
                verified_marker = verify_generation(cassette_root)
            except GenerationInvalidError:
                verified_marker = None
        journals_by_op = {journal.op_id: journal for journal in list_journals(cassette_root)}
        reconciled = 0
        for plan_path in plan_paths:
            try:
                plan = json.loads(plan_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                print(
                    f"cleanup plan {plan_path.name} is unreadable; preserved for operator",
                    flush=True,
                )
                if model_slug_value is not None:
                    unresolved.add(model_slug_value)
                continue
            if not isinstance(plan, dict) or plan.get("schema") != "cleanup-plan/v1":
                print(
                    f"cleanup plan {plan_path.name} has an unknown schema; preserved",
                    flush=True,
                )
                if model_slug_value is not None:
                    unresolved.add(model_slug_value)
                continue
            plan_op = plan.get("op_id")
            plan_model = plan.get("model")
            plan_slug = plan.get("model_slug")
            scenarios = plan.get("scenarios")
            if not (
                isinstance(plan_op, str)
                and isinstance(plan_model, str)
                and isinstance(plan_slug, str)
                and isinstance(scenarios, dict)
            ):
                print(
                    f"cleanup plan {plan_path.name} is malformed; preserved for operator",
                    flush=True,
                )
                if model_slug_value is not None:
                    unresolved.add(model_slug_value)
                continue
            journal = journals_by_op.get(plan_op)
            journal_state = journal.state if journal is not None else None

            if marker_state == "valid" and marker is not None and marker.op_id == plan_op:
                applicable = (
                    verified_marker is not None
                    and journal_state in ("COMMITTED", "PROMOTING")
                    and marker.base_generation_id == plan.get("parent_base")
                    and marker.collection_digest == plan.get("candidate_collection_digest")
                    and journal is not None
                    and journal.candidate_generation_id == marker.generation_id
                )
                snapshot_problems = (
                    _published_snapshot_problems(cassette_root, plan_model, plan_slug, scenarios)
                    if applicable
                    else ["unqualified generation/journal identities"]
                )
                if not applicable or snapshot_problems:
                    unresolved.add(plan_slug)
                    print(
                        f"cleanup plan {plan_op} matches marker op but accepted "
                        "data/committed identities disagree ("
                        + "; ".join(snapshot_problems[:3])
                        + "); preserved unresolved",
                        flush=True,
                    )
                    continue
                try:
                    with record_lock(cassette_root, plan_slug):
                        release_published_staging(
                            cassette_root,
                            plan_model,
                            plan_slug,
                            scenarios,
                            marker.generation_id,
                            published_parent_base=plan.get("parent_base"),
                            plan_path=plan_path,
                        )
                    reconciled += 1
                    print(
                        f"reconciled committed-publication cleanup for {plan_slug} "
                        f"(generation {marker.generation_id[:12]})",
                        flush=True,
                    )
                except (
                    GenerationError,
                    StaleBaseError,
                    ValueError,
                    yaml.YAMLError,
                    OSError,
                ) as exc:
                    print(
                        f"cleanup reconciliation for {plan_slug} refused: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                    unresolved.add(plan_slug)
            elif journal_state == "PROMOTING":
                unresolved.add(plan_slug)
                print(
                    f"cleanup plan {plan_op} belongs to an interrupted "
                    "publication (PROMOTING); preserved — run "
                    "scripts/vcr_publication.py recover first",
                    flush=True,
                )
            elif journal_state in ("STAGED", "ROLLED_BACK"):
                plan_path.unlink(missing_ok=True)
                print(
                    f"retired non-committed cleanup plan {plan_op} (journal {journal_state})",
                    flush=True,
                )
            elif journal_state == "COMMITTED":
                if marker_state != "valid" or marker is None:
                    unresolved.add(plan_slug)
                    print(
                        f"cleanup plan {plan_op} has a committed journal but the "
                        "generation marker is absent/invalid; preserved unresolved",
                        flush=True,
                    )
                    continue
                plan_path.unlink(missing_ok=True)
                print(
                    f"retired superseded cleanup plan {plan_op} (newer committed publication)",
                    flush=True,
                )
            elif marker_state == "invalid":
                unresolved.add(plan_slug)
                print(
                    f"cleanup plan {plan_op}: generation marker is invalid; "
                    "cannot prove abandonment — preserved unresolved",
                    flush=True,
                )
            elif journal_state is None:
                # Publication lock is free (no live publisher) and the
                # publication never entered the commit protocol: genuinely
                # abandoned pre-promotion attempt → retire WITHOUT release.
                plan_path.unlink(missing_ok=True)
                print(
                    f"retired abandoned pre-promotion cleanup plan {plan_op}",
                    flush=True,
                )
            else:
                unresolved.add(plan_slug)
                print(
                    f"cleanup plan {plan_op} has an unknown journal state "
                    f"{journal_state!r}; preserved unresolved",
                    flush=True,
                )
    finally:
        lock.__exit__(None, None, None)
    return reconciled, unresolved


def release_published_staging(
    cassette_root: Path,
    model: str,
    model_slug_value: str,
    published_scenarios: dict[str, dict[str, str]],
    published_generation_id: str,
    *,
    published_parent_base: str | None,
    plan_path: Path | None = None,
) -> None:
    """Release exactly the published takes from staging (R4-F04/R5-F04).

    ``published_scenarios`` maps each published scenario to its FULL
    snapshot identity: ``{"bytes": <sha256 of cassette bytes>,
    "response": <response identity>, "auth": <authorization token>}``,
    captured at candidate materialization (before promotion).

    Recovery contract, in durable order (each step idempotent):

    1. the reduced staged manifest is persisted FIRST (atomic) — released
       bytes become unreachable through staging at this point;
    2. released files are unlinked (missing_ok);
    3. orphan cassettes are released ONLY when their exact bytes match a
       published take's bytes — never by filename;
    4. the base sidecar is rebound only on proven ancestry (the recorded
       binding IS the published parent);
    5. the intent loses only entries whose authorization token AND
       recording identities match the published snapshot for THEIR OWN
       scenario; newer authorizations survive untouched.
    """
    staged_dir = _staged_model_dir(cassette_root, model_slug_value)
    manifest_path = staged_dir / "_manifest.yaml"
    staged_manifest = (
        CassetteManifest.load(manifest_path, model)
        if manifest_path.exists()
        else CassetteManifest(model=model)
    )
    published_bytes = {identity["bytes"] for identity in published_scenarios.values()}
    kept_entries: dict[str, Any] = {}
    for scenario_id, entry in staged_manifest.entries.items():
        snapshot = published_scenarios.get(scenario_id)
        staged_file = staged_dir / entry.file
        identical = (
            snapshot is not None
            and staged_file.exists()
            and hashlib.sha256(staged_file.read_bytes()).hexdigest() == snapshot["bytes"]
        )
        if identical:
            continue
        kept_entries[scenario_id] = entry
    # (1) manifest FIRST — the recovery contract's ordering guarantee.
    staged_manifest.entries = kept_entries
    if kept_entries or not published_scenarios:
        staged_manifest.save(manifest_path)
    else:
        manifest_path.unlink(missing_ok=True)
    # (2) release published bytes; (3) release orphans ONLY by exact byte
    # identity with a published take (same filename with different bytes is
    # preserved — it is someone's unqualified work).
    print(
        sorted(path.name for path in staged_dir.glob("*")) if staged_dir.is_dir() else "gone",
        "| kept:",
        sorted(entry.file for entry in kept_entries.values()),
        "| released_scenarios:",
        list(published_scenarios),
    )
    if staged_dir.is_dir():
        kept_files = {entry.file for entry in kept_entries.values()}
        for leftover in sorted(staged_dir.glob("*.yaml")):
            if leftover.name == "_manifest.yaml" or leftover.name in kept_files:
                continue
            if hashlib.sha256(leftover.read_bytes()).hexdigest() in published_bytes:
                leftover.unlink(missing_ok=True)
    # (4) ancestry-proven rebind only.
    binding = read_staged_base_binding(cassette_root, model_slug_value)
    ancestry_ok = (
        binding.state == "bound" and binding.base_generation_id == published_parent_base
    ) or (binding.state == "first" and published_parent_base is None)
    if ancestry_ok:
        _write_staged_base(cassette_root, model_slug_value, published_generation_id)
    # (5) intent scrub — per-scenario authorization + recording identity.
    intent_path = _replace_intent_path(cassette_root, model_slug_value)
    if intent_path.exists():
        try:
            payload = json.loads(intent_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict):
            original_completed = payload.get("completed")
            original_completed = (
                dict(original_completed) if isinstance(original_completed, dict) else {}
            )
            released_scenarios = set()
            for scenario_id, binding in original_completed.items():
                snapshot = published_scenarios.get(scenario_id)
                if (
                    isinstance(binding, dict)
                    and snapshot is not None
                    and binding.get("auth") == snapshot.get("auth")
                    and binding.get("sha") == snapshot.get("response")
                ):
                    # Completed take of the published authorization.
                    released_scenarios.add(scenario_id)
            snapshot_installed = payload.get("installed")
            snapshot_installed = snapshot_installed if isinstance(snapshot_installed, dict) else {}
            for scenario_id, marker in snapshot_installed.items():
                snapshot = published_scenarios.get(scenario_id)
                if (
                    isinstance(marker, dict)
                    and snapshot is not None
                    and marker.get("auth") == snapshot.get("auth")
                    and marker.get("cassette_sha256") == snapshot.get("bytes")
                ):
                    # Installed-only take (completion interrupted) whose
                    # bytes were published by this receipt.
                    released_scenarios.add(scenario_id)
            completed = payload.get("completed")
            if isinstance(completed, dict):
                payload["completed"] = {
                    scenario: entry_binding
                    for scenario, entry_binding in completed.items()
                    if scenario not in released_scenarios
                }
            pending = payload.get("pending")
            if isinstance(pending, dict):
                payload["pending"] = {
                    scenario: marker
                    for scenario, marker in pending.items()
                    if scenario not in released_scenarios
                }
            installed = payload.get("installed")
            if isinstance(installed, dict):
                payload["installed"] = {
                    scenario: marker
                    for scenario, marker in installed.items()
                    if scenario not in released_scenarios
                }
            scenarios = payload.get("scenarios")
            if isinstance(scenarios, list):
                payload["scenarios"] = [
                    scenario for scenario in scenarios if scenario not in released_scenarios
                ]
            authorizations = payload.get("authorizations")
            if isinstance(authorizations, dict):
                payload["authorizations"] = {
                    scenario: auth_binding
                    for scenario, auth_binding in authorizations.items()
                    if scenario not in released_scenarios
                }
            atomic_write_text(intent_path, json.dumps(payload, sort_keys=True) + "\n")
    if staged_dir.is_dir() and not any(staged_dir.iterdir()):
        staged_dir.rmdir()
    if plan_path is not None:
        # Reconciliation complete: retire the cleanup plan.
        plan_path.unlink(missing_ok=True)


def _publish_staged(
    coordination: Path,
    cassette_root: Path,
    model: str,
    model_slug_value: str,
    required_ids: set[str],
    *,
    cleanup_hook: Callable[[], None] | None = None,
    promotion_fault_hook: Callable[[str], None] | None = None,
) -> None:
    """Publish one model under the root publication lock (R8-F01).

    Holding the publication lock from BEFORE the cleanup plan is persisted
    through its outcome reconciliation is the qualified liveness authority:
    a concurrent recovery observing a plan cannot retire it while this
    publisher can still legally progress (flock, not PID/age guessing).
    """
    with publication_lock(cassette_root):
        _publish_staged_locked(
            coordination,
            cassette_root,
            model,
            model_slug_value,
            required_ids,
            cleanup_hook=cleanup_hook,
            promotion_fault_hook=promotion_fault_hook,
        )


def _publish_staged_locked(
    coordination: Path,
    cassette_root: Path,
    model: str,
    model_slug_value: str,
    required_ids: set[str],
    *,
    cleanup_hook: Callable[[], None] | None = None,
    promotion_fault_hook: Callable[[str], None] | None = None,
) -> None:
    """Validate the merged candidate view and promote it as one generation.

    The candidate view is materialized first and validated in place; its
    digest, not the mutable staging directory, is what promotion binds to.
    A staged snapshot derived from an older base is refused: publishing it
    would silently revert a newer accepted generation.
    """
    staged_dir = _staged_model_dir(cassette_root, model_slug_value)
    staged_base_binding = read_staged_base_binding(cassette_root, model_slug_value)
    current_base = _current_base_id(cassette_root)
    # F14-R04: the binding state is typed. A missing or malformed sidecar is
    # never equivalent to an explicit first-generation binding.
    if staged_base_binding.state == "absent":
        raise StaleBaseError(
            "staged candidate base binding is missing; this staged work cannot "
            "be proven to descend from the accepted generation — run "
            "--restart-staging to re-seed the staged work"
        )
    if staged_base_binding.state == "malformed":
        raise StaleBaseError(
            "staged candidate base binding is malformed; discard the corrupt "
            f"sidecar {staged_base_binding.path.name} and re-seed the staged work"
        )
    staged_base = staged_base_binding.base_generation_id
    if staged_base != current_base:
        # The binding must exist and match: a stale binding means this staged
        # work cannot be proven to descend from the accepted generation —
        # publishing it could revert a newer one. (A None binding is
        # legitimate only as an explicit first-generation record.)
        raise StaleBaseError(
            "staged candidate base binding stale "
            f"(recorded={staged_base[:12] if staged_base else None}, "
            f"accepted={current_base[:12] if current_base else None}); "
            "run --restart-staging to re-seed the staged work from the "
            "current accepted generation"
        )
    # R9-F03: candidate material + intent/completion evidence are
    # captured as ONE consistent snapshot under the model lock (lock order
    # publication_lock -> record_lock) so a concurrent authorized recorder
    # commit cannot mix its authorization into another publication's
    # cleanup plan. The lock is released before validation/promotion.
    with record_lock(cassette_root, model_slug_value):
        op = new_op_id()
        view = stage_candidate_view(
            cassette_root,
            coordination,
            op,
            {model_slug_value: staged_dir},
        )
        # R5-F04: capture the published-snapshot identity at candidate
        # materialization, BEFORE promotion — never from mutable live metadata
        # afterwards. Full per-scenario identity: cassette bytes, response
        # identity and the authorizing token.
        intent_snapshot_path = _replace_intent_path(cassette_root, model_slug_value)
        intent_snapshot: dict[str, Any] = {}
        if intent_snapshot_path.exists():
            try:
                loaded_snapshot = json.loads(intent_snapshot_path.read_text(encoding="utf-8"))
                if isinstance(loaded_snapshot, dict):
                    intent_snapshot = loaded_snapshot
            except (OSError, json.JSONDecodeError):
                intent_snapshot = {}
        published_scenarios: dict[str, dict[str, str]] = {}
        published_manifest_path = view / model_slug_value / "_manifest.yaml"
        if published_manifest_path.exists():
            published_manifest = CassetteManifest.load(published_manifest_path, model)
            snapshot_completed = intent_snapshot.get("completed")
            snapshot_completed = snapshot_completed if isinstance(snapshot_completed, dict) else {}
            snapshot_installed = intent_snapshot.get("installed")
            snapshot_installed = snapshot_installed if isinstance(snapshot_installed, dict) else {}
            for scenario_id, entry in published_manifest.entries.items():
                file_path = view / model_slug_value / entry.file
                completed_binding = snapshot_completed.get(scenario_id)
                installed_binding = snapshot_installed.get(scenario_id)
                bytes_sha = hashlib.sha256(file_path.read_bytes()).hexdigest()
                response_id = entry.response_content_sha256
                # R10-F01: a live authorization token authorizes recording;
                # it does NOT prove ownership of the copied recording.
                # Qualify the published snapshot's completion identity ONLY
                # from evidence that binds this exact take: completed binding
                # with matching response identity, or installed binding with
                # matching bytes and response identity. Otherwise no
                # completion may be consumed by cleanup.
                proven_auth: str | None = None
                if (
                    isinstance(completed_binding, dict)
                    and completed_binding.get("sha") == response_id
                    and isinstance(completed_binding.get("auth"), str)
                ):
                    proven_auth = completed_binding["auth"]
                elif (
                    isinstance(installed_binding, dict)
                    and installed_binding.get("cassette_sha256") == bytes_sha
                    and installed_binding.get("response_identity") == response_id
                    and isinstance(installed_binding.get("auth"), str)
                ):
                    proven_auth = installed_binding["auth"]
                published_scenarios[scenario_id] = {
                    "bytes": bytes_sha,
                    "response": response_id,
                    "auth": proven_auth,
                }
            # R7-F01: persist the cleanup reconciliation PLAN before the
            # publication commit point, bound to the exact publication op_id.
            # The plan alone never authorizes cleanup — qualification against
            # the promotion journal/marker happens in recover_pending_cleanups.
            cleanup_plan = {
                "schema": "cleanup-plan/v1",
                "op_id": op,
                "model": model,
                "model_slug": model_slug_value,
                "parent_base": staged_base,
                "candidate_collection_digest": compute_collection_digest(view),
                "scenarios": published_scenarios,
            }
            atomic_write_text(
                journals_dir_for(cassette_root) / f"{op}.cleanup-plan.json",
                json.dumps(cleanup_plan, sort_keys=True) + "\n",
            )
    try:
        # Canonical validation of the changed model inside the merged view.
        candidate_errors = validate_model(model, cassette_root=str(view))
        if candidate_errors:
            raise GenerationError(
                "staged candidate rejected by canonical validation: "
                + "; ".join(candidate_errors[:5])
            )
        digest = compute_collection_digest(view)
        # Promotion is bound to the staged base binding, never to a reread:
        # if another writer advanced the accepted generation after seeding,
        # promote's stale-base check refuses instead of silently reverting.
        base_id = staged_base
        required_slugs = tuple(model_slug(m) for m in BENCHMARK_MODELS)
        models_present = tuple(sorted(path.name for path in view.iterdir() if path.is_dir()))
        complete = collection_completeness(view, required_slugs, required_ids)
        kind = "FIRST" if base_id is None else "SINGLE_MODEL"
        receipt = promote(
            view,
            cassette_root,
            coordination,
            publication_kind=kind,
            complete=complete,
            engine_source_hash=engine_source_hash(ROOT),
            models=models_present,
            required_scenarios=len(required_ids),
            validated_digest=digest,
            base_generation_id=base_id,
            op_id=op,
            fault_hook=promotion_fault_hook,
            lock_already_held=True,
        )
    finally:
        discard_candidate_view(view)
    # Cleanup only after the promotion receipt is persisted, under the model
    # lock so a concurrent recorder cannot be racing the removal. The
    # release is bound to the published snapshot (F14-R02): staged bytes
    # committed after the snapshot survive; no epoch bump retires in-flight
    # recording work.
    # R5-F04: the composition boundary sits BETWEEN promotion and the
    # cleanup lock section — promotion is committed (its lock released), a
    # concurrent recorder may commit here, and cleanup must still preserve
    # that work.
    # R6-F04: persist the durable cleanup reconciliation state FIRST, bound
    # to the publication receipt — an interruption before/during cleanup is
    # then recoverable by a fresh production invocation without repeating
    # promotion.
    cleanup_state = {
        "schema": "cleanup-recovery/v1",
        "model": model,
        "model_slug": model_slug_value,
        "generation_id": receipt.generation_id,
        "parent_base": receipt.base_generation_id,
        "scenarios": published_scenarios,
    }
    cleanup_state_path = journals_dir_for(cassette_root) / (f"{receipt.op_id}.cleanup.json")
    atomic_write_text(cleanup_state_path, json.dumps(cleanup_state, sort_keys=True) + "\n")
    if cleanup_hook is not None:
        cleanup_hook()
    with record_lock(cassette_root, model_slug_value):
        snapshot_problems = _published_snapshot_problems(
            cassette_root, model, model_slug_value, published_scenarios
        )
        if snapshot_problems:
            # R9-F02: destructive cleanup requires qualified accepted data;
            # preserve staging and the durable plan for truthful recovery.
            raise GenerationError(
                "published snapshot cannot be qualified for cleanup release: "
                + "; ".join(snapshot_problems[:5])
                + "; staging and cleanup plan preserved"
            )
        release_published_staging(
            cassette_root,
            model,
            model_slug_value,
            published_scenarios,
            receipt.generation_id,
            published_parent_base=receipt.base_generation_id,
            plan_path=journals_dir_for(cassette_root) / f"{op}.cleanup-plan.json",
        )
        # Cleanup fully reconciled: retire the durable recovery state.
        cleanup_state_path.unlink(missing_ok=True)
    print(
        f"published generation {receipt.generation_id[:12]} "
        f"(kind={receipt.publication_kind}, complete={receipt.complete}, "
        f"base={receipt.base_generation_id[:12] if receipt.base_generation_id else None}, "
        f"receipt={receipt.receipt_path})"
    )


def select_scenarios(paths: list[Path], requested: str | None) -> list[Path]:
    """Select one exact scenario or return the complete sorted list."""
    ordered = sorted(paths)
    if not requested:
        return ordered
    matches = [path for path in ordered if path.stem == requested]
    if not matches:
        raise ValueError(f"No exact scenario matches {requested!r}")
    return matches


def _resolve_limit(
    parser: argparse.ArgumentParser,
    *,
    explicit: float | None,
    environment_name: str,
) -> float:
    if explicit is not None:
        value = explicit
    elif environment_name in os.environ:
        try:
            value = float(os.environ[environment_name])
        except ValueError as exc:
            parser.error(f"{environment_name} must be a number: {exc}")
    else:
        parser.error(
            f"{environment_name} is required; set it in the process environment, "
            ".env, or the matching CLI option"
        )
    try:
        return _finite_positive(f"{environment_name} / CLI limit", value)
    except ValueError as exc:
        parser.error(str(exc))


def _budget_blocked(label: str, current: float, limit: float) -> bool:
    if current < limit:
        return False
    print(
        f"COST GUARD: {label} has paid ${current:.6f}; limit is ${limit:.6f}",
        file=sys.stderr,
    )
    return True


def _budget_exceeded(label: str, current: float, limit: float) -> bool:
    if current <= limit:
        return False
    print(
        f"COST GUARD EXCEEDED: {label} paid ${current:.6f}; limit is ${limit:.6f}. "
        "Billing is reported only after a response, so the request that crossed the limit "
        "was stopped immediately after accounting and no further request will start.",
        file=sys.stderr,
    )
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model")
    parser.add_argument("--scenario")
    parser.add_argument("--init-scope-only", action="store_true")
    parser.add_argument(
        "--discard-staged-scenario",
        metavar="SCENARIO_ID",
        help="Offline staging maintenance: remove one staged cassette and its "
        "manifest entry from the candidate directory (never touches the accepted root).",
    )
    parser.add_argument(
        "--replace-staged-scenario",
        metavar="SCENARIO_ID",
        help="Offline staging maintenance: record explicit replacement intent "
        "for one scenario - the next recording of it bypasses the existing "
        "staged and accepted cassettes and records fresh into staging "
        "(never touches the accepted root).",
    )
    parser.add_argument(
        "--restart-staging",
        action="store_true",
        help="Offline staging maintenance: remove the staged candidate directory "
        "for the model so the next run reseeds it from the accepted generation.",
    )
    parser.add_argument(
        "--max-cost-per-model-usd",
        type=float,
        default=None,
        help="Required positive per-model paid-cost guard; accepted and rejected responses count.",
    )
    parser.add_argument(
        "--max-total-cost-usd",
        type=float,
        default=None,
        help="Required positive whole-session paid-cost guard across all models.",
    )
    args = parser.parse_args()
    load_local_env()
    if not args.init_scope_only:
        if not args.model:
            parser.error("--model is required unless --init-scope-only is used")
        get_model_profile(args.model)

    try:
        cassette_root = _cassette_root()
        rejected_root = _rejected_root(os.environ)
    except ValueError as exc:
        parser.error(str(exc))

    coordination = coordination_root_for(cassette_root)
    model_slug_value = slug(args.model) if args.model else ""

    # Offline staging maintenance never requires an API key, a budget scope,
    # or any paid capability.
    if args.discard_staged_scenario:
        if not args.model:
            parser.error("--model is required for --discard-staged-scenario")
        return discard_staged_scenario(
            coordination, cassette_root, model_slug_value, args.discard_staged_scenario
        )
    if args.restart_staging:
        if not args.model:
            parser.error("--model is required for --restart-staging")
        return restart_staging(coordination, cassette_root, model_slug_value)
    if args.replace_staged_scenario:
        if not args.model:
            parser.error("--model is required for --replace-staged-scenario")
        return write_replace_intent(
            coordination, cassette_root, model_slug_value, args.replace_staged_scenario
        )

    per_model_limit = _resolve_limit(
        parser,
        explicit=args.max_cost_per_model_usd,
        environment_name="LLM_MAX_COST_PER_MODEL_USD",
    )
    total_limit = _resolve_limit(
        parser,
        explicit=args.max_total_cost_usd,
        environment_name="LLM_MAX_TOTAL_COST_USD",
    )
    if not os.environ.get("OPENROUTER_API_KEY"):
        parser.error("OPENROUTER_API_KEY is required")

    env = os.environ.copy()
    env.update(
        {
            "LLM_PROVIDER": "openrouter",
            "LLM_MODEL": args.model,
            "VCR_MODE": "record",
            "VCR_CASSETTES_ROOT": str(cassette_root),
            "VCR_REJECTED_ROOT": str(rejected_root),
            # The child pytest process performs an independent fail-closed
            # accounting pass. Propagate effective CLI/.env limits explicitly.
            "LLM_MAX_COST_PER_MODEL_USD": format(per_model_limit, ".17g"),
            "LLM_MAX_TOTAL_COST_USD": format(total_limit, ".17g"),
        }
    )
    model_slug = slug(args.model) if args.model else ""
    model_dir = cassette_root / model_slug
    started_at = time.time()
    try:
        raw_session_started_at = float(env.get("LLM_RECORDING_STARTED_AT", started_at))
        session_started_at = _finite_nonnegative(
            "LLM_RECORDING_STARTED_AT",
            raw_session_started_at,
        )
    except ValueError as exc:
        parser.error(f"LLM_RECORDING_STARTED_AT must be a finite epoch number: {exc}")
    if session_started_at > started_at + 1:
        parser.error("LLM_RECORDING_STARTED_AT cannot be in the future")

    # Durable budget scope is resolved lazily: pure offline validation of existing
    # cassettes never needs a paid scope, but the first missing cassette does.
    ledger_root = resolve_ledger_root(None)
    ledger: AttemptLedger | None = None

    def _ensure_ledger() -> AttemptLedger:
        nonlocal ledger
        if ledger is not None:
            return ledger
        explicit_scope = os.environ.get(SCOPE_ENV)
        if explicit_scope:
            scope_id = explicit_scope
        else:
            parser.error(
                f"paid recording requires an explicit budget scope: set {SCOPE_ENV} "
                "to an authorized scope id (NEW via LLM_BUDGET_NEW=1, otherwise RESUME); "
                "a recording timestamp is never a budget authorization"
            )
        try:
            if os.environ.get("LLM_BUDGET_NEW") == "1":
                ledger = AttemptLedger.new_scope(
                    scope_id,
                    per_model_limit=per_model_limit,
                    total_limit=total_limit,
                    root=ledger_root,
                )
                print(f"NEW budget scope {scope_id}", flush=True)
            else:
                # An explicit scope without LLM_BUDGET_NEW means RESUME: a missing
                # marker is a hard failure, never an implicit new budget.
                ledger = AttemptLedger.resume(
                    scope_id,
                    per_model_limit=per_model_limit,
                    total_limit=total_limit,
                    root=ledger_root,
                )
                print(f"RESUME budget scope {scope_id}", flush=True)
        except LedgerError as exc:
            parser.error(str(exc))
        env[SCOPE_ENV] = scope_id
        env[LEDGER_ROOT_ENV] = str(ledger_root)
        return ledger

    if args.init_scope_only:
        _ensure_ledger()
        return 0

    try:
        scenarios = select_scenarios(list(SCENARIO_DIR.glob("*.yaml")), args.scenario)
    except ValueError as exc:
        parser.error(str(exc))

    staged_dir = prepare_staged_model(coordination, cassette_root, model_slug, args.model)
    # The skip-playback env must point at the SAME scoped staging root the
    # recorder writes to (F14-02 scoping).
    staging_record_root = _record_scope_dir(cassette_root)

    failures: list[str] = []
    skipped = 0
    for path in scenarios:
        cassette = model_dir / f"{path.stem}.yaml"
        env["IPBOX_SCENARIO"] = path.stem
        staged_cassette = staged_dir / f"{path.stem}.yaml"
        replace_intents = _read_replace_scenarios(cassette_root, model_slug)
        if staged_cassette.exists() and path.stem not in replace_intents:
            playback_env = env.copy()
            playback_env.pop("OPENROUTER_API_KEY", None)
            playback_env["VCR_MODE"] = "playback"
            playback_env["VCR_CASSETTES_ROOT"] = str(staging_record_root)
            # Shared reader lock: another recorder must not mutate the staged
            # model (manifest-then-rename gap) while this playback reads it.
            with record_lock(cassette_root, model_slug, shared=True):
                playback_code = run(
                    [
                        sys.executable,
                        "-m",
                        "pytest",
                        "tests/llm/test_scenarios.py",
                        "--run-llm",
                        "--vcr-mode=playback",
                        "-q",
                        "--tb=short",
                    ],
                    playback_env,
                )
            if playback_code == 0:
                print(f"SKIP {path.stem}: existing staged cassette passed offline validation")
                skipped += 1
                continue
            print(
                f"STALE STAGED {path.stem}: discard it explicitly with "
                "--discard-staged-scenario before re-recording",
                file=sys.stderr,
            )
            failures.append(path.stem)
            break
        if cassette.exists() and path.stem not in replace_intents:
            playback_env = env.copy()
            playback_env.pop("OPENROUTER_API_KEY", None)
            playback_env["VCR_MODE"] = "playback"
            playback_code = run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "tests/llm/test_scenarios.py",
                    "--run-llm",
                    "--vcr-mode=playback",
                    "-q",
                    "--tb=short",
                ],
                playback_env,
            )
            if playback_code == 0:
                print(f"SKIP {path.stem}: existing cassette passed offline validation")
                skipped += 1
                continue
            print(
                f"STALE {path.stem}: delete the cassette explicitly before re-recording",
                file=sys.stderr,
            )
            failures.append(path.stem)
            break

        # Existing cassettes may be validated offline without acknowledgement.
        # Require a fresh process-level decision immediately before any missing
        # cassette can lead to a paid provider request.
        _require_paid_confirmation(parser)
        active_ledger = _ensure_ledger()
        try:
            active_ledger.check_budget(args.model)
        except (BudgetBlockedError, UnknownCostBlockedError) as exc:
            print(f"COST GUARD: {exc}", file=sys.stderr)
            failures.append(path.stem)
            break

        code = run(
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/llm/test_scenarios.py",
                "--run-llm",
                "--vcr-mode=record",
                "-q",
                "--tb=short",
            ],
            env,
        )

        if code:
            failures.append(path.stem)
            break
        try:
            active_ledger.assert_qualified(args.model)
        except (BudgetBlockedError, UnknownCostBlockedError) as exc:
            print(
                f"COST GUARD EXCEEDED: {exc}. The request that crossed the limit was "
                "accounted and no further request will start.",
                file=sys.stderr,
            )
            failures.append(path.stem)
            break

    # Publication (#14): only a complete staged candidate may be validated and
    # promoted; incomplete staging stays resumable and is never accepted.
    # Publication requires the complete model generation: the required
    # inventory is the full scenario set, never just the selected subset.
    required_ids = {path.stem for path in select_scenarios(list(SCENARIO_DIR.glob("*.yaml")), None)}
    staged_files = (
        {p.stem for p in staged_dir.glob("*.yaml") if p.name != "_manifest.yaml"}
        if staged_dir.is_dir()
        else set()
    )
    published = False
    # Publication requires a successful, authorized model-level operation: a
    # run with failed or budget-refused scenarios never promotes, even when
    # the staged inventory happens to be complete.
    if not failures and staged_files and staged_files == required_ids:
        try:
            _publish_staged(
                coordination,
                cassette_root,
                args.model,
                model_slug,
                required_ids,
            )
            published = True
        except GenerationError as exc:
            print(
                f"Publication refused ({type(exc).__name__}): {exc}\n"
                "Accepted root unchanged; staged work kept. Inspect "
                "scripts/vcr_publication.py status / recover.",
                file=sys.stderr,
            )
            return 1

    accepted_total = recorded_cost(model_dir, args.model)
    staged_total = (
        _manifest_cost(staged_dir / "_manifest.yaml", args.model)
        if (staged_dir / "_manifest.yaml").exists()
        else 0.0
    )
    # Truthful accounting: distinguish proven-no-new-attempts, known spend,
    # scope-not-inspected, unavailable history and unresolved attempts. A scope
    # that was never read is never reported as zero spend.
    model_paid_text = "not_reported"
    global_paid_text = "not_reported"
    unresolved_count: int | None = None
    summary_complete = False
    summary_incomplete_outcomes = 0
    if ledger is None:
        ledger_state = "scope_not_inspected"
    else:
        summary = AttemptLedger.summary(ledger.scope_id, ledger.root)
        integrity = summary.get("integrity")
        unresolved_count = summary.get("unresolved") if integrity == "complete" else None
        if integrity == "complete":
            summary_complete = True
            summary_incomplete_outcomes = int(summary.get("incomplete_outcomes", 0))
            ledger_state = f"complete_known_total=${summary['known_total']}"
            ledger_totals = ledger.totals()
            model_paid_text = f"${float(ledger_totals['per_model'].get(args.model, 0.0)):.6f}"
            global_paid_text = f"${float(ledger_totals['total']):.6f}"
        else:
            ledger_state = f"history_{integrity}"
    unresolved_part = (
        "unresolved=not_reported" if unresolved_count is None else f"unresolved={unresolved_count}"
    )
    incomplete_outcomes_text = (
        "incomplete_outcomes=not_reported"
        if summary_complete is False
        else f"incomplete_outcomes={summary_incomplete_outcomes}"
    )
    published_text = "published" if published else "staged_not_published"
    print(
        f"Model {args.model}: existing={skipped}, failed={len(set(failures))}, "
        f"accepted_manifest_cost=${accepted_total:.6f}, "
        f"staged_candidate_cost=${staged_total:.6f}, disposition={published_text}, "
        f"model_session_paid={model_paid_text}, "
        f"global_session_paid={global_paid_text}, "
        f"ledger_state={ledger_state}, {unresolved_part}, {incomplete_outcomes_text}, "
        f"cassette_dir={model_dir}"
    )
    if failures:
        print("Failed scenarios:", ", ".join(sorted(set(failures))), file=sys.stderr)
        print(
            "Inspect VCR_REJECTED_ROOT and rerun only the exact missing scenario.", file=sys.stderr
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
