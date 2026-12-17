"""Opt-in NAMD loader adapter, shared by planning and subsequent frame consumers."""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from importlib import import_module
from itertools import pairwise
from math import isfinite
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self, TypedDict, cast

from pydantic import Field, field_validator, model_validator

from mania.canonical_reference import InputIdentity
from mania.output_paths import (
    _authority_prefix_kind,
    require_input_file,
    require_input_files,
    safe_absolute,
)
from mania.preprocessing.molecular_partner_metadata_io import read_strict_json
from mania.preprocessing.namd_authority import (
    AuthorityModel,
    DCDIdentity,
    ElementControl,
    LegacyConfigError,
    LegacyTerminalCommentError,
    RawFrameTime,
    SourceIdentity,
    TimeControl,
    derive_time,
    literal_config,
    read_control,
    require_namd_input_formats,
    source_identity,
    validate_elements,
    validate_time,
)
from mania.preprocessing.scientific_runtime import require_mdanalysis
from mania.run_config import RunConfig, RunPreflightError, System, _path
from mania.run_plan import InspectionMethod, RunPlan, inspect_method_requirements

if TYPE_CHECKING:
    from collections.abc import Callable

    from mania.method_status import MethodStatus
    from mania.preprocessing.namd_derived import (
        DerivedTopologyRecord,
        SegmentedTopologyRecord,
    )
    from mania.preprocessing.namd_native_evidence import NativeElements
    from mania.preprocessing.namd_prepared import Preparation
    from mania.preprocessing.namd_segments import LineageRecord
    from mania.preprocessing.physical_time_sampling import (
        ResolvedPhysicalTimeSamplingPlan,
    )


@dataclass(frozen=True)
class NAMDControlPaths:
    elements: Path
    time: Path
    native_system: System | None = None


class _DerivedFileOptions(TypedDict):
    derived_psf: Path
    derived_dcd: Path
    admit_sources: Callable[[dict[str, Path]], None]


def _sample_indexes(count: int) -> tuple[int, ...]:
    return tuple(sorted({*range(min(5, count)), count - 1})) if count else ()


def observe_dcd(reader: Any, path: Path) -> DCDIdentity:
    """Read only first five and last frames; never hash the trajectory."""
    header = reader._file.header
    old_frame = reader.ts.frame
    try:
        times = tuple(
            RawFrameTime(frame=i, time_ps=float(reader[i].time))
            for i in _sample_indexes(len(reader))
        )
    finally:
        reader[old_frame]
    return DCDIdentity(
        path=str(path.resolve()),
        size_bytes=path.stat().st_size,
        atom_count=int(header["natoms"]),
        frame_count=len(reader),
        istart=int(header["istart"]),
        nsavc=int(header["nsavc"]),
        delta=float(header["delta"]),
        dt_ps=float(reader.dt),
        unit_cell=bool(header["is_periodic"]),
        remarks=header["remarks"],
        observed_times=times,
    )


@dataclass(frozen=True)
class _AuthoritativeTime:
    times: tuple[float, ...]
    exact_times_ps: tuple[str, ...]

    def __call__(self, ts: Any) -> Any:
        # Absolute indexed assignment, never an accumulated offset or rounding.
        ts.time = self.times[ts.frame]
        return ts


def verified_exact_times_ps(trajectory: Any) -> tuple[str, ...] | None:
    """Return the exact axis attached by verified NAMD admission, if present."""
    for transform in getattr(trajectory, "transformations", ()):
        if isinstance(transform, _AuthoritativeTime):
            return transform.exact_times_ps
    return None


def apply_namd_authority(
    universe: Any,
    psf: Path,
    dcd: Path,
    controls: NAMDControlPaths,
) -> None:
    """Validate everything before attaching explicit elements/time in memory."""
    require_namd_input_formats(psf, dcd)
    if getattr(universe.trajectory, "format", None) != "DCD":
        raise ValueError("NAMD authority requires a single DCD reader")
    if universe.trajectory.transformations:
        raise ValueError("Authority must be attached before trajectory transformations")
    if (
        Path(universe.filename).resolve() != psf.resolve()
        or Path(universe.trajectory.filename).resolve() != dcd.resolve()
    ):
        raise ValueError("Runtime source paths differ from authority inputs")
    if controls.native_system is not None:
        from mania.preprocessing.namd_native_control import reopen

        system = controls.native_system
        auth = system.namd_authority
        if auth is None or (psf, dcd, controls.elements, controls.time) != (
            system.topology,
            system.trajectories[0],
            auth.elements_path,
            auth.time_path,
        ):
            raise ValueError("Native runtime and configured control roles differ")
        _, native_elements, native_time = reopen(system, full=True)
        header = universe.trajectory._file.header
        actual = (
            len(universe.trajectory),
            len(universe.atoms),
            header["istart"],
            header["nsavc"],
            header["delta"],
        )
        h = native_time.header
        if actual != (h.frame_count, h.atom_count, h.istart, h.nsavc, h.delta_akma):
            raise ValueError("Actual open native reader differs from verified header")
        _attach_frame_only_elements(universe, native_elements)
        exact = native_time.scientific_times_ps
        universe.trajectory.add_transformations(
            _AuthoritativeTime(tuple(map(float, exact)), exact)
        )
        return
    elements = read_control(controls.elements, ElementControl)
    time = read_control(controls.time, TimeControl)
    lookup = validate_elements(elements, psf)
    times = validate_time(time, dcd)
    if observe_dcd(universe.trajectory, dcd) != time.dcd:
        raise ValueError("Stale DCD header/raw timing evidence")
    if (
        len(universe.atoms) != time.dcd.atom_count
        or dict(Counter(universe.atoms.types)) != elements.used_type_counts
    ):
        raise ValueError("Runtime PSF/DCD atom/type correspondence differs")
    assigned = [lookup[str(atom_type)] for atom_type in universe.atoms.types]
    existing = getattr(universe.atoms, "elements", None)
    if existing is not None and list(existing) != assigned:
        raise ValueError("Existing explicit elements conflict with NAMD control")
    if existing is None:
        universe.add_TopologyAttr("elements", assigned)
    universe.trajectory.add_transformations(
        _AuthoritativeTime(times, time.scientific_times_ps)
    )


def _unchanged_inputs(states: Mapping[Path, os.stat_result]) -> None:
    for path, before in states.items():
        after = safe_absolute(path).stat()
        if not os.path.samestat(before, after) or (
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        ) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise RunPreflightError(
                f"Frame-only binding changed during verification: {path.name}"
            )


@dataclass(frozen=True)
class FrameOnlyBindings:
    """The derivative, chemistry, and consumed files for one bound PSF/DCD pair."""

    order: DerivedTopologyRecord | SegmentedTopologyRecord
    elements: ElementControl
    sources: Mapping[str, SourceIdentity]
    _states: Mapping[Path, os.stat_result]
    _verified_coordinates: bool
    lineage: LineageRecord | None = None
    raw_dcd: InspectionDCD | None = None
    preparation: Preparation | None = None

    @property
    def paths(self) -> tuple[Path, ...]:
        return tuple(Path(source.path) for source in self.sources.values())

    def assert_unchanged(self) -> None:
        """Cheap same-run check, including the complete source inventory directories."""
        _unchanged_inputs(self._states)

    def assert_system(self, system: System) -> None:
        policy = system.namd_input
        if policy is None or any(
            Path(self.sources[role].path) != path
            for role, path in (
                ("derived_psf", system.topology),
                ("derived_dcd", system.trajectories[0]),
                ("derived_topology", policy.derived_topology_path),
                ("element_control", policy.elements_path),
            )
        ):
            raise RunPreflightError(
                "Frame-only binding refers to different source paths"
            )
        lineage_path = (
            policy.time.lineage_path
            if policy.time.kind == "verified_segments"
            else None
        )
        source = self.sources.get("lineage")
        if lineage_path != (Path(source.path) if source is not None else None):
            raise RunPreflightError("Derived binding refers to a different time policy")
        self.assert_unchanged()

    def parent_dcd_role(self, segment_id: str) -> str:
        if self.lineage is not None:
            for ordinal, segment in enumerate(self.lineage.segments, 1):
                if segment.segment_id == segment_id:
                    return f"parent_dcd_{ordinal:04d}"
        raise ValueError(f"Unknown bound NAMD source segment {segment_id!r}")

    def _attach_reopened(
        self,
        universe: Any,
        system: System,
    ) -> None:
        """Reapply chemistry to a new reader of an input already proven in this run."""
        if not self._verified_coordinates:
            raise RunPreflightError(
                "Frame-only runtime requires full coordinate verification"
            )
        self.assert_system(system)
        reader = universe.trajectory
        if (
            len(reader) != self.order.derived_frame_count
            or reader.n_atoms != self.order.derived_atom_count
            or len(universe.atoms) != self.order.derived_atom_count
        ):
            raise RunPreflightError(
                "Reopened DCD frame or atom counts differ from the bound input"
            )
        _attach_frame_only_elements(universe, self.elements)


def _bound_dcd_file(universe: Any, system: System, raw_type: type) -> Any:
    reader = universe.trajectory
    raw = reader._file
    if (
        getattr(reader, "format", None) != "DCD"
        or reader.transformations
        or Path(universe.filename) != system.topology
        or Path(reader.filename) != system.trajectories[0]
        or type(raw) is not raw_type
        or getattr(raw, "fname", None) != str(system.trajectories[0]).encode("utf-8")
    ):
        raise RunPreflightError(
            "Verification needs the untouched bound PSF and DCD reader"
        )
    return raw


def _attach_frame_only_elements(
    universe: Any, elements: ElementControl | NativeElements
) -> None:
    types = tuple(str(t) for t in universe.atoms.types)
    if dict(Counter(types)) != elements.used_type_counts:
        raise RunPreflightError(
            "Chemical evidence does not cover the exact loaded PSF types"
        )
    lookup = {entry.atom_type: entry.element for entry in elements.entries}
    assigned = [lookup[t] for t in types]
    existing = getattr(universe.atoms, "elements", None)
    if existing is None:
        universe.add_TopologyAttr("elements", assigned)
    elif list(existing) != assigned or universe._topology.elements.is_guessed:
        raise RunPreflightError(
            "Loaded PSF elements conflict with validated NAMD evidence"
        )


