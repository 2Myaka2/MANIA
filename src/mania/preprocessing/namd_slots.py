"""Slot-only coordinate observations, exact equality classes and point links."""

from __future__ import annotations

import hashlib
import struct
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np

from mania.preprocessing.namd_authority import SourceIdentity
from mania.preprocessing.namd_diagnostic_models import Replica, SnapshotLink, load
from mania.preprocessing.namd_geometry import DETAILS, PROFILE, XYZ, Data, _norm


def _inventory(r: Replica) -> Data:
    return dict(
        status="insufficient",
        reason="no coordinates",
        velocities="inventory only" if r.velocities else None,
        cell_state="inventory only" if r.cell_state else None,
    )


def _link_issue(
    r: Replica, link: SnapshotLink, sources: dict[str, SourceIdentity], extent: int
) -> str | None:
    if (
        link.replica != r.name
        or link.psf_sha256 != sources["psf"].sha256
        or link.dcd_sha256 != sources[f"dcd/{r.name}"].sha256
        or link.coordinates_sha256 != sources[f"coordinates/{r.name}"].sha256
        or link.transformation != "none"
    ):
        return "Point link differs or transformation unknown"
    if link.file_index >= extent:
        return "Point link outside file extent"
    return None


def _format(n: int, endian: str) -> Data:
    return dict(
        atom_count=n,
        byte_order=endian,
        units="angstrom",
        precision="float64 rounded once to DCD float32",
    )


def checkpoint(
    r: Replica, sources: dict[str, SourceIdentity], natoms: int | None, extent: int
) -> tuple[Data, XYZ | None]:
    observation = _inventory(r)
    if not r.coordinates:
        return observation, None
    source = sources[f"coordinates/{r.name}"]
    path = Path(source.path)
    try:
        if path.suffix.lower() != ".coor":
            raise ValueError("Require explicit NAMD binary .coor coordinates")
        with path.open("rb") as stream:
            marker = stream.read(4)
            choices = {
                order: n
                for order in ("<", ">")
                if (
                    n := int.from_bytes(
                        marker, "little" if order == "<" else "big", signed=True
                    )
                )
                > 0
                and source.size_bytes == 4 + 24 * n
            }
            if len(choices) != 1:
                raise ValueError("Wrong length, invalid count or ambiguous byte order")
            endian, n = next(iter(choices.items()))
            observation.update(_format(n, endian))
            if n != natoms:
                raise ValueError("Full PSF count unavailable or incompatible")
            data = np.fromfile(stream, dtype=endian + "f8", count=3 * n).reshape(n, 3)
            if (
                not np.isfinite(data).all()
                or np.max(np.abs(data)) > np.finfo(np.float32).max
            ):
                raise ValueError("Nonfinite or unrepresentable .coor value")
        if not r.link:
            raise ValueError("Missing independent point link")
        try:
            link = load(Path(sources[f"link/{r.name}"].path), SnapshotLink)
        except ValueError as exc:
            raise ValueError("Invalid point link") from exc
        observation["link"] = link.model_dump()
        issue = _link_issue(r, link, sources, extent)
        if issue:
            raise ValueError(issue)
        observation["reason"] = "linked frame untested"
        return observation, data.astype(np.float32).astype(np.float64)
    except (ValueError, struct.error) as exc:
        observation["reason"] = str(exc)[:512]
        return observation, None


def point_result(count: int, first: int | None, maximum: float) -> Data:
    return dict(
        status="contradictory" if count else "compatible",
        reason="linked point only",
        different_slots=count,
        first_slot=first,
        max_component_A=maximum,
    )


def compare_point(
    point: Data, snapshot: XYZ | None, index: int, xyz: XYZ, mapping: list[int]
) -> None:
    if snapshot is None or point["link"]["file_index"] != index:
        return
    delta = np.abs(xyz - snapshot[mapping])
    different = np.flatnonzero(np.any(delta != 0, axis=1))
    point.update(
        point_result(
            len(different),
            int(different[0]) if len(different) else None,
            float(delta.max()),
        )
    )


def fingerprint(xyz: XYZ) -> bytes:
    # Normalize signed zero before hashing. Never trust a fingerprint alone.
    return hashlib.sha256((xyz + 0.0).astype("<f4").tobytes()).digest()


