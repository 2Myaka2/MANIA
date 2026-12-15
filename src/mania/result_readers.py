"""Read-only technical validation of explicit MANIA run result roots."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self, cast

from pydantic import Field, model_validator

from mania.canonical_reference import InputIdentity, Text, _StrictModel
from mania.extensions import ResolvedExtension, mapped_ca_provider, output_provider
from mania.input_binding import FileEvidence, portable_path
from mania.output_paths import require_input_file, safe_absolute
from mania.preprocessing.specialized_contact_window_tables_io import (
    read_protein_glycan_window_csv,
    read_protein_lipid_window_csv,
)
from mania.preprocessing.trajectory_rmsd import SourceAtomKey
from mania.run_config import CONDITIONAL_CONFIGS, Contacts, RunPreflightError, System
from mania.run_plan import PathIdentity, RunPlan, verify_plan_extensions
from mania.run_summary import (
    ConditionalRunSummary,
    ExploratoryRunSummary,
    FrameOnlyRunSummary,
    PreparedRunSummary,
    RunSummary,
    VerifiedRunSummary,
    overall_status,
)

if TYPE_CHECKING:
    from mania.method_status import MethodStatus
    from mania.preprocessing.frame_evidence import FrameEvidence, VerifiedFrameEvidence
    from mania.preprocessing.namd_native_evidence import NativeTime
    from mania.preprocessing.physical_time_sampling import (
        ResolvedPhysicalTimeSamplingPlan,
    )
    from mania.preprocessing.trajectory_protein_contact_export import _ResidueIdentity
    from mania.run_config import RunConfig
    from mania.run_provenance import EffectiveFrameSampling, RunProvenance
    from mania.runtime_metadata import RuntimeMetadata


class ArtifactValidationError(ValueError):
    """Present artifacts fail their required technical contract; CLI exit 4."""


@dataclass(frozen=True)
class ValidatedRun:
    root: Path
    summary: RunSummary | ExploratoryRunSummary
    plan: RunPlan
    artifact_count: int


def _sasa_status_defaults(payload: Any) -> Any:
    """Only the approved default-1 addition is optional in old typed SASA rows."""
    import copy

    result = copy.deepcopy(payload)
    if isinstance(result, dict) and isinstance(result.get("methods"), list):
        for row in result["methods"]:
            if isinstance(row, dict) and row.get("method_id") == "sasa":
                options = row.get("effective_parameters")
                if isinstance(options, dict) and set(options) != {"enabled"}:
                    options.setdefault("frame_stride", 1)
    return result


def read_run_summary(root: str | Path) -> RunSummary | ExploratoryRunSummary:
    from mania.preprocessing.molecular_partner_metadata_io import read_strict_json

    path = require_input_file(safe_absolute(Path(root).absolute()) / "summary.json")
    payload = read_strict_json(path)
    if not isinstance(payload, dict):
        raise ArtifactValidationError("Summary requires a JSON object")
    models: dict[str, type[RunSummary | ExploratoryRunSummary]] = {
        "mania.run_summary.v1": RunSummary,
        "mania.run_summary.v2": ExploratoryRunSummary,
        "mania.run_summary.v3": FrameOnlyRunSummary,
        "mania.run_summary.v4": VerifiedRunSummary,
        "mania.run_summary.v5": ConditionalRunSummary,
        "mania.run_summary.v6": PreparedRunSummary,
    }
    schema = payload.get("schema_version")
    if not isinstance(schema, str) or schema not in models:
        raise ArtifactValidationError("Unsupported run summary schema_version")
    model = models[schema]
    summary = model.model_validate_json(path.read_bytes())
    expected = (
        payload
        if issubclass(model, (FrameOnlyRunSummary, ConditionalRunSummary))
        else _sasa_status_defaults(payload)
    )
    if summary.model_dump(mode="json") != expected:
        raise ArtifactValidationError("Summary requires complete exact fields")
    if summary.status != overall_status(summary.methods):
        raise ArtifactValidationError("Summary status contradicts method states")
    return summary


def validate_run_artifacts(root: str | Path) -> ValidatedRun:
    from mania.scientific_qualification import consumption

    try:
        summary = read_run_summary(root)
    except RunPreflightError:
        raise
    except (ValueError, OSError) as exc:
        raise ArtifactValidationError(f"Invalid result summary: {exc}") from exc
    with consumption(summary.mode, independent=True):
        return _validate_run_artifacts(root)


def _validate_run_artifacts(root: str | Path) -> ValidatedRun:
    """Validate integrity and bound typed artifacts, never biological approval."""
    from mania.artifact_inventory_io import read_artifact_inventory, stream_file_sha256
    from mania.preprocessing.molecular_partner_metadata_io import read_strict_json
    from mania.run_config_io import read_bound_run_config
    from mania.run_provenance_io import read_run_provenance
    from mania.runtime_metadata_io import read_runtime_metadata

    base = safe_absolute(Path(root).absolute())
    if not base.is_dir():
        raise RunPreflightError(
            "Validation requires an explicit existing result directory"
        )
    try:
        summary = read_run_summary(base)
        plan_path = require_input_file(base / "run_plan.json")
        payload = read_strict_json(plan_path)
        plan = RunPlan.model_validate_json(plan_path.read_bytes())
        expected = (
            payload
            if plan.schema_version
            in {
                "mania.run_plan.v2",
                "mania.run_plan.v3",
                "mania.run_plan.v4",
                "mania.run_plan.v5",
                "mania.run_plan.v6",
            }
            else _sasa_status_defaults(payload)
        )
        if plan.model_dump(mode="json") != expected:
            raise ArtifactValidationError("Plan requires complete exact fields")
        config = read_bound_run_config(base / "effective_config.yaml")
        provenance = read_run_provenance(
            require_input_file(base / summary.provenance_path)
        )
        runtime = read_runtime_metadata(
            require_input_file(base / summary.runtime_metadata_path)
        )
        inventory = read_artifact_inventory(
            require_input_file(base / summary.inventory_path)
        )
        if {summary.run_id, provenance.run_id, inventory.run_id, runtime.run_id} != {
            summary.run_id
        } or {provenance.workflow, inventory.workflow, runtime.workflow} != {
            "mania.run"
        }:
            raise ArtifactValidationError("Controller run/workflow identities disagree")
        if (
            summary.project != plan.project
            or summary.mode != plan.mode
            or summary.path_identity_map != plan.path_identity_map
            or summary.selected_extensions != plan.selected_extensions
            or config.model_dump(mode="json", exclude_unset=True)
            != plan.effective_parameters.model_dump(mode="json", exclude_unset=True)
        ):
            raise ArtifactValidationError(
                "Plan/config/summary identity or extension bindings differ"
            )
        if tuple(
            s.identity for s in plan.methods if s.method_id == "profile_outputs"
        ) != tuple(
            s.identity for s in summary.methods if s.method_id == "profile_outputs"
        ):
            raise ArtifactValidationError(
                "Archived profile output identity differs from plan"
            )
        extensions = verify_plan_extensions(plan)
        conditional = config.schema_version in CONDITIONAL_CONFIGS
        prepared = config.schema_version == "mania.run_config.v5"
        if conditional != isinstance(
            summary, ConditionalRunSummary
        ) or prepared != isinstance(summary, PreparedRunSummary):
            raise ArtifactValidationError(
                "Incorrect reconstruction or preparation classification"
            )
        frame_run = config.schema_version == "mania.run_config.v2" or prepared
        if (
            config.has_verified_segments != isinstance(summary, VerifiedRunSummary)
            or frame_run != isinstance(summary, FrameOnlyRunSummary)
            or (
                runtime.schema_version
                != (
                    "mania.runtime_metadata.v0.3"
                    if config.has_verified_segments
                    else "mania.runtime_metadata.v0.2"
                    if frame_run
                    else "mania.runtime_metadata.v0.1"
                )
            )
        ):
            raise ArtifactValidationError(
                "Config/summary/runtime metadata schema differs"
            )
        native_run = config.schema_version == "mania.run_config.v3"
        if (
            frame_run or native_run or conditional
        ) and inventory.checksum_mode != config.reproducibility.checksum_mode:
            raise ArtifactValidationError("Executed inventory checksum policy differs")
        if provenance.to_dict()["resolved_configuration"] != config.model_dump(
            mode="json", exclude_unset=True
        ):
            raise ArtifactValidationError(
                "Provenance configuration differs from executed plan"
            )
        native_selection = None
        if native_run:
            from mania.preprocessing.namd_native_control import plan_evidence, reopen

            native = config.systems[0]
            _, _, clock = reopen(native, full=True)
            native_selection = _NativeSampling.resolve(native, clock)
            native_evidence, _ = plan_evidence(config, native, plan.methods)
            if plan.native_preparation != native_evidence:
                raise ArtifactValidationError(
                    "Native method readiness differs from reopened sources"
                )
        from mania.output_paths import identity_paths

        expected_mapping = tuple(
            p.to_dict()
            for p in identity_paths(
                tuple(s.identity(config.project) for s in config.systems)
            )
        )
        if (
            tuple(p.model_dump(mode="json") for p in plan.path_identity_map)
            != expected_mapping
        ):
            raise ArtifactValidationError("Ordinal path/input identity mapping differs")
        successful = summary.status in ("completed", "completed_with_skips")
        if (provenance.status == "completed") != successful:
            raise ArtifactValidationError("Completion passport contradicts summary")
        owned = {base / summary.inventory_path}
        paths = set()
        inodes = set()
        by_path = {}
        from mania.preprocessing.run_execution import configured_input_files

        input_files = configured_input_files(config)
        original_config = (
            provenance.command[3] if len(provenance.command) >= 4 else None
        )
        if original_config and original_config != "Python-RunConfig":
            input_files = tuple(p for p in input_files if p != config._config_path) + (
                Path(original_config),
            )
        input_by_id = {
            f"input-{i:04d}": p
            for i, p in enumerate(tuple(dict.fromkeys(input_files)), 1)
        }
        for artifact in inventory.artifacts:
            if artifact.direction == "input":
                path = input_by_id.get(artifact.artifact_id)
                if (
                    path is None
                    or artifact.path
                    != f"inputs/i{artifact.artifact_id.removeprefix('input-')}/"
                    f"{path.name}"
                    or artifact.byte_size != require_input_file(path).stat().st_size
                    or artifact.sha256 != stream_file_sha256(path)
                ):
                    raise ArtifactValidationError(
                        "Configured source input descriptor/digest differs"
                    )
                continue
            try:
                path = require_input_file(base / artifact.path)
            except RunPreflightError as exc:
                raise ArtifactValidationError(
                    "Declared owned artifact is missing or unsafe"
                ) from exc
            if (
                path in paths
                or not path.is_relative_to(base)
                or path.stat().st_size != artifact.byte_size
            ):
                raise ArtifactValidationError(
                    "Inventory member/size/uniqueness mismatch"
                )
            inode = (path.stat().st_dev, path.stat().st_ino)
            if inode in inodes:
                raise ArtifactValidationError("Aliased result artifacts")
            paths.add(path)
            inodes.add(inode)
            owned.add(path)
            if (
                artifact.sha256 is not None
                and stream_file_sha256(path) != artifact.sha256
            ):
                raise ArtifactValidationError("Inventory member SHA256 mismatch")
            by_path[artifact.path] = artifact
        if (
            config.reproducibility.checksum_mode == "sha256"
            and inventory.input_artifact_count != len(input_by_id)
        ):
            raise ArtifactValidationError(
                "Reproducibility input inventory is incomplete"
            )
        actual = set()
        for path in base.rglob("*"):
            safe_absolute(path)
            if not path.is_dir():
                require_input_file(path)
                actual.add(path)
        if actual != owned:
            raise ArtifactValidationError("Unowned or missing result artifact")
        if len({a.path for a in summary.artifact_references}) != len(
            summary.artifact_references
        ):
            raise ArtifactValidationError("Duplicate summary artifact path")
        for reference in summary.artifact_references:
            path = require_input_file(base / reference.path)
            if reference.path != summary.inventory_path:
                entry = by_path.get(reference.path)
                if entry is None or entry.role != reference.role:
                    raise ArtifactValidationError(
                        "Summary reference lacks inventory ownership"
                    )
            if (
                reference.sha256 is not None
                and hashlib.sha256(path.read_bytes()).hexdigest() != reference.sha256
            ):
                raise ArtifactValidationError("Summary source/artifact SHA256 mismatch")
        if native_selection is not None:
            _validate_prepared_sampling(
                base, config, plan, summary, provenance, runtime, native_selection
            )
        frame_records: dict[Any, Any] = {}
        if isinstance(summary, ConditionalRunSummary):
            frame_records = _validate_local(
                base, config, plan, summary, provenance, runtime
            )
        if isinstance(summary, FrameOnlyRunSummary):
            frame_records = _validate_frame_records(
                base, config, plan, summary, provenance, runtime
            )
        for position in plan.path_identity_map:
            directory = base / position.directory / "preprocessing"
            frame_record = frame_records.get(position.input_identity)
            methods = [
                s
                for s in summary.methods
                if s.identity == position.input_identity
                and (
                    s.status == "completed"
                    or (s.status == "not_applicable" and s.artifact_roles)
                )
            ]
            for method in methods:
                from mania.scientific_qualification import (
                    consume_run_path,
                    set_consumer,
                )

                set_consumer(method.method_id, position.input_identity)
                configured_system = next(
                    s
                    for s in config.systems
                    if s.identity(config.project) == position.input_identity
                )
                if (
                    configured_system.input_binding_path is not None
                    and method.method_id not in ("qc", "replay")
                ):
                    consume_run_path(
                        configured_system.input_binding_path,
                        position.input_identity,
                        direct=True,
                    )
                if (
                    method.method_id == "rmsd"
                    and getattr(method.effective_parameters, "fit_selection", None)
                    == "legacy_mapped_ca"
                ):
                    adapter = mapped_ca_provider(extensions)
                    metadata, _ = adapter.read_evidence(directory)
                    old = metadata.dataset_identity
                    if (
                        old.dataset_id,
                        old.system_id,
                        old.trajectory_id,
                        old.replica_id,
                        old.engine,
                        old.condition,
                        old.variant_id,
                        old.disulfide_state,
                    ) != tuple(position.input_identity.to_dict().values()):
                        raise ArtifactValidationError(
                            "Legacy RMSD full source identity differs"
                        )
                elif method.method_id == "rmsd":
                    from mania.preprocessing.trajectory_rmsd_io import (
                        read_rmsd_measurement,
                    )

                    measurement = read_rmsd_measurement(directory)
                    if measurement.identity != position.input_identity:
                        raise ArtifactValidationError("RMSD source identity differs")
                    root = _source_root(configured_system, provenance)
                    if native_selection is not None:
                        native_selection.check_measurement(measurement, "rmsd")
                    if frame_record is not None:
                        _validate_frame_measurement(measurement, frame_record, "rmsd")
                        _validate_frame_rmsd_sources(measurement, frame_record, root)
                    options = cast(Any, method.effective_parameters)
                    if (
                        getattr(getattr(options, "reference", None), "kind", None)
                        == "external"
                    ):
                        _, system = next(
                            (i, sys)
                            for i, sys in enumerate(config.systems)
                            if sys.identity(config.project) == position.input_identity
                        )
                        _, pairing = read_external_inputs(system, options, verify=True)
                        if (
                            pairing.identity != measurement.identity
                            or tuple(p.source for p in pairing.fit_pairs)
                            != measurement.fit_atoms
                            or tuple(p.source for p in pairing.evaluation_pairs)
                            != measurement.evaluation_atoms
                        ):
                            raise ArtifactValidationError(
                                "External source/reference correspondence differs"
                            )
                        for role, source in (
                            ("rmsd_external_coordinates", options.reference.path),
                            ("rmsd_atom_mapping", options.reference.atom_mapping_path),
                        ):
                            if (
                                directory / (role + ".json")
                            ).read_bytes() != source.read_bytes():
                                raise ArtifactValidationError(
                                    "Retained external atom authority bytes differ"
                                )
                        from mania.input_binding import verify_authority

                        for authority in measurement.authority:
                            if frame_record is None or authority.role not in (
                                "topology",
                                "trajectory",
                            ):
                                verify_authority(root, authority, measurement.identity)
                elif method.method_id in ("rmsf", "sasa"):
                    _validate_atomic_measurement(
                        directory,
                        configured_system,
                        method,
                        config,
                        plan,
                        summary,
                        provenance,
                        frame_record=frame_record,
                        native_selection=native_selection,
                        extensions=extensions,
                    )
                elif method.method_id == "physical_windows":
                    from mania.preprocessing.physical_time_execution_io import (
                        read_preprocessing_temporal_execution,
                    )
                    from mania.preprocessing.protein_edge_window_table_io import (
                        read_dataset_protein_edge_window_csv,
                    )
                    from mania.preprocessing.window_replay import replay_window_tables

                    temporal = read_preprocessing_temporal_execution(
                        directory / "temporal_execution.json"
                    )
                    table = read_dataset_protein_edge_window_csv(
                        directory / "protein_edges_by_window_source.csv"
                    )
                    if (
                        replay_window_tables(
                            directory / "observations", temporal
                        ).protein
                        != table
                    ):
                        raise ArtifactValidationError(
                            "Source window table differs from retained per-frame "
                            "evidence"
                        )
                elif method.method_id in ("lipid_contacts", "glycan_contacts"):
                    reader = (
                        read_protein_lipid_window_csv
                        if method.method_id == "lipid_contacts"
                        else read_protein_glycan_window_csv
                    )
                    layer = (
                        "lipid" if method.method_id == "lipid_contacts" else "glycan"
                    )
                    reader(directory / f"protein_{layer}_contacts_by_window_source.csv")
                elif method.method_id == "static_rin":
                    from mania.analysis.static_rin_comparison import (
                        _load_centrality_artifact,
                    )
                    from mania.analysis.static_rin_graph import build_static_rin_graph

                    graph = build_static_rin_graph(
                        directory / "residue_table.csv",
                        directory / "protein_contact_edges.csv",
                        edge_semantics_path=directory / "edge_semantics.json",
                    )
                    graph_path = base / position.directory / "analysis/graph.json"
                    if read_strict_json(graph_path) != graph.to_dict():
                        raise ArtifactValidationError(
                            "RIN graph source binding differs"
                        )
                    _load_centrality_artifact(
                        base
                        / position.directory
                        / f"analysis/centrality_{position.trajectory_token}.csv"
                    )
            qc_status = next(
                (
                    m
                    for m in summary.methods
                    if m.identity == position.input_identity
                    and m.method_id == "qc"
                    and "qc_decisions" in m.artifact_roles
                ),
                None,
            )
            if qc_status is not None:
                from mania.scientific_qualification import set_consumer

                set_consumer("qc", position.input_identity)
                from mania._dataset_qc_json import read_model
                from mania.dataset_qc_contract import QCDecisions
                from mania.preprocessing.run_execution import (
                    validate_selected_qc_policy,
                )

                options = cast(Any, qc_status.effective_parameters)
                bundle = execute_qc_sources(
                    options.evidence_manifest_path, policy_path=options.policy_path
                )
                if options.policy_path is None:
                    validate_selected_qc_policy(extensions, bundle.policy)
                expected = next(
                    d for d in bundle.decisions if d.identity == position.input_identity
                )
                if options.review_decisions_path is not None:
                    supplied = read_model(
                        options.review_decisions_path,
                        QCDecisions,
                        root=options.evidence_manifest_path.parent,
                    )
                    if (
                        supplied.identity != expected.identity
                        or supplied.reference != expected.reference
                        or supplied.parameters != expected.parameters
                        or len(supplied.records) != 1
                        or supplied.records[0].checks != expected.records[0].checks
                    ):
                        raise ArtifactValidationError(
                            "Reviewer decision source checks differ"
                        )
                    expected = supplied
                observed = cast(
                    QCDecisions,
                    read_closed_model(
                        base / position.directory / "qc/qc_decisions.json", QCDecisions
                    ),
                )
                if observed != expected:
                    raise ArtifactValidationError(
                        "QC output differs from actual bound sources"
                    )
            _validate_retained_analysis(
                base, position, methods, frame_record=frame_record
            )
            declared = {
                a.role
                for a in summary.artifact_references
                if a.path.startswith(position.directory + "/")
            }
            if any(not set(s.artifact_roles) <= declared for s in methods):
                raise ArtifactValidationError(
                    "Completed method lacks its declared artifact roles"
                )
        from mania.analysis.static_rin_comparison import (
            read_explicit_static_rin_comparison,
        )

        for index, comparison in enumerate(config.comparisons, 1):
            if any(
                s.method_id == "comparison"
                and s.identity == comparison.id
                and s.status == "completed"
                for s in summary.methods
            ):
                identifier = (
                    comparison.matching_path.relative_to(
                        Path(provenance.command[3]).parent
                    ).as_posix()
                    if config._config_path
                    else comparison.matching_path.name
                )
                from mania.scientific_qualification import set_consumer

                set_consumer("comparison", comparison.id)
                read_explicit_static_rin_comparison(
                    base / f"comparisons/g{index:04d}",
                    matching_path=comparison.matching_path,
                    matching_identifier=identifier,
                )
        for status in summary.methods:
            if status.method_id == "profile_outputs" and status.status == "completed":
                from mania.scientific_qualification import set_consumer

                choice, active = output_provider(extensions, identity=status.identity)
                set_consumer("profile_outputs", status.identity)
                active.run_validator(
                    choice.options.qc_manifest_path,
                    release_path=choice.options.release_input_manifest_path,
                    directory=base / "profiles/p0001",
                    **(
                        {
                            "exploratory": True,
                            "run_id": summary.run_id,
                            "pbc_by_identity": tuple(
                                (s.identity(config.project), s.pbc.mode == "unverified")
                                for s in config.systems
                            ),
                        }
                        if config.mode == "exploratory"
                        else {}
                    ),
                )
        if summary.mode == "exploratory":
            _validate_exploratory_bindings(
                base, config, plan, summary, provenance, inventory
            )
            from mania.run_provenance import uses_time_aware_provenance
            from mania.scientific_qualification import build_qualification

            qualification = build_qualification(
                plan, summary.methods, summary.artifact_references
            )
            if (
                not isinstance(summary, ExploratoryRunSummary)
                or qualification != summary.scientific_qualification
                or qualification
                != getattr(provenance, "scientific_qualification", None)
            ):
                raise ArtifactValidationError(
                    "Exploratory summary/provenance/source qualification differs"
                )
            expected_schema = (
                "mania.run_provenance.v0.3"
                if frame_run
                else "mania.run_provenance.v0.2"
            )
            if frame_run and uses_time_aware_provenance(config):
                planned_schema = next(
                    (
                        a.schema_version
                        for a in plan.expected_artifacts
                        if a.role == "run_provenance"
                        and a.path == summary.provenance_path
                    ),
                    None,
                )
                # The executed plan identifies historical mixed-run passports.
                if planned_schema != "mania.run_provenance.v0.3" or any(
                    s.namd_input is not None and not s.frame_only
                    for s in config.systems
                ):
                    expected_schema = "mania.run_provenance.v0.4"
            # Prepared native passports were dispatched and checked against the
            # archived plan and their own sampling contracts above.
            if conditional:
                expected_schema = "mania.run_provenance.v0.7"
            if prepared:
                expected_schema = "mania.run_provenance.v0.8"
            if not native_run and provenance.schema_version != expected_schema:
                raise ArtifactValidationError("Exploratory provenance version differs")
        elif provenance.schema_version != "mania.run_provenance.v0.1":
            raise ArtifactValidationError("Strict mode provenance version differs")
        return ValidatedRun(base, summary, plan, len(inventory.artifacts))
    except RunPreflightError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise ArtifactValidationError(f"Artifact validation failed: {exc}") from exc


def _validate_local(
    base: Path,
    config: RunConfig,
    plan: RunPlan,
    summary: ConditionalRunSummary,
    provenance: Any,
    runtime: Any,
) -> dict[Any, Any]:
    from mania.preprocessing.local_observations import LocalObservations
    from mania.preprocessing.molecular_partner_metadata_io import read_strict_json
    from mania.preprocessing.namd_reconstruction import completed_scope
    from mania.run_provenance import observed_sampling

    pos = plan.path_identity_map[0]
    system = config.systems[0]
    refs = [r for r in summary.artifact_references if r.role == "local_observations"]
    if (
        not plan.conditional
        or summary.conditional
        != completed_scope(plan.conditional, summary.artifact_references)
        or any(
            r.sha256 is None
            for r in summary.artifact_references
            if r.role != "artifact_inventory"
        )
        or len(refs) != runtime.performance.condition_count
        or len(refs) != len(provenance.sampling_by_condition)
    ):
        raise ArtifactValidationError(
            "Local qualification, completion or ownership differs"
        )
    if not refs:
        if summary.status not in {"cancelled", "failed"} or any(
            m.status == "completed" for m in summary.methods
        ):
            raise ArtifactValidationError("Missing local observations")
        _validate_observed_runtime(provenance, runtime, 0)
        return {}
    (ref,) = refs
    if ref.path != pos.directory + "/preprocessing/local_observations.json":
        raise ArtifactValidationError("Local observation path differs")
    path = base / ref.path
    raw = read_strict_json(path)
    record: Any = LocalObservations.model_validate_json(path.read_bytes())
    if record.model_dump(mode="json") != raw:
        raise ArtifactValidationError("Local evidence requires exact fields")
    record.validate_local(config, summary.methods)
    (sample,) = provenance.sampling_by_condition
    if (
        sample.requested != system.frames
        or sample.condition != _condition_label(pos)
        or sample.effective
        != observed_sampling(record.source_frame_count, record.observed_samples)
    ):
        raise ArtifactValidationError("Local samples differ from observed population")
    _validate_observed_runtime(provenance, runtime, len(record.observed_samples))
    _validate_frame_tables(path, record, sample.condition, summary.methods)
    return {pos.input_identity: record}


def _condition_label(position: PathIdentity) -> str:
    return (
        position.input_identity.condition
        or position.system_token + "_" + position.trajectory_token
    )


def _source_root(system: System, provenance: RunProvenance) -> Path:
    if system.input_binding_path is not None:
        return system.input_binding_path.parent
    if len(provenance.command) != 4 or provenance.command[:3] != (
        "mania",
        "run",
        "--config",
    ):
        raise ArtifactValidationError("Controller provenance command differs")
    config_path = provenance.command[3]
    return (
        Path(config_path).parent
        if config_path != "Python-RunConfig"
        else system.topology.parent
    )


_FRAME_METHODS = frozenset(
    {
        "contacts",
        "rg",
        "rmsd",
        "rmsf",
        "sasa",
        "static_rin",
        "communities",
        "temporal_rin",
        "typed_interactions",
        "fingerprints",
        "pca",
        "clustering",
        "region_enrichment",
    }
)


@dataclass(frozen=True)
class _NativeSampling:
    clock: NativeTime
    indexes: tuple[int, ...]
    physical: ResolvedPhysicalTimeSamplingPlan | None

    @classmethod
    def resolve(cls, system: System, clock: NativeTime) -> Self:
        from mania.preprocessing.namd_native_control import native_selection

        indexes, sampling = native_selection(system, clock)
        return cls(clock, indexes, sampling)

    def check_measurement(self, measurement: Any, method: str) -> None:
        context = measurement if method == "rmsd" else measurement.context
        rows = context.rows if method == "rmsd" else context.samples
        if method == "sasa" and measurement.sampling is not None:
            # SASA checks the local stride against this global roster.
            rows = measurement.sampling.global_samples
        expected: tuple[tuple[float | None, int | None], ...]
        if self.physical is None:
            expected = tuple((None, index) for index in self.indexes)
        else:
            slots: dict[int, tuple[float | None, int | None]] = {
                sample.requested_sample_index: (
                    sample.requested_time_ps,
                    sample.source_frame_index,
                )
                for sample in self.physical.selected_samples
            }
            slots.update(
                {
                    sample.requested_sample_index: (sample.requested_time_ps, None)
                    for sample in self.physical.missing_samples
                }
            )
            expected = tuple(
                slots[i] for i in range(self.physical.requested_sample_count)
            )
        if (
            context.sampling_kind
            != ("physical" if self.physical is not None else "frame")
            or getattr(context, "source_frame_count", self.clock.header.frame_count)
            != self.clock.header.frame_count
            or len(rows) != len(expected)
        ):
            raise ArtifactValidationError(
                f"Native {method} sampling population differs"
            )
        for ordinal, (row, (target_ps, index)) in enumerate(
            zip(rows, expected, strict=True)
        ):
            actual_ps = (
                None if index is None else float(self.clock.scientific_times_ps[index])
            )
            state = (
                "missing"
                if index is None
                else "resolved"
                if method == "rmsd"
                else "observed"
            )
            if (
                row.requested_sample_index != ordinal
                or row.state != state
                or row.runtime_frame_index != index
                or row.source_frame_index != index
                or row.prepared_frame_index is not None
                or row.actual_time_ps != actual_ps
                or row.requested_time_ps != target_ps
                or (
                    method != "rmsd"
                    and row.reason
                    != ("requested_time_not_observed" if index is None else None)
                )
            ):
                raise ArtifactValidationError(
                    f"Native {method} sample index/time differs"
                )


def _validate_prepared_sampling(
    base: Path,
    config: RunConfig,
    plan: RunPlan,
    summary: RunSummary | ExploratoryRunSummary,
    provenance: RunProvenance,
    runtime: RuntimeMetadata,
    selection: _NativeSampling,
) -> None:
    from mania.run_provenance import (
        NativeInputRunProvenance,
        NativeRunProvenance,
        RequestedFrameSampling,
    )

    if not isinstance(provenance, NativeRunProvenance):
        raise ArtifactValidationError("Prepared native result lacks a native passport")
    # The v3 configuration admits exactly one native input. An interruption can
    # occur before the controller starts that input or before it observes a frame.
    (system,) = config.systems
    (position,) = plan.path_identity_map
    condition = _condition_label(position)
    samples = provenance.sampling_by_condition
    started = runtime.performance.condition_count
    if (
        started != len(samples)
        or started > 1
        or provenance.conditions != ((condition,) if started else ())
        or (
            not started
            and (
                summary.status in ("completed", "completed_with_skips")
                or any(
                    r.path.startswith(position.directory + "/")
                    for r in summary.artifact_references
                )
            )
        )
    ):
        raise ArtifactValidationError(
            "Native started input and sampling identities differ"
        )
    effective = None
    if samples:
        (sample,) = samples
        if isinstance(provenance, NativeInputRunProvenance):
            (typed_sample,) = provenance.sampling_by_condition
            if (
                typed_sample.input_identity != position.input_identity
                or typed_sample.requested != (system.physical_time or system.frames)
            ):
                raise ArtifactValidationError(
                    "Native input identity or requested sampling differs"
                )
        else:
            # v0.5 can only represent a range. Never reinterpret its lossy
            # all-frames request as an exclusive index list or a physical request.
            frames = system.frames
            if system.physical_time is not None or frames.indexes is not None:
                raise ArtifactValidationError(
                    "Native v0.5 cannot verify an index or physical sampling request"
                )
            if sample.requested != RequestedFrameSampling(
                frames.start, frames.stop, frames.stride, frames.max_frames
            ):
                raise ArtifactValidationError("Native v0.5 requested sampling differs")
        if sample.condition != condition:
            raise ArtifactValidationError("Native sampling condition differs")
        effective = sample.effective
    directory = base / position.directory / "preprocessing"
    methods = tuple(m for m in summary.methods if m.identity == position.input_identity)
    # Source-frame observations alone cannot distinguish a failed contact frame
    # from a successfully measured absence. Keep the two failure records bound.
    aggregates = {
        "contact_edges.csv",
        "protein_contact_edges.csv",
        "edge_semantics.json",
    }
    # A historical destination failure can follow publication of a different
    # table for a fully measured population. Only that failed destination is absent.
    withheld = {
        "contact_population_incomplete": aggregates,
        "contact_perframe_write_failed": {"protein_contacts_perframe.csv"},
        "contact_aggregate_write_failed": {"contact_edges.csv"},
    }
    unavailable = set()
    failed = []
    for method in methods:
        if method.method_id == "contacts" and method.reason_code in withheld:
            if method.status not in ("failed", "cancelled"):
                raise ArtifactValidationError(
                    "Native contact failure and status differ"
                )
            severity = "error" if method.status == "failed" else "warning"
            failed.append((severity, method.reason_code, method.message))
            unavailable.update(withheld[method.reason_code])
    issues = [
        (i.severity, i.code, i.message)
        for i in provenance.issues
        if i.stage == "contacts" and i.code in withheld
    ]
    if issues != failed:
        raise ArtifactValidationError("Native contact failure and provenance differ")
    if effective is None or effective.sampled_frame_count != len(selection.indexes):
        unavailable.update(aggregates)
    if any((directory / name).is_file() for name in unavailable):
        raise ArtifactValidationError(
            "Native contact failure or population contradicts published artifacts"
        )
    _validate_native_sampling(
        directory,
        system,
        condition,
        effective,
        methods,
        (),
        prepared=selection,
    )
    _validate_observed_runtime(
        provenance, runtime, 0 if effective is None else effective.sampled_frame_count
    )
    path = directory / "temporal_execution.json"
    if path.is_file():
        from mania.preprocessing.physical_time_execution_io import (
            read_preprocessing_temporal_execution,
        )
        from mania.preprocessing.run_execution import resolve_temporal_execution

        if read_preprocessing_temporal_execution(path) != resolve_temporal_execution(
            system, config.project, condition, selection.physical
        ):
            raise ArtifactValidationError(
                "Native physical windows differ from the selected clock"
            )


def _native_source_observations(
    system: System,
    condition: str,
    excluded_paths: tuple[Path, ...],
    *,
    prefix_count: int | None,
    atomic_times: bool,
) -> tuple[int, tuple[str, ...] | None, tuple[tuple[int, float | None], ...]]:
    """Reopen the original clock and select only the claimed execution prefix."""
    from mania.input_binding import PhysicalRequest
    from mania.output_paths import require_input_files
    from mania.preprocessing.frame_evidence import resolve_frame_indexes
    from mania.preprocessing.physical_time_execution import (
        collect_runtime_physical_time_source_frames,
    )
    from mania.preprocessing.physical_time_sampling import (
        PhysicalTimeSourceFrame,
        resolve_physical_time_sampling,
    )
    from mania.preprocessing.run_execution import load_runtime

    try:
        inputs = (system.topology, *system.trajectories)
        if system.namd_authority is not None:
            controls = (
                system.namd_authority.elements_path,
                system.namd_authority.time_path,
            )
            if any(path in system.trajectories for path in controls):
                raise ValueError(
                    "Native time or element control aliases the trajectory"
                )
            inputs += controls
        if set(inputs).intersection(excluded_paths):
            raise ValueError("Source overlaps owned results")
        require_input_files((*inputs, *excluded_paths))
        loaded = load_runtime(system, lambda: None, execution_condition=condition)
    except (OSError, ValueError) as exc:
        raise ArtifactValidationError(
            f"Native sampling source binding differs: {exc}"
        ) from exc
    assert loaded.runtime is not None
    runtime = cast(Any, loaded.runtime.runtime_object)
    try:
        count = len(runtime.trajectory)
        exact = runtime.exact_times_ps
        selected: tuple[tuple[int, float | None], ...]
        if system.physical_time is not None:
            source = (
                tuple(PhysicalTimeSourceFrame(i, float(t)) for i, t in enumerate(exact))
                if exact is not None
                else collect_runtime_physical_time_source_frames(loaded)
            )
            sampling = resolve_physical_time_sampling(
                source,
                temporal=PhysicalRequest.model_validate(
                    system.physical_time.model_dump()
                ),
            )
            if sampling.status == "failed":
                raise ArtifactValidationError(
                    "Native physical request cannot resolve on the bound source"
                )
            selected = tuple(
                (s.source_frame_index, s.actual_time_ps)
                for s in sampling.selected_samples[:prefix_count]
            )
        else:
            indexes = (
                system.frames.indexes or resolve_frame_indexes(system.frames, count)
            )[:prefix_count]
            if any(index >= count for index in indexes):
                raise ArtifactValidationError(
                    "Native observed index falls outside the bound source"
                )

            def observed_time(index: int) -> float | None:
                if exact is not None:
                    return float(exact[index])
                timestep = runtime.trajectory[index]
                # Atomic frame selectors retain only times supplied in timestep.data.
                value = (
                    timestep.data.get("time")
                    if atomic_times
                    else getattr(timestep, "time", None)
                )
                return float(value) if value is not None else None

            selected = tuple((i, observed_time(i)) for i in indexes)
        return count, exact, selected
    finally:
        runtime.trajectory.runtime.trajectory.close()


def _validate_native_sampling(
    directory: Path,
    system: System,
    condition: str,
    effective: EffectiveFrameSampling | None,
    methods: tuple[MethodStatus, ...],
    excluded_paths: tuple[Path, ...],
    *,
    prepared: _NativeSampling | None = None,
) -> None:
    """Bind effective sampling to the source selector and actual method outputs."""
    from mania.preprocessing.trajectory_protein_contact_export import (
        PROTEIN_CONTACT_EDGE_COLUMNS,
        PROTEIN_CONTACT_PERFRAME_COLUMNS,
    )
    from mania.preprocessing.trajectory_rg_export import _CSV_HEADER
    from mania.run_provenance import observed_sampling

    completed = {m.method_id for m in methods if m.status == "completed"}
    full_population = bool(completed & {"contacts", "rg", "rmsd", "rmsf", "sasa"})
    contact_table = directory / "protein_contacts_perframe.csv"
    contacts = (
        _read_frame_csv(contact_table, PROTEIN_CONTACT_PERFRAME_COLUMNS)
        if contact_table.is_file()
        else ()
    )
    edge_table = directory / "protein_contact_edges.csv"
    edges = (
        _read_frame_csv(edge_table, PROTEIN_CONTACT_EDGE_COLUMNS)
        if edge_table.is_file()
        else ()
    )
    if prepared is not None:
        for row in contacts:
            _check_contact_distances(row, ("distance_A",), optional=True)
        for row in edges:
            _check_contact_distances(row, ("mean_dist_A", "std_dist_A"), optional=True)
    if effective is None:
        if (
            full_population
            or contacts
            or edges
            or (prepared is not None and (directory / "rg_timeseries.csv").is_file())
        ):
            raise ArtifactValidationError("Native execution lacks observed sampling")
        return
    prefix_count = None if full_population else effective.sampled_frame_count
    if prepared is None:
        count, exact, observed = _native_source_observations(
            system,
            condition,
            excluded_paths,
            prefix_count=prefix_count,
            atomic_times=bool(completed & {"rmsf", "sasa"})
            and not completed & {"contacts", "rg", "rmsd"},
        )
    else:
        exact = prepared.clock.scientific_times_ps
        count = len(exact)
        observed = tuple((i, float(exact[i])) for i in prepared.indexes[:prefix_count])
    if effective != observed_sampling(count, observed, exact_times_ps=exact):
        raise ArtifactValidationError(
            "Native observed sampling differs from bound source/selection"
        )
    times = dict(observed)
    if any(
        row["condition"] != condition
        or int(row["frame_index"]) not in times
        or (float(row["time_ps"]) if row["time_ps"] else None)
        != times[int(row["frame_index"])]
        for row in contacts
    ):
        raise ArtifactValidationError(
            "Native contact observations differ from observed source frames"
        )
    if any(
        row["condition"] != condition
        or int(row["sampled_frame_count"]) != len(observed)
        for row in edges
    ):
        raise ArtifactValidationError(
            "Native contact denominator differs from observed population"
        )
    aggregate = directory / "contact_edges.csv"
    comparable = False
    if prepared is not None and contact_table.is_file():
        contact_method = next(
            (m for m in methods if m.method_id == "contacts"),
            None,
        )
        comparable = contact_method is not None and contact_method.status == "completed"
        _validate_native_contact_counts(
            contacts,
            condition,
            frame_count=len(observed) if comparable else None,
            options=contact_method.effective_parameters if contact_method else None,
            edges=edges if edge_table.is_file() else None,
            aggregate=aggregate if aggregate.is_file() else None,
        )
    if prepared is not None and aggregate.is_file() and not comparable:
        from mania.preprocessing.trajectory_contacts_export import (
            _AGGREGATE_CSV_HEADER,
            _TYPED_AGGREGATE_CSV_HEADER,
        )

        for row in _read_frame_csv(
            aggregate, _AGGREGATE_CSV_HEADER, _TYPED_AGGREGATE_CSV_HEADER
        ):
            _check_contact_distances(row, ("minimum_distance", "mean_minimum_distance"))
            if row["condition_name"] != condition or int(
                row["total_frame_count"]
            ) != len(observed):
                raise ArtifactValidationError(
                    "Native contact aggregate denominator differs"
                )

    rg_path = directory / "rg_timeseries.csv"
    if "rg" in completed:
        rg = _read_frame_csv(rg_path, _CSV_HEADER)
        if tuple(
            (
                row["condition_name"],
                int(row["frame_index"]),
                float(row["time_ps"]) if row["time_ps"] else None,
            )
            for row in rg
        ) != tuple((condition, i, t) for i, t in observed):
            raise ArtifactValidationError(
                "Native Rg observations differ from observed source frames"
            )
    elif prepared is not None and rg_path.is_file():
        partial = _read_frame_csv(rg_path, _CSV_HEADER)
        indexes = tuple(int(row["frame_index"]) for row in partial)
        if indexes != tuple(sorted(set(indexes))) or any(
            row["condition_name"] != condition
            or index not in times
            or float(row["time_ps"]) != times[index]
            for row, index in zip(partial, indexes, strict=True)
        ):
            raise ArtifactValidationError(
                "Native partial Rg source frames or times differ"
            )


def _check_contact_distances(
    row: dict[str, str], columns: tuple[str, ...], *, optional: bool = False
) -> None:
    from mania.preprocessing.trajectory_contact_accumulator import _non_negative_number

    for column in columns:
        value = row[column].strip()
        if optional and not value:
            continue
        try:
            distance = float(value)
        except ValueError as exc:
            raise ArtifactValidationError(f"Invalid contact {column}") from exc
        _non_negative_number(distance, column)


def _retained_contact_rows(
    rows: tuple[dict[str, str], ...],
    condition: str,
    identities: dict[int | str, _ResidueIdentity],
    options: Contacts,
) -> Iterator[tuple[int, tuple[int, int, str], dict[str, str]]]:
    from mania.preprocessing.trajectory_contact_chemistry import (
        typed_contact_distance_allowed,
    )
    from mania.preprocessing.trajectory_contacts import _CONTACT_PAIR_EDGE_TYPES
    from mania.preprocessing.trajectory_protein_contact_export import (
        _remember_identity,
        _ResidueIdentity,
    )

    previous = None
    for row in rows:
        index = int(row["frame_index"])
        i, j = (int(row["residue_index_" + suffix]) for suffix in ("i", "j"))
        edge_type = row["edge_type"]
        if row["condition"] != condition or edge_type not in _CONTACT_PAIR_EDGE_TYPES:
            raise ArtifactValidationError(
                "Contact frame condition or pair type differs from the producer"
            )
        _check_contact_distances(row, ("distance_A",))
        distance_A = float(row["distance_A"])
        if edge_type == "residue_contact":
            if distance_A > options.cutoff_distance:
                raise ArtifactValidationError(
                    "Residue contact exceeds the effective distance cutoff"
                )
        elif not typed_contact_distance_allowed(edge_type, distance_A):
            raise ArtifactValidationError(
                f"Typed contact {edge_type} distance is outside its producer interval"
            )
        if not 0 <= i < j or not row["resname_i"] or not row["resname_j"]:
            raise ArtifactValidationError("Invalid contact residue pair identity")
        for idx, suffix in ((i, "i"), (j, "j")):
            _remember_identity(
                identities,
                _ResidueIdentity(
                    idx,
                    row["resid_" + suffix],
                    row["resname_" + suffix],
                    row["segment_id_" + suffix],
                ),
            )
        key = (i, j, edge_type)
        if previous is not None and (index, key) <= previous:
            raise ArtifactValidationError(
                "Contact typed frame rows repeat or are out of order"
            )
        previous = (index, key)
        yield index, key, row


def _validate_native_contact_counts(
    rows: tuple[dict[str, str], ...],
    condition: str,
    *,
    frame_count: int | None,
    options: object,
    edges: tuple[dict[str, str], ...] | None,
    aggregate: Path | None,
) -> None:
    """Reconcile the observed positives for a comparable native population."""
    from collections import Counter

    from mania.preprocessing.trajectory_contacts_export import (
        _AGGREGATE_CSV_HEADER,
        _TYPED_AGGREGATE_CSV_HEADER,
    )
    from mania.preprocessing.trajectory_protein_contact_export import _identity_row

    if not isinstance(options, Contacts):
        raise ArtifactValidationError("Retained contact rows lack contact options")
    identities: dict[int | str, _ResidueIdentity] = {}
    counts = Counter(
        key
        for _, key, _ in _retained_contact_rows(rows, condition, identities, options)
    )
    if frame_count is None:
        return
    if edges is not None:
        expected = {
            (i, j, edge_type): {
                **_identity_row(condition, identities[i], identities[j]),
                "edge_type": edge_type,
                "contact_frame_count": count,
                "sampled_frame_count": frame_count,
                "contact_freq": count / frame_count,
                "weight": count / frame_count,
            }
            for (i, j, edge_type), count in counts.items()
            if count / frame_count >= options.min_frequency
        }
        for row in edges:
            key = (
                int(row["residue_index_i"]),
                int(row["residue_index_j"]),
                row["edge_type"],
            )
            fields = expected.pop(key, None)
            if fields is None or any(row[k] != str(v) for k, v in fields.items()):
                raise ArtifactValidationError(
                    "Static contact frequencies contradict completed frame population"
                )
        if expected:
            raise ArtifactValidationError(
                "Static contact table lacks an edge meeting the frequency threshold"
            )
    if aggregate is None:
        return

    typed = any(edge_type != "residue_contact" for _, _, edge_type in counts)
    columns = _TYPED_AGGREGATE_CSV_HEADER if typed else _AGGREGATE_CSV_HEADER
    directions = set()
    coverage: Counter[tuple[int, int, str]] = Counter()
    for row in _read_frame_csv(aggregate, columns):
        _check_contact_distances(row, ("minimum_distance", "mean_minimum_distance"))
        source, target = (
            int(row["source_residue_index"]),
            int(row["target_residue_index"]),
        )
        edge_type = row.get("edge_type", "residue_contact")
        key = (min(source, target), max(source, target), edge_type)
        direction = (source, target, edge_type)
        count = int(row["contact_frame_count"])
        if row["total_frame_count"] != str(frame_count):
            raise ArtifactValidationError("Contact aggregate denominator differs")
        if (
            direction in directions
            or not 1 <= count <= counts[key]
            or row["contact_frame_count"] != str(count)
            or row["contact_frequency"] != str(count / frame_count)
            or row["condition_name"] != condition
            or row["atom_filter"] != options.atom_filter
            or row["distance_unit"] != options.distance_unit
        ):
            raise ArtifactValidationError(
                "Contact aggregate identity, count or frequency differs"
            )
        for side, index in (("source", source), ("target", target)):
            residue = identities[index]
            if (
                row[f"{side}_residue_index"],
                row[f"{side}_residue_id"],
                row[f"{side}_resname"],
                row[f"{side}_segid"],
            ) != (
                str(residue.residue_index),
                residue.resid,
                residue.resname,
                residue.segment_id,
            ):
                raise ArtifactValidationError(
                    "Contact aggregate residue identity differs"
                )
        directions.add(direction)
        coverage[key] += count
    # The per-frame exporter collapses the two orientations in a shared frame.
    # Their counts must cover the union; they can overlap on any positive frame.
    if any(coverage[key] < count for key, count in counts.items()):
        raise ArtifactValidationError(
            "Contact aggregate lacks edges or positive frames in retained observations"
        )


def _validate_frame_records(
    base: Path,
    config: RunConfig,
    plan: RunPlan,
    summary: FrameOnlyRunSummary,
    provenance: RunProvenance,
    runtime: RuntimeMetadata,
) -> dict[InputIdentity, FrameEvidence | VerifiedFrameEvidence]:
    from mania.preprocessing.frame_evidence import FrameEvidence, VerifiedFrameEvidence
    from mania.preprocessing.namd_runtime import recheck_frame_only_input
    from mania.run_provenance import (
        FrameOnlyRunProvenance,
        TimeAwareRunProvenance,
        observed_sampling,
    )
    from mania.runtime_metadata import FrameOnlyRuntimeMetadata

    if (
        not isinstance(provenance, (FrameOnlyRunProvenance, TimeAwareRunProvenance))
        or not isinstance(runtime, FrameOnlyRuntimeMetadata)
        or summary.frame_evidence != provenance.frame_evidence
        or summary.frame_evidence != runtime.frame_evidence
        or runtime.metadata_path != summary.runtime_metadata_path
    ):
        raise ArtifactValidationError(
            "Frame evidence summary/provenance/runtime differs"
        )
    references = {ref.path: ref for ref in summary.frame_evidence}
    published_coordinates = {
        artifact.path
        for artifact in plan.expected_artifacts
        if artifact.producer_method in _FRAME_METHODS
    } & {ref.path for ref in summary.artifact_references}
    owned_paths = (
        base / "summary.json",
        *(base / ref.path for ref in summary.artifact_references),
    )
    plan_inputs = {
        item.input_identity: item
        for item in (
            *(plan.frame_only_inputs or ()),
            *(plan.verified_segment_inputs or ()),
        )
    }
    input_count = runtime.performance.condition_count
    active_positions = plan.path_identity_map[:input_count]
    sampling = {s.input_identity: s for s in provenance.sampling_by_condition}
    if (
        input_count > len(config.systems)
        or (
            summary.status in ("completed", "completed_with_skips")
            and input_count != len(config.systems)
        )
        or tuple(sampling) != tuple(p.input_identity for p in active_positions)
    ):
        raise ArtifactValidationError("Runtime source conditions differ")
    records: dict[InputIdentity, FrameEvidence | VerifiedFrameEvidence] = {}
    observed_count = 0
    for position, system in zip(plan.path_identity_map, config.systems, strict=True):
        condition = _condition_label(position)
        sample = sampling.get(position.input_identity)
        requested = (
            system.physical_time
            if isinstance(provenance, TimeAwareRunProvenance)
            and system.physical_time is not None
            else system.frames
        )
        if sample is not None and (
            sample.condition != condition or sample.requested != requested
        ):
            raise ArtifactValidationError("Per-input provenance sampling differs")
        methods = tuple(
            m for m in summary.methods if m.identity == position.input_identity
        )
        if not system.derived_input:
            if isinstance(provenance, TimeAwareRunProvenance) and sample is not None:
                _validate_native_sampling(
                    base / position.directory / "preprocessing",
                    system,
                    condition,
                    sample.effective,
                    methods,
                    owned_paths,
                )
            if sample is not None and sample.effective is not None:
                observed_count += sample.effective.sampled_frame_count
            continue
        needs_evidence = any(
            m.method_id in _FRAME_METHODS and m.status == "completed" for m in methods
        ) or any(
            path.startswith(position.directory + "/") for path in published_coordinates
        )
        reference = references.pop(
            position.directory + "/preprocessing/frame_evidence.json", None
        )
        effective = None
        if reference is None:
            if needs_evidence:
                raise ArtifactValidationError(
                    "Measured derived input lacks frame evidence"
                )
        else:
            model = VerifiedFrameEvidence if system.verified_segments else FrameEvidence
            if reference.schema_version != model.model_fields["schema_version"].default:
                raise ArtifactValidationError(
                    "Frame evidence reference/time policy differs"
                )
            record = read_closed_model(base / reference.path, model)
            try:
                measured = {
                    m.method_id
                    for m in methods
                    if m.status == "completed" or m.artifact_roles
                }
                bindings = recheck_frame_only_input(
                    system,
                    excluded_paths=owned_paths,
                    measured_methods=tuple(
                        row
                        for row in plan.methods
                        if row.identity == position.input_identity
                        and row.method_id in measured
                    )
                    if system.preparation is not None
                    else (),
                )
                physical_plan = record.validate_binding(
                    system, config.project, bindings, methods
                )
                if system.verified_segments and system.pbc.mode == "prepared":
                    from mania.preprocessing.run_execution import _check_loaded_binding

                    _check_loaded_binding(system, bindings, excluded_paths=owned_paths)
            except (OSError, ValueError) as exc:
                raise ArtifactValidationError(
                    f"Frame evidence source binding differs: {exc}"
                ) from exc
            planned = plan_inputs.get(position.input_identity)
            if (
                sample is None
                or planned is None
                or record.source_frame_count != planned.available_frames
                or record.indexes != planned.selected_indexes
                or (
                    system.verified_segments
                    and getattr(planned, "lineage_sha256", None)
                    != bindings.sources["lineage"].sha256
                )
            ):
                raise ArtifactValidationError(
                    "Frame evidence and planned selector differ"
                )
            records[position.input_identity] = record
            observed = record.observed_samples
            observed_count += len(observed)
            effective = observed_sampling(
                record.source_frame_count,
                observed,
                exact_times_ps=tuple(f.time_ps for f in bindings.lineage.frames)
                if bindings.lineage is not None
                else None,
            )
            evidence_path = base / reference.path
            _validate_frame_tables(evidence_path, record, condition, methods)
            if isinstance(record, VerifiedFrameEvidence):
                from mania.preprocessing.physical_time_execution_io import (
                    read_preprocessing_temporal_execution,
                )
                from mania.preprocessing.run_execution import resolve_temporal_execution

                temporal_path = evidence_path.with_name("temporal_execution.json")
                if temporal_path.is_file():
                    temporal = read_preprocessing_temporal_execution(temporal_path)
                    if temporal != resolve_temporal_execution(
                        system, config.project, condition, physical_plan
                    ):
                        raise ArtifactValidationError(
                            "Physical window sampling differs from verified time"
                        )
                    _bind_verified_window_observations(
                        evidence_path.parent, temporal, record
                    )
            bindings.assert_unchanged()
        if sample is not None and sample.effective != effective:
            raise ArtifactValidationError("Derived input provenance sampling differs")
    if references:
        raise ArtifactValidationError(
            "Frame evidence is not owned by a configured input"
        )
    _validate_observed_runtime(provenance, runtime, observed_count)
    return records


def _validate_observed_runtime(
    provenance: RunProvenance, runtime: RuntimeMetadata, observed_count: int
) -> None:
    actual_count = runtime.performance.sampled_frame_count
    if (
        actual_count != observed_count
        or runtime.performance.wall_clock_seconds
        != (provenance.ended_at_utc - provenance.started_at_utc).total_seconds()
        or runtime.performance.seconds_per_sampled_frame
        != (
            runtime.performance.wall_clock_seconds / actual_count
            if actual_count
            else None
        )
    ):
        raise ArtifactValidationError("Runtime performance contradicts frame evidence")


def _check_contact_observation_roster(
    evidence: VerifiedFrameEvidence, completed_counts: dict[int, int]
) -> None:
    if set(completed_counts) != set(evidence.indexes):
        raise ArtifactValidationError("Retained contact observation frames differ")
    expected = tuple(
        (frame.requested_ordinal, "missing", None, "requested_time_not_observed")
        if frame.file_index is None
        else (
            frame.requested_ordinal,
            "completed",
            completed_counts[frame.file_index],
            None,
        )
        for frame in evidence.frames
    )
    observations = evidence.layers["contacts"].observations
    if (
        tuple(
            (o.requested_ordinal, o.state, o.row_count, o.reason) for o in observations
        )
        != expected
    ):
        raise ArtifactValidationError(
            "Requested contact observations differ from resolved and missing frames"
        )


def _bind_verified_window_observations(
    directory: Path, temporal: Any, evidence: VerifiedFrameEvidence
) -> None:
    from collections import Counter

    from mania.preprocessing.perframe_observations import (
        PERFRAME_COMPLETION_FILENAME,
        read_perframe_observations,
    )
    from mania.preprocessing.trajectory_protein_contact_export import (
        PROTEIN_CONTACT_PERFRAME_COLUMNS,
        _artifact_rows,
    )

    observations = directory / "observations"
    if not (observations / PERFRAME_COMPLETION_FILENAME).is_file():
        # A failed publication can preserve a window plan before writing observations.
        # The completed-method graph separately requires the archived observations.
        return
    saved = read_perframe_observations(observations, temporal)
    (result,) = saved.protein.condition_results
    _, rows = _artifact_rows(result, require_complete_population=True)
    counts = Counter(row["frame_index"] for row in rows)
    _check_contact_observation_roster(
        evidence, {f.frame_index: counts[f.frame_index] for f in result.frame_results}
    )
    expected = tuple({key: str(value) for key, value in row.items()} for row in rows)
    if (
        _read_frame_csv(
            directory / "protein_contacts_perframe.csv",
            PROTEIN_CONTACT_PERFRAME_COLUMNS,
        )
        != expected
    ):
        raise ArtifactValidationError(
            "Retained physical window contacts differ from verified frame observations"
        )
    lipid = directory / "protein_lipid_contacts_by_window_source.csv"
    glycan = directory / "protein_glycan_contacts_by_window_source.csv"
    if lipid.is_file() or glycan.is_file():
        from mania.preprocessing.specialized_contact_execution import (
            build_specialized_contact_source_tables,
        )

        expected_lipid, expected_glycan = build_specialized_contact_source_tables(
            saved.specialized, temporal
        )
        if (
            lipid.is_file() and read_protein_lipid_window_csv(lipid) != expected_lipid
        ) or (
            glycan.is_file()
            and read_protein_glycan_window_csv(glycan) != expected_glycan
        ):
            raise ArtifactValidationError(
                "Specialized windows differ from verified per-frame observations"
            )


def _read_frame_csv(
    path: Path, columns: tuple[str, ...], *alternatives: tuple[str, ...]
) -> tuple[dict[str, str], ...]:
    import csv

    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames or ()) not in (columns, *alternatives):
            raise ArtifactValidationError(f"Frame table columns differ: {path.name}")
        rows = tuple(reader)
    if any(None in row or None in row.values() for row in rows):
        raise ArtifactValidationError(f"Malformed frame table row: {path.name}")
    return rows


def _validate_frame_tables(
    evidence_path: Path,
    evidence: FrameEvidence | VerifiedFrameEvidence,
    condition: str,
    methods: Any,
) -> None:
    by_method = {m.method_id: m for m in methods}
    directory = evidence_path.parent
    if "contacts" in evidence.layers:
        contacts = by_method["contacts"]
        _validate_frame_contacts(
            directory,
            evidence,
            condition,
            contacts.effective_parameters,
            missing_population=(
                contacts.status == "not_applicable"
                and contacts.reason_code == "requested_contact_observations_missing"
            ),
            allow_unwritten=(
                contacts.status in ("failed", "cancelled")
                and contacts.reason_code == "contact_perframe_write_failed"
            ),
        )
    if "rg" in evidence.layers:
        from math import isfinite

        from mania.preprocessing.trajectory_rg import _DEFAULT_RG_UNIT
        from mania.preprocessing.trajectory_rg_export import _CSV_HEADER

        layer = evidence.layers["rg"]
        rg = by_method["rg"]
        include_failures = rg.effective_parameters.include_failed_frames
        unpublished = (
            rg.status in ("failed", "cancelled")
            and rg.reason_code == "rg_timeseries_write_failed"
        )
        if any(
            o.row_count not in (0, 1, None)
            or (
                (layer.status == "completed" or unpublished)
                and o.state == "completed"
                and o.row_count != 1
            )
            or (
                o.row_count == 1
                and o.state != "completed"
                and (o.state != "failed" or not include_failures)
            )
            for o in layer.observations
        ):
            raise ArtifactValidationError("Rg frame row count contradicts completion")
        counts = {
            evidence.frames[o.requested_ordinal].file_index: o.state == "completed"
            for o in layer.observations
            if o.row_count
        }
        times = _frame_time_text(evidence)
        path = directory / "rg_timeseries.csv"
        if unpublished:
            # The ledger retains the computed observations and staged row counts.
            # The failed publication leaves no owned Rg rows to validate.
            if path.exists():
                raise ArtifactValidationError(
                    "Unpublished Rg table unexpectedly exists"
                )
            return
        rows = _read_frame_csv(path, _CSV_HEADER) if path.is_file() else ()
        if tuple(int(row["frame_index"]) for row in rows) != tuple(counts) or (
            layer.status == "completed" and not rows
        ):
            raise ArtifactValidationError("Rg frame indexes/counts differ")
        for row in rows:
            passed = counts[int(row["frame_index"])]
            value = row["rg_value"]
            if (
                row["condition_name"] != condition
                or row["time_ps"] != times[int(row["frame_index"])]
                or row["rg_unit"] != _DEFAULT_RG_UNIT
                or row["frame_passed"] != ("true" if passed else "false")
                or (
                    passed
                    and (not value or not isfinite(float(value)) or float(value) < 0)
                )
                or (not passed and value)
            ):
                raise ArtifactValidationError(
                    "Rg frame time, source, unit or completion differs"
                )


def _frame_time_text(
    evidence: FrameEvidence | VerifiedFrameEvidence,
) -> dict[int, str]:
    return {
        frame.file_index: (
            ""
            if frame.scientific_time_ps is None
            else str(float(frame.scientific_time_ps))
        )
        for frame in evidence.frames
        if frame.file_index is not None
    }


def _validate_frame_contacts(
    directory: Path,
    evidence: FrameEvidence | VerifiedFrameEvidence,
    condition: str,
    options: Any,
    *,
    missing_population: bool,
    allow_unwritten: bool,
) -> None:
    from collections import Counter

    from mania.preprocessing.molecular_partner_metadata_io import read_strict_json
    from mania.preprocessing.trajectory_contact_accumulator import (
        InteractionAccumulator,
    )
    from mania.preprocessing.trajectory_contacts_export import (
        _AGGREGATE_CSV_HEADER,
        _TYPED_AGGREGATE_CSV_HEADER,
        _aggregate_row,
    )
    from mania.preprocessing.trajectory_preprocessing_manifests import (
        build_edge_semantics_manifest,
    )
    from mania.preprocessing.trajectory_protein_contact_export import (
        PROTEIN_CONTACT_EDGE_COLUMNS,
        PROTEIN_CONTACT_PERFRAME_COLUMNS,
        _edge_row,
    )

    layer = evidence.layers["contacts"]
    if any(
        o.state != "completed" and o.row_count not in (None, 0)
        for o in layer.observations
    ):
        raise ArtifactValidationError(
            "Incomplete contact observation has scientific rows"
        )
    path = directory / "protein_contacts_perframe.csv"
    static = directory / "protein_contact_edges.csv"
    aggregate = directory / "contact_edges.csv"
    semantics = directory / "edge_semantics.json"
    if len(evidence.indexes) != len(evidence.frames) and (
        static.exists() or aggregate.exists() or semantics.exists()
    ):
        raise ArtifactValidationError(
            "Missing requested observations cannot support a full-population aggregate"
        )
    if not path.is_file() and any(o.state == "completed" for o in layer.observations):
        if allow_unwritten and not (static.exists() or aggregate.exists()):
            return
        raise ArtifactValidationError(
            "Completed contact observations lack per-frame rows"
        )
    rows = (
        _read_frame_csv(path, PROTEIN_CONTACT_PERFRAME_COLUMNS)
        if path.is_file()
        else ()
    )
    expected_counts = {
        evidence.frames[o.requested_ordinal].file_index: o.row_count
        for o in layer.observations
        if o.state == "completed" and o.row_count
    }
    counts = Counter(int(row["frame_index"]) for row in rows)
    if counts != expected_counts:
        raise ArtifactValidationError("Contact rows/counts contradict frame completion")
    if missing_population:
        from mania.preprocessing.frame_evidence import VerifiedFrameEvidence

        if not isinstance(evidence, VerifiedFrameEvidence) or len(
            evidence.indexes
        ) == len(evidence.frames):
            raise ArtifactValidationError(
                "Missing contact observations lack a missing request"
            )
        _check_contact_observation_roster(
            evidence, {i: counts[i] for i in evidence.indexes}
        )
    accumulator = InteractionAccumulator()
    identities: dict[int | str, _ResidueIdentity] = {}
    distances: dict[tuple[int, int, str], list[float]] = {}
    times = _frame_time_text(evidence)
    for idx, (i, j, edge_type), row in _retained_contact_rows(
        rows, condition, identities, options
    ):
        if hasattr(evidence, "contact_domain") and (
            i not in evidence.contact_domain or j not in evidence.contact_domain
        ):
            raise ArtifactValidationError("Pair outside observed domain")
        if row["time_ps"] != times[idx]:
            raise ArtifactValidationError(
                "Contact frame time, source or interaction differs"
            )
        distance = float(row["distance_A"])
        accumulator.add(
            condition_name=condition,
            frame_index=idx,
            resid_i=i,
            resid_j=j,
            edge_type=edge_type,
            distance_A=distance,
        )
        distances.setdefault((i, j, edge_type), []).append(distance)
    if layer.status != "completed":
        if not static.exists() and not aggregate.exists():
            return
        if (
            tuple(
                evidence.frames[o.requested_ordinal].file_index
                for o in layer.observations
                if o.state == "completed"
            )
            != evidence.indexes
        ):
            raise ArtifactValidationError(
                "Incomplete contact population has a full-window aggregate"
            )
        frame_count = len(evidence.indexes)
    else:
        frame_count = len(evidence.complete_indexes("contacts"))
    if not path.is_file() or frame_count == 0:
        raise ArtifactValidationError("Complete contact population lacks observations")
    if (semantics.exists() or layer.status == "completed") and (
        read_strict_json(semantics) != build_edge_semantics_manifest()
    ):
        raise ArtifactValidationError("Contact edge semantics differ")
    interactions = accumulator.finalize(frame_count=frame_count)
    expected_static = tuple(
        {key: str(value) for key, value in _edge_row(a, identities).items()}
        for a in interactions
        if a.contact_freq >= options.min_frequency
    )
    if (static.exists() or layer.status == "completed") and (
        _read_frame_csv(static, PROTEIN_CONTACT_EDGE_COLUMNS) != expected_static
    ):
        raise ArtifactValidationError(
            "Static contact frequencies contradict completed frame population"
        )
    if not aggregate.exists() and layer.status != "completed":
        return
    typed = any(a.edge_type != "residue_contact" for a in interactions)
    columns = _TYPED_AGGREGATE_CSV_HEADER if typed else _AGGREGATE_CSV_HEADER
    for row in _read_frame_csv(aggregate, columns):
        source_index = int(row["source_residue_index"])
        target_index = int(row["target_residue_index"])
        i, j = sorted((source_index, target_index))
        edge_type = row.get("edge_type", "residue_contact")
        observed = distances.pop((i, j, edge_type), None)
        if observed is None:
            raise ArtifactValidationError(
                "Contact aggregate edge differs from per-frame observations"
            )
        source, target = identities[source_index], identities[target_index]
        # Per-frame evidence orders pairs by index. The generic exporter retains
        # source and target orientation, so look up each side by its actual index.
        expected = _aggregate_row(
            (
                condition,
                source_index,
                target_index,
                source.resid,
                target.resid,
                source.resname,
                target.resname,
                source.segment_id,
                target.segment_id,
                options.distance_unit,
                options.atom_filter,
                edge_type,
            ),
            observed,
            frame_count,
            include_edge_type=typed,
        )
        for field, value in zip(columns, expected, strict=True):
            if row[field] != value:
                raise ArtifactValidationError(
                    f"Contact aggregate {field} differs from per-frame observations "
                    "or effective options"
                )
    if distances:
        raise ArtifactValidationError(
            "Contact aggregate lacks edges from per-frame observations"
        )


def _validate_frame_measurement(
    measurement: Any, evidence: FrameEvidence | VerifiedFrameEvidence, method: str
) -> None:
    context = measurement if method == "rmsd" else measurement.context
    rows = context.rows if method == "rmsd" else context.samples
    layer = evidence.layers[method]
    samples = evidence.frames[:: layer.stride]
    physical = getattr(evidence.frames[0], "requested_time_ps", None) is not None
    if (
        context.sampling_kind != ("physical" if physical else "frame")
        or getattr(context, "source_frame_count", evidence.source_frame_count)
        != evidence.source_frame_count
        or tuple(row.runtime_frame_index for row in rows)
        != tuple(frame.file_index for frame in samples)
    ):
        raise ArtifactValidationError(f"{method.upper()} frame lineage differs")

    def check_time(rows: Any, expected: Any) -> None:
        for pos, (row, frame) in enumerate(zip(rows, expected, strict=True)):
            requested = getattr(frame, "requested_time_ps", None)
            actual = (
                None
                if frame.scientific_time_ps is None
                else float(frame.scientific_time_ps)
            )
            resolved_state = "resolved" if method == "rmsd" else "observed"
            prepared_index = (
                frame.file_index
                if method != "rmsd"
                and context.pbc.mode == "prepared"
                and (physical or actual is not None)
                else None
            )
            if (
                row.requested_sample_index != pos
                or row.runtime_frame_index != frame.file_index
                or row.source_frame_index != frame.file_index
                or row.prepared_frame_index != prepared_index
                or row.state
                != ("missing" if frame.file_index is None else resolved_state)
                or row.requested_time_ps != requested
                or row.actual_time_ps != actual
                or row.time_delta_ps != getattr(frame, "time_delta_ps", None)
                or (method != "rmsd" and row.reason != getattr(frame, "reason", None))
            ):
                raise ArtifactValidationError(
                    f"{method.upper()} sample index/time differs"
                )

    check_time(rows, samples)
    if method == "sasa" and measurement.sampling is not None:
        check_time(measurement.sampling.global_samples, evidence.frames)
        if measurement.sampling.selected_global_ordinals != tuple(
            sample.requested_ordinal for sample in samples
        ):
            raise ArtifactValidationError(
                "SASA stride differs from requested frame evidence"
            )
    measured_rows = len(measurement.options.variants) if method == "sasa" else 1
    if any(
        o.row_count != (None if o.state == "missing" else measured_rows)
        for o in layer.observations
    ):
        raise ArtifactValidationError(f"{method.upper()} observation row count differs")


def _validate_frame_rmsd_sources(
    measurement: Any, evidence: FrameEvidence | VerifiedFrameEvidence, root: Path
) -> None:
    observed = tuple(
        (a.role, a.path, a.sha256, a.source_identity)
        for a in measurement.authority
        if a.role in ("topology", "trajectory")
    )
    topology = "psf" if hasattr(evidence, "contact_domain") else "derived_psf"
    trajectory = (
        "dcd/" + evidence.identity.replica_id if topology == "psf" else "derived_dcd"
    )
    expected = tuple(
        (
            role,
            Path(source.path).relative_to(root).as_posix(),
            source.sha256,
            evidence.identity,
        )
        for role, source in (
            ("topology", evidence.sources[topology]),
            ("trajectory", evidence.sources[trajectory]),
        )
    )
    if observed != expected:
        raise ArtifactValidationError("RMSD topology/trajectory source binding differs")


def _serialized_rows(
    columns: tuple[str, ...], rows: object, formatter: object
) -> bytes:
    import csv
    import io
    from typing import Any, cast

    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    for row in cast(Any, rows):
        writer.writerow(
            {key: cast(Any, formatter)(value) for key, value in row.to_dict().items()}
        )
    return stream.getvalue().encode("utf-8")


def _validate_retained_analysis(
    base: Path,
    position: object,
    methods: object,
    *,
    frame_record: FrameEvidence | VerifiedFrameEvidence | None = None,
) -> None:
    from typing import Any, cast

    from mania.analysis import (
        conformation_clustering,
        conformation_pca,
        contact_fingerprints,
        static_rin_communities,
        static_rin_graph,
        static_rin_metrics,
        temporal,
        temporal_rin_metrics,
        temporal_rin_windows,
    )
    from mania.preprocessing.frame_evidence import (
        VerifiedFileFrame,
        VerifiedFrameEvidence,
    )

    p = cast(Any, position)
    requested = {s.method_id: s for s in cast(Any, methods)}
    preprocessing = base / p.directory / "preprocessing"
    analysis = base / p.directory / "analysis"

    def check(
        path: Path, columns: tuple[str, ...], rows: object, formatter: object
    ) -> None:
        if path.read_bytes() != _serialized_rows(columns, rows, formatter):
            raise ArtifactValidationError(
                "Retained source-derived scientific values/columns differ: " + path.name
            )

    if "static_rin" in requested:
        graph = static_rin_graph.build_static_rin_graph(
            preprocessing / "residue_table.csv",
            preprocessing / "protein_contact_edges.csv",
            edge_semantics_path=preprocessing / "edge_semantics.json",
        )
        metrics = static_rin_metrics.compute_static_rin_metrics(graph)
        check(
            analysis / f"centrality_{p.trajectory_token}.csv",
            static_rin_metrics.STATIC_RIN_METRICS_COLUMNS,
            metrics.node_metrics,
            static_rin_metrics._csv_value,
        )
        if "communities" in requested:
            result = static_rin_communities.compute_static_rin_communities(graph)
            check(
                analysis / f"communities_{p.trajectory_token}.csv",
                static_rin_communities.STATIC_RIN_COMMUNITIES_COLUMNS,
                result.assignments,
                static_rin_communities._csv_value,
            )
    if any(
        name in requested
        for name in ("temporal_rin", "fingerprints", "pca", "clustering")
    ):
        with (preprocessing / "protein_contacts_perframe.csv").open(
            encoding="utf-8", newline=""
        ) as stream:
            import csv

            # Its condition is the retained source routing label, not inferred
            # from filenames or biological identities.
            row = next(csv.DictReader(stream), None)
        source_condition = (
            _condition_label(p)
            if frame_record is not None
            else row["condition"]
            if row is not None
            else p.input_identity.condition
        )
        if source_condition is None:
            raise ArtifactValidationError("Temporal source condition is unestablished")
        option = requested.get("temporal_rin")
        options = option.effective_parameters if option else None
        config = temporal.TemporalRinConfig(
            window_size=getattr(options, "window_size", 10),
            step_size=getattr(options, "step_size", 10),
            min_frequency=getattr(options, "min_frequency", 0.25),
        )
        inp = temporal.load_temporal_rin_input(
            preprocessing / "protein_contacts_perframe.csv",
            condition=source_condition,
            config=config,
            completed_frame_indexes=(
                frame_record.complete_indexes("contacts")
                if frame_record is not None
                else None
            ),
            completed_frame_times_ps=(
                {
                    frame.file_index: float(frame.scientific_time_ps)
                    for frame in frame_record.frames
                    if isinstance(frame, VerifiedFileFrame)
                }
                if isinstance(frame_record, VerifiedFrameEvidence)
                else None
            ),
        )
        if "temporal_rin" in requested:
            result_t = temporal_rin_metrics.compute_temporal_rin_metrics(
                temporal_rin_windows.build_temporal_rin_window_graphs(inp)
            )
            check(
                analysis / f"temporal_rin_{p.trajectory_token}.csv",
                temporal_rin_metrics.TEMPORAL_RIN_METRICS_COLUMNS,
                result_t.windows,
                temporal_rin_metrics._csv_value,
            )
        matrix = contact_fingerprints.build_contact_fingerprint_matrix(inp)
        projection = None
        if "pca" in requested:
            projection = conformation_pca.build_conformation_pca_projection(
                matrix,
                enable_pca=True,
                max_pca_components=requested["pca"].effective_parameters.max_components,
            )
            check(
                analysis / f"conformation_pca_{p.trajectory_token}.csv",
                conformation_pca.CONFORMATION_PCA_COLUMNS,
                projection.rows,
                conformation_pca._csv_value,
            )
        if "clustering" in requested:
            options = requested["clustering"].effective_parameters
            labels = conformation_clustering.build_conformation_clusters(
                matrix,
                clustering_basis=options.basis,
                pca_projection=projection,
                pca_components_for_clustering=options.pca_components,
                config=conformation_clustering.ConformationClusteringConfig(
                    max_k=options.max_k, max_iterations=options.max_iterations
                ),
            )
            check(
                analysis / f"conformation_labels_{p.trajectory_token}.csv",
                conformation_clustering.CONFORMATION_LABELS_COLUMNS,
                labels.rows,
                conformation_clustering._csv_value,
            )


# Four approved A/B/C input contracts use retained C05 evidence primitives.


class ReferenceAtomKey(_StrictModel):
    atom_index: Annotated[int, Field(ge=0)]
    chain_id: Text | None
    segment_id: Text | None
    resid: Text
    insertion_code: Text | None
    resname: Text
    atom_name: Text
    element: Text
    altloc: Text | None


class ExternalAtom(_StrictModel):
    atom: ReferenceAtomKey
    xyz_A: tuple[float, float, float]

    @model_validator(mode="after")
    def _finite(self) -> Self:
        import math

        if any(not math.isfinite(v) for v in self.xyz_A):
            raise ValueError("External coordinates must be finite")
        return self


class ExternalCoordinates(_StrictModel):
    schema_version: Literal["mania.rmsd_external_coordinates.v1"]
    kind: Literal["mania_rmsd_external_coordinates"]
    reference_id: Text
    unit: Literal["angstrom"]
    atoms: Annotated[tuple[ExternalAtom, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _roster(self) -> Self:
        keys = [a.atom for a in self.atoms]
        if len(set(keys)) != len(keys) or len({a.atom_index for a in keys}) != len(
            keys
        ):
            raise ValueError("External atom roster must be unique")
        return self


class AtomPair(_StrictModel):
    source: SourceAtomKey
    reference: ReferenceAtomKey


class ExternalAtomMapping(_StrictModel):
    schema_version: Literal["mania.rmsd_atom_mapping.v1"]
    kind: Literal["mania_rmsd_atom_mapping"]
    identity: InputIdentity
    source_topology: FileEvidence
    reference: FileEvidence
    fit_pairs: Annotated[tuple[AtomPair, ...], Field(min_length=3)]
    evaluation_pairs: Annotated[tuple[AtomPair, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _pairs(self) -> Self:
        for pairs in (self.fit_pairs, self.evaluation_pairs):
            if any(p.source.element != p.reference.element for p in pairs):
                raise ValueError(
                    "External atom correspondence elemental identity differs"
                )
            for side in ("source", "reference"):
                keys = [getattr(p, side) for p in pairs]
                if len(set(keys)) != len(keys) or len(
                    {a.atom_index for a in keys}
                ) != len(keys):
                    raise ValueError(
                        "Atom pairing must be one-to-one within each selection"
                    )
            if any(p.source.engine != self.identity.engine for p in pairs):
                raise ValueError("Atom pairing engine differs from source identity")
        return self


def read_closed_model(path: Path, model: Any) -> Any:
    """Exact UTF-8 JSON fields/types; no repair or legacy envelope fallback."""
    from mania.preprocessing.molecular_partner_metadata_io import read_strict_json

    path = require_input_file(safe_absolute(path))
    payload = read_strict_json(path)
    value = model.model_validate_json(path.read_bytes())
    if value.model_dump(mode="json") != payload:
        raise ValueError("Input document requires complete exact fields")
    return value


def bound_file(root: Path, evidence: FileEvidence, *, verify: bool) -> Path:
    path = require_input_file(safe_absolute(root / evidence.path))
    if (
        not path.is_relative_to(safe_absolute(root))
        or path.stat().st_size != evidence.size_bytes
    ):
        raise ValueError("Bound evidence path/size differs")
    if verify:
        evidence.verify(root)
    return path


def read_external_inputs(
    system: Any, options: Any, *, verify: bool
) -> tuple[ExternalCoordinates, ExternalAtomMapping]:
    mapping = cast(
        ExternalAtomMapping,
        read_closed_model(options.reference.atom_mapping_path, ExternalAtomMapping),
    )
    root = options.reference.atom_mapping_path.parent
    if (
        mapping.source_topology.role != "topology"
        or mapping.reference.role != "reference"
    ):
        raise ValueError(
            "External RMSD FileEvidence roles must bind topology and reference"
        )
    topology = bound_file(root, mapping.source_topology, verify=verify)
    reference_path = bound_file(root, mapping.reference, verify=verify)
    if topology != system.topology or reference_path != options.reference.path:
        raise ValueError("External RMSD topology/reference path differs from YAML")
    coordinates = cast(
        ExternalCoordinates, read_closed_model(reference_path, ExternalCoordinates)
    )
    atoms = {a.atom: a.xyz_A for a in coordinates.atoms}
    if any(
        p.reference not in atoms
        for p in (*mapping.fit_pairs, *mapping.evaluation_pairs)
    ):
        raise ValueError("Atom correspondence contains an unknown external key")
    return coordinates, mapping


class WindowInputBinding(_StrictModel):
    temporal_evidence: FileEvidence
    observation_directory: Text
    observation_evidence: tuple[FileEvidence, ...]
    mapping_evidence: FileEvidence
    reference_evidence: FileEvidence

    @model_validator(mode="after")
    def _directory(self) -> Self:
        portable_path(self.observation_directory)
        return self

    def reconstruct(self, root: Path, identity: InputIdentity) -> Any:
        from mania.canonical_reference_io import read_protein_reference
        from mania.canonical_residue_mapping_io import read_residue_mapping
        from mania.replica_aggregation_manifest import ReplicaWindowInput

        reference = read_protein_reference(
            bound_file(root, self.reference_evidence, verify=True)
        )
        mapping = read_residue_mapping(
            bound_file(root, self.mapping_evidence, verify=True), reference=reference
        )
        result = ReplicaWindowInput(
            identity,
            root,
            self.temporal_evidence,
            self.observation_directory,
            mapping,
            reference,
            self.observation_evidence,
            self.mapping_evidence,
            self.reference_evidence,
        )
        result.read_back()
        return result


class MetricSelectionBinding(_StrictModel):
    check_id: Text
    source: FileEvidence
    source_row_key: tuple[Any, ...]
    numeric_field: Text
    unit: Text | None

    @model_validator(mode="after")
    def _key(self) -> Self:
        import math

        if not self.source_row_key or any(
            type(v) not in (str, int, float, type(None))
            or type(v) is float
            and not math.isfinite(v)
            for v in self.source_row_key
        ):
            raise ValueError("Source row key requires the retained exact scalar tuple")
        return self

    def selection(self) -> Any:
        return (
            self.check_id,
            self.source,
            self.source_row_key,
            self.numeric_field,
            self.unit,
        )


class QCSourceMember(_StrictModel):
    identity: InputIdentity
    qc_evidence: FileEvidence
    window_input: WindowInputBinding
    metric_selections: tuple[MetricSelectionBinding, ...]


class QCSourceBindings(_StrictModel):
    schema_version: Literal["mania.qc_source_bindings.v1"]
    kind: Literal["mania_qc_source_bindings"]
    policy_evidence: FileEvidence
    group_evidence: FileEvidence
    members: Annotated[tuple[QCSourceMember, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _members(self) -> Self:
        if len({m.identity for m in self.members}) != len(self.members):
            raise ValueError("Duplicate QC source identity")
        return self


def read_qc_source_bindings(
    path: Path, *, policy_path: Path | None = None, verify: bool = False
) -> QCSourceBindings:
    bindings = cast(QCSourceBindings, read_closed_model(path, QCSourceBindings))
    root = path.parent
    policy = bound_file(root, bindings.policy_evidence, verify=verify)
    if policy_path is not None and policy != policy_path:
        raise ValueError("QC policy source conflicts with YAML")
    bound_file(root, bindings.group_evidence, verify=verify)
    for m in bindings.members:
        files = (
            m.qc_evidence,
            m.window_input.temporal_evidence,
            m.window_input.mapping_evidence,
            m.window_input.reference_evidence,
            *m.window_input.observation_evidence,
            *(s.source for s in m.metric_selections),
        )
        for f in files:
            bound_file(root, f, verify=verify)
    return bindings


@dataclass(frozen=True)
class QCSourceExecution:
    bindings: QCSourceBindings
    policy: Any
    group: Any
    inputs: tuple[Any, ...]
    evidences: tuple[Any, ...]
    selections: tuple[Any, ...]
    hard: tuple[Any, ...]
    review: tuple[Any, ...]
    decisions: tuple[Any, ...]


def execute_qc_sources(
    path: Path, *, policy_path: Path | None = None
) -> QCSourceExecution:
    from mania._dataset_qc_json import read_model
    from mania.dataset_hard_qc import verify_hard_measurement_sources
    from mania.dataset_qc_contract import QCDecisions, QCPolicy
    from mania.dataset_qc_evidence_io import read_replica_hard_qc_evidence
    from mania.dataset_qc_summary import automatic_decision
    from mania.dataset_review_qc import evaluate_dataset_review_qc
    from mania.replica_aggregation_contract import ReplicaGroup

    bindings = read_qc_source_bindings(path, policy_path=policy_path, verify=True)
    root = path.parent
    policy = read_model(bindings.policy_evidence.verify(root), QCPolicy, root=root)
    group = read_model(bindings.group_evidence.verify(root), ReplicaGroup, root=root)
    if tuple(m.identity for m in bindings.members) != tuple(
        m.identity for m in group.members
    ):
        raise ValueError("QC source cohort order/member roster differs")
    inputs = tuple(
        m.window_input.reconstruct(root, m.identity) for m in bindings.members
    )
    evidence = tuple(
        read_replica_hard_qc_evidence(
            m.qc_evidence.verify(root), root=root, policy=policy
        )
        for m in bindings.members
    )
    selections = tuple(
        tuple(s.selection() for s in m.metric_selections) for m in bindings.members
    )
    hard = []
    for m, e, inp in zip(bindings.members, evidence, inputs, strict=True):
        if e.identity != m.identity:
            raise ValueError("QC scientific evidence identity differs")
        raw_records = [
            r
            for r in e.records
            if r.check_id
            in (
                "topology_readable",
                "trajectory_readable",
                "topology_trajectory_atom_count",
                "topology_trajectory_atom_order",
            )
            and r.state != "missing"
        ]
        raw = None
        if raw_records:
            authority = [
                a
                for a in e.authority
                if (a.role, a.sha256, a.source_identity)
                == (
                    raw_records[0].evidence_role,
                    raw_records[0].evidence_sha256,
                    m.identity,
                )
            ]
            if len(authority) != 1:
                raise ValueError("Raw integrity authority is absent or ambiguous")
            f = require_input_file(safe_absolute(root / authority[0].path))
            raw = FileEvidence(
                role=authority[0].role,
                path=authority[0].path,
                size_bytes=f.stat().st_size,
                sha256=authority[0].sha256,
            )
        hard.append(
            verify_hard_measurement_sources(
                e, source=inp, policy=policy, raw_integrity=raw
            )
        )
    reviews = evaluate_dataset_review_qc(
        evidence,
        policy=policy,
        group=group,
        window_inputs=inputs,
        metric_selections=selections,
        hard_evaluations=tuple(hard),
    )
    decisions = []
    for e, h, r in zip(evidence, hard, reviews, strict=True):
        decision = automatic_decision(
            e.identity,
            tuple(
                sorted(
                    (*h, *r), key=lambda c: policy.required_check_ids.index(c.check_id)
                )
            ),
        )
        decisions.append(
            QCDecisions(
                schema_version="mania.qc_decisions.v1",
                kind="mania_qc_decisions",
                identity=e.identity,
                reference=e.reference,
                parameters=e.parameters,
                records=(decision,),
                authority=e.authority,
            )
        )
    return QCSourceExecution(
        bindings,
        policy,
        group,
        inputs,
        evidence,
        selections,
        tuple(hard),
        reviews,
        tuple(decisions),
    )


def _validate_exploratory_bindings(
    base: Path, config: Any, plan: Any, summary: Any, provenance: Any, inventory: Any
) -> None:
    """Cross-check execution, ownership and offline derived outputs, not authority."""
    import tempfile

    from mania.preprocessing import run_execution as adapters
    from mania.scientific_qualification import set_consumer

    if (
        plan.mode != config.mode
        or tuple(s.identity(config.project) for s in config.systems)
        != plan.input_identities
    ):
        raise ArtifactValidationError("Exploratory plan source roster/mode differs")
    if tuple((s.method_id, s.identity) for s in plan.methods) != tuple(
        (s.method_id, s.identity) for s in summary.methods
    ):
        raise ArtifactValidationError(
            "Exploratory final method roster/order differs from plan"
        )
    for requested, final in zip(plan.methods, summary.methods, strict=True):
        if (requested.prerequisites, requested.request_origin) != (
            final.prerequisites,
            final.request_origin,
        ):
            raise ArtifactValidationError("Method dependency/origin differs")
        if requested.status != "planned" and requested.status != final.status:
            raise ArtifactValidationError("Unrequested method status changed")
        if requested.status == "planned" and final.status in (
            "not_requested",
            "planned",
            "running",
        ):
            raise ArtifactValidationError(
                "Requested method has no final execution status"
            )
        if requested.method_id == "rg":
            for field in ("selection", "selection_origin", "include_failed_frames"):
                if getattr(requested.effective_parameters, field, None) != getattr(
                    final.effective_parameters, field, None
                ):
                    raise ArtifactValidationError(
                        "Rg request differs from resolved method"
                    )
        elif requested.effective_parameters != final.effective_parameters:
            raise ArtifactValidationError("Method parameters differ from executed plan")
    refs = summary.artifact_references
    marker = next((i for i, a in enumerate(refs) if a.role == "run_provenance"), None)
    if marker is None or tuple(
        (r.role, r.path) for r in provenance.artifact_references
    ) != tuple((r.role, r.path) for r in refs[:marker]):
        raise ArtifactValidationError(
            "Provenance output graph differs from published sources"
        )
    if provenance.schema_version != refs[marker].schema_version:
        raise ArtifactValidationError("Exploratory provenance version differs")
    expected = {(r.role, r.path) for r in refs if r.path != summary.inventory_path} | {
        ("run_summary", "summary.json")
    }
    if expected != {
        (e.role, e.path) for e in inventory.artifacts if e.direction == "output"
    }:
        raise ArtifactValidationError(
            "Exploratory summary/inventory output coverage differs"
        )
    if any(r.sha256 is None for r in refs if r.path != summary.inventory_path):
        raise ArtifactValidationError("Exploratory owned output lacks its exact SHA256")
    from mania.scientific_qualification import planned_producer

    for reference in refs:
        declared = [
            a
            for a in plan.expected_artifacts
            if (a.role, a.path) == (reference.role, reference.path)
        ]
        if not declared or reference.schema_version != declared[0].schema_version:
            raise ArtifactValidationError(
                "Exploratory owned output schema/plan binding differs"
            )
    owned = {r.path for r in refs}
    completed = {
        (s.method_id, s.identity) for s in summary.methods if s.status == "completed"
    }
    for artifact in plan.expected_artifacts:
        if artifact.producer_method == "controller":
            continue
        producer = planned_producer(plan, artifact)
        if producer in completed and artifact.path not in owned:
            raise ArtifactValidationError(
                "Completed exploratory method lacks a required output"
            )
    warnings = {
        (i.code, i.message) for i in provenance.issues if i.severity == "warning"
    }
    if not any(code == "SCIENTIFIC_VALIDATION_NOT_PERFORMED" for code, _ in warnings):
        raise ArtifactValidationError("Exploratory provenance warning is missing")
    import json

    log_records = [
        json.loads(line) for line in (base / "run.log").read_text().splitlines()
    ]
    from mania.scientific_qualification import warning_records

    expected_warnings = warning_records(config, summary.scientific_qualification)
    if log_records[len(expected_warnings) :] != [
        s.model_dump(mode="json") for s in summary.methods
    ]:
        raise ArtifactValidationError("Exploratory log final method states differ")
    if tuple(log_records[: len(expected_warnings)]) != expected_warnings:
        raise ArtifactValidationError(
            "Exploratory log warnings differ from actual source scope"
        )
    for warning in expected_warnings:
        message = str(warning["message"]) + (
            " " + json.dumps(warning["input_identity"], sort_keys=True)
            if "input_identity" in warning
            else ""
        )
        if (warning["code"], message) not in warnings:
            raise ArtifactValidationError("Source-scoped provenance warning differs")
    with tempfile.TemporaryDirectory(prefix="mania-readback-") as temporary:
        staging = Path(temporary)
        for status in summary.methods:
            if status.status != "completed":
                continue
            set_consumer(status.method_id, status.identity)
            if status.method_id == "replica_aggregation":
                actual = adapters.execute_group_method(config, status, [], staging)
                for _, path, _ in actual:
                    if (
                        path.read_bytes()
                        != (base / path.relative_to(staging)).read_bytes()
                    ):
                        raise ArtifactValidationError(
                            "Replica values differ from actual source-bound statistics"
                        )
            if status.method_id == "replay":
                system = next(
                    s
                    for s in config.systems
                    if s.identity(config.project) == status.identity
                )
                execution = adapters.InputExecution(system, [status])
                execution.values["project"] = config.project
                directory = staging / "replay"
                directory.mkdir(exist_ok=True)
                adapters.execute_replay(
                    execution, status.effective_parameters, directory
                )
                position = next(
                    p
                    for p in plan.path_identity_map
                    if p.input_identity == status.identity
                )
                for _, path, _ in execution.artifacts:
                    if (
                        path.read_bytes()
                        != (
                            base / position.directory / "preprocessing" / path.name
                        ).read_bytes()
                    ):
                        raise ArtifactValidationError(
                            "Replay values differ from exact completed per-frame inputs"
                        )


def _validate_atomic_measurement(
    directory: Path,
    system: Any,
    method: Any,
    config: Any,
    plan: Any,
    summary: Any,
    provenance: Any,
    *,
    frame_record: FrameEvidence | VerifiedFrameEvidence | None = None,
    native_selection: _NativeSampling | None = None,
    extensions: tuple[ResolvedExtension, ...] = (),
) -> None:
    from mania.preprocessing import run_execution as adapters
    from mania.preprocessing.run_execution import InputExecution
    from mania.preprocessing.trajectory_rmsd import identity_digest
    from mania.preprocessing.trajectory_rmsf_io import read_rmsf_measurement
    from mania.preprocessing.trajectory_sasa_io import read_sasa_measurement
    from mania.run_config import merge_methods

    measurement: Any = (
        read_rmsf_measurement(directory)
        if method.method_id == "rmsf"
        else read_sasa_measurement(directory)
    )
    context = measurement.context
    if frame_record is None:
        preflight_config = config.model_copy()
        if provenance.command[3] != "Python-RunConfig":
            preflight_config._config_path = Path(provenance.command[3])
        adapters.validate_authorities(preflight_config, extensions=extensions)
    requested = next(
        (
            s
            for s in plan.methods
            if s.method_id == method.method_id and s.identity == method.identity
        ),
        None,
    )
    options: Any = merge_methods(config, system).get(method.method_id)
    if (
        requested is None
        or requested.effective_parameters != method.effective_parameters
        or options != measurement.options
        or method.effective_parameters != measurement.options
        or context.identity != method.identity
        or context.mode != config.mode
        or context.pbc != system.pbc
    ):
        raise ArtifactValidationError(
            "Atomic source/options/mode/PBC/plan/status differs"
        )
    roles = {Path(name).stem for name in measurement.csv_sha256} | {
        method.method_id + "_measurement"
    }
    if method.method_id == "rmsf" and measurement.reference_kind == "external":
        roles |= {"rmsf_external_coordinates", "rmsf_atom_mapping"}
    if set(method.artifact_roles) != roles or len(method.artifact_roles) != len(roles):
        raise ArtifactValidationError("Atomic method output role coverage differs")
    relative_directory = (
        next(
            p.directory
            for p in plan.path_identity_map
            if p.input_identity == method.identity
        )
        + "/preprocessing/"
    )
    for reference in summary.artifact_references:
        if (
            reference.path.startswith(relative_directory)
            and Path(reference.path).stem in roles
        ):
            expected = next(
                (
                    a
                    for a in plan.expected_artifacts
                    if a.path == reference.path
                    and a.role == reference.role
                    and a.producer_method == method.method_id
                ),
                None,
            )
            if expected is None or reference.schema_version != expected.schema_version:
                raise ArtifactValidationError(
                    "Unknown atomic artifact role/path/schema"
                )
    actual_roles = {
        a.role
        for a in summary.artifact_references
        if a.path.startswith(relative_directory) and a.role in roles
    }
    if actual_roles != roles:
        raise ArtifactValidationError("Missing atomic method output")
    root = _source_root(system, provenance)
    execution = InputExecution(system, [])
    execution.values.update(project=config.project, config_root=root)
    if frame_record is not None:
        execution.values["verified_sources"] = {
            Path(source.path): source.sha256 for source in frame_record.sources.values()
        }
    reference = options.reference if method.method_id == "rmsf" else None
    legacy_root = (
        None
        if all(a.path.startswith("atomic_sources/") for a in context.authority)
        else root
    )
    adapters._verify_atomic_sources(
        execution, context.authority, reference=reference, legacy_root=legacy_root
    )
    samples = context.samples
    sampling = getattr(measurement, "sampling", None)
    if frame_record is not None:
        _validate_frame_measurement(measurement, frame_record, method.method_id)
        if sampling is not None:
            samples = sampling.global_samples
    elif native_selection is not None:
        native_selection.check_measurement(measurement, method.method_id)
        if sampling is not None:
            samples = sampling.global_samples
    elif sampling is not None:
        samples = sampling.global_samples
        position = next(
            p for p in plan.path_identity_map if p.input_identity == context.identity
        )
        execution.values["execution_condition"] = (
            system.condition
            if system.condition is not None
            else position.system_token + "_" + position.trajectory_token
        )
        loaded = adapters.load_runtime(
            system,
            lambda *args, **kwargs: None,
            execution_condition=execution.values["execution_condition"],
        )
        if loaded.runtime is None:
            raise ArtifactValidationError("SASA source sampling runtime is unavailable")
        atomic_runtime: Any = loaded.runtime.runtime_object
        try:
            adapters.prepare_sampling(execution, loaded)
            actual_global = adapters._atomic_samples(execution, atomic_runtime)
            if samples != actual_global or context.source_frame_count != len(
                atomic_runtime.trajectory
            ):
                raise ArtifactValidationError(
                    "SASA global sampling/header lineage differs"
                )
        finally:
            atomic_runtime.trajectory.runtime.trajectory.close()
        adapters._verify_atomic_sources(
            execution, context.authority, reference=reference, legacy_root=legacy_root
        )
    if system.physical_time is None:
        frames = system.frames
        expected_indexes = frames.indexes
        if expected_indexes is None:
            expected_indexes = tuple(
                range(
                    frames.start,
                    min(
                        frames.stop or context.source_frame_count,
                        context.source_frame_count,
                    ),
                    frames.stride,
                )
            )
            if frames.max_frames is not None:
                expected_indexes = expected_indexes[: frames.max_frames]
        if tuple(s.runtime_frame_index for s in samples) != expected_indexes or any(
            s.requested_time_ps is not None or s.state != "observed" for s in samples
        ):
            raise ArtifactValidationError("Atomic actual frame selector differs")
    else:
        from mania.preprocessing.physical_time_sampling import (
            _matches,
            _requested_times,
        )

        physical = system.physical_time
        targets = _requested_times(
            physical.production_start_ns,
            physical.production_end_ns,
            physical.frame_stride_ps,
        )
        if (
            context.sampling_kind != "physical"
            or tuple(s.requested_time_ps for s in samples) != targets
            or any(
                s.state == "observed"
                and not _matches(s.actual_time_ps, s.requested_time_ps)
                for s in samples
            )
        ):
            raise ArtifactValidationError("Atomic physical-time lineage differs")
    if method.method_id == "rmsf" and measurement.reference_kind == "external":
        coordinates, pairing = read_external_inputs(system, options, verify=True)
        if (
            pairing.identity != context.identity
            or tuple(p.source for p in pairing.fit_pairs) != measurement.fit_atoms
            or tuple(p.source for p in pairing.evaluation_pairs)
            != measurement.evaluation_atoms
        ):
            raise ArtifactValidationError("RMSF ordered external mapping differs")
        values = {a.atom: a.xyz_A for a in coordinates.atoms}
        if (
            identity_digest([values[p.reference] for p in pairing.fit_pairs])
            != measurement.reference_coordinate_sha256
        ):
            raise ArtifactValidationError("External RMSF reference coordinates differ")
        for role, source in (
            ("rmsf_external_coordinates", options.reference.path),
            ("rmsf_atom_mapping", options.reference.atom_mapping_path),
        ):
            if (directory / (role + ".json")).read_bytes() != cast(
                Path, source
            ).read_bytes():
                raise ArtifactValidationError(
                    "Retained RMSF external source bytes differ"
                )
