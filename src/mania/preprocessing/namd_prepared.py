"""Independently replay an external group translation after exact subset proof."""

from __future__ import annotations

import os
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
from pydantic import Field

from mania.output_paths import require_input_files
from mania.preprocessing.namd_authority import (
    AuthorityModel,
    Digest,
    SourceIdentity,
    _ChemistryInputs,
    _inspect_elements,
    source_identity,
)
from mania.preprocessing.namd_derived import _dcd_layout, _open_dcd
from mania.preprocessing.namd_diagnostic_models import Index, Note, load
from mania.preprocessing.namd_runtime import (
    FrameOnlyBindings,
    _attach_frame_only_elements,
    _bound_raw_clock,
    _unchanged_inputs,
    bounded_frame_only_input,
    open_frame_only_input,
)
from mania.preprocessing.namd_slots import read_at
from mania.run_config import System

if TYPE_CHECKING:
    from mania.method_status import MethodStatus


class Translation(AuthorityModel):
    file_index: Index
    segment_id: Note
    parent_frame: Index
    step: Index
    lengths_A: tuple[float, float, float]
    shifts: tuple[tuple[int, int, int], ...]


class Preparation(AuthorityModel):
    schema_version: Literal["mania.segment_preparation.v1"]
    producer: Note
    version: Note
    units: Literal["angstrom"]
    operation: Literal["ordered_subset_then_integer_translation"]
    cell_source: Literal["parent_dcd_orthogonal_cosines"]
    precision: Literal["binary64_then_binary32"]
    order_sha256: Digest
    elements_sha256: Digest
    parent_elements_sha256: Digest
    raw_sha256: Digest
    prepared_sha256: Digest
    groups: tuple[tuple[Index, ...], ...] = Field(min_length=1)
    frames: tuple[Translation, ...] = Field(min_length=1)


def _groups(universe: Any, doc: Preparation) -> list[Any]:
    slots = {i: k for k, group in enumerate(doc.groups) for i in group}
    if (
        set(slots) != set(range(len(universe.atoms)))
        or sum(map(len, doc.groups)) != len(slots)
        or not all(doc.groups)
    ):
        raise ValueError("Translation groups must partition all subset slots exactly")
    for residue in universe.residues:
        if len({slots[int(i)] for i in residue.atoms.indices}) != 1:
            raise ValueError("A translation group cuts a residue")
    for bond in universe.bonds:
        if len({slots[int(i)] for i in bond.indices}) != 1:
            raise ValueError("A translation group cuts a covalent bond")
    return [np.asarray(group, dtype=np.intp) for group in doc.groups]


def _check_geometry(
    original: Any, prepared: Any, file_index: int, groups: list[int]
) -> None:
    if len(original) < 2:
        return
    where = f"file index {file_index}, translation groups {groups}"
    if len(np.unique(prepared, axis=0)) < len(np.unique(original, axis=0)):
        raise ValueError(f"Float32 preparation collapsed distinct sites at {where}")
    before, after = original.astype(np.float64), prepared.astype(np.float64)
    error = (after - after[0]) - (before - before[0])
    spread = np.ptp(error, axis=0)
    # The span of displacement errors bounds the error of every pair along
    # each axis. Allow at most one raw binary32 spacing at the original scale,
    # including the displacement span.
    scale = np.maximum(np.max(np.abs(before), axis=0), np.ptp(before, axis=0))
    exponent = np.where(scale > 0, np.frexp(scale)[1] - 24, -149)
    spacing = np.ldexp(1.0, np.maximum(exponent, -149))
    if np.any(spread > spacing):
        raise ValueError(
            f"Preparation lost raw float32 displacement precision at {where}"
        )