def read_at(reader: Any, i: int) -> Any:
    reader.seek(i)
    return reader.read()


class Equality:
    def __init__(self) -> None:
        self.readers: dict[str, Any] = {}
        self.hits: dict[bytes, list[tuple[str, int, int]]] = defaultdict(list)
        self.count = 0

    def identify(self, name: str, index: int, xyz: XYZ) -> int:
        bucket = self.hits[fingerprint(xyz)]
        for replica, i, group in bucket:
            other = read_at(self.readers[replica], i)
            if np.array_equal(other.xyz, xyz):
                return group
        self.count += 1
        bucket.append((name, index, self.count))
        return self.count


def observe(
    index: int,
    xyz: XYZ,
    cell: Data,
    name: str,
    equality: Equality,
    previous: XYZ | None,
) -> Data:
    valid = np.isfinite(xyz)
    row: Data = dict(
        file_index=index,
        finite_components=int(valid.sum()),
        spread_A=None,
        cell=cell,
        coordinate_group=None,
        max_displacement_A=None,
        jump=None,
    )
    if not valid.all():
        row["nonfinite_examples"] = [
            [int(i), int(j), float(xyz[i, j]).hex()]
            for i, j in np.argwhere(~valid)[:DETAILS]
        ]
        return row
    centered = xyz - xyz.mean(axis=0)
    row.update(
        spread_A=float(np.sqrt((centered * centered).sum(axis=1).mean())),
        coordinate_group=equality.identify(name, index, xyz),
    )
    if previous is not None and np.isfinite(previous).all():
        value = float(_norm(xyz - previous).max())
        row.update(max_displacement_A=value, jump=value > PROFILE["jump_A"])
    return row


def continuity(files: list[Data]) -> Data:
    """Use actual file adjacency. Keep the entire equality index in the file rows."""
    groups: dict[int, list[list[Any]]] = defaultdict(list)
    cells: dict[int, list[Any]] = {}
    changed = []
    sequences: dict[str, dict[int, int]] = {}
    frozen: list[list[Any]] = []
    for f in files:
        name = f["replica"]
        seq = sequences[name] = {}
        for row in sorted(f["frames"], key=lambda r: r["file_index"]):
            i, g = row["file_index"], row["coordinate_group"]
            if g is None:
                continue
            seq[i] = g
            groups[g].append([name, i])
            cell = row["cell"]["raw"]
            if cells.setdefault(g, cell) != cell:
                changed.append([name, i, g])
            if seq.get(i - 1) == g:
                if frozen and frozen[-1][:2] == [name, g] and frozen[-1][-1] == i - 1:
                    frozen[-1][-1] = i
                else:
                    frozen.append([name, g, i - 1, i])
    # Index adjacent pairs by their preceding symbol. Only maximal left edges
    # need extension. Identical runs do not generate a quadratic comparison table.
    starts: dict[tuple[int, int], dict[int | None, list[tuple[str, int]]]] = (
        defaultdict(lambda: defaultdict(list))
    )
    blocks: dict[str, list[Data]] = {"within": [], "between": []}
    truncated = set()
    for name, seq in sequences.items():
        for i, g in seq.items():
            if i + 1 not in seq:
                continue
            prefix = seq.get(i - 1)
            buckets = starts[g, seq[i + 1]]
            for prev, hits in buckets.items():
                if prev is not None and prev == prefix:
                    continue
                for other, j in hits:
                    kind = "within" if name == other else "between"
                    if len(blocks[kind]) == DETAILS:
                        truncated.add(kind)
                        if len(truncated) == 2:
                            break
                        continue
                    length = 2
                    previous = sequences[other]
                    while i + length in seq and seq[i + length] == previous.get(
                        j + length
                    ):
                        length += 1
                    blocks[kind].append(
                        dict(first=[other, j], second=[name, i], length=length)
                    )
            buckets[prefix].append((name, i))
    return dict(
        repeats=[v for v in groups.values() if len(v) > 1],
        frozen=frozen,
        cell_changes=changed,
        blocks=blocks,
        truncated=sorted(truncated),
    )
