"""Resolve a selected file axis and retain source-bound, per-method completion."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self

from pydantic import Field, model_validator

from mania.canonical_reference import Digest, InputIdentity, Text, _StrictModel
from mania.input_binding import PhysicalRequest
from mania.method_status import MethodState, MethodStatus
from mania.preprocessing.namd_authority import SourceIdentity
from mania.preprocessing.namd_derived import DerivedTopologyRecord
from mania.preprocessing.namd_runtime import InspectionDCD
from mania.preprocessing.physical_time_sampling import (
    PhysicalTimeSourceFrame,
    ResolvedPhysicalTimeSamplingPlan,
    resolve_physical_time_sampling,
)
from mania.run_config import FrameOnlyTime, Frames, System

if TYPE_CHECKING:
    from mania.preprocessing.namd_runtime import FrameOnlyBindings

Index = Annotated[int, Field(ge=0)]
Positive = Annotated[int, Field(gt=0)]
ObservationState = Literal["completed", "failed", "cancelled", "invalid", "missing"]
_DIRECT = {"contacts", "rg", "rmsd", "rmsf", "sasa"}
_CONTACT_DEPENDENTS = {
    "typed_interactions",
    "static_rin",
    "communities",
    "region_enrichment",
    "temporal_rin",
    "fingerprints",
    "pca",
    "clustering",
}


def resolve_frame_indexes(frames: Frames, available_frames: int) -> tuple[int, ...]:
    """Resolve the public selector against the runtime file, preserving its indices."""
    if frames.indexes is not None:
        indexes = frames.indexes
    else:
        stop = min(frames.stop or available_frames, available_frames)
        requested = range(frames.start, stop, frames.stride)
        indexes = tuple(requested[: frames.max_frames])
    if not indexes or indexes[-1] >= available_frames:
        raise ValueError("Selected frame population is empty or outside the bound DCD")
    return indexes


def _resolve_derived_selection(
    system: System, bindings: FrameOnlyBindings
) -> tuple[tuple[int, ...], ResolvedPhysicalTimeSamplingPlan | None]:
    if system.physical_time is None:
        return resolve_frame_indexes(
            system.frames, bindings.order.derived_frame_count
        ), None
    if bindings.lineage is None:
        raise ValueError("Physical sampling requires verified segment time")
    if system.physical_time.windows is not None:
        from mania.dataset_identity import validate_window_duration

        request = system.physical_time
        validate_window_duration(
            request.production_start_ns,
            request.production_end_ns,
            system.physical_time.windows.length_ns,
        )
    sampling = resolve_physical_time_sampling(
        tuple(
            PhysicalTimeSourceFrame(frame.file_index, float(frame.time_ps))
            for frame in bindings.lineage.frames
        ),
        temporal=PhysicalRequest.model_validate(system.physical_time.model_dump()),
    )
    if sampling.status == "failed":
        raise ValueError(
            "Physical sampling failed: " + "; ".join(i.message for i in sampling.issues)
        )
    return tuple(s.source_frame_index for s in sampling.selected_samples), sampling


def resolve_derived_indexes(
    system: System, bindings: FrameOnlyBindings
) -> tuple[int, ...]:
    """Resolve a derived input's selector without reading runtime coordinates."""
    indexes, _ = _resolve_derived_selection(system, bindings)
    return indexes


class FrameOnlyTimestep:
    """Expose coordinates and the original frame without exposing a reader clock."""

    time = None
    dt = None
    frame_only = True

    def __init__(self, timestep: Any) -> None:
        self._timestep = timestep

    @property
    def data(self) -> dict[str, Any]:
        return {
            k: v
            for k, v in self._timestep.data.items()
            if k not in ("time", "dt", "time_offset")
        }

    def __getattr__(self, key: str) -> Any:
        return getattr(self._timestep, key)


