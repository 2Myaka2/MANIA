"""One shared completion ledger, with no synthetic parent or clock."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Literal

from mania.canonical_reference import Digest
from mania.method_status import MethodStatus
from mania.preprocessing.frame_evidence import FrameLedger, LocalFrame, _FrameEvidence
from mania.preprocessing.namd_authority import SourceIdentity
from mania.preprocessing.namd_native_sources import digest
from mania.preprocessing.namd_reconstruction import VerifiedProjection, classification
from mania.run_config import RunConfig


class LocalObservations(_FrameEvidence):
    schema_version: Literal["mania.local_observations.v1"] = (
        "mania.local_observations.v1"
    )
    frames: tuple[LocalFrame, ...]
    conditional: dict[str, Any]
    map_sha256: Digest
    topology_sha256: Digest
    contact_domain: dict[int, int]
    coverage: dict[str, tuple[str, ...]]
    evidence_sha256: Digest

    def validate_local(
        self, config: RunConfig, methods: Iterable[MethodStatus]
    ) -> None:
        from mania.preprocessing.frame_evidence import resolve_frame_indexes

        s = config.systems[0]
        rec = s.reconstruction
        assert rec
        methods = tuple(methods)
        self._validate_methods(methods)
        if "contacts" in self.layers:
            status = next(
                m
                for m in methods
                if m.method_id == "contacts" and m.identity == self.identity
            )
            self._validate_contact_attempts(status)
        sources = {k: v.model_dump() for k, v in self.sources.items()}
        if (
            self.conditional != classification(config)
            or self.map_sha256 != rec.map_sha256
            or self.topology_sha256 != rec.topology_sha256
            or self.source_frame_count != rec.available_frames
            or self.identity != s.identity(config.project)
            or self.indexes != resolve_frame_indexes(s.frames, rec.available_frames)
            or digest(sources) != rec.sources_sha256
            or digest(self.contact_domain) != rec.domain_sha256
            or self.coverage != coverage(self.layers, len(self.frames))
            or self.evidence_sha256
            != digest(self.model_dump(mode="json", exclude={"evidence_sha256"}))
            or any(
                o.state in {"invalid", "missing"}
                or (o.state != "completed" and not o.reason)
                for layer in self.layers.values()
                for o in layer.observations
            )
        ):
            raise ValueError(
                "Inconsistent local population, identity or observation evidence"
            )

    def _validate_contact_attempts(self, status: MethodStatus) -> None:
        observations = self.layers["contacts"].observations
        for expected, row in enumerate(observations):
            if row.requested_ordinal != expected:
                raise ValueError(
                    "Contact attempts must form a prefix of requested file order"
                )
            if row.state == "cancelled":
                # The contact iterator stops at the first interrupt. Publication
                # errors can append context to the original interruption message.
                # KeyboardInterrupt without a message uses the exception name
                # in the observation and the terminal state in the method.
                reasons = (
                    ("KeyboardInterrupt", "cancelled")
                    if row.reason == "KeyboardInterrupt"
                    else (row.reason,)
                )
                message = status.message or ""
                if (
                    expected != len(observations) - 1
                    or status.status != "cancelled"
                    or not any(
                        reason
                        and (
                            message == reason
                            or message.startswith(reason + ". Could not publish ")
                        )
                        for reason in reasons
                    )
                ):
                    raise ValueError(
                        "Contact interruption differs from attempts or terminal status"
                    )


def coverage(layers: dict[str, Any], size: int) -> dict[str, tuple[str, ...]]:
    result = {}
    for name, layer in layers.items():
        if layer.source_layer:
            continue
        states = [
            "never_attempted" if i % layer.stride == 0 else "excluded"
            for i in range(size)
        ]
        for row in layer.observations:
            states[row.requested_ordinal] = (
                "complete_empty"
                if row.state == "completed" and row.row_count == 0
                else "complete_with_rows"
                if row.state == "completed"
                else row.state
            )
        result[name] = tuple(states)
    return result


class LocalLedger(FrameLedger):
    def __init__(self, config: RunConfig, verified: VerifiedProjection) -> None:
        self.config = config
        self.system = config.systems[0]
        self.project = config.project
        self.verified = verified
        self.indexes = tuple(verified.file["requested"])
        self.sampling = None
        self._ordinals = {index: i for i, index in enumerate(self.indexes)}
        self._observations = {}
        from mania.preprocessing.namd_reconstruction import contact_domain

        self.domain = contact_domain(config, verified.candidate)

    def time_ps(self, index: int) -> None:
        return None

    def local_record(self, methods: Iterable[MethodStatus]) -> LocalObservations:
        rec = self.system.reconstruction
        assert rec
        layers = self._layers(methods)
        result = LocalObservations(
            identity=self.system.identity(self.project),
            conditional=classification(self.config),
            map_sha256=rec.map_sha256,
            topology_sha256=rec.topology_sha256,
            source_frame_count=rec.available_frames,
            sources={
                k: SourceIdentity.model_validate(v)
                for k, v in self.verified.evidence["sources"].items()
            },
            frames=tuple(
                LocalFrame(
                    requested_ordinal=i, file_index=index, scientific_time_ps=None
                )
                for i, index in enumerate(self.indexes)
            ),
            layers=layers,
            contact_domain=self.domain,
            coverage=coverage(layers, len(self.indexes)),
            evidence_sha256="0" * 64,
        )
        return result.model_copy(
            update={
                "evidence_sha256": digest(
                    result.model_dump(mode="json", exclude={"evidence_sha256"})
                )
            }
        )
