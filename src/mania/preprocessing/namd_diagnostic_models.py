"""Closed requests and independent attestations for export diagnostics."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal, Self, TypeVar

from pydantic import Field, model_validator

from mania.output_paths import require_bounded_authority_file
from mania.preprocessing.namd_authority import (
    AuthorityModel,
    Digest,
    Element,
    _unique_pairs,
)
from mania.preprocessing.namd_native_sources import digest

Name = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_.-]+$")]
File = Annotated[str, Field(min_length=1, max_length=4096, pattern=r"\S")]
Note = Annotated[str, Field(min_length=1, max_length=4096, pattern=r"\S")]
Index = Annotated[int, Field(ge=0)]
Model = TypeVar("Model", bound=AuthorityModel)


def strict_data(path: Path, *, limit: int = 16 << 20) -> str:
    require_bounded_authority_file(path.absolute())
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"JSON exceeds {limit} byte limit")
    text = raw.decode("utf-8")
    obj = json.loads(text, object_pairs_hook=_unique_pairs)
    json.dumps(obj, allow_nan=False)
    return text


def load(path: Path, model: type[Model]) -> Model:
    return model.model_validate_json(strict_data(path))


class OrderedList(AuthorityModel):
    base: int = Field(ge=0, le=1)
    indices: tuple[Index, ...] = Field(min_length=1)
    origin: Note


class Candidate(AuthorityModel):
    name: Name
    # Without a supplied file the sole rule is MDAnalysis protein.
    ordered_list: File | None = None
    reviews: tuple[File, ...] = ()


class ReviewFields(AuthorityModel):
    scope_sha256: Digest
    atom_type: Note
    element: Element
    reviewer: Note
    rationale: Note


class HistoricalReview(ReviewFields):
    """Readable only as part of a prior diagnostic."""

    schema_version: Literal["mania.projected_review.v1"]


class ProjectionReview(ReviewFields):
    schema_version: Literal["mania.projected_review.v2"]
    decision_sha256: Digest

    @model_validator(mode="after")
    def check_decision(self) -> Self:
        if digest(self.model_dump(exclude={"decision_sha256"})) != self.decision_sha256:
            raise ValueError("Inconsistent projection decision")
        return self


class SnapshotLink(AuthorityModel):
    schema_version: Literal["mania.snapshot_link.v1"]
    psf_sha256: Digest
    dcd_sha256: Digest
    coordinates_sha256: Digest
    replica: Name
    step: Index
    file_index: Index
    transformation: Note
    provenance: Note


class Replica(AuthorityModel):
    name: Name
    dcd: File
    frames: Literal["all"] | Annotated[tuple[Index, ...], Field(min_length=1)]
    trusted_cell: Literal["orthogonal-cosines", "orthogonal-degrees"] | None = None
    coordinates: File | None = None
    link: File | None = None
    velocities: File | None = None
    cell_state: File | None = None

    @model_validator(mode="after")
    def check_replica(self) -> Self:
        if self.frames != "all" and len(set(self.frames)) != len(self.frames):
            raise ValueError("File indexes must be distinct")
        if self.link and not self.coordinates:
            raise ValueError("Link requires a separate coordinate file")
        return self


class DiagnosticRequest(AuthorityModel):
    schema_version: Literal["mania.export_request.v1"]
    replicas: tuple[Replica, ...] = Field(min_length=1)
    psf: File | None = None
    candidates: tuple[Candidate, ...] = ()
    definitions: tuple[File, ...] = ()

    @property
    def proposals(self) -> tuple[Candidate, ...]:
        if not self.psf:
            return ()
        return self.candidates or (Candidate(name="protein"),)

    @model_validator(mode="after")
    def check_request(self) -> Self:
        if not self.psf and (self.candidates or self.definitions):
            raise ValueError("A projection requires an explicit PSF")
        for names in (
            [r.name for r in self.replicas],
            [c.name for c in self.candidates],
        ):
            if len(names) != len(set(names)):
                raise ValueError("Repeated name")
        return self

    def files(self) -> dict[str, str]:
        result = {"psf": self.psf} if self.psf else {}
        for j, path in enumerate(self.definitions):
            result[f"definition/{j}"] = path
        for c in self.proposals:
            if c.ordered_list:
                result[f"list/{c.name}"] = c.ordered_list
            for j, path in enumerate(c.reviews):
                result[f"review/{c.name}/{j}"] = path
        for r in self.replicas:
            for role in ("dcd", "coordinates", "link", "velocities", "cell_state"):
                path = getattr(r, role)
                if path:
                    result[f"{role}/{r.name}"] = path
        return result