class VerifiedTimeTimestep:
    """Use the indexed source time and hide unverified reader cadence."""

    dt = None

    def __init__(self, timestep: Any, time_ps: float) -> None:
        self._timestep = timestep
        self.time = time_ps

    @property
    def data(self) -> dict[str, Any]:
        return {
            **{
                k: v
                for k, v in self._timestep.data.items()
                if k not in ("dt", "time_offset")
            },
            "time": self.time,
        }

    def __getattr__(self, key: str) -> Any:
        return getattr(self._timestep, key)


class LocalFrame(_StrictModel):
    requested_ordinal: Index
    file_index: Index
    scientific_time_ps: None


class FileFrame(_StrictModel):
    requested_ordinal: Index
    file_index: Index
    parent_frame: Index
    scientific_time_ps: None = None


class VerifiedFileFrame(_StrictModel):
    requested_ordinal: Index
    requested_time_ps: float | None
    time_delta_ps: float | None
    file_index: Index
    parent_frame: Index
    parent_dcd_role: Text
    segment_id: Text
    write_ordinal: Index
    step: Index
    timestep_fs: Text
    scientific_time_ps: Text


class MissingTimeFrame(_StrictModel):
    requested_ordinal: Index
    requested_time_ps: float
    file_index: None = None
    scientific_time_ps: None = None
    reason: Literal["requested_time_not_observed"] = "requested_time_not_observed"


class FrameObservation(_StrictModel):
    requested_ordinal: Index
    state: ObservationState
    row_count: Index | None
    reason: Text | None = None

    @model_validator(mode="after")
    def _completed(self) -> Self:
        if self.state == "completed" and (self.row_count is None or self.reason):
            raise ValueError("A completed observation requires its actual row count")
        return self


class FrameLayer(_StrictModel):
    """Sampling stride is applied to global requested ordinals before observation."""

    stride: Positive
    protocol_sha256: Digest
    status: MethodState
    source_layer: Literal["contacts"] | None
    observations: tuple[FrameObservation, ...]


