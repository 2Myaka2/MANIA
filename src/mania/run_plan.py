"""Immutable bounded plans, source defaults and explicit method dependencies."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from pydantic import (
    BeforeValidator,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    ValidationError,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)

from mania.canonical_reference import InputIdentity
from mania.extensions import (
    EXTENSION_API_VERSION,
    ExtensionError,
    OutputHooks,
    ResolvedExtension,
    output_provider,
    resolve_extensions,
)
from mania.method_status import MethodID, MethodStatus, unknown_rg
from mania.output_paths import (
    identity_paths,
    protected_product_roots,
    require_input_files,
    validate_output_root,
)
from mania.preprocessing.namd_native_control import NativePlanEvidence
from mania.run_config import (
    CONDITIONAL_CONFIGS,
    METHOD_IDS,
    QC,
    RMSD,
    Clustering,
    Contacts,
    Digest,
    ExtensionName,
    ExtensionVersion,
    Method,
    Methods,
    RunConfig,
    RunConfigError,
    RunModel,
    RunPreflightError,
    System,
    _ordered,
    merge_methods,
    preset_methods,
    requires_coordinates,
)


class PathIdentity(RunModel):
    system_token: str
    trajectory_token: str
    input_identity: InputIdentity

    @property
    def directory(self) -> str:
        return f"systems/{self.system_token}/{self.trajectory_token}"


class SelectedExtension(RunModel):
    """Portable archive fields. Planning and replay verify the installed inventory."""

    id: ExtensionName
    distribution: ExtensionName
    version: ExtensionVersion
    profile: ExtensionName
    api_version: Literal["mania.extension_api.v1"]
    resource_digests: dict[str, Digest]

    @field_validator("resource_digests")
    @classmethod
    def _resources(cls, value: dict[str, str]) -> dict[str, str]:
        from mania.input_binding import portable_path

        for name in value:
            portable_path(name)
        return value


class ExpectedArtifact(RunModel):
    role: str
    path: str
    schema_version: str | None
    producer_method: MethodID | Literal["controller"]

    @field_validator("path")
    @classmethod
    def _portable(cls, value: str) -> str:
        from mania.input_binding import portable_path

        return portable_path(value)


class UnverifiedCondition(RunModel):
    property: str
    input_identity: InputIdentity
    reason: str


class ResourceEstimate(RunModel):
    frame_count: Annotated[int, Field(ge=0)] | None = None
    hash_io_bytes: Annotated[int, Field(ge=0)] | None = None
    output_bytes: Annotated[int, Field(ge=0)] | None = None


class FrameOnlyPlan(RunModel):
    input_identity: InputIdentity
    available_frames: Annotated[int, Field(gt=0)]
    selected_indexes: Annotated[
        tuple[Annotated[int, Field(ge=0)], ...],
        BeforeValidator(_ordered),
        Field(min_length=1),
    ]


class VerifiedSegmentPlan(FrameOnlyPlan):
    """The selected roster from the record, pending actual-open coordinate proof."""

    lineage_sha256: Digest
    coordinate_proof: Literal["deferred_until_execution"] = "deferred_until_execution"


class RunPlan(RunModel):
    _frame_only_source_paths: tuple[Path, ...] = PrivateAttr(default=())
    schema_version: Literal[
        "mania.run_plan.v1",
        "mania.run_plan.v2",
        "mania.run_plan.v3",
        "mania.run_plan.v4",
        "mania.run_plan.v5",
        "mania.run_plan.v6",
    ] = "mania.run_plan.v1"
    kind: Literal["mania_run_plan"] = "mania_run_plan"
    project: str
    mode: Literal["basic", "custom", "full", "exploratory"]
    input_identities: Annotated[tuple[InputIdentity, ...], BeforeValidator(_ordered)]
    path_identity_map: Annotated[tuple[PathIdentity, ...], BeforeValidator(_ordered)]
    methods: Annotated[tuple[MethodStatus, ...], BeforeValidator(_ordered)]
    effective_parameters: RunConfig
    selected_extensions: Annotated[
        tuple[SelectedExtension, ...], BeforeValidator(_ordered)
    ]
    expected_artifacts: Annotated[
        tuple[ExpectedArtifact, ...], BeforeValidator(_ordered)
    ]
    unverified_conditions: Annotated[
        tuple[UnverifiedCondition, ...], BeforeValidator(_ordered)
    ]
    resource_estimate: ResourceEstimate
    frame_only_inputs: (
        Annotated[
            tuple[FrameOnlyPlan, ...], BeforeValidator(_ordered), Field(min_length=1)
        ]
        | None
    ) = None

    native_preparation: NativePlanEvidence | None = None
    conditional: dict[str, Any] | None = None

    verified_segment_inputs: (
        Annotated[
            tuple[VerifiedSegmentPlan, ...],
            BeforeValidator(_ordered),
            Field(min_length=1),
        ]
        | None
    ) = None

    @model_validator(mode="before")
    @classmethod
    def _plan_schema(cls, value: object) -> object:
        if isinstance(value, dict):
            schema = value.get("schema_version", "mania.run_plan.v1")
            if (schema == "mania.run_plan.v4") != ("native_preparation" in value):
                raise ValueError(
                    "Native preparation evidence requires mania.run_plan.v4"
                )
            native = value.get("native_preparation")
            if schema == "mania.run_plan.v4" and isinstance(native, dict):
                if (
                    not {"verification", "warnings"} <= native.keys()
                    or native.get("authoritative_release_eligible") is not False
                ):
                    raise ValueError(
                        "Native plan requires explicit verification and qualification"
                    )
            if schema == "mania.run_plan.v4" and "frame_only_inputs" in value:
                raise ValueError("Derived inputs conflict with native preparation")
            if (schema == "mania.run_plan.v5") != ("conditional" in value):
                raise ValueError("Conditional plan evidence requires v5")
            if (
                schema in {"mania.run_plan.v5", "mania.run_plan.v6"}
                and "frame_only_inputs" in value
            ):
                raise ValueError("Frame-only evidence conflicts with this scope")
            if (
                schema not in {"mania.run_plan.v3", "mania.run_plan.v6"}
                and "verified_segment_inputs" in value
            ):
                raise ValueError("Verified segment inputs require mania.run_plan.v3")
            if schema == "mania.run_plan.v3" and not value.get(
                "verified_segment_inputs"
            ):
                raise ValueError("mania.run_plan.v3 requires verified segment inputs")
            if schema == "mania.run_plan.v1" and "frame_only_inputs" in value:
                raise ValueError("frame_only_inputs requires mania.run_plan.v2")
            if schema == "mania.run_plan.v2" and value.get("frame_only_inputs") is None:
                raise ValueError("mania.run_plan.v2 requires frame_only_inputs")
        return value

    @model_validator(mode="after")
    def _extension_bindings(self) -> RunPlan:
        """Check the ordered selection without importing installed profiles."""
        requested = tuple(
            (e.id, e.version, e.profile) for e in self.effective_parameters.extensions
        )
        recorded = tuple(
            (e.id, "==" + e.version, e.profile) for e in self.selected_extensions
        )
        if requested != recorded:
            raise ValueError("Plan extension selection differs from configuration")
        method = self.effective_parameters.methods.profile_outputs
        producers = tuple(m for m in self.methods if m.method_id == "profile_outputs")
        if method is not None and method.enabled:
            if (
                len(producers) != 1
                or producers[0].status != "planned"
                or not isinstance(producers[0].identity, str)
                or producers[0].identity
                not in {e.profile for e in self.selected_extensions}
            ):
                raise ValueError(
                    "Profile output producer differs from the plan selection"
                )
        elif producers or any(
            a.producer_method == "profile_outputs" for a in self.expected_artifacts
        ):
            raise ValueError("Plan contains unrequested profile outputs")
        return self

    @model_validator(mode="after")
    def _frame_only_plan(self) -> RunPlan:
        config = self.effective_parameters
        expected_schema = (
            "mania.run_plan.v5"
            if config.schema_version in CONDITIONAL_CONFIGS
            else "mania.run_plan.v6"
            if config.schema_version == "mania.run_config.v5"
            else "mania.run_plan.v3"
            if config.has_verified_segments
            else "mania.run_plan.v2"
            if config.schema_version == "mania.run_config.v2"
            else "mania.run_plan.v4"
            if config.schema_version == "mania.run_config.v3"
            else "mania.run_plan.v1"
        )
        if self.schema_version != expected_schema:
            raise ValueError(
                "Plan schema conflicts with the effective configuration schema"
            )
        if config.schema_version == "mania.run_config.v3":
            from mania.preprocessing.namd_native_control import validate_native_roster
            from mania.run_config import NativeAuthority, _path
            from mania.run_config_io import _distinct_trajectory_roles

            system = config.systems[0]
            evidence = self.native_preparation
            authority = system.namd_authority
            identities = (system.identity(config.project),)
            expected_methods = _input_statuses(config, system)
            if (
                not evidence
                or not isinstance(authority, NativeAuthority)
                or evidence.bindings_sha256 != authority.bindings_sha256
                or self.project != config.project
                or self.mode != config.mode
                or self.input_identities != identities
                or self.path_identity_map != _path_map(identities)
                or self.selected_extensions
                or tuple(m.model_dump(mode="json") for m in self.methods)
                != tuple(m.model_dump(mode="json") for m in expected_methods)
                or self.unverified_conditions
                != _unverified_conditions(config, identities, expected_methods, [], [])
            ):
                raise ValueError("Native plan identity, methods or evidence disagree")
            roots = tuple(
                _path(p)
                for p in (authority.source_directory, authority.parameter_directory)
            )
            controls = (
                authority.bindings_path,
                authority.time_path,
                authority.elements_path,
            )
            if (
                any(not p.is_absolute() or p == p.parent for p in roots)
                or not all(
                    p.is_relative_to(roots[0])
                    for p in (system.topology, *system.trajectories)
                )
                or len(set(controls)) != len(controls)
                or any(
                    not p.is_absolute() or any(p.is_relative_to(root) for root in roots)
                    for p in controls
                )
            ):
                raise ValueError(
                    "Native roles contradict the selected source directories"
                )
            _distinct_trajectory_roles(config)
            validate_native_roster(config, system, self.methods, evidence)
        from mania.preprocessing.frame_evidence import resolve_frame_indexes

        if self.schema_version in {"mania.run_plan.v5", "mania.run_plan.v6"}:
            system = config.systems[0]
            identities = (system.identity(config.project),)
            if (
                self.project != config.project
                or self.mode != config.mode
                or self.input_identities != identities
                or self.path_identity_map != _path_map(identities)
                or self.methods != _input_statuses(config, system)
                or self.expected_artifacts
                != _expected_artifacts(config, self.path_identity_map, self.methods)
                or self.selected_extensions
            ):
                raise ValueError(
                    "Plan differs from configured input, methods or outputs"
                )
            if system.reconstruction and self.conditional != _conditional_plan(
                config, self.methods
            ):
                raise ValueError("Plan differs from conditional decision")

        for roster, systems in (
            (self.frame_only_inputs or (), (s for s in config.systems if s.frame_only)),
            (
                self.verified_segment_inputs or (),
                (s for s in config.systems if s.verified_segments),
            ),
        ):
            for entry, system in zip(roster, systems, strict=True):
                indexes = entry.selected_indexes
                if (
                    entry.input_identity != system.identity(config.project)
                    or tuple(sorted(set(indexes))) != indexes
                    or indexes[-1] >= entry.available_frames
                    or (
                        system.physical_time is None
                        and indexes
                        != resolve_frame_indexes(system.frames, entry.available_frames)
                    )
                ):
                    raise ValueError(
                        "Derived plan identity or selector differs from config"
                    )
        return self

    @model_serializer(mode="wrap")
    def _wire_plan(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        payload = cast(dict[str, object], handler(self))
        if self.conditional is None:
            payload.pop("conditional", None)
        if self.native_preparation is None:
            payload.pop("native_preparation", None)
        if self.frame_only_inputs is None:
            payload.pop("frame_only_inputs", None)
        if self.verified_segment_inputs is None:
            payload.pop("verified_segment_inputs", None)
        return payload

    @field_serializer("effective_parameters")
    def _configuration(self, value: RunConfig) -> dict[str, object]:
        return value.model_dump(mode="json", exclude_unset=True)

    def to_dict(self) -> dict[str, object]:
        return self.model_dump(mode="json")


DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "static_rin": ("contacts",),
    "communities": ("static_rin",),
    "region_enrichment": ("communities",),
    "typed_interactions": ("contacts",),
    "temporal_rin": ("contacts",),
    "fingerprints": ("contacts",),
    "pca": ("fingerprints",),
    "clustering": ("fingerprints",),
    "physical_windows": ("contacts",),
    "lipid_contacts": ("physical_windows",),
    "glycan_contacts": ("physical_windows",),
}
REPLICA_FILENAMES = {
    "protein": "protein_edges_by_window_replica_aggregation.csv",
    "lipid": "protein_lipid_contacts_by_window_replica_aggregation.csv",
    "glycan": "protein_glycan_contacts_by_window_replica_aggregation.csv",
}
GROUP_METHODS = {"comparison", "replica_aggregation", "profile_outputs"}
DEFAULT_SOURCES = {
    "rmsf": (
        "Core RMSF: float64 proper Kabsch, first_selected alignment, atomic mean, "
        "divisor N; Full adds this applicable preset after historical 0.2.0"
    ),
    "sasa": (
        "Core SASA: Bondi8 H1.20 C1.70 N1.55 O1.52 P1.80 S1.80 Na2.27 Cl1.75 A; "
        "DOIs 10.1021/j100785a001,10.1021/jp8111556,10.1021/jp953141+; "
        "3840 fixed Fibonacci points; frame_stride selects global requested positions "
        "0,s,2s before missing filtering, independently of all other methods; "
        "Full adds applicable isolated SASA after 0.2.0"
    ),
    "contacts": (
        "trajectory_contacts.PreprocessingContactDetectionOptions; run preset protein"
    ),
    "static_rin": (
        "analysis.static_rin_graph / static_rin_metrics; retained "
        "edge priority and weights"
    ),
    "communities": (
        "analysis.static_rin_communities; retained deterministic greedy modularity"
    ),
    "temporal_rin": "analysis.temporal.TemporalRinConfig",
    "fingerprints": (
        "analysis.contact_fingerprints; retained ordered binary feature basis"
    ),
    "pca": "analysis.conformation_pca; explicitly enabled reduced centered float64 SVD",
    "clustering": (
        "analysis.conformation_clustering; retained k/iteration/basis defaults"
    ),
    "physical_windows": (
        "preprocessing.physical_time_sampling/windows; supplied physical options"
    ),
    "lipid_contacts": (
        "preprocessing.protein_lipid_contacts; retained 6.0 angstrom definitions"
    ),
    "glycan_contacts": (
        "preprocessing.protein_glycan_contacts; retained 4.5 "
        "angstrom/covalent definitions"
    ),
}


def _origin(
    config: RunConfig, system: System, name: str
) -> Literal["preset", "explicit", "dependency"]:
    if getattr(config.methods, name) is not None or (
        system.method_overrides is not None
        and getattr(system.method_overrides, name) is not None
    ):
        return "explicit"
    return "preset"


def _missing_inputs(
    config: RunConfig | None,
    system: System | None,
    name: str,
    option: Method | None,
    *,
    frame_only: bool = False,
) -> Iterator[str]:
    """In planner precedence order. A bare source inspection supplies no run config."""
    if (
        system is not None
        and system.verified_segments
        and name == "rmsd"
        and isinstance(option, RMSD)
        and "legacy_mapped_ca" in (option.fit_selection, option.evaluation_selection)
    ):
        yield (
            "legacy_mapped_ca requires independently proven matching raw and prepared "
            "topologies and complete corresponding axes. "
            "Use ordered generic RMSD selections."
        )
        return
    if frame_only or (
        system is not None and (system.frame_only or system.reconstruction)
    ):
        if name in (
            "physical_windows",
            "lipid_contacts",
            "glycan_contacts",
            "replica_aggregation",
        ):
            yield (
                "A verified physical time axis is required. Remove this request "
                "or supply a separate supported physical-time configuration."
            )
            return
        if (
            name == "rmsd"
            and isinstance(option, RMSD)
            and "legacy_mapped_ca"
            in (option.fit_selection, option.evaluation_selection)
        ):
            yield (
                "legacy_mapped_ca RMSD requires verified physical time. "
                "Use explicit ordered generic fit/evaluation selections and reference."
            )
            return
    if name in ("physical_windows", "lipid_contacts", "glycan_contacts"):
        if not (system and system.physical_time and system.physical_time.windows):
            yield "physical_time.windows is required"
        if system is None or system.variant_id is None:
            yield "retained source-window identity requires a supplied variant_id"
    if name in ("lipid_contacts", "glycan_contacts") and not (
        system and system.partners_path
    ):
        yield (
            "supplied partners_path is required; absent metadata is not inapplicability"
        )
    if name == "region_enrichment":
        if not (
            getattr(option, "annotations_path", None)
            or (system and system.annotations_path)
        ):
            yield "supplied region annotations are required"
        if not (system and system.reference and system.mapping_path):
            yield "generic annotations require explicit reference and source mapping"
    if name == "qc" and (isinstance(option, QC) or system is None):
        if not getattr(option, "evidence_manifest_path", None):
            yield "explicit source-bound QC evidence is required"
        if not (getattr(option, "policy_path", None) or (config and config.extensions)):
            yield "explicit QC policy is required"


def _group_requirement(name: str) -> str:
    return f"{name} requires explicit group definitions"


_PROFILE_REQUIREMENT = (
    "Profile outputs require an explicit provider and release_input_manifest_path"
)


class InspectionMethod(RunModel):
    """Input-level blockers and checks left to the configured native workflow."""

    method_id: MethodID
    prerequisites: tuple[MethodID, ...]
    blockers: tuple[str, ...]
    deferred_checks: tuple[str, ...]


def inspect_method_requirements(
    methods: tuple[str, ...],
    blockers: tuple[str, ...],
    *,
    frame_only: bool = False,
) -> tuple[InspectionMethod, ...]:
    """Describe input readiness with planner defaults, options and dependencies."""
    selected = methods or tuple(preset_methods("exploratory"))
    if len(set(selected)) != len(selected) or set(selected) - set(METHOD_IDS):
        raise ValueError("Unknown or duplicate inspection method")
    result = []
    for name in selected:
        reasons = list(blockers) if requires_coordinates(name) else []
        reasons.extend(_missing_inputs(None, None, name, None, frame_only=frame_only))
        try:
            Methods.model_validate({name: {}})
        except ValidationError as exc:
            reasons.extend(e["msg"].removeprefix("Value error, ") for e in exc.errors())
        if name in ("comparison", "replica_aggregation"):
            reasons.append(_group_requirement(name))
        if name == "profile_outputs":
            reasons.append(_PROFILE_REQUIREMENT)
        checks = (
            ["Configured input identity, PBC declaration and method options"]
            if requires_coordinates(name)
            else ["Source-bound inputs, qualification and configured method options"]
        )
        if frame_only and requires_coordinates(name):
            checks.append("Configured v2 preflight and full proof on the bound DCD")
        if name in ("rg", "contacts", "static_rin", "typed_interactions"):
            checks.append("Selected atom/residue population and finite coordinates")
        if name == "rg":
            checks.append("Mass evidence and eligibility of the selected atoms")
        if name in ("rmsd", "rmsf"):
            checks.append(
                "Ordered selections, reference, fit rank and available frames"
            )
        if name == "sasa":
            checks.append(
                "Target atoms and radii; actual environment atoms if requested"
            )
        if name in ("lipid_contacts", "glycan_contacts"):
            checks.append("Actual partner coordinates, identity and metadata")
        if name in ("temporal_rin", "fingerprints", "pca", "clustering"):
            checks.append("Observed frames and applicability of the requested features")
        result.append(
            InspectionMethod(
                method_id=cast(MethodID, name),
                prerequisites=cast(tuple[MethodID, ...], DEPENDENCIES.get(name, ())),
                blockers=tuple(dict.fromkeys(reasons)),
                deferred_checks=tuple(checks),
            )
        )
    return tuple(result)


def _method_dependencies(name: str, option: Method) -> tuple[str, ...]:
    dependencies = DEPENDENCIES.get(name, ())
    if (
        name == "clustering"
        and isinstance(option, Clustering)
        and option.basis == "pca"
    ):
        return (*dependencies, "pca")
    return dependencies


def _input_statuses(config: RunConfig, system: System) -> tuple[MethodStatus, ...]:
    options = merge_methods(config, system)
    origins = {name: _origin(config, system, name) for name in options}
    if config.mode in ("basic", "full"):
        for name in ("contacts", "static_rin"):
            if not options[name].enabled:
                raise RunConfigError(
                    f"{config.mode} requires {name}; "
                    "use Custom for another scientific request"
                )
    # Annotation is an applicable Full candidate only with supplied data. The
    # explicit option validator remains strict; no incomplete explicit request.
    if (
        config.mode == "full"
        and "region_enrichment" not in options
        and system.annotations_path is not None
    ):
        options["region_enrichment"] = Method()
        origins["region_enrichment"] = "preset"
    auto_rg = config.mode in ("basic", "full") and "rg" not in options
    if auto_rg:
        options["rg"] = Method()
        origins["rg"] = "preset"
    # Unavailable optional preset methods do not enable scientific dependencies.
    unavailable = {
        name: next(_missing_inputs(config, system, name, option), None)
        for name, option in options.items()
        if option.enabled
    }
    for name, reason in unavailable.items():
        if reason and origins[name] == "explicit":
            raise RunPreflightError(
                f"{system.id}/{system.trajectory_id}: {name}: {reason}"
            )
    pending = [
        name
        for name, option in options.items()
        if option.enabled and not unavailable.get(name)
    ]
    while pending:
        name = pending.pop()
        deps = _method_dependencies(name, options[name])
        for dependency in deps:
            if dependency in options and not options[dependency].enabled:
                raise RunConfigError(
                    f"{name} requires explicitly disabled {dependency}"
                )
            if dependency not in options:
                from mania.run_config import PCA

                models = {"contacts": Contacts, "pca": PCA}
                options[dependency] = models.get(dependency, Method)()
                origins[dependency] = "dependency"
                pending.append(dependency)
    if (
        options.get("static_rin", Method(enabled=False)).enabled
        and getattr(options.get("contacts"), "selection", None) != "protein"
    ):
        raise RunConfigError("Protein static RIN requires contacts.selection=protein")
    if (
        system.verified_segments
        and options.get("physical_windows", Method(enabled=False)).enabled
        and getattr(options.get("contacts"), "selection", None) != "protein"
    ):
        raise RunPreflightError(
            "Protein physical_windows requires contacts.selection=protein"
        )
    identity = system.identity(config.project)
    statuses = []
    for name in METHOD_IDS:
        if name in GROUP_METHODS:
            continue
        option = options.get(name, Method(enabled=False))
        origin = origins.get(name, "explicit")
        reason = unavailable.get(name)
        state: Literal["planned", "not_requested", "missing_optional_input"] = (
            "planned" if option.enabled else "not_requested"
        )
        if reason:
            state = "missing_optional_input"
        parameters: Any = option
        if name == "rg" and option.enabled:
            parameters = unknown_rg(
                getattr(option, "selection", None) or "protein",
                automatic=auto_rg,
                include_failed_frames=getattr(option, "include_failed_frames", True),
            )
        deps = _method_dependencies(name, option)
        statuses.append(
            MethodStatus(
                method_id=cast(MethodID, name),
                identity=identity,
                request_origin=origin,
                status=state,
                reason_code="missing_optional_input"
                if reason
                else ("not_requested" if not option.enabled else None),
                message=reason
                or (
                    "Default source: "
                    + DEFAULT_SOURCES.get(
                        name, "supplied explicit options/retained API"
                    )
                ),
                prerequisites=cast(tuple[MethodID, ...], deps),
                effective_parameters=parameters,
                artifact_roles=(),
            )
        )
    return tuple(statuses)


def selected_extension_records(
    extensions: tuple[ResolvedExtension, ...],
) -> tuple[SelectedExtension, ...]:
    return tuple(
        SelectedExtension(
            id=extension.choice.id,
            distribution=extension.contribution.metadata.distribution,
            version=extension.contribution.metadata.version,
            profile=extension.choice.profile,
            api_version=EXTENSION_API_VERSION,
            resource_digests=dict(extension.resource_digests),
        )
        for extension in extensions
    )


def verify_plan_extensions(plan: RunPlan) -> tuple[ResolvedExtension, ...]:
    """Reopen recorded evidence and retain the contributions it actually attests."""
    resolved = resolve_extensions(plan.effective_parameters.extensions)
    if plan.selected_extensions != selected_extension_records(resolved):
        raise ExtensionError(
            "Installed extension identity or resources differ from plan"
        )
    return resolved


def _frame_only_groups(config: RunConfig) -> None:
    systems = {(s.id, s.trajectory_id, s.replica_id): s for s in config.systems}
    for method, groups in (
        ("comparison", config.comparisons),
        ("replica_aggregation", config.replica_groups),
    ):
        option = getattr(config.methods, method)
        if option is None or not option.enabled:
            continue
        for group in groups:
            axes = {
                systems[m.system_id, m.trajectory_id, m.replica_id].frame_only
                for m in group.members
            }
            if True not in axes:
                continue
            if method == "replica_aggregation":
                reason = next(
                    _missing_inputs(config, None, method, option, frame_only=True)
                )
                raise RunPreflightError(f"{method}/{group.id}: {reason}")
            if len(axes) > 1:
                raise RunPreflightError(
                    f"comparison/{group.id} mixes frame-only and physical axes. "
                    "Use members with compatible time policies."
                )


def _path_map(identities: tuple[InputIdentity, ...]) -> tuple[PathIdentity, ...]:
    return tuple(
        PathIdentity(
            system_token=p.system_token,
            trajectory_token=p.trajectory_token,
            input_identity=p.input_identity,
        )
        for p in identity_paths(identities)
    )


def build_run_plan(config: RunConfig) -> RunPlan:
    from mania.scientific_qualification import consumption

    if type(config) is not RunConfig:
        raise RunConfigError("A validated RunConfig is required")
    with consumption(config.mode):
        return _build_run_plan(config)


def _conditional_plan(
    config: RunConfig, statuses: tuple[MethodStatus, ...]
) -> dict[str, Any]:
    from mania.preprocessing.namd_reconstruction import (
        classification,
        decisions,
        require_decisions,
    )

    checks = decisions(config, statuses)
    require_decisions(checks)
    return {
        **classification(config),
        "eligibility": [row.model_dump(mode="json") for row in checks],
    }


def _build_run_plan(config: RunConfig) -> RunPlan:
    """Validate bounded inputs and scope; never calculate or create outputs."""
    from mania.run_config_io import _bind, _paths, _reject_trajectory_role_aliases

    if type(config) is not RunConfig:
        raise RunConfigError("A validated RunConfig is required")
    # Revalidate direct Python construction, including unchecked model copies.
    source_config_path = config._config_path
    base = source_config_path.parent if source_config_path is not None else Path.cwd()
    try:
        config = RunConfig.model_validate(_bind(config, base))
        config = RunConfig.model_validate(_bind(config, base))
    except ValidationError as exc:
        if any(
            isinstance(e.get("ctx", {}).get("error"), RunPreflightError)
            for e in exc.errors()
        ):
            raise RunPreflightError(f"Missing required authority: {exc}") from exc
        raise RunConfigError(str(exc)) from exc
    config._config_path = source_config_path
    _reject_trajectory_role_aliases(config)
    inputs = tuple(
        p
        for name in type(config).model_fields
        if name != "output"
        for p in _paths(getattr(config, name))
    )
    inputs = require_input_files(
        (*inputs, source_config_path) if source_config_path else inputs
    )
    extensions = resolve_extensions(config.extensions)
    identities = tuple(s.identity(config.project) for s in config.systems)
    mapping = _path_map(identities)
    statuses = tuple(
        status
        for system in config.systems
        for status in _input_statuses(config, system)
    )
    frame_only = config.schema_version in {"mania.run_config.v2", "mania.run_config.v5"}
    _frame_only_groups(config)
    nested_paths: tuple[Path, ...] = ()
    field_directories: tuple[Path, ...] = ()
    frame_only_inputs: list[FrameOnlyPlan] = []
    verified_inputs: list[VerifiedSegmentPlan] = []
    native_preparation = None
    if config.systems[0].reconstruction:
        from mania.preprocessing.namd_reconstruction import bounded

        nested_paths = bounded(config)
    if config.schema_version == "mania.run_config.v3":
        from mania.preprocessing.namd_native_control import plan_evidence

        native_preparation, nested_paths = plan_evidence(
            config, config.systems[0], statuses
        )
        auth = config.systems[0].namd_authority
        from mania.run_config import NativeAuthority

        assert isinstance(auth, NativeAuthority)
        field_directories = (
            Path(auth.source_directory),
            Path(auth.parameter_directory),
            auth.bindings_path.parent,
        )
    if frame_only:
        from mania.preprocessing.frame_evidence import _resolve_derived_selection
        from mania.preprocessing.namd_runtime import (
            bounded_frame_only_input,
            check_frame_only_method_inputs,
            derived_attachment_paths,
        )

        for identity, system in zip(identities, config.systems, strict=True):
            if not system.derived_input:
                continue
            universe, bindings = bounded_frame_only_input(
                system, excluded_paths=(*inputs, *nested_paths)
            )
            try:
                attachments, directories = derived_attachment_paths(system, bindings)
            except (OSError, ValueError) as exc:
                raise RunPreflightError(f"Derived input binding: {exc}") from exc
            nested_paths += (*bindings.paths, *attachments)
            field_directories += (
                Path(bindings.elements.source_directory),
                *directories,
            )
            try:
                indexes, sampling = _resolve_derived_selection(system, bindings)
            except ValueError as exc:
                raise RunPreflightError(
                    f"{system.id}/{system.trajectory_id}: {exc}"
                ) from exc
            check_frame_only_method_inputs(
                universe,
                system,
                tuple(status for status in statuses if status.identity == identity),
                selected_count=len(indexes),
                sampling=sampling,
            )
            if system.verified_segments:
                verified_inputs.append(
                    VerifiedSegmentPlan(
                        input_identity=identity,
                        available_frames=bindings.order.derived_frame_count,
                        selected_indexes=indexes,
                        lineage_sha256=bindings.sources["lineage"].sha256,
                    )
                )
            else:
                frame_only_inputs.append(
                    FrameOnlyPlan(
                        input_identity=identity,
                        available_frames=bindings.order.derived_frame_count,
                        selected_indexes=indexes,
                    )
                )
    from mania.preprocessing.run_execution import validate_authorities

    if frame_only:
        nested_paths += validate_authorities(
            config,
            extensions=extensions,
            bounded_trajectory_paths=tuple(
                dict.fromkeys(
                    (
                        *(p for system in config.systems for p in system.trajectories),
                        *(
                            p
                            for p in nested_paths
                            if p.suffix.lower() in {".dcd", ".xtc", ".trr"}
                        ),
                    )
                )
            ),
        )
    if config.schema_version == "mania.run_config.v6":
        nested_paths += validate_authorities(
            config,
            bounded_trajectory_paths=config.systems[0].trajectories,
            extensions=extensions,
        )
    validate_output_root(
        config.output.root,
        inputs=require_input_files((*inputs, *nested_paths)),
        overwrite=config.output.overwrite,
        protected_roots=(*protected_product_roots(), *field_directories),
    )
    if not frame_only and config.schema_version != "mania.run_config.v6":
        validate_authorities(config, extensions=extensions)
    groups = []
    for method_id, definitions in (
        ("comparison", config.comparisons),
        ("replica_aggregation", config.replica_groups),
    ):
        option = getattr(config.methods, method_id)
        considered = bool(definitions) and config.mode == "full"
        explicit = option is not None and option.enabled
        if explicit and not definitions:
            raise RunPreflightError(_group_requirement(method_id))
        if considered and option is not None and not option.enabled:
            considered = False
        if not (considered or explicit):
            continue
        for definition in definitions:
            groups.append(
                MethodStatus(
                    method_id=cast(MethodID, method_id),
                    identity=definition.id,
                    request_origin="explicit" if explicit else "preset",
                    status="planned",
                    effective_parameters=option or Method(),
                    message="Explicit source/group authority; no grouping by labels",
                )
            )
    profile = config.methods.profile_outputs
    profile_outputs = None
    if profile is not None and profile.enabled:
        choice, profile_outputs = output_provider(extensions)
        if choice.options.release_input_manifest_path is None:
            raise RunPreflightError(_PROFILE_REQUIREMENT)
        groups.append(
            MethodStatus(
                method_id="profile_outputs",
                identity=choice.profile,
                request_origin="explicit",
                status="planned",
                effective_parameters=profile,
            )
        )
    statuses = (*statuses, *groups)
    unverified = _unverified_conditions(
        config, identities, statuses, frame_only_inputs, verified_inputs
    )
    retention = any(
        s.status == "planned"
        and s.method_id
        in (
            "temporal_rin",
            "fingerprints",
            "pca",
            "clustering",
            "physical_windows",
            "lipid_contacts",
            "glycan_contacts",
            "replay",
            "replica_aggregation",
        )
        for s in statuses
    )
    effective = config.model_copy(
        update={
            "output": config.output.model_copy(
                update={"retain_perframe": config.output.retain_perframe or retention}
            )
        }
    )
    expected = _expected_artifacts(effective, mapping, statuses, profile_outputs)
    hash_bytes = None
    if config.reproducibility.checksum_mode == "sha256":
        from mania.preprocessing.run_execution import configured_input_files

        hash_bytes = 2 * sum(p.stat().st_size for p in configured_input_files(config))
    version_fields: dict[str, Any] = (
        {
            "schema_version": "mania.run_plan.v2",
            "frame_only_inputs": tuple(frame_only_inputs),
        }
        if frame_only
        else {}
    )
    if config.systems[0].reconstruction:
        version_fields.update(
            schema_version="mania.run_plan.v5",
            conditional=_conditional_plan(config, statuses),
        )
    if native_preparation:
        version_fields.update(
            schema_version="mania.run_plan.v4", native_preparation=native_preparation
        )
    if verified_inputs:
        version_fields["schema_version"] = (
            "mania.run_plan.v6"
            if config.systems[0].preparation
            else "mania.run_plan.v3"
        )
        version_fields["verified_segment_inputs"] = tuple(verified_inputs)
        if not frame_only_inputs:
            version_fields.pop("frame_only_inputs")
    plan = RunPlan(
        **version_fields,
        project=config.project,
        mode=config.mode,
        input_identities=identities,
        path_identity_map=mapping,
        methods=statuses,
        effective_parameters=effective,
        selected_extensions=selected_extension_records(extensions),
        expected_artifacts=expected,
        unverified_conditions=unverified,
        resource_estimate=ResourceEstimate(hash_io_bytes=hash_bytes),
    )
    plan._frame_only_source_paths = tuple(
        dict.fromkeys((*nested_paths, *field_directories))
    )
    return plan


def _unverified_conditions(
    config: RunConfig,
    identities: tuple[InputIdentity, ...],
    statuses: tuple[MethodStatus, ...],
    frame_only_inputs: list[FrameOnlyPlan],
    verified_inputs: list[VerifiedSegmentPlan],
) -> tuple[UnverifiedCondition, ...]:
    unverified = tuple(
        UnverifiedCondition(property=prop, input_identity=identity, reason=reason)
        for identity, system in zip(identities, config.systems, strict=True)
        for prop, reason in (
            (
                "complete_frame_time_axis",
                (
                    "Header metadata cannot establish all selected "
                    "source-frame/time identities"
                ),
            ),
            (
                "coordinate_pbc_suitability",
                "No coordinate science or preparation is performed during planning",
            ),
            (
                "rg_eligibility",
                (
                    "Complete selection, masses/data and PBC require independent "
                    "runtime observations"
                ),
            ),
        )
        if not (system.derived_input and prop == "complete_frame_time_axis")
    )
    unverified += tuple(
        UnverifiedCondition(
            property=prop, input_identity=row.input_identity, reason=reason
        )
        for row in frame_only_inputs
        for prop, reason in (
            (
                "physical_time",
                "Scientific time is unavailable under the explicit frame-only policy",
            ),
            (
                "derived_coordinate_order",
                "Complete DCD digests and XYZ slot replay are deferred to execution",
            ),
        )
    )
    unverified += tuple(
        UnverifiedCondition(
            property="derived_coordinate_order",
            input_identity=row.input_identity,
            reason=(
                "Coordinate and clock admission awaits complete source digests "
                "and XYZ replay on the open DCD"
            ),
        )
        for row in verified_inputs
    )
    unverified += tuple(
        UnverifiedCondition(
            property=method + "_eligibility",
            input_identity=s.identity(config.project),
            reason=(
                "Actual ordered selections, sourced elements/frames "
                "and geometry require runtime preflight"
            ),
        )
        for s in config.systems
        for method in ("rmsf", "sasa")
        if any(
            x.method_id == method
            and x.identity == s.identity(config.project)
            and x.status == "planned"
            for x in statuses
        )
    )
    if config.mode == "exploratory":
        unverified += tuple(
            UnverifiedCondition(
                property="pbc",
                input_identity=s.identity(config.project),
                reason="PBC_UNVERIFIED",
            )
            for s in config.systems
            if s.pbc.mode == "unverified"
        )
    return unverified


def _expected_artifacts(
    config: RunConfig,
    mapping: tuple[PathIdentity, ...],
    statuses: tuple[MethodStatus, ...],
    profile_outputs: OutputHooks | None = None,
) -> tuple[ExpectedArtifact, ...]:
    from mania.run_provenance import uses_time_aware_provenance

    frame_only = config.schema_version in {"mania.run_config.v2", "mania.run_config.v5"}
    records = [
        ExpectedArtifact(
            role=role, path=path, schema_version=schema, producer_method="controller"
        )
        for role, path, schema in (
            ("effective_config", "effective_config.yaml", config.schema_version),
            (
                "run_plan",
                "run_plan.json",
                "mania.run_plan.v5"
                if config.systems[0].reconstruction
                else "mania.run_plan.v6"
                if config.systems[0].preparation
                else "mania.run_plan.v3"
                if config.has_verified_segments
                else "mania.run_plan.v2"
                if frame_only
                else "mania.run_plan.v4"
                if config.schema_version == "mania.run_config.v3"
                else "mania.run_plan.v1",
            ),
            (
                "run_summary",
                "summary.json",
                "mania.run_summary.v5"
                if config.systems[0].reconstruction
                else "mania.run_summary.v6"
                if config.systems[0].preparation
                else "mania.run_summary.v4"
                if config.has_verified_segments
                else "mania.run_summary.v3"
                if frame_only
                else "mania.run_summary.v2"
                if config.mode == "exploratory"
                else "mania.run_summary.v1",
            ),
            ("run_log", "run.log", None),
            (
                "run_provenance",
                "provenance/run_provenance.json",
                "mania.run_provenance.v0.7"
                if config.systems[0].reconstruction
                else "mania.run_provenance.v0.8"
                if config.systems[0].preparation
                else "mania.run_provenance.v0.6"
                if config.schema_version == "mania.run_config.v3"
                else "mania.run_provenance.v0.4"
                if uses_time_aware_provenance(config)
                else "mania.run_provenance.v0.3"
                if frame_only
                else "mania.run_provenance.v0.2"
                if config.mode == "exploratory"
                else "mania.run_provenance.v0.1",
            ),
            (
                "artifact_inventory",
                "provenance/artifact_inventory.json",
                "mania.artifact_inventory.v0.1",
            ),
            (
                "runtime_metadata",
                "provenance/runtime_metadata.json",
                "mania.runtime_metadata.v0.3"
                if config.has_verified_segments
                else "mania.runtime_metadata.v0.2"
                if frame_only
                else "mania.runtime_metadata.v0.1",
            ),
        )
    ]
    families = {
        "rmsf": (
            ("rmsf_atoms", "preprocessing/rmsf_atoms.csv", None),
            ("rmsf_samples", "preprocessing/rmsf_samples.csv", None),
            (
                "rmsf_measurement",
                "preprocessing/rmsf_measurement.json",
                "mania.rmsf_measurement.v1",
            ),
        ),
        "sasa": (
            *(
                ("sasa_" + name, "preprocessing/sasa_" + name + ".csv", None)
                for name in (
                    "atom_frames",
                    "residue_frames",
                    "total_frames",
                    "atom_means",
                    "residue_means",
                    "total_means",
                )
            ),
            (
                "sasa_measurement",
                "preprocessing/sasa_measurement.json",
                "mania.sasa_measurement.v1",
            ),
        ),
        "contacts": (
            ("contact_edges", "preprocessing/contact_edges.csv", None),
            ("protein_contact_edges", "preprocessing/protein_contact_edges.csv", None),
            ("edge_semantics", "preprocessing/edge_semantics.json", None),
        ),
        "static_rin": (
            ("residue_table", "preprocessing/residue_table.csv", None),
            ("static_rin_graph", "analysis/graph.json", "mania.static_rin_graph.v0.1"),
            ("centrality", "analysis/centrality_{token}.csv", None),
        ),
        "communities": (("communities", "analysis/communities_{token}.csv", None),),
        "region_enrichment": (
            ("region_enrichment", "analysis/region_enrichment_{token}.csv", None),
        ),
        "typed_interactions": (
            (
                "protein_contacts_perframe",
                "preprocessing/protein_contacts_perframe.csv",
                None,
            ),
        ),
        "replay": (
            (
                "replayed_protein_windows",
                "preprocessing/protein_edges_by_window_source.csv",
                None,
            ),
        ),
        "rg": (("rg_timeseries", "preprocessing/rg_timeseries.csv", None),),
        "rmsd": (
            ("rmsd_timeseries", "preprocessing/rmsd_timeseries.csv", None),
            (
                "rmsd_measurement",
                "preprocessing/rmsd_measurement.json",
                "mania.rmsd.v1",
            ),
        ),
        "temporal_rin": (("temporal_rin", "analysis/temporal_rin_{token}.csv", None),),
        "pca": (("pca", "analysis/conformation_pca_{token}.csv", None),),
        "clustering": (
            ("clustering", "analysis/conformation_labels_{token}.csv", None),
        ),
        "physical_windows": (
            (
                "temporal_execution",
                "preprocessing/temporal_execution.json",
                "mania.preprocessing_temporal_execution.v0.1",
            ),
            (
                "protein_windows",
                "preprocessing/protein_edges_by_window_source.csv",
                "mania.dataset_protein_edges_by_window_source.v0.1",
            ),
        ),
        "lipid_contacts": (
            (
                "lipid_windows",
                "preprocessing/protein_lipid_contacts_by_window_source.csv",
                None,
            ),
        ),
        "glycan_contacts": (
            (
                "glycan_windows",
                "preprocessing/protein_glycan_contacts_by_window_source.csv",
                None,
            ),
        ),
        "qc": (("qc_decisions", "qc/qc_decisions.json", "mania.qc_decisions.v1"),),
    }
    for position in mapping:
        selected = [
            s
            for s in statuses
            if s.identity == position.input_identity and s.status == "planned"
        ]
        for status in selected:
            artifacts = families.get(status.method_id, ())
            if (
                status.method_id == "rmsd"
                and getattr(status.effective_parameters, "fit_selection", None)
                == "legacy_mapped_ca"
            ):
                artifacts = (
                    (
                        "legacy_rmsd_timeseries",
                        "preprocessing/protein_rmsd_timeseries.csv",
                        None,
                    ),
                    (
                        "legacy_rmsd_measurement",
                        "preprocessing/protein_rmsd_measurement.json",
                        "mania.protein_rmsd_measurement.v0.1",
                    ),
                    (
                        "temporal_execution",
                        "preprocessing/temporal_execution.json",
                        "mania.preprocessing_temporal_execution.v0.1",
                    ),
                )
            for role, relative, schema in artifacts:
                records.append(
                    ExpectedArtifact(
                        role=role,
                        path=position.directory
                        + "/"
                        + relative.format(token=position.trajectory_token),
                        schema_version=schema,
                        producer_method=status.method_id,
                    )
                )
    if config.output.retain_perframe or frame_only:
        for position, system in zip(mapping, config.systems, strict=True):
            if not (config.output.retain_perframe or system.derived_input):
                continue
            if any(
                s.identity == position.input_identity
                and s.method_id == "contacts"
                and s.status == "planned"
                for s in statuses
            ):
                path = (
                    position.directory + "/preprocessing/protein_contacts_perframe.csv"
                )
                if not any(r.path == path for r in records):
                    records.append(
                        ExpectedArtifact(
                            role="protein_contacts_perframe",
                            path=path,
                            schema_version=None,
                            producer_method="contacts",
                        )
                    )
    for position, system in zip(mapping, config.systems, strict=True):
        if system.reconstruction:
            records.append(
                ExpectedArtifact(
                    role="local_observations",
                    path=position.directory + "/preprocessing/local_observations.json",
                    schema_version="mania.local_observations.v1",
                    producer_method="controller",
                )
            )
        if system.derived_input:
            records.append(
                ExpectedArtifact(
                    role="frame_evidence",
                    path=position.directory + "/preprocessing/frame_evidence.json",
                    schema_version="mania.frame_evidence.v2"
                    if system.verified_segments
                    else "mania.frame_evidence.v1",
                    producer_method="controller",
                )
            )
        planned = {
            s.method_id
            for s in statuses
            if s.identity == position.input_identity and s.status == "planned"
        }

        def add(
            role: str,
            relative: str,
            schema: str | None,
            producer: MethodID,
            directory: str = position.directory,
        ) -> None:
            path = directory + "/preprocessing/" + relative
            if not any(r.path == path for r in records):
                records.append(
                    ExpectedArtifact(
                        role=role,
                        path=path,
                        schema_version=schema,
                        producer_method=producer,
                    )
                )

        rmsf = merge_methods(config, system).get("rmsf")
        if (
            "rmsf" in planned
            and getattr(getattr(rmsf, "reference", None), "kind", None) == "external"
        ):
            add(
                "rmsf_external_coordinates",
                "rmsf_external_coordinates.json",
                "mania.rmsd_external_coordinates.v1",
                "rmsf",
            )
            add(
                "rmsf_atom_mapping",
                "rmsf_atom_mapping.json",
                "mania.rmsd_atom_mapping.v1",
                "rmsf",
            )

        if "physical_windows" in planned:
            from mania.preprocessing.perframe_observations import (
                PERFRAME_COMPLETION_FILENAME,
                PERFRAME_COMPLETION_VERSION,
                PROTEIN_GLYCAN_PERFRAME_VERSION,
                PROTEIN_LIPID_PERFRAME_VERSION,
                PROTEIN_PERFRAME_PATH,
                SPECIALIZED_PERFRAME_FILES,
            )

            add(
                "perframe_completion",
                "observations/" + PERFRAME_COMPLETION_FILENAME,
                PERFRAME_COMPLETION_VERSION,
                "physical_windows",
            )
            add(
                "contacts_perframe",
                "observations/" + PROTEIN_PERFRAME_PATH,
                None,
                "physical_windows",
            )
            if planned & {"lipid_contacts", "glycan_contacts"}:
                for layer, schema in (
                    ("lipid", PROTEIN_LIPID_PERFRAME_VERSION),
                    ("glycan", PROTEIN_GLYCAN_PERFRAME_VERSION),
                ):
                    add(
                        "protein_" + layer + "_perframe",
                        "observations/" + SPECIALIZED_PERFRAME_FILES[layer],
                        schema,
                        "physical_windows",
                    )
                add(
                    "molecular_partner_catalog",
                    "observations/molecular_partner_catalog.json",
                    "mania.molecular_partner_catalog.v0.1",
                    "physical_windows",
                )
            if (
                system.physical_time
                and system.physical_time.windows
                and system.physical_time.windows.boundary_profile
                == "mania.window_boundaries.inclusive.v1"
            ):
                records[:] = [
                    r.model_copy(
                        update={
                            "schema_version": (
                                "mania.preprocessing_temporal_execution.v0.2"
                            )
                        }
                    )
                    if r.path
                    == position.directory + "/preprocessing/temporal_execution.json"
                    else r
                    for r in records
                ]
        legacy = any(
            s.identity == position.input_identity
            and s.method_id == "rmsd"
            and getattr(s.effective_parameters, "fit_selection", None)
            == "legacy_mapped_ca"
            for s in statuses
        )
        if (
            system.reference is not None
            and system.mapping_path is not None
            and not legacy
        ):
            for layer, producer in (
                ("protein", "physical_windows"),
                ("lipid", "lipid_contacts"),
                ("glycan", "glycan_contacts"),
            ):
                if producer in planned:
                    add(
                        layer + "_reference_windows",
                        layer + "_reference_windows.csv",
                        "mania.reference_windows.v1",
                        producer,
                    )
                    if system.annotations_path is not None:
                        add(
                            layer + "_annotated_reference_windows",
                            layer + "_annotated_reference_windows.csv",
                            "mania.annotated_reference_windows.v1",
                            producer,
                        )
    definition: Any
    for method, definitions, folder in (
        ("comparison", config.comparisons, "comparisons"),
        ("replica_aggregation", config.replica_groups, "replicas"),
    ):
        for index, definition in enumerate(definitions, 1):
            if any(
                s.method_id == method
                and s.identity == definition.id
                and s.status == "planned"
                for s in statuses
            ):
                names = (
                    (
                        (
                            "comparison",
                            "comparison.csv",
                            "mania.static_rin_comparison.v1",
                        ),
                        ("stats", "stats.csv", "mania.static_rin_stats.v1"),
                    )
                    if method == "comparison"
                    else (
                        (
                            "replica_aggregation",
                            REPLICA_FILENAMES[definition.layer],
                            "mania.replica_windows.v1",
                        ),
                    )
                )
                for role, name, schema in names:
                    records.append(
                        ExpectedArtifact(
                            role=role,
                            path=f"{folder}/g{index:04d}/{name}",
                            schema_version=schema,
                            producer_method=cast(MethodID, method),
                        )
                    )
    for position in mapping:
        for status in statuses:
            if (
                status.identity == position.input_identity
                and status.method_id == "rmsd"
                and status.status == "planned"
                and getattr(
                    getattr(status.effective_parameters, "reference", None),
                    "kind",
                    None,
                )
                == "external"
            ):
                for role in ("rmsd_external_coordinates", "rmsd_atom_mapping"):
                    records.append(
                        ExpectedArtifact(
                            role=role,
                            path=position.directory
                            + "/preprocessing/"
                            + role
                            + ".json",
                            schema_version="mania." + role + ".v1",
                            producer_method="rmsd",
                        )
                    )
    if profile_outputs is not None:
        for role, path, schema in profile_outputs.run_artifacts(
            **({"exploratory": True} if config.mode == "exploratory" else {})
        ):
            records.append(
                ExpectedArtifact(
                    role=role,
                    path="profiles/p0001/" + path,
                    schema_version=schema,
                    producer_method="profile_outputs",
                )
            )
    if config.mode == "exploratory" and (config.output.retain_perframe or frame_only):
        frame_only_paths = {
            position.directory + "/preprocessing/protein_contacts_perframe.csv"
            for position, system in zip(mapping, config.systems, strict=True)
            if system.derived_input
        }
        records = [
            r.model_copy(update={"producer_method": "contacts"})
            if r.role == "protein_contacts_perframe"
            and (config.output.retain_perframe or r.path in frame_only_paths)
            else r
            for r in records
        ]
    return tuple(records)