def _replay(
    doc: Preparation,
    bound: FrameOnlyBindings,
    groups: list[Any],
    target: Any,
    universe: Any,
) -> None:
    assert bound.lineage
    with ExitStack() as stack:
        raw = stack.enter_context(_open_dcd(Path(bound.sources["derived_dcd"].path)))
        parents = {
            s.segment_id: stack.enter_context(_open_dcd(Path(s.dcd.path)))
            for s in bound.lineage.segments
        }
        if not all(r.header["is_periodic"] for r in (raw, target, *parents.values())):
            raise ValueError("Missing periodic cell record")
        for row in doc.frames:
            original = read_at(parents[row.segment_id], row.parent_frame)
            subset = read_at(raw, row.file_index)
            prepared = read_at(target, row.file_index)
            x, y, z = row.lengths_A
            cell = np.array([x, 0, y, 0, 0, z], dtype=np.float64)
            if not all(
                np.array_equal(f.unitcell, cell) for f in (original, subset, prepared)
            ):
                raise ValueError(f"Cell differs at file index {row.file_index}")
            expected = np.array(subset.xyz, dtype=np.float64)
            common_shifts: dict[tuple[int, int, int], list[int]] = {}
            with np.errstate(over="raise", invalid="raise"):
                for group_id, shift in enumerate(row.shifts):
                    common_shifts.setdefault(shift, []).append(group_id)
                    expected[groups[group_id]] += (
                        np.asarray(shift, dtype=np.float64) * cell[[0, 2, 5]]
                    )
                xyz = expected.astype(np.float32)
            ts = universe.trajectory[row.file_index]
            if (
                not np.isfinite(xyz).all()
                or ts.frame != row.file_index
                or not np.array_equal(prepared.xyz, xyz)
                or not np.array_equal(ts.positions, xyz)
            ):
                raise ValueError(
                    f"Prepared XYZ replay differs at file index {row.file_index}"
                )
            for shift, group_ids in common_shifts.items():
                if not any(shift):
                    continue
                for group_id in group_ids:
                    slots = groups[group_id]
                    _check_geometry(
                        subset.xyz[slots], xyz[slots], row.file_index, [group_id]
                    )
                if len(group_ids) > 1:
                    # Check between groups that share the same translation too.
                    slots = np.concatenate([groups[i] for i in group_ids])
                    _check_geometry(
                        subset.xyz[slots], xyz[slots], row.file_index, group_ids
                    )


def check_method_geometry(
    universe: Any,
    system: System,
    bound: FrameOnlyBindings,
    methods: tuple[MethodStatus, ...],
) -> None:
    """Check that the groups used together by each method retain a common image."""
    from mania.preprocessing.frame_evidence import _resolve_derived_selection
    from mania.preprocessing.namd_runtime import check_frame_only_method_inputs
    from mania.preprocessing.scientific_runtime import require_mdanalysis

    doc = bound.preparation
    assert doc is not None
    indexes, sampling = _resolve_derived_selection(system, bound)
    slot_group = {i: k for k, group in enumerate(doc.groups) for i in group}
    topology = require_mdanalysis().Universe(universe._topology, to_guess=())

    def check(method: MethodStatus, atoms: set[int]) -> None:
        groups = sorted({slot_group[i] for i in atoms})
        if len(groups) < 2:
            return
        stride = (
            getattr(method.effective_parameters, "frame_stride", 1)
            if method.method_id == "sasa"
            else 1
        )
        samples = (
            (
                s.source_frame_index
                for s in sampling.selected_samples
                if s.requested_sample_index % stride == 0
            )
            if sampling is not None
            else iter(indexes[::stride])
        )
        for index in samples:
            shifts = doc.frames[index].shifts
            if len({shifts[i] for i in groups}) > 1:
                raise ValueError(
                    f"Relative images differ at file index {index}, "
                    f"translation groups {groups}"
                )

    check_frame_only_method_inputs(
        topology,
        system,
        methods,
        selected_count=len(indexes),
        sampling=sampling,
        check_atoms=check,
    )