def _layer_contract(
    method: MethodStatus,
) -> tuple[int, str, Literal["contacts"] | None]:
    options = method.effective_parameters.model_dump(mode="json")
    encoded = json.dumps(
        options, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return (
        options.get("frame_stride", 1) if method.method_id == "sasa" else 1,
        hashlib.sha256(encoded.encode()).hexdigest(),
        "contacts" if method.method_id in _CONTACT_DEPENDENTS else None,
    )


class _FrameEvidence(_StrictModel):
    identity: InputIdentity
    source_frame_count: Positive
    sources: dict[Text, SourceIdentity]
    frames: tuple[
        FileFrame | VerifiedFileFrame | MissingTimeFrame | LocalFrame, ...
    ] = Field(min_length=1)
    layers: dict[Text, FrameLayer]

    @property
    def indexes(self) -> tuple[int, ...]:
        return tuple(f.file_index for f in self.frames if f.file_index is not None)

    @property
    def observed_indexes(self) -> tuple[int, ...]:
        return tuple(index for index, _ in self.observed_samples)

    @property
    def observed_samples(self) -> tuple[tuple[int, float | None], ...]:
        completed = {
            o.requested_ordinal
            for layer in self.layers.values()
            for o in layer.observations
            if o.state == "completed"
        }
        return tuple(
            (frame.file_index, _time_ps(frame))
            for o in sorted(completed)
            if (frame := self.frames[o]).file_index is not None
        )

    def complete_indexes(self, method: str) -> tuple[int, ...]:
        layer = self.layers[method]
        if layer.source_layer:
            if layer.status != "completed":
                raise ValueError("Dependent method did not complete")
            return self.complete_indexes(layer.source_layer)
        requested = range(0, len(self.frames), layer.stride)
        complete = tuple(
            o.requested_ordinal for o in layer.observations if o.state == "completed"
        )
        if layer.status != "completed" or complete != tuple(requested):
            raise ValueError(
                "Full-window frequency requires every requested observation"
            )
        indexes = tuple(self.frames[i].file_index for i in requested)
        if any(index is None for index in indexes):
            raise ValueError("A completed observation requires a mapped file frame")
        return tuple(index for index in indexes if index is not None)

    @model_validator(mode="after")
    def _population(self) -> Self:
        if tuple(f.requested_ordinal for f in self.frames) != tuple(
            range(len(self.frames))
        ):
            raise ValueError("Requested frame ordinals must be contiguous")
        if (
            not self.indexes
            or self.indexes != tuple(sorted(set(self.indexes)))
            or self.indexes[-1] >= self.source_frame_count
        ):
            raise ValueError("Invalid source file frame roster")
        if not self.sources:
            raise ValueError("Invalid frame lineage or absent source bindings")
        for method, layer in self.layers.items():
            ordinals = tuple(o.requested_ordinal for o in layer.observations)
            if (
                method not in _DIRECT | _CONTACT_DEPENDENTS
                or (method in _DIRECT) != (layer.source_layer is None)
                or (
                    layer.source_layer
                    and (ordinals or layer.source_layer not in self.layers)
                )
                or layer.status in {"planned", "running", "not_requested"}
                or ordinals != tuple(sorted(set(ordinals)))
                or any(i >= len(self.frames) or i % layer.stride for i in ordinals)
            ):
                raise ValueError(f"Invalid frame layer or observations for {method}")
            if isinstance(self, VerifiedFrameEvidence) and any(
                (self.frames[o.requested_ordinal].file_index is None)
                != (o.state == "missing")
                for o in layer.observations
            ):
                raise ValueError(f"Invalid missing observation for {method}")
            if layer.status == "completed":
                if isinstance(self, VerifiedFrameEvidence) and method in {
                    "rg",
                    "rmsd",
                    "rmsf",
                    "sasa",
                }:
                    expected = tuple(
                        (
                            i,
                            "missing"
                            if self.frames[i].file_index is None
                            else "completed",
                        )
                        for i in range(0, len(self.frames), layer.stride)
                    )
                    if (
                        tuple(
                            (o.requested_ordinal, o.state) for o in layer.observations
                        )
                        != expected
                    ):
                        raise ValueError(
                            f"Incomplete requested population for {method}"
                        )
                else:
                    self.complete_indexes(method)
        return self

    def _validate_methods(self, methods: Iterable[MethodStatus]) -> None:
        expected: dict[str, MethodStatus] = {
            m.method_id: m
            for m in methods
            if m.identity == self.identity
            and m.method_id in _DIRECT | _CONTACT_DEPENDENTS
            and m.status != "not_requested"
        }
        if set(self.layers) != set(expected):
            raise ValueError("Frame evidence method roster differs")
        for name, layer in self.layers.items():
            if expected[name].status != layer.status or (
                layer.stride,
                layer.protocol_sha256,
                layer.source_layer,
            ) != _layer_contract(expected[name]):
                raise ValueError(
                    f"Frame evidence status, protocol or selection differs for {name}"
                )


def _time_ps(
    frame: FileFrame | VerifiedFileFrame | MissingTimeFrame | LocalFrame,
) -> float | None:
    return None if frame.scientific_time_ps is None else float(frame.scientific_time_ps)


class FrameEvidence(_FrameEvidence):
    schema_version: Literal["mania.frame_evidence.v1"] = "mania.frame_evidence.v1"
    time_kind: Literal["frame_only"] = "frame_only"
    declaration: Text
    time_spacing_status: Literal["unavailable"] = "unavailable"
    frames: tuple[FileFrame, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_parents(self) -> Self:
        parents = tuple(frame.parent_frame for frame in self.frames)
        if parents != tuple(sorted(set(parents))):
            raise ValueError("Invalid frame lineage")
        return self

    def validate_binding(
        self,
        system: System,
        project: str,
        bindings: FrameOnlyBindings,
        methods: Iterable[MethodStatus],
    ) -> None:
        indexes = resolve_frame_indexes(
            system.frames, bindings.order.derived_frame_count
        )
        if (
            system.namd_input is None
            or not isinstance(system.namd_input.time, FrameOnlyTime)
            or not isinstance(bindings.order, DerivedTopologyRecord)
            or self.identity != system.identity(project)
            or self.declaration != system.namd_input.time.declaration
            or self.source_frame_count != bindings.order.derived_frame_count
            or self.sources != bindings.sources
            or self.indexes != indexes
            or tuple(f.parent_frame for f in self.frames)
            != tuple(bindings.order.procedure.source_frames[i] for i in indexes)
        ):
            raise ValueError(
                "Frame evidence differs from configured source or selected roster"
            )
        self._validate_methods(methods)


def _verified_frames(
    bindings: FrameOnlyBindings,
    indexes: tuple[int, ...],
    sampling: ResolvedPhysicalTimeSamplingPlan | None,
) -> tuple[VerifiedFileFrame | MissingTimeFrame, ...]:
    assert bindings.lineage is not None
    source_frames = bindings.lineage.frames
    selected = (
        {s.requested_sample_index: s for s in sampling.selected_samples}
        if sampling is not None
        else {}
    )
    missing = (
        {s.requested_sample_index: s for s in sampling.missing_samples}
        if sampling is not None
        else {}
    )
    frames: list[VerifiedFileFrame | MissingTimeFrame] = []
    count = sampling.requested_sample_count if sampling is not None else len(indexes)
    for ordinal in range(count):
        if ordinal in missing:
            frames.append(
                MissingTimeFrame(
                    requested_ordinal=ordinal,
                    requested_time_ps=missing[ordinal].requested_time_ps,
                )
            )
            continue
        sample = selected.get(ordinal)
        frame = source_frames[
            indexes[ordinal] if sample is None else sample.source_frame_index
        ]
        frames.append(
            VerifiedFileFrame(
                requested_ordinal=ordinal,
                requested_time_ps=None if sample is None else sample.requested_time_ps,
                time_delta_ps=None if sample is None else sample.time_delta_ps,
                file_index=frame.file_index,
                parent_frame=frame.parent_frame,
                parent_dcd_role=bindings.parent_dcd_role(frame.segment_id),
                segment_id=frame.segment_id,
                write_ordinal=frame.write_ordinal,
                step=frame.step,
                timestep_fs=frame.timestep_fs,
                scientific_time_ps=frame.time_ps,
            )
        )
    return tuple(frames)


class VerifiedFrameEvidence(_FrameEvidence):
    schema_version: Literal["mania.frame_evidence.v2"] = "mania.frame_evidence.v2"
    time_kind: Literal["verified_segments"] = "verified_segments"
    raw_dcd: InspectionDCD
    frames: tuple[VerifiedFileFrame | MissingTimeFrame, ...] = Field(min_length=1)

    def validate_binding(
        self,
        system: System,
        project: str,
        bindings: FrameOnlyBindings,
        methods: Iterable[MethodStatus],
    ) -> ResolvedPhysicalTimeSamplingPlan | None:
        indexes, sampling = _resolve_derived_selection(system, bindings)
        if (
            not system.verified_segments
            or self.identity != system.identity(project)
            or self.source_frame_count != bindings.order.derived_frame_count
            or self.sources != bindings.sources
            or self.raw_dcd != bindings.raw_dcd
            or self.frames != _verified_frames(bindings, indexes, sampling)
        ):
            raise ValueError("Verified frame evidence differs from source or selection")
        self._validate_methods(methods)
        return sampling


class FrameLedger:
    """One execution's verified axis. Only the producing method can finish a sample."""

    def __init__(
        self, system: System, project: str, bindings: FrameOnlyBindings
    ) -> None:
        self.system, self.project, self.bindings = system, project, bindings
        self.indexes, self.sampling = _resolve_derived_selection(system, bindings)
        self._ordinals = (
            {
                s.source_frame_index: s.requested_sample_index
                for s in self.sampling.selected_samples
            }
            if self.sampling is not None
            else {index: i for i, index in enumerate(self.indexes)}
        )
        self._observations: dict[str, dict[int, FrameObservation | None]] = {}

    @property
    def has_missing(self) -> bool:
        return self.sampling is not None and bool(self.sampling.missing_samples)

    def withholds_contact_aggregate(self, method: str) -> bool:
        return self.has_missing and method in _CONTACT_DEPENDENTS

    def time_ps(self, index: int) -> float | None:
        lineage = self.bindings.lineage
        return None if lineage is None else float(lineage.frames[index].time_ps)

    def attempt(self, method: str, file_index: int) -> None:
        observed = self._observations.setdefault(method, {})
        if (
            method not in _DIRECT
            or file_index not in self._ordinals
            or file_index in observed
        ):
            raise ValueError(
                f"Unexpected or repeated {method} attempt at file frame {file_index}"
            )
        observed[file_index] = None

    def finish(
        self,
        method: str,
        file_index: int,
        *,
        state: ObservationState = "completed",
        row_count: int | None = 0,
        reason: str | None = None,
    ) -> None:
        observed = self._observations[method]
        if file_index not in observed or observed[file_index] is not None:
            raise ValueError("A frame outcome requires exactly one preceding attempt")
        observed[file_index] = FrameObservation(
            requested_ordinal=self._ordinals[file_index],
            state=state,
            row_count=row_count,
            reason=reason,
        )

    def complete_indexes(self, method: str) -> tuple[int, ...]:
        observed = self._observations.get(method, {})
        if self.has_missing or any(
            (row := observed.get(i)) is None or row.state != "completed"
            for i in self.indexes
        ):
            raise ValueError(
                "Full-window frequency requires every requested observation"
            )
        return self.indexes

    def _layers(self, methods: Iterable[MethodStatus]) -> dict[str, FrameLayer]:
        layers: dict[str, FrameLayer] = {}
        for m in methods:
            if (
                m.method_id not in _DIRECT | _CONTACT_DEPENDENTS
                or m.status == "not_requested"
            ):
                continue
            stride, digest, source_layer = _layer_contract(m)
            observations = [
                row
                if row is not None
                else FrameObservation(
                    requested_ordinal=self._ordinals[index],
                    state="cancelled" if m.status == "cancelled" else "failed",
                    row_count=None,
                    reason=m.reason_code,
                )
                for index, row in sorted(
                    self._observations.get(m.method_id, {}).items()
                )
            ]
            if source_layer is None and self.sampling is not None:
                observations.extend(
                    FrameObservation(
                        requested_ordinal=missing.requested_sample_index,
                        state="missing",
                        row_count=None,
                        reason="requested_time_not_observed",
                    )
                    for missing in self.sampling.missing_samples
                    if missing.requested_sample_index % stride == 0
                )
            layers[m.method_id] = FrameLayer(
                stride=stride,
                protocol_sha256=digest,
                status=m.status,
                source_layer=source_layer,
                observations=tuple(
                    sorted(observations, key=lambda o: o.requested_ordinal)
                ),
            )
        return layers

    def record(
        self, methods: Iterable[MethodStatus]
    ) -> FrameEvidence | VerifiedFrameEvidence:
        layers = self._layers(methods)
        order = self.bindings.order
        assert self.system.namd_input is not None
        if self.system.verified_segments:
            if self.bindings.raw_dcd is None:
                raise ValueError(
                    "Verified frame evidence requires the observed DCD header"
                )
            return VerifiedFrameEvidence(
                identity=self.system.identity(self.project),
                source_frame_count=order.derived_frame_count,
                sources=dict(self.bindings.sources),
                raw_dcd=self.bindings.raw_dcd,
                frames=_verified_frames(self.bindings, self.indexes, self.sampling),
                layers=layers,
            )
        assert isinstance(order, DerivedTopologyRecord)
        assert isinstance(self.system.namd_input.time, FrameOnlyTime)
        return FrameEvidence(
            identity=self.system.identity(self.project),
            declaration=self.system.namd_input.time.declaration,
            source_frame_count=order.derived_frame_count,
            sources=dict(self.bindings.sources),
            frames=tuple(
                FileFrame(
                    requested_ordinal=i,
                    file_index=index,
                    parent_frame=order.procedure.source_frames[index],
                )
                for i, index in enumerate(self.indexes)
            ),
            layers=layers,
        )
