"""Reopen the native controls at planning, runtime and result-validation boundaries."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, TypeVar

from pydantic import BeforeValidator, ValidationError, model_validator

from mania.method_status import MethodID
from mania.output_paths import require_bounded_authority_file, require_input_files
from mania.preprocessing.namd_authority import (
    AuthorityModel,
    Digest,
    SourceIdentity,
    _unique_pairs,
    require_namd_input_formats,
)
from mania.preprocessing.namd_derived import _FileState, _state
from mania.preprocessing.namd_native_config import configuration_cwd, historical_path
from mania.preprocessing.namd_native_evidence import (
    NativeBindings,
    NativeElements,
    NativeTime,
    assess,
)
from mania.preprocessing.namd_native_sources import (
    binding_conflicts,
    declared_sources,
    directory,
    directory_relocation,
    explicit_files,
    member,
)
from mania.preprocessing.namd_segments import _MAX_RECORD
from mania.run_config import (
    METHOD_IDS,
    Methods,
    NativeAuthority,
    RunConfig,
    RunPreflightError,
    System,
    _ordered,
)

if TYPE_CHECKING:
    from mania.method_status import MethodStatus
    from mania.preprocessing.physical_time_sampling import (
        ResolvedPhysicalTimeSamplingPlan,
    )


class NativeMethod(AuthorityModel):
    method_id: MethodID
    status: Literal["planned", "available_on_request", "requires_input", "blocked"]
    prerequisites: Annotated[tuple[MethodID, ...], BeforeValidator(_ordered)]
    reasons: Annotated[tuple[str, ...], BeforeValidator(_ordered)]
    deferred_checks: Annotated[tuple[str, ...], BeforeValidator(_ordered)]

    @model_validator(mode="after")
    def _eligibility(self) -> NativeMethod:
        if bool(self.reasons) != (self.status in {"requires_input", "blocked"}):
            raise ValueError("Method eligibility contradicts its blocking reasons")
        if not self.deferred_checks or any(
            not text.strip() for text in (*self.reasons, *self.deferred_checks)
        ):
            raise ValueError(
                "Native method diagnostics require nonblank checks and reasons"
            )
        return self


LiteralWarnings = Annotated[
    tuple[Literal["PBC_UNVERIFIED"], Literal["SCIENTIFIC_VALIDATION_NOT_PERFORMED"]],
    BeforeValidator(_ordered),
]
NATIVE_WARNINGS: LiteralWarnings = (
    "PBC_UNVERIFIED",
    "SCIENTIFIC_VALIDATION_NOT_PERFORMED",
)


class NativePlanEvidence(AuthorityModel):
    bindings_sha256: Digest
    verification: Literal["bounded; full source revalidation required at use"] = (
        "bounded; full source revalidation required at use"
    )
    methods: Annotated[tuple[NativeMethod, ...], BeforeValidator(_ordered)]
    warnings: LiteralWarnings = NATIVE_WARNINGS
    authoritative_release_eligible: Literal[False] = False


Model = TypeVar("Model", bound=AuthorityModel)


def identified_record(
    path: Path, model: type[Model], sha: str | None = None
) -> tuple[Model, SourceIdentity]:
    import json

    require_bounded_authority_file(path)
    size = path.stat().st_size
    if size > _MAX_RECORD:
        raise ValueError(f"{path.name}: native evidence exceeds {_MAX_RECORD} bytes")
    with path.open("rb") as stream:
        raw = stream.read(size + 1)
    if len(raw) != size:
        raise ValueError(f"{path.name}: native evidence changed during reading")
    digest = hashlib.sha256(raw).hexdigest()
    if sha is not None and digest != sha:
        raise ValueError(f"{path.name}: evidence SHA-256 differs")
    json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
    value = model.model_validate_json(raw)
    for row in (
        value,
        *getattr(value, "decisions", ()),
        *getattr(value, "accepted_decisions", ()),
    ):
        for tag in ("schema_version", "engine_version"):
            if tag in type(row).model_fields and tag not in row.model_fields_set:
                raise ValueError(f"{path.name}: missing explicit {tag}")
    return value, SourceIdentity(path=str(path), size_bytes=len(raw), sha256=digest)


def record(path: Path, model: type[Model], sha: str | None = None) -> Model:
    return identified_record(path, model, sha)[0]


def _reject_constant(token: str) -> None:
    raise ValueError(f"invalid JSON number {token}")


@dataclass(frozen=True)
class NativeSourceGuard:
    """Track the files admitted together, through the final output publication."""

    system: System
    states: dict[Path, _FileState]

    @classmethod
    def capture(cls, system: System) -> NativeSourceGuard:
        auth = system.namd_authority
        if not isinstance(auth, NativeAuthority):
            raise ValueError("A native 3.0.3 authority is required")
        controls = (auth.bindings_path, auth.time_path, auth.elements_path)
        states = {p: _state(p) for p in controls}
        bindings, _, _ = reopen(system, full=False)
        sources = dict.fromkeys(Path(source.file.path) for source in bindings.sources)
        states.update((p, _state(p)) for p in sources)
        guard = cls(system, states)
        guard.assert_unchanged()
        return guard

    def assert_unchanged(self) -> None:
        for path, state in self.states.items():
            try:
                current = _state(path)
            except OSError as exc:
                raise OSError(
                    f"Native source changed or became unavailable: {path}"
                ) from exc
            if current != state:
                raise OSError(f"Native source changed during execution: {path}")


def reopen(
    system: System, *, full: bool
) -> tuple[NativeBindings, NativeElements, NativeTime]:
    auth = system.namd_authority
    if not isinstance(auth, NativeAuthority):
        raise ValueError("native_3_0_3 source authority is required")
    require_namd_input_formats(system.topology, system.trajectories[0])
    root, params = directory(auth.source_directory), directory(auth.parameter_directory)
    controls = (auth.bindings_path, auth.elements_path, auth.time_path)
    if len(set(controls)) != 3:
        raise ValueError("native controls alias")
    for p in controls:
        require_bounded_authority_file(p, system.trajectories)
        if p.is_relative_to(root) or p.is_relative_to(params):
            raise ValueError("a native control overlaps a source directory")
    bindings = record(auth.bindings_path, NativeBindings, auth.bindings_sha256)
    request = bindings.request
    if (str(root), str(params), system.id) != (
        request.directory,
        request.parameter_directory,
        request.system,
    ):
        raise ValueError(
            "native source directories or system identity differ from the run"
        )
    original_config = historical_path(bindings.original_configuration)
    if request.original_config is not None:
        if historical_path(request.original_config) != original_config:
            raise ValueError("native historical configuration differs from the request")
    if bindings.invocation_directory is not None:
        historical_path(bindings.invocation_directory)
    base = original_config.parent / configuration_cwd(bindings.declarations)
    historical_path(bindings.effective_base)
    if not original_config.is_absolute() or str(base) != bindings.effective_base:
        raise ValueError(
            "native historical configuration and effective directory differ"
        )
    declared = declared_sources(bindings.declarations, base)
    historical: dict[str, Path | None] = {"config": original_config, "log": None}
    historical.update({role: name for role, (_, name) in declared.items()})
    sources = {}
    paths = {}
    seen: dict[Path, SourceIdentity] = {}
    for entry in bindings.sources:
        parameter = entry.role.startswith("parameters:")
        role = "parameters" if parameter else entry.role
        if entry.role in sources or role not in {
            "config",
            "log",
            "coordinates",
            "structure",
            "dcdfile",
            "parameters",
        }:
            raise ValueError("unexpected or repeated native source role")
        declaration = declared.get(entry.role)
        name = historical.get(entry.role)
        if (
            entry.role not in historical
            or entry.original != (declaration[0].tokens[0] if declaration else None)
            or entry.declaration_line != (declaration[0].line if declaration else None)
            or entry.historical_path != (str(name) if name is not None else None)
        ):
            raise ValueError(
                f"{entry.role}: historical evidence differs from declaration"
            )
        p = member(params if parameter else root, entry.file.path)
        if p in seen and seen[p] != entry.file:
            raise ValueError(f"{entry.role}: conflicting source identities for {p}")
        seen[p] = entry.file
        paths[entry.role] = p
        if p.stat().st_size != entry.file.size_bytes:
            raise ValueError(f"{entry.role}: changed native source size")
        sources[entry.role] = entry.file
    if conflicts := binding_conflicts(historical, paths):
        raise ValueError(next(iter(conflicts.values())))
    overrides, _, binding_errors = explicit_files(request, declared, base, root, params)
    if binding_errors:
        raise ValueError("; ".join(binding_errors))
    if any(paths.get(role) != path for role, path in overrides.items()):
        raise ValueError("native source inventory contradicts explicit file bindings")
    require_input_files((*controls, *seen))
    if (
        not {"config", "log", "coordinates", "structure", "dcdfile"} <= sources.keys()
        or sources["structure"].path != str(system.topology)
        or sources["dcdfile"].path != str(system.trajectories[0])
    ):
        raise ValueError("native source roster does not identify this system")
    elements = record(auth.elements_path, NativeElements, bindings.elements_sha256)
    time = record(auth.time_path, NativeTime, bindings.time_sha256)
    required_roles = {"config", "log", "coordinates", "structure", "dcdfile"} | {
        f"parameters:{r.line}" for r in bindings.declarations if r.key == "parameters"
    }
    if set(sources) != required_roles or tuple(sources) != ("config", "log", *declared):
        raise ValueError("native source inventory differs from its declared roles")
    relocation = directory_relocation(request, root, params)
    if relocation:
        for role, (_, name) in declared.items():
            if any(name.is_relative_to(old) for old in relocation.directories):
                if relocation.resolve(str(name), paths["config"]) != paths[role]:
                    raise ValueError(
                        f"{role}: native source contradicts directory binding"
                    )
        relocation.check_used()
    ordered = tuple(
        sources[f"parameters:{r.line}"]
        for r in bindings.declarations
        if r.key == "parameters"
    )
    if (
        elements.psf != sources["structure"]
        or elements.sources != ordered
        or (time.config, time.log, time.dcd)
        != tuple(sources[k] for k in ("config", "log", "dcdfile"))
        or time.header.atom_count != sum(elements.used_type_counts.values())
        or bindings.cells.invalid
        or bindings.cells.ambiguous
        or bindings.cells.frames_read != time.header.frame_count
        or len(time.scientific_times_ps) != time.header.frame_count
    ):
        raise ValueError("native source, PSF, clock or coverage controls disagree")
    if full:
        actual = assess(request, elements.decisions)
        if actual.issues:
            raise ValueError("; ".join(actual.issues))
        if (
            actual.elements != elements
            or actual.time != time
            or actual.bindings(bindings.time_sha256, bindings.elements_sha256)
            != bindings
        ):
            raise ValueError(
                "native evidence differs from independently reopened sources"
            )
    return bindings, elements, time


def native_selection(
    system: System, time: NativeTime
) -> tuple[tuple[int, ...], ResolvedPhysicalTimeSamplingPlan | None]:
    """Resolve the configured selector on the native indexed scientific clock."""
    from mania.input_binding import PhysicalRequest
    from mania.preprocessing.frame_evidence import resolve_frame_indexes
    from mania.preprocessing.physical_time_sampling import (
        PhysicalTimeSourceFrame,
        resolve_physical_time_sampling,
    )

    if system.physical_time is None:
        return resolve_frame_indexes(system.frames, time.header.frame_count), None
    sampling = resolve_physical_time_sampling(
        tuple(
            PhysicalTimeSourceFrame(i, float(t))
            for i, t in enumerate(time.scientific_times_ps)
        ),
        temporal=PhysicalRequest.model_validate(system.physical_time.model_dump()),
    )
    if sampling.status == "failed":
        raise ValueError("; ".join(i.message for i in sampling.issues))
    return tuple(s.source_frame_index for s in sampling.selected_samples), sampling


def _default_method(
    config: RunConfig, system: System, name: MethodID
) -> tuple[MethodStatus | None, list[str]]:
    from mania.method_status import MethodStatus
    from mania.run_plan import GROUP_METHODS, _missing_inputs

    try:
        option = getattr(Methods.model_validate({name: {}}), name)
    except ValidationError as exc:
        return None, [e["msg"] for e in exc.errors(include_url=False)]
    reasons = list(_missing_inputs(config, system, name, option))
    if name in GROUP_METHODS:
        reasons.append("requires a separately configured qualified group or profile")
    return MethodStatus(
        method_id=name,
        identity=system.identity(config.project),
        request_origin="explicit",
        status="planned",
        effective_parameters=option,
    ), reasons


def _deferred_checks(method_id: str, checks: tuple[str, ...]) -> tuple[str, ...]:
    if method_id == "static_rin":
        return (*checks, "Graph-mappable measured contacts or backbone edges")
    return checks


def validate_native_roster(
    config: RunConfig,
    system: System,
    statuses: tuple[MethodStatus, ...],
    evidence: NativePlanEvidence,
) -> None:
    """Check only the internal evidence of a saved plan, without source I/O."""
    from mania.run_plan import inspect_method_requirements

    if tuple(row.method_id for row in evidence.methods) != METHOD_IDS:
        raise ValueError(
            "Native eligibility has an incomplete or unordered method roster"
        )
    decisions = {row.method_id: row for row in evidence.methods}
    status_by_id = {row.method_id: row for row in statuses}
    for inspection, row in zip(
        inspect_method_requirements(METHOD_IDS, ()), evidence.methods, strict=True
    ):
        status = status_by_id.get(inspection.method_id)
        planned = status is not None and status.status == "planned"
        deps = status.prerequisites if status else inspection.prerequisites
        if (
            row.prerequisites != deps
            or (row.status == "planned") != planned
            or row.deferred_checks
            != _deferred_checks(row.method_id, inspection.deferred_checks)
        ):
            raise ValueError(
                f"{row.method_id}: native eligibility differs from controller"
            )
        if not planned:
            _, required = _default_method(config, system, row.method_id)
            if any(reason not in row.reasons for reason in required):
                raise ValueError(
                    f"{row.method_id}: missing configured prerequisite or reason"
                )
        if any(decisions[dep].reasons for dep in deps) and not row.reasons:
            raise ValueError(
                f"{row.method_id}: blocked prerequisite recorded as available"
            )


def plan_evidence(
    config: RunConfig,
    system: System,
    statuses: tuple[MethodStatus, ...],
) -> tuple[NativePlanEvidence, tuple[Path, ...]]:
    from mania.preprocessing.namd_runtime import (
        _attach_frame_only_elements,
        check_frame_only_method_inputs,
    )
    from mania.preprocessing.scientific_runtime import require_mdanalysis
    from mania.run_plan import (
        inspect_method_requirements,
    )

    try:
        bound, elements, times = reopen(system, full=False)
        md = require_mdanalysis()
        universe = md.Universe(
            md.topology.PSFParser.PSFParser(str(system.topology)).parse(), to_guess=()
        )
        _attach_frame_only_elements(universe, elements)
        partner_counts = {}
        if system.partners_path is not None:
            from mania.preprocessing.molecular_partner_identification import (
                identify_molecular_partners,
            )
            from mania.preprocessing.molecular_partner_metadata_io import (
                read_molecular_partner_metadata,
            )
            from mania.preprocessing.specialized_contact_execution import (
                adapt_molecular_partner_topology,
            )

            metadata = read_molecular_partner_metadata(system.partners_path)
            topology, protein = adapt_molecular_partner_topology(universe)
            catalog = identify_molecular_partners(
                topology,
                protein_residue_indexes=protein,
                classifications=metadata.classifications,
                explicit_partners=metadata.explicit_partners,
            )
            partner_counts = {
                "lipid_contacts": catalog.lipid_partner_count,
                "glycan_contacts": catalog.glycan_partner_count,
            }
        indexes, sampling = native_selection(system, times)
        count = len(indexes)
        status_by_id = {s.method_id: s for s in statuses}
        lookup = {s.method_id: s for s in statuses if s.status == "planned"}
        results: dict[str, NativeMethod] = {}
        # Evaluate dependencies after inspecting the full registry.
        for inspection in inspect_method_requirements(METHOD_IDS, ()):
            name = inspection.method_id
            reasons: list[str] = []
            status = lookup.get(name)
            if status is None:
                status, reasons = _default_method(config, system, name)
            if name in {"lipid_contacts", "glycan_contacts"}:
                category = "lipids" if name == "lipid_contacts" else "carbohydrates"
                if partner_counts.get(name) == 0:
                    reasons.append(
                        f"No {category} partner in the bound "
                        "topology and supplied partner metadata"
                    )
                elif system.partners_path is None:
                    reasons.append(
                        f"Inventory has {bound.composition[category].atoms} assigned "
                        f"{category} atoms; supply matching partner evidence"
                    )
            if name == "clustering" and count < 3:
                reasons.append(
                    "Silhouette selection requires at least three observed frames"
                )
            if not reasons and status is not None:
                try:
                    check_frame_only_method_inputs(
                        universe,
                        system,
                        (status,),
                        selected_count=count,
                        sampling=sampling,
                    )
                except (ValueError, AttributeError) as exc:
                    reasons.append(str(exc))
            resolved = status_by_id.get(name)
            results[name] = NativeMethod(
                method_id=name,
                prerequisites=resolved.prerequisites
                if resolved
                else inspection.prerequisites,
                status="requires_input"
                if reasons
                else "planned"
                if name in lookup
                else "available_on_request",
                reasons=tuple(reasons),
                deferred_checks=_deferred_checks(name, inspection.deferred_checks),
            )
        for method_name, result in tuple(results.items()):
            pending = list(result.prerequisites)
            dependencies = set()
            while pending:
                dep = pending.pop()
                if dep not in dependencies:
                    dependencies.add(dep)
                    pending.extend(results[dep].prerequisites)
            blockers = (
                *result.reasons,
                *(
                    f"requires {dep}: {', '.join(results[dep].reasons)}"
                    for dep in sorted(dependencies)
                    if results[dep].reasons
                ),
            )
            if blockers:
                if method_name in lookup:
                    raise ValueError(f"{method_name}: {'; '.join(blockers)}")
                results[method_name] = result.model_copy(
                    update={"status": "requires_input", "reasons": blockers}
                )
        assert isinstance(system.namd_authority, NativeAuthority)
        return (
            NativePlanEvidence(
                bindings_sha256=system.namd_authority.bindings_sha256,
                methods=tuple(results.values()),
            ),
            tuple(Path(s.file.path) for s in bound.sources),
        )
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        raise RunPreflightError(f"Native preparation: {exc}") from exc
