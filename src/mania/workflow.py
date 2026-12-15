"""Public C06 controller over retained scientific APIs and owned result paths."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any

import yaml

from mania.canonical_reference import InputIdentity
from mania.extensions import ExtensionError
from mania.method_status import MethodStatus, RgEffectiveParameters
from mania.output_paths import (
    PriorResult,
    ResultCleanupWarning,
    ResultInstallationError,
    ResultTransaction,
    require_input_file,
    safe_absolute,
    validate_output_root,
)
from mania.preprocessing import run_execution as adapters
from mania.preprocessing.trajectory_protein_contact_export import (
    PROTEIN_CONTACT_PERFRAME_COLUMNS,
    _artifact_rows,
    _write_csv,
)
from mania.run_config import (
    CONDITIONAL_CONFIGS,
    RunConfig,
    RunConfigError,
    RunPreflightError,
)
from mania.run_plan import RunPlan, verify_plan_extensions
from mania.run_plan import build_run_plan as build_run_plan
from mania.run_summary import (
    ArtifactReference,
    ExploratoryRunSummary,
    RunSummary,
    overall_status,
)
from mania.scientific_qualification import (
    build_qualification,
    changed_upstreams,
    consumption,
    set_consumer,
    warning_records,
)

if TYPE_CHECKING:
    from mania.preprocessing.namd_runtime import FrameOnlyBindings


_PUBLICATION_REASONS = {
    "protein_contacts_perframe": "contact_perframe_write_failed",
    "contact_edges": "contact_aggregate_write_failed",
    "rg_timeseries": "rg_timeseries_write_failed",
}
_PUBLICATION_ERRORS = (OSError, RunPreflightError, KeyboardInterrupt)


@dataclass(frozen=True)
class RunResult:
    plan: RunPlan
    summary: RunSummary | ExploratoryRunSummary
    output_root: Path | None
    inputs: tuple[adapters.InputExecution, ...]
    previous: PriorResult | None = None
    cleanup_warning: ResultCleanupWarning | None = None


class RunExecutionError(RuntimeError):
    def __init__(self, message: str, result: RunResult, exit_code: int) -> None:
        super().__init__(message)
        self.result, self.exit_code = result, exit_code


class RunMetadataPublicationError(RuntimeError):
    """A run generation could not be confirmed as published."""

    def __init__(
        self,
        path: str,
        detail: str,
        *,
        exit_code: int,
        attempt_id: str | None = None,
        previous: PriorResult | None = None,
        recovery: PriorResult | None = None,
        unverified_paths: tuple[Path, ...] = (),
    ) -> None:
        super().__init__(f"Could not publish result metadata {path!r}: {detail}")
        self.exit_code = exit_code
        self.attempt_id = attempt_id
        self.previous = previous
        self.recovery = recovery
        self.unverified_paths = unverified_paths


class _OwnedWriter:
    def __init__(self, config: RunConfig, bound_inputs: tuple[Path, ...] = ()) -> None:
        from mania.run_config_io import _paths

        self.root = safe_absolute(config.output.root)
        self.inputs = (
            tuple(
                p
                for name in type(config).model_fields
                if name != "output"
                for p in _paths(getattr(config, name))
            )
            + bound_inputs
        )
        self.previous = set(
            validate_output_root(
                self.root, inputs=self.inputs, overwrite=config.output.overwrite
            )
        )
        self.states = {
            p: (p.stat(), hashlib.sha256(p.read_bytes()).hexdigest())
            for p in self.previous
        }
        self.written: set[Path] = set()
        self.root.mkdir(parents=True, exist_ok=True)
        self.root_identity = (self.root.stat().st_dev, self.root.stat().st_ino)

    def publish(self, source: Path, relative: str) -> Path:
        from mania.input_binding import portable_path

        if (self.root.stat().st_dev, self.root.stat().st_ino) != self.root_identity:
            raise RunPreflightError("Output root changed during execution")
        portable_path(relative)
        path = safe_absolute(self.root / relative)
        if path.exists():
            if path not in self.previous and path not in self.written:
                raise RunPreflightError("Refusing unowned output collision")
            before, digest = self.states[path]
            current = path.stat()
            if (
                current.st_dev,
                current.st_ino,
                current.st_size,
                current.st_mtime_ns,
            ) != (
                before.st_dev,
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
            ) or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise RunPreflightError(
                    "Owner changed a previous output during execution"
                )
        path.parent.mkdir(parents=True, exist_ok=True)
        safe_absolute(path)
        data = require_input_file(source).read_bytes()
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=path.parent, prefix=".mania-", delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write(data)
            safe_absolute(path)
            if path in self.previous or path in self.written:
                os.replace(temporary, path)
            else:
                os.link(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self.written.add(path)
        self.states[path] = (path.stat(), hashlib.sha256(path.read_bytes()).hexdigest())
        return path


def _completion_last(
    artifacts: list[tuple[str, Path, str | None]],
) -> list[tuple[str, Path, str | None]]:
    return sorted(artifacts, key=lambda member: member[0] == "perframe_completion")


def _json(path: Path, data: Any) -> None:
    from mania.preprocessing.trajectory_rmsd_io import atomic_json

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, data)


def _sampling(
    execution: adapters.InputExecution, *, per_input: bool, time_aware: bool
) -> Any:
    from mania.run_provenance import (
        ConditionSamplingProvenance,
        InputSamplingProvenance,
        PhysicalInputSamplingProvenance,
        RequestedFrameSampling,
        observed_sampling,
    )

    frames = execution.system.frames
    effective = observed_sampling(
        execution.source_frame_count,
        execution.observed_frames,
        exact_times_ps=execution.exact_times_ps if time_aware else None,
    )
    condition = execution.values["execution_condition"]
    if per_input:
        identity = execution.system.identity(execution.values["project"])
        if time_aware and execution.system.physical_time is not None:
            return PhysicalInputSamplingProvenance(
                identity, condition, execution.system.physical_time, effective
            )
        return InputSamplingProvenance(identity, condition, frames, effective)
    return ConditionSamplingProvenance(
        condition,
        RequestedFrameSampling(
            frames.start, frames.stop, frames.stride, frames.max_frames
        ),
        effective,
    )


def _provenance(
    config: RunConfig,
    run_id: str,
    started: datetime,
    ended: datetime,
    methods: tuple[MethodStatus, ...],
    artifacts: tuple[ArtifactReference, ...],
    sampling: tuple[Any, ...],
    conditions: tuple[str, ...],
    qualification: Any = None,
) -> Any:
    from mania.run_provenance import (
        PortableArtifactReference,
        RunProvenance,
        RunProvenanceIssue,
        uses_time_aware_provenance,
    )
    from mania.software_identity import get_software_identity

    successful = overall_status(methods) in ("completed", "completed_with_skips")
    issues = tuple(
        RunProvenanceIssue(
            "error" if s.status == "failed" else "warning",
            s.reason_code or s.status,
            s.message or s.status,
            stage=s.method_id,
        )
        for s in methods
        if s.status
        in (
            "failed",
            "cancelled",
            "pending_review",
            "missing_optional_input",
            "not_applicable",
        )
    )
    if config.mode == "full":
        issues += (
            RunProvenanceIssue(
                "warning",
                "full_method_expansion",
                "This development build adds applicable RMSF and isolated SASA to Full "
                "after historical 0.2.0; exact historical replay requires "
                "the recorded binary/runtime.",
                stage="plan",
            ),
        )
    issues += tuple(
        RunProvenanceIssue(
            "warning",
            "atomic_method_parameters",
            json.dumps(
                {
                    "method": s.method_id,
                    "options": s.effective_parameters.model_dump(mode="json"),
                },
                sort_keys=True,
            ),
            stage=s.method_id,
        )
        for s in methods
        if s.method_id in ("rmsf", "sasa") and s.status != "not_requested"
    )
    model: Any = RunProvenance
    extra: dict[str, Any] = {}
    if config.mode == "exploratory":
        from mania.run_provenance import ExploratoryRunProvenance

        model = ExploratoryRunProvenance
        if config.schema_version == "mania.run_config.v3":
            from mania.run_config import NativeAuthority
            from mania.run_provenance import NativeInputRunProvenance

            native = config.systems[0].namd_authority
            assert isinstance(native, NativeAuthority)
            model = NativeInputRunProvenance
            extra["native_bindings_sha256"] = native.bindings_sha256
        if config.schema_version in {"mania.run_config.v2", "mania.run_config.v5"}:
            from mania.run_provenance import (
                FrameOnlyRunProvenance,
                TimeAwareRunProvenance,
            )

            model = (
                TimeAwareRunProvenance
                if uses_time_aware_provenance(config)
                else FrameOnlyRunProvenance
            )
            extra["frame_evidence"] = tuple(
                a for a in artifacts if a.role == "frame_evidence"
            )
        if config.systems[0].reconstruction:
            from mania.run_provenance import ConditionalRunProvenance

            model = ConditionalRunProvenance
        if config.systems[0].preparation:
            from mania.run_provenance import PreparedRunProvenance

            model = PreparedRunProvenance
        extra["scientific_qualification"] = qualification
        issues += tuple(
            RunProvenanceIssue(
                "warning",
                str(w["code"]),
                str(w["message"])
                + (
                    " " + json.dumps(w["input_identity"], sort_keys=True)
                    if "input_identity" in w
                    else ""
                ),
                stage="exploratory",
                condition=None,
            )
            for w in warning_records(config, qualification)
        )
    return model(
        **extra,
        run_id=run_id,
        workflow="mania.run",
        status="completed" if successful else "failed",
        started_at_utc=started,
        ended_at_utc=ended,
        software_identity=get_software_identity(),
        command=(
            "mania",
            "run",
            "--config",
            str(config._config_path) if config._config_path else "Python-RunConfig",
        ),
        resolved_configuration=config.model_dump(mode="json", exclude_unset=True),
        conditions=conditions,
        sampling_by_condition=sampling,
        artifact_references=tuple(
            PortableArtifactReference(a.role, a.path) for a in artifacts
        ),
        issues=issues,
    )


def run(
    config: RunConfig, *, progress: Callable[[Any], None] | None = None
) -> RunResult:
    if type(config) is not RunConfig:
        raise RunConfigError("A validated RunConfig is required")
    with consumption(config.mode, independent=True):
        from contextlib import ExitStack

        with ExitStack() as cleanup:
            return _run(config, progress=progress, cleanup=cleanup)


def _with_sasa_frame_stride(config: RunConfig) -> RunConfig:
    """Record an explicit method's default without turning presets into requests."""
    from mania.run_config import SASA, merge_methods

    if config.schema_version in CONDITIONAL_CONFIGS:
        # The review binds supplied options as well as effective defaults.
        # The plan and measurement already record the resolved stride.
        return config

    updates: dict[str, Any] = {}
    if config.methods.sasa is not None:
        option = config.methods.sasa
        if "frame_stride" not in option.model_fields_set:
            updates["methods"] = config.methods.model_copy(
                update={
                    "sasa": option.model_copy(
                        update={"frame_stride": option.frame_stride}
                    )
                }
            )
    systems = []
    for system in config.systems:
        overrides = system.method_overrides
        if overrides is not None and overrides.sasa is not None:
            option = overrides.sasa
            if "frame_stride" not in option.model_fields_set:
                effective = merge_methods(config, system)["sasa"]
                assert isinstance(effective, SASA)
                system = system.model_copy(
                    update={
                        "method_overrides": overrides.model_copy(
                            update={
                                "sasa": option.model_copy(
                                    update={"frame_stride": effective.frame_stride}
                                )
                            }
                        )
                    }
                )
        systems.append(system)
    if any(a is not b for a, b in zip(systems, config.systems, strict=True)):
        updates["systems"] = tuple(systems)
    return config.model_copy(update=updates) if updates else config


