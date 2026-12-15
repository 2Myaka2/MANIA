"""Frozen synthetic screens for raw geometry. No coordinate preparation."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import numpy as np
from numpy.typing import NDArray

from mania.preprocessing.namd_native_evidence import _cell_issue

Data = dict[str, Any]
XYZ = NDArray[np.float64]
Rows = NDArray[np.intp]

PROFILE: Data = {
    "version": "mania.raw_geometry.v1",
    "calibration": "synthetic XYZ, binary32 input, binary64 arithmetic",
    "bond_A": [0.6, 2.5],
    "peptide_A": [1.0, 1.8],
    "angle_deg": [35.0, 175.0],
    "planarity_deg": 30.0,
    "signed_volume_fraction": 0.05,
    "jump_A": 5.0,
    "L_alpha": "ALA ARG ASN ASP CYS GLN GLU HIS ILE LEU LYS MET "
    "PHE PRO SER THR TRP TYR VAL",
    "policy": "closed distance intervals; low angle hard, high warning; "
    "cis or trans; negative L volume hard outside closed degeneracy band",
}
CLASSES = ("bond", "angle", "peptide", "omega", "handedness")
DETAILS = 16


def roster(p: Data) -> tuple[dict[str, Rows], Data]:
    atoms = p["atoms"]
    terms = p["terms"]
    rows: dict[str, list[list[int]]] = {k: [] for k in CLASSES}
    rows["bond"] = terms["NBOND"]
    rows["angle"] = terms.get("NTHETA", [])
    neighbors: dict[int, set[int]] = defaultdict(set)
    residues: dict[int, dict[str, int]] = defaultdict(dict)
    for i, a in enumerate(atoms):
        residues[a["residue_index"]][a["name"]] = i
    other = []
    for i, j in rows["bond"]:
        neighbors[i].add(j)
        neighbors[j].add(i)
    for i, j in rows["bond"]:
        if atoms[i]["name"] == "N":
            i, j = j, i
        a, b = atoms[i], atoms[j]
        left, right = a["residue_index"], b["residue_index"]
        if left == right:
            continue
        if not (
            a["protein"] and b["protein"] and a["name"] == "C" and b["name"] == "N"
        ):
            other.append([i, j])
            continue
        rows["peptide"].append([i, j])
        x, y = residues[left].get("CA"), residues[right].get("CA")
        if x in neighbors[i] and y in neighbors[j]:
            assert x is not None and y is not None
            rows["omega"].append([x, i, j, y])
    unsupported = []
    gly = []
    for r, group in residues.items():
        name = atoms[next(iter(group.values()))]["residue_name"]
        if name == "GLY":
            gly.append(r)
            continue
        if (
            name not in PROFILE["L_alpha"].split()
            or not {"N", "CA", "C", "CB"} <= group.keys()
        ):
            unsupported.append(r)
            continue
        ca = group["CA"]
        ligands = {group[k] for k in ("N", "C", "CB")}
        extra = neighbors[ca] - ligands
        if (
            ligands <= neighbors[ca]
            and len(extra) <= 1
            and all(
                atoms[j]["name"] == "HA" and atoms[j]["residue_index"] == r
                for j in extra
            )
        ):
            rows["handedness"].append([group["N"], ca, group["C"], group["CB"]])
        else:
            unsupported.append(r)
    arrays = {k: np.asarray(v, dtype=np.intp) for k, v in rows.items()}
    return arrays, dict(
        per_frame={k: len(v) for k, v in rows.items()},
        unsupported_stereo_residues=unsupported,
        glycine_inapplicable=gly,
        other_inter_residue_bonds=other,
        unavailable_omega=len(rows["peptide"]) - len(rows["omega"]),
        unbonded_slots=[i for i in range(len(atoms)) if not neighbors[i]],
    )


def cell_evidence(cell: XYZ | None, trust: str | None) -> Data:
    if cell is None:
        return dict(issue="absent", raw=None, lengths_A=None)
    raw = [float(v) if np.isfinite(v) else float(v).hex() for v in cell]
    issue = _cell_issue(cell)
    if not issue:
        angles = cell[[1, 3, 4]]
        if not trust:
            issue = "untrusted cell basis"
        elif not np.all(angles == (0 if trust == "orthogonal-cosines" else 90)):
            issue = "incompatible convention or unsupported triclinic cell"
    return dict(
        raw=raw, issue=issue, lengths_A=None if issue else cell[[0, 2, 5]].tolist()
    )


def _norm(v: XYZ) -> XYZ:
    return np.asarray(np.sqrt(np.sum(v * v, axis=1)), dtype=np.float64)


def _unit(v: XYZ) -> XYZ:
    with np.errstate(divide="ignore", invalid="ignore"):
        return v / _norm(v)[:, None]


def measure(key: str, xyz: XYZ, rows: Rows) -> XYZ:
    a, b = xyz[rows[:, 0]], xyz[rows[:, 1]]
    if key in ("bond", "peptide"):
        return _norm(a - b)
    c = xyz[rows[:, 2]]
    u, v = _unit(a - b), _unit(c - b)
    if key == "angle":
        return np.asarray(
            np.degrees(np.arccos(np.clip(np.sum(u * v, axis=1), -1, 1))),
            dtype=np.float64,
        )
    d = xyz[rows[:, 3]]
    if key == "handedness":
        # As for the angle cosines, bound normalized roundoff before recording
        # extrema or classifying. A zero-length vector still yields NaN.
        signed = np.sum(np.cross(u, v) * _unit(d - b), axis=1)
        return np.asarray(np.clip(signed, -1.0, 1.0), dtype=np.float64)
    left, right = _unit(np.cross(u, v)), _unit(np.cross(d - c, v))
    return np.asarray(
        np.degrees(np.arccos(np.clip(np.sum(left * right, axis=1), -1, 1))),
        dtype=np.float64,
    )


def classify(key: str, v: XYZ) -> NDArray[np.int8]:
    """0 compatible, 1 warning, 2 contradiction, 3 indeterminate."""
    code = np.zeros(len(v), dtype=np.int8)
    if key in ("bond", "peptide"):
        low, high = PROFILE[key + "_A"]
        code[(v < low) | (v > high)] = 2
    elif key == "angle":
        low, high = PROFILE["angle_deg"]
        code[v < low] = 2
        code[v > high] = 1
    elif key == "omega":
        code[np.minimum(v, 180 - v) > PROFILE["planarity_deg"]] = 1
    else:
        limit = PROFILE["signed_volume_fraction"]
        code[v < -limit] = 2
        code[np.abs(v) <= limit] = 3
    code[~np.isfinite(v)] = 3
    return code


def _mic(delta: XYZ, cell: Data) -> XYZ | None:
    if cell["lengths_A"] is None:
        return None
    box = np.asarray(cell["lengths_A"])
    # Avoid overflow in the ratio for very small cell lengths.
    wrapped = np.remainder(np.abs(delta), box)
    return _norm(np.minimum(wrapped, box - wrapped))


def check_frame(
    state: Data, roster: dict[str, Rows], index: int, xyz: XYZ, cell: Data
) -> None:
    for key, rows in roster.items():
        if not len(rows):
            continue
        values = measure(key, xyz, rows)
        code = classify(key, values)
        finite = values[np.isfinite(values)]
        low, high = (
            (float(finite.min()), float(finite.max())) if len(finite) else (None, None)
        )
        counts = np.bincount(code, minlength=4).tolist()
        state["frames"][key].append([index, *counts, low, high])
        mic = None
        if key in state["sensitivity"] and counts[2]:
            pairs = rows[code == 2]
            mic = _mic(xyz[pairs[:, 0]] - xyz[pairs[:, 1]], cell)
            state["sensitivity"][key].append(
                [
                    index,
                    counts[2],
                    None if mic is None else int((classify(key, mic) == 2).sum()),
                ]
            )
        for status, label in enumerate(
            ("warning", "contradiction", "indeterminate"), 1
        ):
            details = state["examples"][key][label]
            if not counts[status] or len(details) >= DETAILS:
                continue
            for ordinal, j in enumerate(
                np.flatnonzero(code == status)[: DETAILS - len(details)]
            ):
                row = rows[j]
                value = values[j]
                event = dict(
                    file_index=index,
                    slots=row.tolist(),
                    value=float(value) if np.isfinite(value) else None,
                )
                if key in ("bond", "peptide"):
                    event["mic_A"] = float(mic[ordinal]) if mic is not None else None
                details.append(event)


def _runs(indices: list[int]) -> list[list[int]]:
    runs: list[list[int]] = []
    for i in sorted(indices):
        if runs and i == runs[-1][1] + 1:
            runs[-1][1] = i
        else:
            runs.append([i, i])
    return runs


def summary(state: Data, n: int) -> Data:
    outcome: Data = {}
    for key, rows in state["frames"].items():
        size = state["roster"]["per_frame"][key]
        totals = [sum(row[j] for row in rows) for j in range(1, 5)]
        labels = ["compatible", "warning", "contradiction", "indeterminate"]
        scope = state["roster"]
        if size:
            applicability = "tested" if len(rows) == n else "untested frames"
        elif (key == "handedness" and scope["unsupported_stereo_residues"]) or (
            key == "omega" and scope["unavailable_omega"]
        ):
            applicability = "unsupported"
        elif key in ("bond", "angle"):
            applicability = "no supplied terms"
        else:
            applicability = "inapplicable"
        outcome[key] = dict(
            applicability=applicability,
            expected=n * size,
            tested=sum(totals),
            distribution=dict(zip(labels, totals, strict=True)),
            minimum=min((r[5] for r in rows if r[5] is not None), default=None),
            maximum=max((r[6] for r in rows if r[6] is not None), default=None),
            contradiction_runs=_runs([r[0] for r in rows if r[3]]),
            warning_runs=_runs([r[0] for r in rows if r[2]]),
            truncated=[
                label
                for label, t in zip(labels[1:], totals[1:], strict=True)
                if t > DETAILS
            ],
        )
    return outcome
