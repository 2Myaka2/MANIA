"""Synthetic non-prefix protein export, no parental DCD or ordered map provided."""

import argparse
import json
import runpy
from pathlib import Path

import numpy as np
from MDAnalysis.lib.formats.libdcd import DCDFile


def create(root: Path, *, fault: bool = False):
    example = Path(__file__).with_name("prepare_diagnostic_fixture.py")
    request = runpy.run_path(str(example))["create"](root, fault)
    with DCDFile(str(root / "slots.dcd")) as stream:
        xyz = np.stack([f.xyz.copy() for f in stream])
    # Deliberately artificial. At cutoff 1 A, file 4 has no events at all.
    xyz[[1, 7], 7:, :] += np.array([-12, 0, 0.875], dtype=np.float32)
    with DCDFile(str(root / "export.dcd"), "w") as stream:
        stream.write_header("Synthetic only", 14, 0, 1, 1.0, 1)
        for frame in xyz:
            stream.write(frame, np.array([40.0, 0, 40, 0, 0, 40]))
    (root / "definitions.prm").write_text("MASS 1 C 12 C\nMASS 2 N 14 N\nMASS 3 OW\n")
    request.update(
        definitions=["definitions.prm"],
        replicas=[dict(name="example", dcd="export.dcd", frames=[1, 4, 7])],
    )
    (root / "selected.json").write_text(json.dumps(request, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--fault", action="store_true")
    args = parser.parse_args()
    create(args.workspace, fault=args.fault)