def prepared_bindings(
    system: System,
    universe: Any,
    *,
    full: bool,
    excluded_paths: tuple[Path, ...],
    opened_states: Mapping[Path, os.stat_result] | None,
    target_reader: Any,
) -> FrameOnlyBindings:
    spec = system.preparation
    assert spec
    target = system.trajectories[0]
    extra = (spec.operations, spec.parent_elements, target)
    require_input_files((*extra, spec.raw_subset, *excluded_paths))
    states = {p: p.stat() for p in extra}
    states.update(opened_states or {})
    doc = load(spec.operations, Preparation)
    ops = source_identity(spec.operations)
    if ops.sha256 != spec.operations_sha256:
        raise ValueError("Stale external operation record")
    raw_system = system.model_copy(
        update={"trajectories": (spec.raw_subset,), "preparation": None}
    )
    excluded = (*excluded_paths, *extra)
    if full:
        with open_frame_only_input(raw_system, excluded_paths=excluded) as (_, bound):
            bound.assert_unchanged()
    else:
        _, bound = bounded_frame_only_input(raw_system, excluded_paths=excluded)
    assert bound.lineage
    if len(bound.lineage.segments) < 2:
        raise ValueError("Prepared segment verification needs multiple originals")
    if set(extra).intersection(bound.paths):
        raise ValueError("Prepared and raw evidence roles alias")
    require_input_files((*bound.paths, *extra))
    parent_path = Path(bound.sources["parent_psf"].path)
    inputs = _ChemistryInputs(
        p for p in (*bound.paths, target) if p.suffix.lower() == ".dcd"
    )
    report, control = _inspect_elements(
        parent_path,
        None,
        required_sources=(),
        element_control=spec.parent_elements,
        reviews=None,
        inputs=inputs,
        source_root=bound.order.source_root,
    )
    if (
        not report.verified
        or control is None
        or control.sources != bound.elements.sources
    ):
        raise ValueError(
            "Require validated parent and subset chemistry from the same sources"
        )
    lookup = {a.atom_type: a.element for a in control.entries}
    if any(lookup.get(a.atom_type) != a.element for a in bound.elements.entries):
        raise ValueError("Parent and subset chemical assignments disagree")
    parent_elements = source_identity(spec.parent_elements)
    sources = dict(bound.sources)
    if (
        sources["derived_topology"].sha256 != doc.order_sha256
        or sources["element_control"].sha256 != doc.elements_sha256
        or parent_elements.sha256 != doc.parent_elements_sha256
        or sources["derived_dcd"].sha256 != doc.raw_sha256
    ):
        raise ValueError("Operation disagrees with subset or chemistry bindings")
    _attach_frame_only_elements(universe, bound.elements)
    groups = _groups(universe, doc)
    for row, frame in zip(doc.frames, bound.lineage.frames, strict=True):
        if (row.file_index, row.segment_id, row.parent_frame, row.step) != (
            frame.file_index,
            frame.segment_id,
            frame.parent_frame,
            frame.step,
        ):
            raise ValueError("Preparation differs from segment write or file order")
        if (
            not all(np.isfinite(v) and v > 0 for v in row.lengths_A)
            or len(row.shifts) != len(groups)
            or any(abs(i) > 2**53 for shift in row.shifts for i in shift)
        ):
            raise ValueError("Invalid box, group shifts or inexact lattice integer")
    prepared = SourceIdentity(
        path=str(target), size_bytes=target.stat().st_size, sha256=doc.prepared_sha256
    )
    raw_dcd = None
    if full:
        if source_identity(target) != prepared:
            raise ValueError("Prepared target changed")
        _dcd_layout(target, target_reader, len(universe.atoms))
        if len(target_reader) != len(doc.frames):
            raise ValueError("Prepared frame count differs")
        _replay(doc, bound, groups, target_reader, universe)
        raw_dcd = _bound_raw_clock(universe.trajectory, target)
    sources.update(
        raw_subset=sources["derived_dcd"],
        derived_dcd=prepared,
        preparation=ops,
        parent_elements=parent_elements,
    )
    states.update(bound._states)
    inputs.recheck()
    _unchanged_inputs(states)
    return FrameOnlyBindings(
        bound.order,
        bound.elements,
        MappingProxyType(sources),
        MappingProxyType(states),
        full,
        bound.lineage,
        raw_dcd,
        doc,
    )
