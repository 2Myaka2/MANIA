"""Small synthetic coordinate export without a parent trajectory or clock."""

import argparse
import json
from pathlib import Path

import numpy as np
from MDAnalysis.lib.formats.libdcd import DCDFile


def create(root: Path, fault: bool = False):
    root.mkdir(exist_ok=False)
    atoms = []
    xyz = []
    bonds = []
    angles = []
    for n, seg in enumerate(("A", "B")):
        offset = len(atoms)
        atoms.append(f"W {2 * n + 1} HOH O OW 0 16 0")
        for a in ("N", "CA", "C", "CB"):
            mass = 14 if a == "N" else 12
            atoms.append(f"{seg} 1A ALA {a} {a[0]} 0 {mass} 0")
        atoms.append(f"W {2 * n + 2} HOH O OW 0 16 0")
        for a in ("N", "CA", "C"):
            mass = 14 if a == "N" else 12
            atoms.append(f"{seg} 2 GLY {a} {a[0]} 0 {mass} 0")
        for i, j in [(2, 3), (3, 4), (3, 5), (4, 7), (7, 8), (8, 9)]:
            bonds.append(f"{offset + i} {offset + j}")
        for i, j, k in [(2, 3, 4), (3, 4, 7), (4, 7, 8)]:
            angles.append(f"{offset + i} {offset + j} {offset + k}")
        xyz.extend(
            np.array(
                [
                    [0, 1.45, 0],
                    [0, 0, 0],
                    [1.5, 0, 0],
                    [0, 0, -1.5],
                    [2.1, 1.2, 0],
                    [3.55, 1.2, 0],
                    [4.2, 2.52, 0],
                ]
            )
            + [12 * n, 0, 0]
        )
    lines = [
        "PSF NAMD",
        "",
        "1 !NTITLE",
        " REMARKS artificial",
        "",
        f"{len(atoms)} !NATOM",
    ]
    lines.extend(f"{i} {a}" for i, a in enumerate(atoms, 1))
    for label, terms, width in (("NBOND", bonds, 4), ("NTHETA", angles, 3)):
        lines.extend(["", f"{len(terms)} !{label}"])
        lines.extend(
            " ".join(terms[i : i + width]) for i in range(0, len(terms), width)
        )
    lines.extend(["", "0 !NPHI", "", "0 !NIMPHI", "", "1 0 !NGRP NST2", "0 0 0", ""])
    (root / "full.psf").write_text("\n".join(lines))
    with DCDFile(str(root / "slots.dcd"), "w") as stream:
        stream.write_header("Synthetic only", len(xyz), 0, 1, 1.0, 1)
        for i in range(9):
            frame = np.asarray(xyz, dtype=np.float32) + [0, 0, i / 8]
            if fault and i == 6:
                frame[[1, 8]] = frame[[8, 1]]
            stream.write(frame.astype(np.float32), np.array([40.0, 0, 40, 0, 0, 40]))
    request = dict(
        schema_version="mania.export_request.v1",
        psf="full.psf",
        replicas=[dict(name="example", dcd="slots.dcd", frames="all")],
    )
    (root / "request.json").write_text(json.dumps(request, indent=2) + "\n")
    return request


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("new_workspace", type=Path)
    parser.add_argument("--fault", action="store_true")
    args = parser.parse_args()
    create(args.new_workspace, args.fault)