def _run(
    config: RunConfig, *, cleanup: Any, progress: Callable[[Any], None] | None = None
) -> RunResult:
    """Execute the validated request; failed/cancelled results remain structured."""
    plan = build_run_plan(_with_sasa_frame_stride(config))
    adapters.validate_execution_dependencies(plan)
    config = plan.effective_parameters
    try:
        extensions = verify_plan_extensions(plan)
    except ExtensionError as exc:
        raise RunPreflightError(str(exc)) from exc
    native_guard = None
    if plan.native_preparation is not None:
        from mania.preprocessing.namd_native_control import NativeSourceGuard

        native_guard = NativeSourceGuard.capture(config.systems[0])
    started_monotonic = monotonic()
    started = datetime.now(UTC)
    run_id = uuid.uuid4().hex
    adapters.verify_input_checksum_manifest(config, execution=True)
    initial_inputs = (
        adapters.input_inventory(config, run_id)
        if config.reproducibility.checksum_mode == "sha256"
        else None
    )
    statuses = list(plan.methods)
    inputs: list[adapters.InputExecution] = []
    artifacts: list[ArtifactReference] = []
    projection = None
    if plan.conditional:
        from mania.preprocessing.namd_reconstruction import verify

        projection = verify(config, plan.methods)
        cleanup.callback(projection.universe.trajectory.close)
    transaction = ResultTransaction(config, plan._frame_only_source_paths, cleanup)
    writer = _OwnedWriter(transaction.staged_config, plan._frame_only_source_paths)
    exit_code = 0
    error: BaseException | None = None
    failed_destinations: dict[
        InputIdentity | str, dict[str, tuple[str, BaseException]]
    ] = {}

    def notify(value: Any) -> None:
        if progress is not None:
            if plan.conditional and isinstance(value, dict):
                value = {**value, "conditional": plan.conditional}
            progress(value)

    def check_bound_sources() -> None:
        if native_guard is not None:
            native_guard.assert_unchanged()
        if projection is not None:
            projection.check()
        else:
            for execution in inputs:
                if ledger := execution.values.get("frame_evidence"):
                    ledger.bindings.assert_unchanged()

    with tempfile.TemporaryDirectory(prefix="mania-run-") as temporary:
        staging = Path(temporary)
        config_path = staging / "effective_config.yaml"
        config_path.write_text(
            (
                "# Full adds applicable RMSF and isolated SASA after "
                "historical 0.2.0 in this development build.\n"
                if config.mode == "full"
                else ""
            )
            + "".join(
                "# Effective methods.sasa.frame_stride: "
                + json.dumps(
                    {
                        "identity": row.identity.to_dict()
                        if not isinstance(row.identity, str)
                        else row.identity,
                        "frame_stride": row.effective_parameters.frame_stride,
                    },
                    sort_keys=True,
                )
                + "\n"
                for row in plan.methods
                if row.method_id == "sasa"
                and row.status != "not_requested"
                and hasattr(row.effective_parameters, "frame_stride")
            )
            + yaml.safe_dump(
                config.model_dump(mode="json", exclude_unset=True),
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        _json(staging / "run_plan.json", plan.to_dict())

        def publish_owned(
            path: Path,
            relative: str,
            role: str,
            identity: InputIdentity | str | None,
        ) -> Path:
            try:
                return writer.publish(path, relative)
            except _PUBLICATION_ERRORS as exc:
                if identity is not None:
                    failed_destinations.setdefault(identity, {})[relative] = (role, exc)
                    raise
                message = str(exc) or "interrupted"
                if error is not None:
                    first = str(error) or "interrupted"
                    message += f". First execution failure: {first}"
                if exit_code == 130 or isinstance(exc, KeyboardInterrupt):
                    code = 130
                else:
                    code = 3 if isinstance(exc, RunPreflightError) else 4
                raise RunMetadataPublicationError(
                    relative,
                    message,
                    exit_code=code,
                    attempt_id=run_id,
                    previous=transaction.previous,
                ) from (error if error is not None else exc)

        def publish(
            role: str,
            path: Path,
            schema: str | None = None,
            *,
            identity: InputIdentity | str | None = None,
        ) -> None:
            relative = path.relative_to(staging).as_posix()
            if role == "perframe_completion":
                archive = Path(relative).parent
                if any(
                    writer.root / a.path not in writer.written
                    for a in plan.expected_artifacts
                    if a.role != role and Path(a.path).is_relative_to(archive)
                ):
                    if error is not None:
                        return
                    raise RunPreflightError(
                        "Per-frame completion requires published payloads"
                    )
            if config.mode == "exploratory":
                from mania.preprocessing.molecular_partner_metadata_io import (
                    read_strict_json,
                )

                expected = next(
                    (
                        a
                        for a in plan.expected_artifacts
                        if (a.role, a.path) == (role, relative)
                    ),
                    None,
                )
                if expected is None:
                    raise RunPreflightError("Unplanned exploratory artifact role/path")
                if schema is None and expected.schema_version is not None:
                    payload = read_strict_json(path)
                    if payload.get("schema_version") != expected.schema_version:
                        raise RunPreflightError(
                            "Exploratory producer schema differs from plan"
                        )
                    schema = expected.schema_version
                if schema != expected.schema_version:
                    raise RunPreflightError(
                        "Exploratory artifact schema differs from plan"
                    )
            existing = next((a for a in artifacts if a.path == relative), None)
            if existing is not None:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                if (
                    existing.sha256 != digest
                    or hashlib.sha256((writer.root / relative).read_bytes()).hexdigest()
                    != digest
                ):
                    raise RunPreflightError(
                        "A published artifact changed during execution"
                    )
                return
            target = publish_owned(path, relative, role, identity)
            digest = hashlib.sha256(target.read_bytes()).hexdigest()
            artifacts.append(
                ArtifactReference(
                    role=role, path=relative, schema_version=schema, sha256=digest
                )
            )

        publish("effective_config", config_path, config.schema_version)
        publish("run_plan", staging / "run_plan.json", plan.schema_version)
        opened_runtimes: list[Any] = []
        verified_sources: dict[tuple[Path, ...], FrameOnlyBindings] = {}
        try:
            notify({"event": "plan_ready", "plan": plan})
            for position, system in zip(
                plan.path_identity_map, config.systems, strict=True
            ):
                indices = [
                    i
                    for i, s in enumerate(statuses)
                    if s.identity == position.input_identity
                ]
                execution = adapters.InputExecution(
                    system, [statuses[i] for i in indices]
                )
                execution.values["mode"] = config.mode
                execution.values["project"] = config.project
                execution.values["selected_extensions"] = extensions
                execution.values["execution_condition"] = (
                    system.condition
                    if system.condition is not None
                    else position.system_token + "_" + position.trajectory_token
                )
                execution.values["trajectory_token"] = position.trajectory_token
                execution.values["config_root"] = (
                    config._config_path.parent
                    if config._config_path
                    else system.topology.parent
                )
                execution.values["published_preprocessing"] = (
                    writer.root / position.directory / "preprocessing"
                )
                inputs.append(execution)
                if projection is not None:
                    from mania.preprocessing.local_observations import LocalLedger

                    execution.values["frame_evidence"] = LocalLedger(config, projection)
                    execution.source_frame_count = projection.file["shape"][0]
                    execution.values["verified_sources"] = {
                        Path(s["path"]): s["sha256"]
                        for s in projection.evidence["sources"].values()
                    }
                base = staging / position.directory
                preprocessing, analysis = base / "preprocessing", base / "analysis"
                preprocessing.mkdir(parents=True)
                analysis.mkdir()
                requested = {
                    s.method_id for s in execution.statuses if s.status == "planned"
                }
                coordinate_methods = requested - {"replay", "qc"}
                loaded = None
                if coordinate_methods:
                    from mania.scientific_qualification import consume_run_path

                    if system.input_binding_path is not None:
                        for s in execution.statuses:
                            if s.method_id in coordinate_methods:
                                set_consumer(s.method_id, position.input_identity)
                                consume_run_path(
                                    system.input_binding_path,
                                    position.input_identity,
                                    direct=True,
                                )
                    notify(
                        {"stage": "load", "identity": position.input_identity.to_dict()}
                    )
                    loader = adapters.load_runtime
                    if projection is not None:
                        loader = partial(loader, projection=projection)
                    if native_guard is not None:
                        loader = partial(loader, native_guard=native_guard)
                    proof_key: tuple[Path, ...] | None = None
                    if system.namd_input is not None:
                        proof_key = (
                            system.topology,
                            system.trajectories[0],
                            system.namd_input.derived_topology_path,
                            system.namd_input.elements_path,
                        )
                        if system.verified_segments:
                            from mania.run_config import VerifiedSegmentsTime

                            time = system.namd_input.time
                            assert isinstance(time, VerifiedSegmentsTime)
                            proof_key += (time.lineage_path,)
                        loader = partial(
                            loader,
                            verified_bindings=verified_sources.get(proof_key),
                            excluded_paths=tuple(
                                p for p in writer.inputs if p.is_file()
                            ),
                        )
                    loaded = loader(
                        system,
                        partial(
                            notify,
                            {
                                "stage": "frame",
                                "identity": position.input_identity.to_dict(),
                            },
                        ),
                        execution_condition=execution.values["execution_condition"],
                    )
                    if loaded.runtime is not None:
                        opened_runtimes.append(loaded.runtime.runtime_object)
                        if proof_key is not None:
                            from mania.preprocessing.frame_evidence import FrameLedger

                            bindings = loaded.runtime.frame_bindings
                            if bindings is None:
                                raise RunPreflightError(
                                    "Derived input lacks verified bindings"
                                )
                            verified_sources[proof_key] = bindings
                            verified_ledger = FrameLedger(
                                system, config.project, bindings
                            )
                            planned_source = next(
                                (
                                    row
                                    for row in (
                                        *(plan.frame_only_inputs or ()),
                                        *(plan.verified_segment_inputs or ()),
                                    )
                                    if row.input_identity == position.input_identity
                                ),
                                None,
                            )
                            if (
                                planned_source is None
                                or planned_source.available_frames
                                != bindings.order.derived_frame_count
                                or planned_source.selected_indexes
                                != verified_ledger.indexes
                                or (
                                    system.verified_segments
                                    and getattr(planned_source, "lineage_sha256", None)
                                    != bindings.sources["lineage"].sha256
                                )
                            ):
                                raise RunPreflightError(
                                    "Derived input sampling changed after planning"
                                )
                            execution.values.update(
                                frame_evidence=verified_ledger,
                                selected_indexes=verified_ledger.indexes,
                                verified_sources={
                                    Path(s.path): s.sha256
                                    for s in bindings.sources.values()
                                },
                            )
                            execution.source_frame_count = (
                                bindings.order.derived_frame_count
                            )
                            if system.preparation is not None:
                                from mania.preprocessing.namd_prepared import (
                                    check_method_geometry,
                                )

                                check_method_geometry(
                                    loaded.runtime.runtime_object,
                                    system,
                                    bindings,
                                    tuple(execution.statuses),
                                )
                    adapters.prepare_sampling(execution, loaded)
                    notify({"event": "load_done", "identity": position.input_identity})
                    if native_guard is not None:
                        native_guard.assert_unchanged()
                order = (
                    "contacts",
                    "static_rin",
                    "communities",
                    "region_enrichment",
                    "typed_interactions",
                    "temporal_rin",
                    "fingerprints",
                    "pca",
                    "clustering",
                    "rg",
                    "rmsd",
                    "rmsf",
                    "sasa",
                    "physical_windows",
                    "lipid_contacts",
                    "glycan_contacts",
                    "replay",
                    "qc",
                )
                pending_windows: tuple[int, MethodStatus] | None = None
                for method in order:
                    index = next(i for i in indices if statuses[i].method_id == method)
                    status = statuses[index]
                    if status.status != "planned":
                        continue
                    ledger = execution.values.get("frame_evidence")
                    if ledger is not None and ledger.withholds_contact_aggregate(
                        method
                    ):
                        statuses[index] = status.model_copy(
                            update={
                                "status": "not_applicable",
                                "reason_code": "requested_contact_observations_missing",
                                "message": (
                                    "Full-population output requires every requested "
                                    "contact observation."
                                ),
                            }
                        )
                        execution.statuses = [statuses[i] for i in indices]
                        notify({"event": "method_done", "method": statuses[index]})
                        continue
                    resolved_atomic = None
                    if method in ("rmsf", "sasa"):
                        assert loaded is not None
                        try:
                            resolved_atomic = adapters.resolve_atomic_method(
                                execution, loaded, method, status.effective_parameters
                            )
                        except adapters.AtomicEligibilityError as exc:
                            if status.request_origin != "preset":
                                raise
                            statuses[index] = status.model_copy(
                                update={
                                    "status": "missing_optional_input",
                                    "reason_code": method
                                    + "_eligibility_unestablished",
                                    "message": str(exc),
                                }
                            )
                            execution.statuses = [statuses[i] for i in indices]
                            notify({"event": "method_done", "method": statuses[index]})
                            continue
                    statuses[index] = status.model_copy(update={"status": "running"})
                    notify(
                        {"stage": method, "identity": position.input_identity.to_dict()}
                    )
                    set_consumer(method, position.input_identity)
                    before = len(execution.artifacts)
                    options = status.effective_parameters
                    if method == "rg":
                        assert (
                            loaded is not None
                            and loaded.runtime is not None
                            and isinstance(options, RgEffectiveParameters)
                        )
                        group, resolved = adapters.resolve_rg(
                            loaded.runtime.runtime_object, system, options
                        )
                        statuses[index] = statuses[index].model_copy(
                            update={"effective_parameters": resolved}
                        )
                        eligible = all(
                            getattr(resolved.eligibility, name).state == "established"
                            for name in (
                                "protein_selection",
                                "masses_and_input",
                                "pbc_suitability",
                            )
                        )
                        if (
                            config.mode == "exploratory"
                            and system.pbc.mode == "unverified"
                        ):
                            eligible = all(
                                getattr(resolved.eligibility, name).state
                                == "established"
                                for name in ("protein_selection", "masses_and_input")
                            )
                        if not eligible:
                            if status.request_origin == "preset":
                                statuses[index] = statuses[index].model_copy(
                                    update={
                                        "status": "missing_optional_input",
                                        "reason_code": "rg_eligibility_unestablished",
                                        "message": (
                                            "Automatic Rg eligibility is unestablished"
                                        ),
                                    }
                                )
                                notify(
                                    {"event": "method_done", "method": statuses[index]}
                                )
                                continue
                            raise RunPreflightError(
                                "Explicit Rg eligibility is unestablished"
                            )
                        adapters.execute_rg(
                            execution, loaded, group, resolved, preprocessing
                        )
                    elif method == "contacts":
                        assert loaded is not None
                        adapters.execute_contacts(
                            execution,
                            loaded,
                            options,
                            preprocessing,
                            config.output.retain_perframe or system.derived_input,
                            notify if projection is not None else progress,
                        )
                    elif method == "typed_interactions":
                        # The contact backend always retains all coexisting types;
                        # this request controls only their publication.
                        if not any(
                            r == "protein_contacts_perframe"
                            for r, _, _ in execution.artifacts
                        ):
                            _, rows = _artifact_rows(execution.values["contacts"])
                            path = preprocessing / "protein_contacts_perframe.csv"
                            _write_csv(path, PROTEIN_CONTACT_PERFRAME_COLUMNS, rows)
                            execution.artifacts.append(
                                ("protein_contacts_perframe", path, None)
                            )
                    elif method in (
                        "static_rin",
                        "communities",
                        "temporal_rin",
                        "fingerprints",
                        "pca",
                        "clustering",
                    ):
                        adapters.execute_analysis(
                            execution,
                            method,
                            options,
                            preprocessing,
                            analysis,
                            position.trajectory_token,
                        )
                    elif method == "rmsd":
                        assert loaded is not None
                        adapters.execute_rmsd(execution, loaded, options, preprocessing)
                    elif method == "rmsf":
                        assert resolved_atomic is not None
                        adapters.execute_rmsf(
                            execution, resolved_atomic, options, preprocessing
                        )
                    elif method == "sasa":
                        assert resolved_atomic is not None
                        adapters.execute_sasa(
                            execution, resolved_atomic, options, preprocessing
                        )
                    elif method in (
                        "physical_windows",
                        "lipid_contacts",
                        "glycan_contacts",
                    ):
                        assert loaded is not None and loaded.runtime is not None
                        adapters.execute_windows(
                            execution,
                            method,
                            loaded.runtime.runtime_object,
                            preprocessing,
                        )
                    elif method == "replay":
                        adapters.execute_replay(execution, options, preprocessing)
                    else:
                        adapters.execute_authoritative_method(
                            execution, method, options, preprocessing, analysis
                        )
                    new = execution.artifacts[before:]
                    for role, path, schema in new:
                        publish(role, path, schema, identity=position.input_identity)
                    method_state, method_reason = adapters.result_state(
                        execution, method
                    )
                    message = "Retained API execution and serialization completed"
                    if method_reason == "requested_contact_observations_missing":
                        message = (
                            "Retained resolved contacts. The full-population aggregate "
                            "requires every requested observation."
                        )
                    if method in ("rmsf", "sasa") and status.request_origin == "preset":
                        message = (
                            "Full adds this applicable Core method "
                            "after historical 0.2.0. " + message
                        )
                    final_status = statuses[index].model_copy(
                        update={
                            "status": method_state,
                            "reason_code": method_reason,
                            "artifact_roles": tuple(r for r, _, _ in new),
                            "message": message,
                        }
                    )
                    if method == "physical_windows":
                        # The saved windows are reopenable after their completion
                        # evidence has been published alongside all requested layers.
                        pending_windows = (index, final_status)
                        continue
                    statuses[index] = final_status
                    execution.statuses = [statuses[i] for i in indices]
                    notify({"event": "method_done", "method": statuses[index]})
                if "physical_windows" in requested:
                    set_consumer("physical_windows", position.input_identity)
                    before = len(execution.artifacts)
                    adapters.retain_windows(execution, preprocessing)
                    for role, path, schema in _completion_last(
                        execution.artifacts[before:]
                    ):
                        publish(role, path, schema, identity=position.input_identity)
                    if pending_windows is not None:
                        index, final_status = pending_windows
                        statuses[index] = final_status
                        execution.statuses = [statuses[i] for i in indices]
                        notify({"event": "method_done", "method": final_status})
            for index, status in enumerate(statuses):
                if status.status != "planned":
                    continue
                statuses[index] = status.model_copy(update={"status": "running"})
                notify({"stage": status.method_id, "identity": status.identity})
                set_consumer(status.method_id, status.identity)
                paths = adapters.execute_group_method(
                    config,
                    status,
                    inputs,
                    staging,
                    run_id=run_id,
                    extensions=extensions,
                )
                for role, path, schema in paths:
                    publish(role, path, schema, identity=status.identity)
                statuses[index] = status.model_copy(
                    update={
                        "status": "completed",
                        "artifact_roles": tuple(r for r, _, _ in paths),
                    }
                )
                notify({"event": "method_done", "method": statuses[index]})
            notify({"event": "publication_started"})
            check_bound_sources()
        except KeyboardInterrupt as exc:
            error, exit_code = exc, 130
        except RunPreflightError as exc:
            error, exit_code = exc, 3
        except Exception as exc:
            error, exit_code = exc, 4
        finally:
            for runtime in opened_runtimes:
                try:
                    runtime.trajectory.runtime.trajectory.close()
                except Exception as exc:
                    if error is None:
                        error, exit_code = exc, 4
        final_inputs = initial_inputs
        if initial_inputs is not None:
            try:
                final_inputs = adapters.input_inventory(config, run_id)
            except (OSError, ValueError) as exc:
                # Preserve the last verified input inventory and record the failure.
                if error is None:
                    if config.schema_version == "mania.run_config.v1":
                        raise
                    error = RuntimeError(f"Final source verification failed: {exc}")
                    exit_code = 4
        if error is not None:
            state = "cancelled" if exit_code == 130 else "failed"
            # The generic aggregate and per-frame table are prerequisites for
            # retaining the rest of the contact export on a publication failure.
            aggregates = {
                "contact_edges",
                "protein_contact_edges",
                "edge_semantics",
            }
            staged_contact_failures: dict[InputIdentity | str, str] = {}
            published_paths = {a.path for a in artifacts}
            for execution in inputs:
                identity = execution.system.identity(config.project)
                failures = failed_destinations.get(identity, {})
                withheld: set[str] = set()
                strict_contacts = (
                    execution.system.derived_input
                    or native_guard is not None
                    or projection is not None
                )
                if strict_contacts:
                    failed_roles = {role for role, _ in failures.values()}
                    for role, dependent_roles in (
                        (
                            "protein_contacts_perframe",
                            aggregates | {"protein_contacts_perframe"},
                        ),
                        ("contact_edges", aggregates),
                    ):
                        reason = _PUBLICATION_REASONS[role]
                        if execution.values.get(reason):
                            staged_contact_failures[identity] = reason
                            withheld = dependent_roles
                            break
                        if role in failed_roles:
                            withheld = dependent_roles
                            break
                if execution.values.get("contact_population_incomplete"):
                    staged_contact_failures[identity] = "contact_population_incomplete"
                    withheld.update(aggregates)
                for role, path, schema in _completion_last(execution.artifacts):
                    relative = path.relative_to(staging).as_posix()
                    if (
                        role in withheld
                        or relative in published_paths
                        or relative in failures
                        or not path.is_file()
                    ):
                        continue
                    try:
                        publish(role, path, schema, identity=identity)
                    except _PUBLICATION_ERRORS:
                        # The publication helper records failures during recovery
                        # as well. Keep the original exception as the cause.
                        if relative not in failed_destinations.get(identity, {}):
                            raise
                        if strict_contacts and role in (
                            "protein_contacts_perframe",
                            "contact_edges",
                        ):
                            withheld.update(aggregates)
            for index, status in enumerate(statuses):
                if status.status in ("planned", "running"):
                    reason = "cancelled" if exit_code == 130 else "execution_failed"
                    message = str(error).strip() or state
                    if status.status == "running":
                        failures = failed_destinations.get(status.identity, {})
                        if failures:
                            first_role, _ = next(iter(failures.values()))
                            reason = _PUBLICATION_REASONS.get(
                                first_role, "artifact_publication_failed"
                            )
                        reason = staged_contact_failures.get(status.identity, reason)
                        for relative, (_, write_error) in failures.items():
                            message += f". Could not publish {relative!r}"
                            if write_error is not error:
                                message += f" ({str(write_error) or 'interrupted'})"
                    statuses[index] = status.model_copy(
                        update={
                            "status": state,
                            "reason_code": reason,
                            "message": message,
                        }
                    )
            if config.schema_version in {
                "mania.run_config.v2",
                "mania.run_config.v3",
                "mania.run_config.v4",
                "mania.run_config.v5",
                "mania.run_config.v6",
            } and not any(s.status == state for s in statuses):
                # A source change or interruption can also occur during finalization.
                last = next(
                    (
                        i
                        for i in reversed(range(len(statuses)))
                        if statuses[i].status == "completed"
                    ),
                    None,
                )
                if last is not None:
                    statuses[last] = statuses[last].model_copy(
                        update={
                            "status": state,
                            "reason_code": "finalization_" + state,
                            "message": str(error) or state,
                        }
                    )
        ended = datetime.now(UTC)
        if ended < started:
            elapsed = monotonic() - started_monotonic
            raise RunMetadataPublicationError(
                "provenance/run_provenance.json",
                f"UTC ordering failed (started_at_utc={started.isoformat()}, "
                f"ended_at_utc={ended.isoformat()}, elapsed_monotonic_s={elapsed:.9f})",
                exit_code=130 if exit_code == 130 else 4,
                attempt_id=run_id,
                previous=transaction.previous,
            )
        if (
            error is None
            and initial_inputs is not None
            and final_inputs is not None
            and final_inputs.artifacts != initial_inputs.artifacts
        ):
            exit_code = 4
            error = RuntimeError("Configured input changed during scientific execution")
            last = next(
                (
                    i
                    for i in reversed(range(len(statuses)))
                    if statuses[i].status == "completed"
                ),
                None,
            )
            if last is not None:
                statuses[last] = statuses[last].model_copy(
                    update={
                        "status": "failed",
                        "reason_code": "source_changed_during_execution",
                        "message": str(error),
                    }
                )
        if error is None and changed_upstreams():
            exit_code = 4
            error = RuntimeError("Bound upstream changed during execution")
            last = next(
                (
                    i
                    for i in reversed(range(len(statuses)))
                    if statuses[i].status == "completed"
                ),
                None,
            )
            if last is not None:
                statuses[last] = statuses[last].model_copy(
                    update={
                        "status": "failed",
                        "reason_code": "upstream_changed_during_execution",
                        "message": str(error),
                    }
                )
        states = tuple(statuses)
        for execution in inputs:
            identity = execution.system.identity(config.project)
            execution.statuses = [s for s in states if s.identity == identity]
            if ledger := execution.values.get("frame_evidence"):
                if projection is not None:
                    record = ledger.local_record(execution.statuses)
                    evidence_path = (
                        staging
                        / plan.path_identity_map[0].directory
                        / "preprocessing/local_observations.json"
                    )
                    _json(evidence_path, record.model_dump(mode="json"))
                    publish("local_observations", evidence_path, record.schema_version)
                    execution.observed_frames = list(record.observed_samples)
                    continue
                record = ledger.record(execution.statuses)
                directory = next(
                    p.directory
                    for p in plan.path_identity_map
                    if p.input_identity == identity
                )
                evidence_path = (
                    staging / directory / "preprocessing/frame_evidence.json"
                )
                _json(evidence_path, record.model_dump(mode="json"))
                publish("frame_evidence", evidence_path, record.schema_version)
                execution.observed_frames = list(record.observed_samples)
        run_state = overall_status(states)
        if run_state == "pending_review":
            exit_code = 5
        elif run_state == "failed" and not exit_code:
            exit_code = 4
            error = RuntimeError("Required source QC checks failed")
        qualification = (
            build_qualification(plan, states, tuple(artifacts))
            if config.mode == "exploratory"
            else None
        )
        log = staging / "run.log"
        log.write_text(
            (
                "".join(
                    json.dumps(w, ensure_ascii=False, sort_keys=True) + "\n"
                    for w in warning_records(config, qualification)
                )
                if config.mode == "exploratory"
                else ""
            )
            + "".join(
                json.dumps(
                    s.model_dump(mode="json"), ensure_ascii=False, sort_keys=True
                )
                + "\n"
                for s in states
            ),
            encoding="utf-8",
        )
        publish("run_log", log)
        conditions = tuple(
            dict.fromkeys(e.values["execution_condition"] for e in inputs)
        )
        per_input = config.schema_version in (
            "mania.run_config.v2",
            "mania.run_config.v3",
            "mania.run_config.v4",
            "mania.run_config.v5",
            "mania.run_config.v6",
        )
        from mania.run_provenance import uses_time_aware_provenance

        time_aware = uses_time_aware_provenance(config)
        samples = tuple(
            _sampling(e, per_input=per_input, time_aware=time_aware) for e in inputs
        )
        if not per_input:
            # The historical passports only support unique condition labels.
            samples = tuple(
                s
                for s in samples
                if sum(x.condition == s.condition for x in samples) == 1
            )
        provenance = _provenance(
            config,
            run_id,
            started,
            ended,
            states,
            tuple(artifacts),
            samples,
            conditions,
            qualification,
        )
        _json(staging / "provenance/run_provenance.json", provenance.to_dict())
        publish(
            "run_provenance",
            staging / "provenance/run_provenance.json",
            provenance.schema_version,
        )
        from mania.runtime_metadata import (
            build_runtime_metadata,
            build_runtime_performance,
            collect_runtime_environment,
        )

        count = sum(len(e.observed_frames) for e in inputs)
        frame_fields = (
            {
                "frame_evidence": tuple(
                    a for a in artifacts if a.role == "frame_evidence"
                )
            }
            if config.schema_version in {"mania.run_config.v2", "mania.run_config.v5"}
            else {}
        )
        runtime = build_runtime_metadata(
            **frame_fields,
            verified_segments=config.has_verified_segments,
            run_id=run_id,
            workflow="mania.run",
            scope="analysis",
            metadata_path="provenance/runtime_metadata.json",
            environment=collect_runtime_environment(),
            performance=build_runtime_performance(
                started_at_utc=started,
                ended_at_utc=ended,
                condition_count=len(inputs),
                sampled_frame_count=count,
            ),
        )
        _json(staging / "provenance/runtime_metadata.json", runtime.to_dict())
        publish(
            "runtime_metadata",
            staging / "provenance/runtime_metadata.json",
            runtime.schema_version,
        )
        artifacts.append(
            ArtifactReference(
                role="artifact_inventory",
                path="provenance/artifact_inventory.json",
                schema_version="mania.artifact_inventory.v0.1",
                sha256=None,
            )
        )
        summary_model: Any = (
            ExploratoryRunSummary if config.mode == "exploratory" else RunSummary
        )
        summary_extra: dict[str, Any] = (
            {"scientific_qualification": qualification}
            if config.mode == "exploratory"
            else {}
        )
        if config.schema_version in {"mania.run_config.v2", "mania.run_config.v5"}:
            from mania.run_summary import FrameOnlyRunSummary, VerifiedRunSummary

            summary_model = (
                VerifiedRunSummary
                if config.has_verified_segments
                else FrameOnlyRunSummary
            )
        if plan.conditional:
            from mania.run_summary import ConditionalRunSummary

            summary_model = ConditionalRunSummary
            from mania.preprocessing.namd_reconstruction import completed_scope

            summary_extra["conditional"] = completed_scope(
                plan.conditional, tuple(artifacts)
            )
        if config.systems[0].preparation:
            from mania.run_summary import PreparedRunSummary

            summary_model = PreparedRunSummary
        summary = summary_model(
            **frame_fields,
            **summary_extra,
            project=config.project,
            mode=config.mode,
            run_id=run_id,
            status=run_state,
            methods=states,
            path_identity_map=plan.path_identity_map,
            artifact_references=tuple(artifacts),
            selected_extensions=plan.selected_extensions,
        )
        _json(staging / "summary.json", summary.model_dump(mode="json"))
        from mania.artifact_inventory_io import (
            ArtifactInventoryFileSpec,
            build_artifact_inventory,
        )

        specs = tuple(
            ArtifactInventoryFileSpec(
                artifact_id=f"output-{i:04d}",
                direction="output",
                role=a.role,
                local_path=writer.root / a.path,
                path=a.path,
                format=Path(a.path).suffix.lstrip(".") or "text",
            )
            for i, a in enumerate(artifacts)
            if a.path != "provenance/artifact_inventory.json"
        )
        specs += (
            ArtifactInventoryFileSpec(
                "run-summary",
                "output",
                "run_summary",
                staging / "summary.json",
                "summary.json",
                "json",
            ),
        )
        inventory = build_artifact_inventory(
            run_id=run_id,
            workflow="mania.run",
            inventory_path="provenance/artifact_inventory.json",
            file_specs=specs,
            checksum_mode=config.reproducibility.checksum_mode,
        )
        if final_inputs is not None:
            inventory = replace(
                inventory, artifacts=(*final_inputs.artifacts, *inventory.artifacts)
            )
        _json(staging / "provenance/artifact_inventory.json", inventory.to_dict())
        publish_owned(
            staging / "provenance/artifact_inventory.json",
            "provenance/artifact_inventory.json",
            "artifact_inventory",
            None,
        )
        publish_owned(staging / "summary.json", "summary.json", "run_summary", None)

    root: Path | None = None
    previous = None
    warning = None
    publication = None
    if transaction.previous is not None and exit_code not in (0, 5):
        previous = transaction.previous
    else:

        def check_generation_sources() -> None:
            try:
                check_bound_sources()
            except (OSError, ValueError, KeyboardInterrupt) as exc:
                raise RunMetadataPublicationError(
                    "summary.json",
                    str(exc) or "Publication interrupted",
                    exit_code=130 if isinstance(exc, KeyboardInterrupt) else 4,
                    attempt_id=run_id,
                    previous=transaction.previous,
                ) from exc

        try:
            publication = transaction.publish(
                run_id,
                before_commit=check_generation_sources if error is None else None,
            )
            root, warning = publication.root, publication.cleanup_warning
        except ResultInstallationError as exc:
            raise RunMetadataPublicationError(
                "summary.json",
                str(exc),
                exit_code=130 if exc.interrupted else 4,
                attempt_id=run_id,
                previous=exc.previous,
                recovery=exc.recovery,
                unverified_paths=exc.unverified_paths,
            ) from exc.__cause__
        except RunPreflightError as exc:
            raise RunMetadataPublicationError(
                "summary.json", str(exc), exit_code=3, attempt_id=run_id
            ) from exc
        except (OSError, KeyboardInterrupt) as exc:
            raise RunMetadataPublicationError(
                "summary.json",
                str(exc) or "Publication interrupted",
                exit_code=130 if isinstance(exc, KeyboardInterrupt) else 4,
                attempt_id=run_id,
            ) from exc
        for execution in inputs:
            path = execution.values["published_preprocessing"]
            execution.values["published_preprocessing"] = root / path.relative_to(
                writer.root
            )
    result = RunResult(plan, summary, root, tuple(inputs), previous, warning)
    if publication is not None and publication.exception is not None:
        installation_error = publication.exception
        interrupted = isinstance(installation_error, KeyboardInterrupt)
        message = (
            "Interrupted after result installation"
            if interrupted
            else (
                f"Installation error after result was published: {installation_error}"
            )
        )
        if publication.unverified_prior is not None:
            message += f". Prior state is unverified at {publication.unverified_prior}"
        raise RunExecutionError(
            message, result, 130 if interrupted else 4
        ) from installation_error
    if warning is not None and warning.interrupted:
        raise RunExecutionError("Interrupted during prior-result cleanup", result, 130)
    try:
        notify({"event": "provenance_done"})
        notify({"event": "finalized", "status": result.summary.status})
    except KeyboardInterrupt as exc:
        raise RunExecutionError(
            "Cancelled after artifact finalization", result, 130
        ) from exc
    except Exception as exc:
        raise RunExecutionError(str(exc), result, 4) from exc
    if exit_code:
        failure = RunExecutionError(
            str(error) if error is not None else "QC review remains pending",
            result,
            exit_code,
        )
        raise failure from error
    return result