def _frame_only_bindings(
    system: System,
    universe: Any,
    *,
    verification: Literal["bounded", "bindings", "full"],
    excluded_paths: tuple[Path, ...],
    opened_states: Mapping[Path, os.stat_result] | None = None,
    target_reader: Any = None,
) -> FrameOnlyBindings:
    from mania.preprocessing.namd_authority import _ChemistryInputs, _inspect_elements
    from mania.preprocessing.namd_derived import (
        DerivedTopologyRecord,
        _reopen_segmented_topology,
        _verify_opened_derived_topology,
        check_derived_headers,
        read_derived_topology,
        recheck_derived_topology_bindings,
    )

    if system.preparation:
        from mania.preprocessing.namd_prepared import prepared_bindings

        try:
            return prepared_bindings(
                system,
                universe,
                full=verification == "full",
                excluded_paths=excluded_paths,
                opened_states=opened_states,
                target_reader=target_reader,
            )
        except (ValueError, OSError, ArithmeticError, RuntimeError, EOFError) as exc:
            raise RunPreflightError(f"Prepared segment chain: {exc}") from exc
    policy = system.namd_input
    if policy is None:
        raise RunPreflightError("Frame-only verification needs an explicit namd_input")
    psf, dcd = system.topology, system.trajectories[0]
    order_states: dict[Path, os.stat_result] = dict(opened_states or {})
    order_paths: dict[str, Path] = {}

    def admit(paths: dict[str, Path]) -> None:
        if policy.elements_path in paths.values():
            raise RunPreflightError("Element control aliases a different evidence role")
        require_input_files((*paths.values(), policy.elements_path, *excluded_paths))
        order_paths.update(paths)
        for path in paths.values():
            if path not in order_states:
                order_states[path] = path.stat()
        _unchanged_inputs(order_states)

    try:
        # A supplied control may only read text roles. Include all preparation
        # sources and unrelated configured inputs in its alias guard.
        order_options: _DerivedFileOptions = {
            "derived_psf": psf,
            "derived_dcd": dcd,
            "admit_sources": admit,
        }
        lineage = None
        order: DerivedTopologyRecord | SegmentedTopologyRecord
        if policy.time.kind == "verified_segments":
            order, lineage = _reopen_segmented_topology(
                policy.derived_topology_path,
                **order_options,
                lineage_path=policy.time.lineage_path,
                full=verification != "bounded",
                target_reader=target_reader,
            )
        elif verification == "full":
            assert target_reader is not None
            order = _verify_opened_derived_topology(
                policy.derived_topology_path,
                **order_options,
                target_reader=target_reader,
            )
        elif verification == "bindings":
            order = recheck_derived_topology_bindings(
                policy.derived_topology_path, **order_options
            )
        else:
            order = read_derived_topology(policy.derived_topology_path, **order_options)
            check_derived_headers(order)
        if len(universe.atoms) != order.derived_atom_count:
            raise ValueError(
                "Loaded PSF atom count differs from the verified extraction"
            )
        chemical_paths = _ChemistryInputs(
            path
            for path in (
                *order_paths.values(),
                *(
                    p
                    for p in excluded_paths
                    if p.suffix.lower() in (".dcd", ".xtc", ".trr")
                ),
            )
            if path != psf
        )
        chemistry, control = _inspect_elements(
            psf,
            None,
            required_sources=(),
            element_control=policy.elements_path,
            reviews=None,
            inputs=chemical_paths,
            source_root=order.source_root,
        )
        if not chemistry.verified or control is None:
            issues = "; ".join(
                f"{issue.cause} {issue.action}" for issue in chemistry.issues
            )
            raise ValueError(f"Invalid loaded-PSF element evidence: {issues}")
        _attach_frame_only_elements(universe, control)
        if isinstance(order, DerivedTopologyRecord):
            sources = {
                "parent_psf": order.parent_psf,
                "parent_dcd": order.parent_dcd,
                "derived_psf": order.derived_psf,
                "derived_dcd": order.derived_dcd,
                "atom_map": order.atom_map,
                "export": order.export,
                "parent_config": order.config,
                "parent_log": order.log,
            }
        else:
            assert lineage is not None
            sources = {**lineage.sources, "lineage": order.lineage}
        sources.update(
            derived_topology=source_identity(policy.derived_topology_path),
            element_control=source_identity(policy.elements_path),
        )
        sources.update(
            {
                f"force_field_{i:04d}": source
                for i, source in enumerate(control.sources, 1)
            }
        )
        require_input_files(
            (*excluded_paths, *(Path(source.path) for source in sources.values()))
        )
        raw_dcd = (
            _bound_raw_clock(universe.trajectory, dcd)
            if lineage is not None and verification == "full"
            else None
        )
        chemical_paths.recheck()
        _unchanged_inputs(order_states)
        states = {**chemical_paths.states, **order_states}
        return FrameOnlyBindings(
            order,
            control,
            MappingProxyType(sources),
            MappingProxyType(states),
            verification == "full",
            lineage,
            raw_dcd,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        label = "Frame-only" if system.frame_only else "Verified-segment"
        raise RunPreflightError(
            f"{label} NAMD evidence for {system.id}/{system.trajectory_id}: {exc}"
        ) from exc


def derived_attachment_paths(
    system: System, bindings: FrameOnlyBindings
) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """Admit optional prepared-coordinate bindings without reading trajectory data."""
    from mania.input_binding import InputBinding
    from mania.output_paths import require_bounded_authority_file
    from mania.preprocessing.run_execution import (
        _check_prepared_segment_sources,
        binding_path,
    )

    path = system.input_binding_path
    if path is None:
        return (), ()
    require_bounded_authority_file(path, system.trajectories)
    read_strict_json(path)
    binding = InputBinding.model_validate_json(path.read_bytes())
    if system.frame_only and any(
        f.role in {"raw_namd_time", "namd_time", "time_control"} for f in binding.files
    ):
        raise RunPreflightError("Frame-only inputs cannot supply a NAMD time control")
    files = {f.role: binding_path(path.parent, f.path) for f in binding.files}
    if not system.verified_segments:
        return tuple(files.values()), ()
    if files.keys() & {"namd_time", "time_control"}:
        raise RunPreflightError("Native time overrides conflict with verified_segments")
    if system.pbc.mode != "prepared":
        return tuple(files.values()), ()

    from mania.preprocessing.namd_authority import _ChemistryInputs

    roles = {
        "raw_trajectory",
        "prepared_trajectory",
        "preparation_evidence",
        "raw_namd_time",
        "raw_namd_elements",
    }
    if missing := roles - files.keys():
        raise RunPreflightError(
            "Prepared verified input lacks independent raw/prepared roles: "
            + ", ".join(sorted(missing))
        )
    if (
        files["prepared_trajectory"] != system.trajectories[0]
        or files["preparation_evidence"] != system.pbc.preparation_evidence_path
    ):
        raise RunPreflightError(
            "Prepared trajectory or preparation evidence differs from the configuration"
        )
    if (
        binding.preparation is None
        or binding.preparation.mode != "prepared"
        or not (
            binding.preparation.atom_order_preserved
            and binding.preparation.frame_order_preserved
        )
    ):
        raise RunPreflightError(
            "Independent preparation evidence must preserve atom and frame order"
        )
    trajectories = (files["raw_trajectory"], files["prepared_trajectory"])
    for role, source in files.items():
        if role not in {"raw_trajectory", "prepared_trajectory"}:
            require_bounded_authority_file(source, trajectories)
    time = read_control(files["raw_namd_time"], TimeControl)
    elements = read_control(files["raw_namd_elements"], ElementControl)
    root = Path(bindings.order.source_root)
    if Path(time.dcd.path) != files["raw_trajectory"]:
        raise RunPreflightError("Raw NAMD clock describes a different raw trajectory")
    nested = [
        Path(source.path)
        for source in (time.config, time.log, elements.psf, *elements.sources)
    ]
    directory = safe_absolute(Path(elements.source_directory))
    if not directory.is_relative_to(root) or any(
        not p.is_relative_to(root) for p in nested
    ):
        raise RunPreflightError("Raw NAMD authority escapes the source workspace")
    for item in nested:
        require_bounded_authority_file(item, trajectories)
    discovered = _ChemistryInputs(trajectories).toppar_files(directory)
    if set(discovered) != {Path(source.path) for source in elements.sources}:
        raise RunPreflightError("Raw element control force-field inventory differs")
    _check_prepared_segment_sources(system, binding, bindings, (), bounded=True)
    return require_input_files((*files.values(), *nested)), (directory,)


def _topology_for_frame_only(system: System) -> Any:
    if not system.derived_input:
        raise RunPreflightError("An explicit derived NAMD policy is required")
    require_input_files((system.topology, system.trajectories[0]))
    try:
        md = require_mdanalysis()
    except Exception as exc:
        raise RunPreflightError(str(exc)) from exc
    issues: list[InspectionIssue] = []
    _, universe = _inspect_psf(system.topology, md, issues)
    if universe is None:
        details = " ".join(f"{issue.cause} {issue.action}" for issue in issues)
        raise RunPreflightError(f"Cannot load explicit derived PSF. {details}")
    universe.filename = str(system.topology)
    return universe


def _configured_frame_only_input(
    system: System,
    *,
    verification: Literal["bounded", "bindings"],
    excluded_paths: tuple[Path, ...],
) -> tuple[Any, FrameOnlyBindings]:
    psf = require_input_file(system.topology)
    states = {psf: psf.stat()}
    universe = _topology_for_frame_only(system)
    bindings = _frame_only_bindings(
        system,
        universe,
        verification=verification,
        excluded_paths=excluded_paths,
        opened_states=states,
    )
    return universe, bindings


def bounded_frame_only_input(
    system: System,
    *,
    excluded_paths: tuple[Path, ...] = (),
) -> tuple[Any, FrameOnlyBindings]:
    """Check topology, DCD headers, source text and chemistry before XYZ replay."""
    return _configured_frame_only_input(
        system,
        verification="bounded",
        excluded_paths=excluded_paths,
    )


def check_frame_only_method_inputs(
    universe: Any,
    system: System,
    statuses: tuple[MethodStatus, ...],
    *,
    selected_count: int,
    sampling: ResolvedPhysicalTimeSamplingPlan | None = None,
    check_atoms: Callable[[MethodStatus, set[int]], None] | None = None,
) -> None:
    """Check topology-dependent prerequisites with no coordinate calculations."""
    from mania.preprocessing.run_execution import (
        _atomic_group,
        _default_protein,
        atom_keys,
        atomic_sample_ordinals,
        check_default_rmsf_ca,
    )
    from mania.preprocessing.trajectory_contacts import (
        PreprocessingContactDetectionOptions,
        _reviewed_hydrogen_discrepancy,
        _selected_contact_residue_items,
        build_atom_cache,
    )

    exceptions = import_module("MDAnalysis.exceptions")
    no_data = exceptions.NoDataError
    selection_error = exceptions.SelectionError

    def select(expression: str, minimum: int = 1) -> Any:
        try:
            atoms = universe.select_atoms(expression)
        except (no_data, AttributeError):
            if check_atoms is not None:
                raise ValueError(
                    "Prepared segment proof requires a static atom selection: "
                    f"{expression!r}"
                ) from None
            # Coordinate-dependent selections must be confirmed at runtime.
            if not hasattr(universe, "trajectory"):
                return None
            raise
        if len(atoms) < minimum:
            raise ValueError(
                f"Selection {expression!r} requires at least {minimum} atoms"
            )
        return atoms

    def atomic(expression: str, minimum: int = 1, default: bool = False) -> Any:
        if select(expression, minimum) is None:
            return None
        if default:
            return _default_protein(universe, system)
        return _atomic_group(universe, expression, system)

    def check_external(option: Any, fit: Any, evaluation: Any) -> None:
        if option.reference.kind != "external":
            return
        from mania.result_readers import read_external_inputs

        _, mapping = read_external_inputs(system, option, verify=False)
        for pairs, keys in (
            (mapping.fit_pairs, fit),
            (mapping.evaluation_pairs, evaluation),
        ):
            if keys is not None and tuple(p.source for p in pairs) != keys:
                raise ValueError(
                    "External atom mapping differs from the ordered selection"
                )

    requested_count = sampling.requested_sample_count if sampling else selected_count
    missing_ordinals = (
        {s.requested_sample_index for s in sampling.missing_samples}
        if sampling
        else set()
    )
    for status in statuses:
        if status.status != "planned":
            continue
        option: Any = status.effective_parameters
        method = status.method_id
        atoms: set[int] = set()
        try:
            if method in {"rmsf", "sasa"}:
                atomic_sample_ordinals(
                    method,
                    requested_count,
                    missing_ordinals,
                    option.frame_stride if method == "sasa" else 1,
                )
            if method == "contacts":
                contact_options = PreprocessingContactDetectionOptions(
                    contact_selection=option.selection,
                    atom_filter=option.atom_filter,
                    skip_resnames=option.skip_resnames,
                )
                residues, issue = _selected_contact_residue_items(
                    universe, contact_options
                )
                if issue is not None:
                    raise ValueError(issue.message)
                cache = build_atom_cache(residues, options=contact_options)
                eligible = tuple(entry for entry in cache if entry.contact_eligible)
                discrepancy = _reviewed_hydrogen_discrepancy(eligible)
                if discrepancy is not None:
                    raise ValueError(discrepancy.message)
                if check_atoms is not None:
                    # Typed measurements and backbone observations can consult
                    # atoms excluded by the generic distance filter.
                    atoms.update(
                        int(cast(Any, atom).index)
                        for entry in eligible
                        for atom in entry.all_atoms
                    )
                    if contact_options.contact_selection == "protein":
                        # The backbone path can consult all selected Cα atoms.
                        atoms.update(
                            int(cast(Any, atom).index)
                            for entry in cache
                            for atom in entry.all_atoms
                            if getattr(atom, "name", "") == "CA"
                        )
            elif method == "rg":
                group = select(option.selection)
                if group is not None and (
                    universe._topology.masses.is_guessed
                    or any(not isfinite(mass) or mass <= 0 for mass in group.masses)
                ):
                    raise ValueError(
                        "Rg selection requires finite positive topology masses"
                    )
                if check_atoms is not None:
                    atoms.update(map(int, group.indices))
            elif method == "rmsd":
                fit = select(option.fit_selection, 3)
                evaluation = select(option.evaluation_selection)
                if check_atoms is not None:
                    atoms.update(map(int, fit.indices))
                    atoms.update(map(int, evaluation.indices))
                check_external(
                    option,
                    atom_keys(fit, system.engine) if fit is not None else None,
                    atom_keys(evaluation, system.engine)
                    if evaluation is not None
                    else None,
                )
            elif method == "rmsf":
                fit_group = atomic(option.fit_selection, 3)
                evaluation_group = atomic(option.atom_selection)
                for expression, group in (
                    (option.fit_selection, fit_group),
                    (option.atom_selection, evaluation_group),
                ):
                    if group is not None:
                        check_default_rmsf_ca(universe, system, expression, group[1])
                        if check_atoms is not None:
                            atoms.update(map(int, group[0].indices))
                check_external(
                    option,
                    fit_group[1] if fit_group is not None else None,
                    evaluation_group[1] if evaluation_group is not None else None,
                )
            elif method == "sasa":
                from mania.preprocessing.trajectory_sasa_radii import radii_for

                target_group = atomic(
                    option.target_selection,
                    default=option.target_selection == "protein",
                )
                environment = (
                    atomic(option.environment_selection)
                    if "with_environment" in option.variants
                    else None
                )
                if (
                    target_group is not None
                    and environment is not None
                    and set(target_group[0].indices) & set(environment[0].indices)
                ):
                    raise ValueError("SASA target/environment selections overlap")
                for group in (target_group, environment):
                    if group is not None:
                        radii_for(
                            tuple(
                                a.element
                                for a in group[1]
                                if option.include_hydrogens or a.element != "H"
                            )
                        )
                        if check_atoms is not None:
                            atoms.update(
                                int(index)
                                for index, key in zip(
                                    group[0].indices, group[1], strict=True
                                )
                                if option.include_hydrogens or key.element != "H"
                            )
            elif check_atoms is not None and method in {
                "lipid_contacts",
                "glycan_contacts",
            }:
                from mania.preprocessing.molecular_partner_metadata_io import (
                    read_molecular_partner_metadata,
                )
                from mania.preprocessing.specialized_contact_execution import (
                    _partner_atoms,
                    _partner_catalog,
                )

                assert system.partners_path is not None
                metadata = read_molecular_partner_metadata(system.partners_path)
                topology, protein, catalog = _partner_catalog(universe, metadata)
                if catalog.partner_count:
                    atoms = _partner_atoms(topology, protein, catalog)
            if check_atoms is not None and atoms:
                check_atoms(status, atoms)
        except (ValueError, selection_error) as exc:
            label = (
                "Frame-only"
                if system.frame_only
                else "Verified-segment"
                if system.derived_input
                else "Native"
            )
            raise RunPreflightError(f"{label} {method}: {exc}") from exc


def recheck_frame_only_input(
    system: System,
    *,
    excluded_paths: tuple[Path, ...] = (),
    measured_methods: tuple[MethodStatus, ...] = (),
) -> FrameOnlyBindings:
    """Recheck sources for readback, including the complete verified segment proof."""
    if system.verified_segments:
        with open_frame_only_input(system, excluded_paths=excluded_paths) as (
            universe,
            bound,
        ):
            if system.preparation is not None and measured_methods:
                from mania.preprocessing.namd_prepared import check_method_geometry

                check_method_geometry(universe, system, bound, measured_methods)
            return bound
    _, bindings = _configured_frame_only_input(
        system,
        verification="bindings",
        excluded_paths=excluded_paths,
    )
    return bindings


def _load_frame_only_input(
    system: System,
    *,
    excluded_paths: tuple[Path, ...] = (),
    bindings: FrameOnlyBindings | None = None,
) -> tuple[Any, FrameOnlyBindings]:
    """Verify the opened reader and transfer ownership to the caller."""
    paths = require_input_files((system.topology, system.trajectories[0]))
    opened_states = {path: path.stat() for path in paths}
    universe = _topology_for_frame_only(system)
    md = require_mdanalysis()
    with ExitStack() as cleanup:
        reader = _new_dcd_reader(md.coordinates.DCD.DCDReader, system.trajectories[0])
        cleanup.callback(reader.close)
        universe.trajectory = reader
        raw = _bound_dcd_file(universe, system, md.lib.formats.libdcd.DCDFile)
        cleanup.callback(raw.close)
        _unchanged_inputs(opened_states)
        if bindings is None or system.preparation:
            bindings = _frame_only_bindings(
                system,
                universe,
                verification="full",
                excluded_paths=excluded_paths,
                opened_states=opened_states,
                target_reader=raw,
            )
        else:
            bindings._attach_reopened(universe, system)
        _unchanged_inputs(opened_states)
        if universe.trajectory is not reader or reader._file is not raw:
            raise RunPreflightError("Bound DCD reader changed during verification")
        if bindings.lineage is not None:
            exact = tuple(row.time_ps for row in bindings.lineage.frames)
            times = tuple(map(float, exact))
            if not all(map(isfinite, times)) or any(b <= a for a, b in pairwise(times)):
                raise RunPreflightError(
                    "Verified times cannot be represented distinctly at runtime"
                )
            reader.add_transformations(_AuthoritativeTime(times, exact))
        cleanup.pop_all()
    return universe, bindings


@contextmanager
def open_frame_only_input(
    system: System,
    *,
    excluded_paths: tuple[Path, ...] = (),
    bindings: FrameOnlyBindings | None = None,
) -> Iterator[tuple[Any, FrameOnlyBindings]]:
    """Own the actual DCD reader across binding checks and scientific consumers."""
    universe, bindings = _load_frame_only_input(
        system, excluded_paths=excluded_paths, bindings=bindings
    )
    reader = universe.trajectory
    try:
        yield universe, bindings
    finally:
        reader.close()


# Diagnostic records describe partial observations. Native DCDIdentity intentionally
# retains its stronger rules for physical clocks, including remarks and sample count.
_Count = Annotated[int, Field(ge=0)]
_Finite = Annotated[float, Field(allow_inf_nan=False)]
_Severity = Literal["error", "warning", "info"]
_State = Literal[
    "verified",
    "readable",
    "unverified",
    "blocked",
    "deferred",
    "invalid",
    "unknown",
    "local_only",
    "unavailable",
    "missing",
    "stale",
    "inconsistent",
]


class InspectionIssue(AuthorityModel):
    code: str
    role: str
    locator: str
    severity: _Severity
    cause: str
    action: str


class InspectionPSF(AuthorityModel):
    role: Literal["psf"] = "psf"
    locator: Literal["psf"] = "psf"
    format: Literal["PSF"] | None = None
    variant: str | None = None
    reader: str | None = None
    reader_version: str | None = None
    atom_count: _Count | None = None
    used_type_counts: dict[str, _Count] = Field(default_factory=dict)


class InspectionHeader(AuthorityModel):
    natoms: _Count
    istart: int
    nsavc: int
    delta: _Finite | None
    is_periodic: bool
    remarks: str


class InspectionDCD(AuthorityModel):
    role: Literal["dcd"] = "dcd"
    locator: Literal["dcd"] = "dcd"
    format: Literal["DCD"] | None = None
    reader: str | None = None
    reader_version: str | None = None
    size_bytes: _Count | None = None
    atom_count: _Count | None = None
    frame_count: _Count | None = None
    raw_header: InspectionHeader | None = None
    reader_dt_ps: _Finite | None = None
    reader_times: tuple[RawFrameTime, ...] = ()
    reader_time_authority: Literal["diagnostic_only"] = "diagnostic_only"


class InspectionSelection(AuthorityModel):
    expression: str
    atom_count: _Count | None
    count_matches_dcd: bool | None
    reason: str


class InspectionAssessment(AuthorityModel):
    status: _State
    reason: str


class InspectionTime(InspectionAssessment):
    first_ps: _Finite | None = None
    last_ps: _Finite | None = None


class InspectionType(AuthorityModel):
    atom_type: str
    count: _Count
    status: str
    element: str | None


class InspectionChemistry(InspectionAssessment):
    used_type_counts: dict[str, _Count]
    types: tuple[InspectionType, ...]


class InputInspection(AuthorityModel):
    """One read-only diagnostic record shared by Python, text and JSON consumers."""

    schema_version: Literal["mania.input_inspection.v1"]
    engine: Literal["namd"] = "namd"
    outcome: Literal["complete", "partial", "failed", "cancelled"]
    exit_code: Literal[0, 2, 130]
    run_readiness: Literal["blocked", "requires_preflight"]
    psf: InspectionPSF
    dcd: InspectionDCD
    selections: tuple[InspectionSelection, ...]
    topology: InspectionAssessment
    coordinate_order: InspectionAssessment
    chemistry: InspectionChemistry
    frame_lineage: InspectionAssessment
    physical_time: InspectionTime
    pbc: InspectionAssessment
    issues: tuple[InspectionIssue, ...]
    methods: tuple[InspectionMethod, ...]

    @field_validator("exit_code", mode="before")
    @classmethod
    def _integer_exit_code(cls, value: Any) -> int:
        if type(value) is not int:
            raise ValueError("Inspection exit code must be an integer")
        return value

    @model_validator(mode="after")
    def _consistent_observations(self) -> Self:
        codes = {"complete": 0, "partial": 2, "failed": 2, "cancelled": 130}
        if self.exit_code != codes[self.outcome]:
            raise ValueError("Inspection exit code disagrees with its outcome")
        atoms = self.psf.atom_count
        raw = self.dcd.raw_header
        if raw is not None and raw.natoms != self.dcd.atom_count:
            raise ValueError("DCD atom count disagrees with its observed header")
        observed = atoms is not None or raw is not None
        if observed != (self.outcome in ("partial", "complete")):
            raise ValueError("Inspection outcome disagrees with the available inputs")
        dcd_readable = (
            raw is not None
            and raw.delta is not None
            and self.dcd.reader_dt_ps is not None
            and self.dcd.frame_count is not None
            and self.dcd.frame_count > 0
            and tuple(row.frame for row in self.dcd.reader_times)
            == _sample_indexes(self.dcd.frame_count)
        )
        # A count mismatch is diagnosed after both inputs have been read.
        dcd_error = any(
            i.role == "dcd"
            and i.severity == "error"
            and i.code != "atom_count_mismatch"
            for i in self.issues
        )
        if (self.outcome == "complete") != (
            bool(atoms) and dcd_readable and not dcd_error
        ):
            raise ValueError("Inspection outcome disagrees with input readability")
        if self.topology.status in ("readable", "verified") and not atoms:
            raise ValueError("A topology claim requires an observed PSF population")
        order = self.coordinate_order.status == "verified"
        if order and (
            self.outcome != "complete"
            or atoms != self.dcd.atom_count
            or self.topology.status not in ("readable", "verified")
        ):
            raise ValueError("Verified order requires a readable matching PSF/DCD pair")
        chemistry = self.chemistry.status == "verified"
        if chemistry and (
            not atoms
            or sum(self.psf.used_type_counts.values()) != atoms
            or self.chemistry.used_type_counts != self.psf.used_type_counts
            or {row.atom_type: row.count for row in self.chemistry.types}
            != self.psf.used_type_counts
            or any(
                row.status not in ("direct", "reviewed") or not row.element
                for row in self.chemistry.types
            )
        ):
            raise ValueError(
                "Verified chemistry requires assignments for the PSF types"
            )
        clock = self.physical_time.status == "verified"
        if clock and (
            not dcd_readable
            or self.physical_time.first_ps is None
            or self.physical_time.last_ps is None
        ):
            raise ValueError("Verified time requires DCD observations and time bounds")
        if self.frame_lineage.status == "verified" and not (
            clock or (order and self.topology.status == "verified")
        ):
            raise ValueError(
                "Verified lineage requires native time or a verified extraction"
            )
        if self.pbc.status == "verified":
            raise ValueError(
                "Input inspection cannot establish physical PBC suitability"
            )
        if self.run_readiness == "requires_preflight" and (
            not (order and clock and chemistry)
            or self.topology.status != "readable"
            or self.frame_lineage.status != "verified"
            or not self.methods
            or any(row.blockers for row in self.methods)
            or any(
                i.code
                in (
                    "element_control_missing",
                    "native_source_format",
                    "derived_execution_unavailable",
                )
                for i in self.issues
            )
        ):
            raise ValueError(
                "Preflight readiness requires native evidence and unblocked methods"
            )
        return self

    @classmethod
    def cancelled(cls) -> Self:
        """An interrupted caller has no finalized observations to report."""
        reason = "Inspection was interrupted before a report was finalized."
        unchecked = InspectionAssessment(status="unverified", reason=reason)
        return cls(
            schema_version="mania.input_inspection.v1",
            outcome="cancelled",
            exit_code=130,
            run_readiness="blocked",
            psf=InspectionPSF(),
            dcd=InspectionDCD(),
            selections=(),
            topology=unchecked,
            coordinate_order=unchecked,
            frame_lineage=unchecked,
            pbc=unchecked,
            chemistry=InspectionChemistry(
                status="unverified", reason=reason, used_type_counts={}, types=()
            ),
            physical_time=InspectionTime(status="unknown", reason=reason),
            issues=(
                InspectionIssue(
                    code="inspection_cancelled",
                    role="inspection",
                    locator="inspection",
                    severity="warning",
                    cause=reason,
                    action="Repeat the inspection to collect evidence.",
                ),
            ),
            methods=(),
        )


class ConfiguredDerivative(AuthorityModel):
    identity: InputIdentity
    clock_policy: Literal["frame_only", "verified_segments"]
    coordinate_proof: Literal["deferred", "verified"]
    raw_dcd: InspectionDCD


class ConfiguredInputInspection(AuthorityModel):
    """Bounded plan or explicit full source verification for derived NAMD inputs."""

    schema_version: Literal["mania.input_inspection.v2"] = "mania.input_inspection.v2"
    verification: Literal["bounded", "full"]
    outcome: Literal["admitted", "blocked", "cancelled"]
    plan: RunPlan | None
    inputs: tuple[ConfiguredDerivative, ...] = ()
    diagnostic: str | None

    @model_validator(mode="after")
    def _checks(self) -> Self:
        if self.outcome == "admitted":
            if (
                self.plan is None
                or self.diagnostic is not None
                or not any(
                    s.derived_input for s in self.plan.effective_parameters.systems
                )
            ):
                raise ValueError(
                    "An admitted inspection requires a configured derived-input plan"
                )
            derived = tuple(
                s for s in self.plan.effective_parameters.systems if s.derived_input
            )
            rosters = {
                entry.input_identity: entry.available_frames
                for entry in (
                    *(self.plan.frame_only_inputs or ()),
                    *(self.plan.verified_segment_inputs or ()),
                )
            }
            for system, item in zip(derived, self.inputs, strict=True):
                if (
                    item.identity != system.identity(self.plan.project)
                    or system.namd_input is None
                    or item.clock_policy != system.namd_input.time.kind
                    or item.coordinate_proof
                    != ("verified" if self.verification == "full" else "deferred")
                    or item.raw_dcd.raw_header is None
                    or item.raw_dcd.frame_count != rosters.get(item.identity)
                ):
                    raise ValueError(
                        "Configured proof or raw DCD differs from the planned input"
                    )
        elif self.inputs or self.plan is not None or not self.diagnostic:
            raise ValueError("An unsuccessful inspection requires a diagnostic")
        return self


class NativeInputInspection(AuthorityModel):
    schema_version: Literal["mania.input_inspection.v3"] = "mania.input_inspection.v3"
    verification: Literal["bounded"] = "bounded"
    outcome: Literal["admitted", "blocked", "cancelled"]
    plan: RunPlan | None
    diagnostic: str | None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.outcome == "admitted":
            if (
                self.plan is None
                or self.plan.native_preparation is None
                or self.diagnostic is not None
            ):
                raise ValueError("Admitted native inspection requires its v4 plan")
        elif self.plan is not None or not self.diagnostic:
            raise ValueError("Blocked native inspection requires a diagnostic")
        return self


class ConditionalInspection(AuthorityModel):
    schema_version: Literal["mania.input_inspection.v4"] = "mania.input_inspection.v4"
    verification: Literal["bounded", "full"]
    outcome: Literal["admitted", "blocked", "cancelled"]
    plan: RunPlan | None
    diagnostic: str | None
    eligibility: tuple[dict[str, str], ...] = ()

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.outcome == "admitted":
            if (
                self.plan is None
                or self.plan.conditional is None
                or self.diagnostic is not None
            ):
                raise ValueError("Missing conditional scope")
            from mania.preprocessing.namd_reconstruction import READY_REASON

            checks = self.plan.conditional["eligibility"]
            if self.verification == "full":
                checks = [
                    {
                        **row,
                        "state": "eligible",
                        "reason": READY_REASON,
                    }
                    for row in checks
                ]
            if list(self.eligibility) != checks:
                raise ValueError("Conditional inspection does not match planning scope")
        elif self.plan is not None or not self.diagnostic or self.eligibility:
            raise ValueError("Invalid blocked inspection")
        return self


def inspect_configured_inputs(
    config: RunConfig | Path, *, verify_derived: bool = False
) -> ConfiguredInputInspection | NativeInputInspection | ConditionalInspection:
    """Apply the controller's planner, optionally checking every derived XYZ slot."""
    from mania.run_config import CONDITIONAL_CONFIGS
    from mania.run_config_io import load_run_config
    from mania.run_plan import build_run_plan

    verification: Literal["bounded", "full"] = "full" if verify_derived else "bounded"
    try:
        bound = load_run_config(config) if isinstance(config, Path) else config
        if bound.schema_version in CONDITIONAL_CONFIGS:
            from mania.preprocessing.namd_reconstruction import verify

            try:
                plan = build_run_plan(bound)
                assert plan.conditional
                rows = plan.conditional["eligibility"]
                if verify_derived:
                    verified = verify(plan.effective_parameters, plan.methods)
                    verified.universe.trajectory.close()
                    rows = [d.model_dump() for d in verified.eligibility]
                return ConditionalInspection(
                    verification=verification,
                    outcome="admitted",
                    plan=plan,
                    diagnostic=None,
                    eligibility=tuple(rows),
                )
            except KeyboardInterrupt:
                return ConditionalInspection(
                    verification=verification,
                    outcome="cancelled",
                    plan=None,
                    diagnostic="Inspection cancelled",
                )
            except (ValueError, OSError) as exc:
                return ConditionalInspection(
                    verification=verification,
                    outcome="blocked",
                    plan=None,
                    diagnostic=str(exc),
                )
        if bound.schema_version == "mania.run_config.v3":
            try:
                if verify_derived:
                    raise ValueError(
                        "Use prepare-native revalidate for a native full verification"
                    )
                return NativeInputInspection(
                    outcome="admitted", plan=build_run_plan(bound), diagnostic=None
                )
            except KeyboardInterrupt:
                return NativeInputInspection(
                    outcome="cancelled", plan=None, diagnostic="Inspection cancelled"
                )
            except (ValueError, OSError) as exc:
                return NativeInputInspection(
                    outcome="blocked", plan=None, diagnostic=str(exc)
                )
        if not any(system.derived_input for system in bound.systems):
            raise ValueError(
                "Configured NAMD inspection requires an explicit derived input"
            )
        plan = build_run_plan(bound)
        inputs = []
        for system in bound.systems:
            if system.namd_input is None:
                continue
            raw = None
            if verify_derived:
                with open_frame_only_input(
                    system,
                    excluded_paths=tuple(
                        p for p in plan._frame_only_source_paths if p.is_file()
                    ),
                ) as (universe, bindings):
                    if system.preparation is not None:
                        from mania.preprocessing.namd_prepared import (
                            check_method_geometry,
                        )

                        check_method_geometry(universe, system, bindings, plan.methods)
                    raw = bindings.raw_dcd
            if raw is None:
                issues: list[InspectionIssue] = []
                raw = _inspect_dcd(system.trajectories[0], require_mdanalysis(), issues)
                if issues and raw.raw_header is None:
                    raise ValueError(issues[0].cause)
            inputs.append(
                ConfiguredDerivative(
                    identity=system.identity(bound.project),
                    clock_policy=system.namd_input.time.kind,
                    coordinate_proof="verified" if verify_derived else "deferred",
                    raw_dcd=raw,
                )
            )
        return ConfiguredInputInspection(
            outcome="admitted",
            verification=verification,
            plan=plan,
            diagnostic=None,
            inputs=tuple(inputs),
        )
    except KeyboardInterrupt:
        return ConfiguredInputInspection(
            outcome="cancelled",
            verification=verification,
            plan=None,
            diagnostic="Inspection cancelled",
        )
    except (ValueError, OSError) as exc:
        return ConfiguredInputInspection(
            outcome="blocked", verification=verification, plan=None, diagnostic=str(exc)
        )


def read_input_inspection(
    path: Path,
) -> (
    InputInspection
    | ConfiguredInputInspection
    | NativeInputInspection
    | ConditionalInspection
):
    """Read a saved strict JSON diagnostic. This does not reverify source inputs."""
    payload = read_strict_json(_safe_file(path, text_role=True))
    if (
        isinstance(payload, dict)
        and payload.get("schema_version") == "mania.input_inspection.v4"
    ):
        return ConditionalInspection.model_validate_json(
            json.dumps(payload, allow_nan=False)
        )
    if (
        isinstance(payload, dict)
        and payload.get("schema_version") == "mania.input_inspection.v3"
    ):
        if "verification" not in payload:
            raise ValueError(
                "Native inspection requires an explicit verification scope"
            )
        return NativeInputInspection.model_validate_json(
            json.dumps(payload, allow_nan=False)
        )
    model = (
        ConfiguredInputInspection
        if isinstance(payload, dict)
        and (payload.get("schema_version") == "mania.input_inspection.v2")
        else InputInspection
    )
    return model.model_validate_json(json.dumps(payload, allow_nan=False))


def _issue(
    issues: list[InspectionIssue],
    code: str,
    role: str,
    cause: str,
    action: str,
    *,
    locator: str | None = None,
    severity: _Severity = "error",
) -> None:
    issues.append(
        InspectionIssue(
            code=code,
            role=role,
            locator=locator or role,
            severity=severity,
            cause=cause,
            action=action,
        )
    )


class _InputFault(ValueError):
    def __init__(self, kind: str, reason: str):
        super().__init__(reason)
        self.kind = kind


def _safe_file(
    value: Path, excluded: tuple[Path, ...] = (), *, text_role: bool = False
) -> Path:
    """Admit before opening, including hard-link aliases of trajectory roles."""
    try:
        path = require_input_file(_path(value).absolute())
    except ValueError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            raise _InputFault("missing", "The declared file is missing.") from exc
        raise _InputFault(
            "unsafe", "The path is unsafe, inaccessible or not a regular file."
        ) from exc
    own = path.stat()
    for other in excluded:
        try:
            stat = Path(other).stat()
        except OSError:
            continue
        if (own.st_dev, own.st_ino) == (stat.st_dev, stat.st_ino):
            raise _InputFault("alias", "The file aliases a different input role.")
    if text_role:
        # A renamed trajectory can otherwise turn a text/control parser into a
        # complete binary read.
        with path.open("rb") as stream:
            kind = _authority_prefix_kind(stream.read(8))
        if path.suffix.lower() == ".dcd" or kind is not None:
            raise _InputFault(
                "alias", "A trajectory was supplied for a text evidence role."
            )
    return path


def _admit(
    value: Path,
    role: str,
    issues: list[InspectionIssue],
    *,
    excluded: tuple[Path, ...] = (),
    locator: str | None = None,
    text_role: bool = False,
) -> Path | None:
    try:
        return _safe_file(value, excluded, text_role=text_role)
    except _InputFault as exc:
        _issue(
            issues,
            f"{role}_{exc.kind}",
            role,
            str(exc),
            "Supply a separate readable regular file for this role.",
            locator=locator,
        )
    except OSError:
        _issue(
            issues,
            f"{role}_unreadable",
            role,
            "The input could not be opened.",
            "Check the file and its read permissions.",
            locator=locator,
        )
    return None


def _qualified(cls: type[Any]) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def _inspect_psf(
    path: Path, md: Any, issues: list[InspectionIssue]
) -> tuple[InspectionPSF, Any]:
    try:
        cls = md.topology.PSFParser.PSFParser
        base = dict(reader=_qualified(cls), reader_version=md.__version__)
    except (AttributeError, ImportError):
        _issue(
            issues,
            "psf_reader_unavailable",
            "psf",
            "The MDAnalysis PSF parser is unavailable.",
            "Check the approved MDAnalysis installation.",
        )
        return InspectionPSF(), None
    try:
        with path.open("rb") as stream:
            if stream.read(3) != b"PSF":
                raise ValueError("Missing PSF signature")
        # Name the stream by its role. Parser diagnostics must not print private
        # paths or arbitrary text embedded in a malformed first line.
        with path.open(encoding="utf-8") as source:
            with md.lib.util.NamedStream(source, "topology.psf", close=False) as stream:
                parser = cls(stream)
                topology = parser.parse()
        # A topology-only Universe supports topology selections with no fake
        # coordinates, trajectory reader, default types, or element guesses.
        universe = md.Universe(topology, to_guess=())
        counts = dict(sorted(Counter(str(t) for t in universe.atoms.types).items()))
        if not counts:
            raise ValueError("Empty PSF population")
        return InspectionPSF(
            **base,
            format="PSF",
            variant=parser._format,
            atom_count=len(universe.atoms),
            used_type_counts=counts,
        ), universe
    except Exception:
        _issue(
            issues,
            "psf_unreadable",
            "psf",
            "The PSF reader could not parse the topology and atom types.",
            "Check the PSF header and topology sections, or re-export the PSF.",
        )
        return InspectionPSF(**base), None


def _new_dcd_reader(cls: Any, path: Path) -> Any:
    # DCDReader acquires its file before constructing the first Timestep. Own the
    # instance before __init__ so an exception or cancellation closes that file
    # even when an exception traceback or a caller keeps the reader alive.
    reader = cls.__new__(cls)
    # MDAnalysis 2.x also calls close() from its finalizer after a failed open.
    reader._auxs = {}
    reader._file = ExitStack()
    try:
        cls.__init__(reader, str(path))
    except BaseException:
        reader.close()
        raise
    return reader


@contextmanager
def _managed_dcd(cls: Any, path: Path) -> Iterator[Any]:
    reader = _new_dcd_reader(cls, path)
    try:
        yield reader
    finally:
        reader.close()


def _inspection_header(fields: Mapping[str, Any]) -> InspectionHeader:
    delta = float(fields["delta"])
    return InspectionHeader(
        natoms=int(fields["natoms"]),
        istart=int(fields["istart"]),
        nsavc=int(fields["nsavc"]),
        delta=delta if isfinite(delta) else None,
        is_periodic=bool(fields["is_periodic"]),
        remarks=fields["remarks"],
    )


def _bound_raw_clock(reader: Any, path: Path) -> InspectionDCD:
    """Retain diagnostic values from the actual reader before attaching authority."""
    md = require_mdanalysis()
    header = _inspection_header(reader._file.header)
    dt = float(reader.dt)
    saved = reader.ts.frame
    observed = []
    try:
        for index in _sample_indexes(len(reader)):
            value = float(reader[index].time)
            if isfinite(value):
                observed.append(RawFrameTime(frame=index, time_ps=value))
    finally:
        reader[saved]
    return InspectionDCD(
        format="DCD",
        reader=_qualified(type(reader)),
        reader_version=md.__version__,
        size_bytes=path.stat().st_size,
        atom_count=header.natoms,
        frame_count=len(reader),
        raw_header=header,
        reader_dt_ps=dt if isfinite(dt) else None,
        reader_times=tuple(observed),
    )


def _inspect_dcd(path: Path, md: Any, issues: list[InspectionIssue]) -> InspectionDCD:
    try:
        raw_reader = md.lib.formats.libdcd.DCDFile
        base: dict[str, Any] = dict(
            reader=_qualified(raw_reader), reader_version=md.__version__
        )
    except (AttributeError, ImportError):
        _issue(
            issues,
            "dcd_reader_unavailable",
            "dcd",
            "The low-level MDAnalysis DCD reader is unavailable.",
            "Check the approved MDAnalysis installation.",
        )
        return InspectionDCD()
    samples = []
    try:
        base["size_bytes"] = path.stat().st_size
        # Preserve readable header/counts even if the Timestep constructor fails.
        with raw_reader(str(path)) as raw:
            header = _inspection_header(raw.header)
            base.update(
                format="DCD",
                atom_count=header.natoms,
                frame_count=len(raw),
                raw_header=header,
            )
        if header.delta is None:
            _issue(
                issues,
                "dcd_invalid_delta",
                "dcd",
                "The DCD header time step (delta) is nonfinite.",
                "Check the header against the original trajectory and production log.",
                locator="dcd.header.delta",
            )
            return InspectionDCD(**base)
        try:
            cls = md.coordinates.DCD.DCDReader
            base["reader"] = _qualified(cls)
        except (AttributeError, ImportError):
            _issue(
                issues,
                "dcd_reader_unavailable",
                "dcd",
                "The MDAnalysis frame-time reader is unavailable.",
                "Check the approved MDAnalysis installation.",
            )
            return InspectionDCD(**base)
        with _managed_dcd(cls, path) as reader:
            dt = float(reader.dt)
            if not isfinite(dt) or not len(reader):
                raise ValueError("Invalid reader clock or missing frames")
            base["reader_dt_ps"] = dt
            for index in _sample_indexes(len(reader)):
                try:
                    samples.append(
                        RawFrameTime(frame=index, time_ps=float(reader[index].time))
                    )
                except Exception:
                    _issue(
                        issues,
                        "dcd_frame_unreadable",
                        "dcd",
                        "The sampled frame or its reader time could not be read.",
                        "Check this frame in the original trajectory for truncation.",
                        locator=f"dcd.frame[{index}]",
                    )
    except Exception:
        _issue(
            issues,
            "dcd_unreadable",
            "dcd",
            "The DCD reader failed to parse the header or initialize frame access.",
            "Check the DCD format, header, frame records and read permissions.",
        )
    return InspectionDCD(**base, reader_times=tuple(samples))


def _selections(
    expressions: tuple[str, ...],
    universe: Any,
    dcd_count: int | None,
    issues: list[InspectionIssue],
) -> tuple[InspectionSelection, ...]:
    result = []
    for index, expression in enumerate(expressions):
        count = None
        if universe is None:
            reason = "The PSF atom population was unavailable."
        else:
            try:
                count = len(universe.select_atoms(expression))
            except Exception:
                reason = "Unavailable for this topology and its supplied attributes."
                _issue(
                    issues,
                    "selection_unavailable",
                    "selection",
                    reason,
                    "Supply a topology selection and its required attributes.",
                    locator=f"selection[{index}]",
                    severity="warning",
                )
            else:
                if count == 0:
                    reason = "The expression selected no PSF atoms."
                elif dcd_count is None:
                    reason = "The DCD atom count was unavailable for comparison."
                elif count == dcd_count:
                    reason = "Counts agree. Slot order needs separate evidence."
                else:
                    reason = "The PSF selection and DCD atom counts differ."
        match = (
            count == dcd_count if count is not None and dcd_count is not None else None
        )
        result.append(
            InspectionSelection(
                expression=expression,
                atom_count=count,
                count_matches_dcd=match,
                reason=reason,
            )
        )
    return tuple(result)


def _chemical_assessment(
    psf: Path | None,
    observed: InspectionPSF,
    universe: Any,
    *,
    source_directory: Path | None,
    source_root: Path | None,
    required_sources: tuple[Path, ...],
    element_control: Path | None,
    reviews: Path | None,
    excluded: tuple[Path, ...],
    issues: list[InspectionIssue],
) -> InspectionChemistry:
    from mania.preprocessing.namd_authority import inspect_chemistry

    counts = observed.used_type_counts
    if psf is None or universe is None:
        return InspectionChemistry(
            status="unavailable",
            reason="The PSF atom population was unavailable.",
            used_type_counts=counts,
            types=(),
        )
    coverage = inspect_chemistry(
        psf,
        source_directory,
        required_sources=required_sources,
        element_control=element_control,
        reviews=reviews,
        excluded_paths=excluded,
        source_root=source_root,
    )
    for issue in coverage.issues:
        _issue(
            issues,
            issue.code,
            issue.role,
            issue.cause,
            issue.action,
            locator=issue.locator,
        )
    types = tuple(
        InspectionType(
            atom_type=t.atom_type, count=t.count, status=t.status, element=t.element
        )
        for t in coverage.types
    )
    status: _State
    if coverage.used_type_counts != counts:
        _issue(
            issues,
            "chemistry_population_mismatch",
            "psf",
            "The source and loaded PSF type populations disagree.",
            "Check the PSF type fields and supply a control for the actual loaded PSF.",
        )
        status, reason = (
            "invalid",
            "Chemical evidence does not cover the loaded PSF population.",
        )
    elif coverage.verified:
        elements = {t.atom_type: t.element for t in types}
        universe.add_TopologyAttr(
            "elements", [elements[str(t)] for t in universe.atoms.types]
        )
        status, reason = (
            "verified",
            "All exact loaded PSF types have validated element assignments.",
        )
    elif (
        element_control is not None
        or source_directory is not None
        or required_sources
        or reviews is not None
    ):
        status, reason = (
            "invalid",
            "The supplied evidence did not establish all loaded PSF elements.",
        )
    else:
        status, reason = (
            "unverified",
            "No source-bound element authority was supplied for the loaded PSF.",
        )
    return InspectionChemistry(
        status=status,
        reason=reason,
        used_type_counts=coverage.used_type_counts,
        types=types,
    )


def _observed_native_identity(item: InspectionDCD, path: Path) -> DCDIdentity:
    raw = item.raw_header
    if (
        raw is None
        or raw.delta is None
        or item.size_bytes is None
        or item.atom_count is None
        or item.frame_count is None
        or item.reader_dt_ps is None
    ):
        raise ValueError("DCD header unavailable")
    return DCDIdentity(
        path=str(path),
        size_bytes=item.size_bytes,
        atom_count=item.atom_count,
        frame_count=item.frame_count,
        istart=raw.istart,
        nsavc=raw.nsavc,
        delta=raw.delta,
        dt_ps=item.reader_dt_ps,
        unit_cell=raw.is_periodic,
        remarks=raw.remarks,
        observed_times=item.reader_times,
    )


def _time_error(exc: Exception, issues: list[InspectionIssue], role: str) -> None:
    # The validators' exception text may embed absolute filenames or raw JSON.
    # Only recognized scientific causes enter the portable inspection record.
    message = str(exc)
    code, cause = (
        "time_evidence_invalid",
        "The supplied native v1 evidence is invalid or unreadable.",
    )
    action = "Check the original config, complete log, exact DCD and native v1 control."
    locator = None
    if isinstance(exc, _InputFault):
        code, cause = "time_source_" + exc.kind, message
    elif message.startswith("Stale source identity/hash"):
        code, cause = (
            "time_source_stale",
            "A current config or log differs from its bound source identity.",
        )
    elif isinstance(exc, LegacyConfigError):
        code, role, cause = "config_unsupported", "config", message
        if exc.line is not None:
            locator = f"config:{exc.line}"
        if isinstance(exc, LegacyTerminalCommentError):
            cause, action = exc.reason, exc.action
        elif exc.explicit_start:
            locator = "config.firsttimestep"
            action = (
                "Supply independent native v1 evidence with an explicit initial step, "
                "or evaluate the original inputs with mania prepare-native."
            )
    elif message.startswith(("Missing/duplicate/irregular", "Unparsed coordinate")):
        code, role, cause = (
            "write_history_incomplete",
            "log",
            "Coordinate writes are missing, ambiguous or differ from the DCD count.",
        )
    elif message.startswith(("Config/log disagree", "Config/log source linkage")):
        code, role, cause = (
            "config_log_mismatch",
            "log",
            "Config and log disagree on the production or its outputs.",
        )
    elif message.startswith(
        ("Wrong DCD binding", "DCD header/config/log linkage", "DCD header differs")
    ):
        code, cause = (
            "time_dcd_mismatch",
            "The control differs from the current DCD or its diagnostic samples.",
        )
    elif message.startswith("Time control differs"):
        code, cause = (
            "time_derivation_mismatch",
            "The control's reported times differ from the config/log derivation.",
        )
    _issue(issues, code, role, cause, action, locator=locator)


def _config_links(
    conf: Path,
    values: dict[str, str],
    psf: Path | None,
    dcd: Path | None,
    issues: list[InspectionIssue],
) -> tuple[bool, bool]:
    # Native structure and dcdfile refer to this run's input/output. Bare name
    # equality cannot link an identically named file in a different directory.
    structure = safe_absolute(conf.parent / _path(values["structure"]))
    output = safe_absolute(conf.parent / _path(values["dcdfile"]))
    if structure != psf:
        _issue(
            issues,
            "native_psf_linkage_mismatch",
            "config",
            "The literal structure path does not identify this PSF.",
            "Use the production PSF or verify the external derivative and its DCD.",
            locator="config.structure",
        )
    if output != dcd:
        if output.exists():
            _issue(
                issues,
                "native_dcd_linkage_mismatch",
                "config",
                "The config names a different source trajectory.",
                "Inspect its declared DCD or supply explicit derived evidence.",
                locator="config.dcdfile",
            )
        else:
            _issue(
                issues,
                "segment_missing",
                "config",
                "The trajectory named by the config is missing.",
                "Locate the named original trajectory and its corresponding log.",
                locator="config.dcdfile",
            )
    return structure == psf, output == dcd


def _native_order_issue(
    issues: list[InspectionIssue], role: str, config_error: LegacyConfigError | None
) -> None:
    locator = f"native_order.{role}"
    if config_error is not None and config_error.line is not None:
        locator = f"{locator}:{config_error.line}"
    cause = (
        str(config_error)
        if config_error is not None
        else "Native order is unproven by the config, write records and header."
    )
    action = "Supply native evidence or verify the derivative extraction."
    if isinstance(config_error, LegacyTerminalCommentError):
        cause, action = config_error.reason, config_error.action
    _issue(
        issues,
        "native_order_unverified",
        "coordinate_order",
        cause,
        action,
        locator=locator,
    )


def _native_order(
    psf: Path | None,
    dcd: Path | None,
    config: Path,
    log: Path,
    observed: InspectionDCD,
    issues: list[InspectionIssue],
) -> bool:
    from mania.preprocessing.namd_derived import (
        DerivedEvidenceError,
        check_native_order,
    )

    if (
        psf is None
        or dcd is None
        or observed.frame_count is None
        or observed.raw_header is None
        or observed.raw_header.delta is None
    ):
        return False
    try:
        check_native_order(
            psf=psf,
            dcd=dcd,
            config=config,
            log=log,
            frame_count=observed.frame_count,
            header=observed.raw_header.model_dump(),
        )
    except DerivedEvidenceError as exc:
        _native_order_issue(
            issues,
            exc.role,
            exc.__cause__ if isinstance(exc.__cause__, LegacyConfigError) else None,
        )
        return False
    return True


def _embedded_time_path(value: str, supplied: Path | None, root: Path) -> Path:
    # Compare declarations lexically first. An untrusted nested reference must
    # not cause a file to be opened or hashed before it is independently admitted.
    nested = _path(value)
    if not nested.is_absolute() or str(nested) != value:
        raise _InputFault(
            "unsafe", "The control requires canonical absolute source paths."
        )
    if supplied is not None:
        if _path(supplied).absolute() != nested:
            raise _InputFault(
                "mismatch", "Explicit files differ from the time control bindings."
            )
    elif not nested.is_relative_to(root):
        raise _InputFault(
            "outside_root",
            "The embedded time source lies outside the declared workspace.",
        )
    return nested


def _loose_time(
    config: Path | None,
    log: Path | None,
    psf: Path | None,
    dcd: Path | None,
    observation: InspectionDCD,
    excluded: tuple[Path, ...],
    issues: list[InspectionIssue],
    *,
    allow_order: bool,
) -> bool:
    if config is None and log is None:
        return False
    conf = (
        _admit(config, "config", issues, excluded=excluded, text_role=True)
        if config is not None
        else None
    )
    run_log = (
        _admit(
            log,
            "log",
            issues,
            excluded=(*excluded, *((conf,) if conf else ())),
            text_role=True,
        )
        if log is not None
        else None
    )
    if config is None or log is None:
        role = "config" if config is None else "log"
        _issue(
            issues,
            role + "_missing",
            role,
            "The corresponding native production evidence was not supplied.",
            "Supply the matching config and complete production log.",
        )
    if conf is None:
        return False
    count = observation.frame_count
    try:
        values = literal_config(conf)
        links = _config_links(conf, values, psf, dcd, issues)
        if run_log is not None and count is not None:
            derive_time(conf, run_log, count)
    except Exception as exc:
        _time_error(exc, issues, "config")
        if allow_order and all(p is not None for p in (psf, dcd, run_log, count)):
            from mania.preprocessing.namd_derived import _check_native_statements

            try:
                _check_native_statements(conf)
            except LegacyConfigError as order_error:
                _native_order_issue(issues, "config", order_error)
            except (OSError, UnicodeError):
                pass  # The failed read is already covered by the time diagnostic.
    else:
        if run_log is not None and count is not None:
            _issue(
                issues,
                "native_time_control_required",
                "time_control",
                "The config/log pair was inspected without a native v1 time control.",
                "Supply the validated time control to establish scientific time.",
                severity="info",
            )
            if allow_order and all(links):
                return _native_order(psf, dcd, conf, run_log, observation, issues)
    return False


def _time_assessment(
    control_path: Path | None,
    config: Path | None,
    log: Path | None,
    psf: Path | None,
    dcd: Path | None,
    observation: InspectionDCD,
    excluded: tuple[Path, ...],
    *,
    source_root: Path | None,
    derived: bool,
    multisegment: bool,
    issues: list[InspectionIssue],
) -> tuple[InspectionTime, bool]:
    if control_path is None:
        native_order = _loose_time(
            config,
            log,
            psf,
            dcd,
            observation,
            excluded,
            issues,
            allow_order=not derived and not multisegment,
        )
        return InspectionTime(
            status="unknown",
            reason="Scientific time has no validated source-bound clock.",
        ), native_order
    invalid = InspectionTime(
        status="invalid",
        reason="The supplied control did not establish scientific time for this input.",
    )
    if derived or multisegment:
        _issue(
            issues,
            "time_scope_unsupported",
            "time_control",
            "Native v1 cannot establish derived or multisegment physical time.",
            "Keep the scientific clock unresolved for these inputs.",
        )
        _loose_time(
            config, log, psf, dcd, observation, excluded, issues, allow_order=False
        )
        return invalid, False
    if dcd is None or any(i.role == "dcd" and i.severity == "error" for i in issues):
        _issue(
            issues,
            "time_dcd_unavailable",
            "time_control",
            "The complete set of bounded DCD observations is unavailable.",
            "Repair the source trajectory and retry verification.",
        )
        return invalid, False
    try:
        path = _safe_file(control_path, excluded, text_role=True)
        control = read_control(path, TimeControl)
        if _observed_native_identity(observation, dcd) != control.dcd:
            raise ValueError("DCD header differs")
        if source_root is None:
            root = (
                path.parent if dcd.is_relative_to(path.parent) else path.parent.parent
            )
        else:
            root = safe_absolute(_path(source_root).absolute())
        if not root.is_dir() or root == root.parent:
            raise _InputFault(
                "unsafe", "Supply a source workspace below the filesystem root."
            )
        config_ref = _embedded_time_path(control.config.path, config, root)
        log_ref = _embedded_time_path(control.log.path, log, root)
        bound = (*excluded, path)
        conf = _safe_file(config_ref, bound, text_role=True)
        run_log = _safe_file(log_ref, (*bound, conf), text_role=True)
        times = validate_time(control, dcd)
        psf_linked, dcd_linked = _config_links(
            conf, literal_config(conf), psf, dcd, issues
        )
        if not dcd_linked:
            return invalid, False
        native_order = psf_linked and _native_order(
            psf, dcd, conf, run_log, observation, issues
        )
        return InspectionTime(
            status="verified",
            reason="Native v1 time agrees with the config, log and DCD observations.",
            first_ps=times[0],
            last_ps=times[-1],
        ), native_order
    except Exception as exc:
        _time_error(exc, issues, "time_control")
        return invalid, False


def _derived_assessments(
    record_path: Path,
    source_root: Path | None,
    full_check: bool,
    psf: Path,
    dcd: Path,
    topology: InspectionAssessment,
    issues: list[InspectionIssue],
) -> tuple[InspectionAssessment, InspectionAssessment]:
    from mania.preprocessing.namd_derived import (
        DerivedEvidenceError,
        read_derived_topology,
        verify_derived_topology,
    )

    try:
        path = _safe_file(record_path, (psf, dcd), text_role=True)
        read_derived_topology(
            path, derived_psf=psf, derived_dcd=dcd, source_root=source_root
        )
        topology = InspectionAssessment(
            status="verified",
            reason="The external PSF and ordered map agree with the parent topology.",
        )
        if not full_check:
            return topology, InspectionAssessment(
                status="deferred",
                reason="The map was checked. Actual DCD slot comparison is deferred.",
            )
        verify_derived_topology(
            path, derived_psf=psf, derived_dcd=dcd, source_root=source_root
        )
        return topology, InspectionAssessment(
            status="verified",
            reason="All target frames and slots matched the ordered parent extraction.",
        )
    except DerivedEvidenceError as exc:
        kind, role = exc.code, exc.role
    except _InputFault as exc:
        kind = "missing" if exc.kind == "missing" else "inconsistent"
        role = "derived_record"
    cause = {
        "missing": "A required derivative evidence file is missing.",
        "stale": "A current source differs from its recorded identity.",
        "unavailable": "The required coordinate reader or source is unavailable.",
        "inconsistent": "The evidence contradicts the recorded extraction.",
    }[kind]
    _issue(
        issues,
        f"derived_{kind}",
        "derived_record",
        cause,
        "Check the indicated source, map and export, then reverify the DCD.",
        locator="derived_record." + role,
    )
    if role not in ("derived_dcd", "parent_dcd", "config", "log"):
        topology = InspectionAssessment(status=kind, reason=cause)
    return topology, InspectionAssessment(status=kind, reason=cause)


def inspect_inputs(
    *,
    engine: Literal["namd"],
    psf: Path,
    dcd: Path,
    selections: tuple[str, ...] = (),
    methods: tuple[str, ...] = (),
    element_control: Path | None = None,
    time_control: Path | None = None,
    source_directory: Path | None = None,
    required_sources: tuple[Path, ...] = (),
    reviews: Path | None = None,
    config: Path | None = None,
    log: Path | None = None,
    segments: tuple[Path, ...] = (),
    derived_record: Path | None = None,
    verify_derived: bool = False,
    source_root: Path | None = None,
) -> InputInspection:
    """Inspect an explicitly identified NAMD PSF/DCD pair, without running a method.

    Source paths are local to the caller. Config references resolve against the
    config directory. Only verify_derived=True requests complete DCD verification.
    Cancellation propagates after readers close. Issue locators refer to input
    roles, indexed frames/selections, or source-relative chemistry evidence.
    """
    if engine != "namd":
        raise ValueError("Inspection requires the explicit NAMD engine ('namd').")
    if type(verify_derived) is not bool or (verify_derived and derived_record is None):
        raise ValueError(
            "Full verification requires a derivative record and a boolean option."
        )
    if type(selections) not in (tuple, list) or not all(
        isinstance(s, str) and s.strip() for s in selections
    ):
        raise ValueError("Candidate selections must be ordered, nonempty expressions.")
    if type(methods) not in (tuple, list) or not all(
        isinstance(m, str) for m in methods
    ):
        raise ValueError("Method names must be an ordered sequence.")
    if verify_derived:
        inspect_method_requirements(tuple(methods), ())
    issues: list[InspectionIssue] = []
    psf_path = _admit(psf, "psf", issues, excluded=(dcd,), text_role=True)
    dcd_path = _admit(dcd, "dcd", issues)
    try:
        md = require_mdanalysis()
    except (ImportError, OSError, RuntimeError, ValueError):
        md = None
        _issue(
            issues,
            "mdanalysis_unavailable",
            "readers",
            "The optional MDAnalysis runtime or a reader dependency is unavailable.",
            "Install the approved MDAnalysis extra for this Python environment.",
        )
    psf_obs, universe = (
        _inspect_psf(psf_path, md, issues)
        if md is not None and psf_path is not None
        else (InspectionPSF(), None)
    )
    dcd_obs = (
        _inspect_dcd(dcd_path, md, issues)
        if md is not None and dcd_path is not None
        else InspectionDCD()
    )
    excluded = tuple(
        p
        for p in (dcd, *segments, time_control, config, log, derived_record)
        if p is not None
    )
    chemistry = _chemical_assessment(
        psf_path,
        psf_obs,
        universe,
        source_directory=source_directory,
        source_root=source_root,
        required_sources=required_sources,
        element_control=element_control,
        reviews=reviews,
        excluded=excluded,
        issues=issues,
    )
    candidates = _selections(selections, universe, dcd_obs.atom_count, issues)

    for index, segment in enumerate(segments):
        _admit(
            segment,
            "segment",
            issues,
            excluded=(psf, dcd, *segments[:index]),
            locator=f"segment[{index}]",
        )
    if segments:
        _issue(
            issues,
            "segment_lineage_deferred",
            "segment",
            "Native v1 covers one DCD. Restart and continuation are unverified.",
            "Preserve original segments, configs, logs and restart evidence.",
        )
    time_excluded = tuple(
        p
        for p in (psf, dcd, *segments, element_control, reviews, derived_record)
        if p is not None
    )
    clock, native_order = _time_assessment(
        time_control,
        config,
        log,
        psf_path,
        dcd_path,
        dcd_obs,
        time_excluded,
        source_root=source_root,
        derived=derived_record is not None,
        multisegment=bool(segments),
        issues=issues,
    )
    topology = (
        InspectionAssessment(
            status="readable",
            reason="The PSF reader parsed the topology and exact atom types.",
        )
        if universe is not None
        else InspectionAssessment(
            status="unavailable", reason="The PSF topology could not be read."
        )
    )
    readable = (
        universe is not None
        and dcd_obs.frame_count is not None
        and not any(i.role == "dcd" and i.severity == "error" for i in issues)
    )
    blockers = []
    if not readable:
        blockers.append("input_unreadable")
    order = InspectionAssessment(
        status="unverified",
        reason="Atom counts alone cannot identify DCD slot order.",
    )
    if (
        psf_obs.atom_count is not None
        and dcd_obs.atom_count is not None
        and psf_obs.atom_count != dcd_obs.atom_count
    ):
        order = InspectionAssessment(
            status="blocked",
            reason=f"PSF atoms: {psf_obs.atom_count}. DCD slots: {dcd_obs.atom_count}.",
        )
        _issue(
            issues,
            "atom_count_mismatch",
            "dcd",
            order.reason,
            "Supply the matching PSF or verify an external subset and its DCD order.",
        )
        blockers.append("atom_count_mismatch")
    elif (
        derived_record is not None
        and readable
        and psf_path is not None
        and dcd_path is not None
    ):
        topology, order = _derived_assessments(
            derived_record,
            source_root,
            verify_derived,
            psf_path,
            dcd_path,
            topology,
            issues,
        )
    elif native_order and readable:
        order = InspectionAssessment(
            status="verified",
            reason="Native source evidence links this production PSF and DCD.",
        )
    if order.status != "verified":
        blockers.append("coordinate_order_unverified")
        _issue(
            issues,
            "coordinate_order_unverified",
            "coordinate_order",
            order.reason,
            "Supply native source linkage or verify the ordered parent extraction.",
            severity="warning",
        )
    if derived_record is not None:
        blockers.append("configured_frame_only_preflight_required")
        _issue(
            issues,
            "configured_frame_only_preflight_required",
            "derived_record",
            "This inspection reports native v1 readiness. "
            "A derivative needs explicit frame-only admission.",
            "Use mania.run_config.v2 with mode exploratory, namd_input and a time "
            "declaration, then run mania run --dry-run.",
            severity="info",
        )
    if chemistry.status != "verified":
        blockers.append("chemistry_unverified")
    if element_control is None:
        blockers.append("element_control_missing")
        _issue(
            issues,
            "element_control_missing",
            "element_control",
            "Coordinate execution requires an element control bound to this PSF.",
            "Prepare and supply a validated v1 element control for the loaded PSF.",
            severity="warning",
        )
    if clock.status != "verified":
        code = (
            "physical_time_unknown"
            if clock.status == "unknown"
            else "physical_time_invalid"
        )
        blockers.append(code)
        _issue(
            issues,
            code,
            "time_control",
            clock.reason,
            "Native execution requires a validated v1 time control. "
            "Derivatives can request configured v2 frame-only analysis.",
            severity="warning",
        )
    if (
        psf_path is not None
        and dcd_path is not None
        and (psf_path.suffix.lower() != ".psf" or dcd_path.suffix.lower() != ".dcd")
    ):
        blockers.append("native_source_format")
        _issue(
            issues,
            "native_source_format",
            "readers",
            "Native v1 requires .psf and .dcd extensions for the declared roles.",
            "Declare the original .psf and .dcd sources for native preflight.",
        )
    if order.status == "verified" and derived_record is not None:
        lineage = InspectionAssessment(
            status="verified",
            reason="Parent frames verified. Write and restart history unresolved.",
        )
    elif clock.status == "verified":
        lineage = InspectionAssessment(
            status="verified",
            reason="Each native DCD frame is linked to its coordinate write.",
        )
    elif dcd_obs.frame_count is not None:
        lineage = InspectionAssessment(
            status="local_only",
            reason="DCD file order observed. Parent and write history unresolved.",
        )
    else:
        lineage = InspectionAssessment(
            status="unavailable", reason="No DCD frame roster was available."
        )
    pbc = InspectionAssessment(
        status="unverified",
        reason="The DCD unit-cell flag cannot establish physical PBC suitability.",
    )
    partial = psf_obs.atom_count is not None or dcd_obs.raw_header is not None
    requirements = inspect_method_requirements(
        tuple(methods), tuple(blockers), frame_only=derived_record is not None
    )
    blocked = bool(blockers) or any(row.blockers for row in requirements)
    return InputInspection(
        schema_version="mania.input_inspection.v1",
        outcome="complete" if readable else ("partial" if partial else "failed"),
        exit_code=0 if readable else 2,
        run_readiness="blocked" if blocked else "requires_preflight",
        psf=psf_obs,
        dcd=dcd_obs,
        selections=candidates,
        topology=topology,
        coordinate_order=order,
        chemistry=chemistry,
        frame_lineage=lineage,
        physical_time=clock,
        pbc=pbc,
        issues=tuple(issues),
        methods=requirements,
    )
