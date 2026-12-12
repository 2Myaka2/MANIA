"""Generate tiny synthetic PSF/DCD evidence in a new user workspace."""

import argparse
import json
import shutil
from pathlib import Path

import MDAnalysis as mda
import numpy as np
from MDAnalysis.lib.formats.libdcd import DCDFile
from MDAnalysis.units import convert

from mania.preprocessing.namd_authority import prepare_element_control
from mania.preprocessing.namd_derived import prepare_derived_topology


def _write_psf(path, atoms):
    lines = [
        "PSF NAMD",
        "",
        "         1 !NTITLE",
        " REMARKS synthetic",
        "",
        f"{len(atoms):10d} !NATOM",
    ]
    for serial, (resid, resname, name, element, mass) in enumerate(atoms, 1):
        segment = "SOL" if resname == "HOH" else "PROA"
        lines.append(
            f"{serial:10d} {segment:<8} {resid:<8} {resname:<8} {name:<8} "
            f"{element:<4} {0:14.6f}{mass:14.4f}{0:8d}"
        )
    path.write_text(
        "\n".join(lines) + "\n\n         0 !NBOND: bonds\n", encoding="ascii"
    )


def _write_dcd(path, xyz, *, title, first, stride, timestep):
    cell = np.array([40, 0, 40, 0, 0, 40], dtype=np.float64)
    with DCDFile(str(path), "w") as stream:
        stream.write_header(
            title, xyz.shape[1], first, stride, convert(timestep, "ps", "AKMA"), 1
        )
        for positions in xyz:
            stream.write(positions, cell)


def prepare_fixture(root, *, subset=False):
    """Create the identity export, or an ordered subset of a different source."""
    root = Path(root).absolute()
    root.mkdir(exist_ok=False)
    for name in ("raw", "prepared", "order", "export", "elements", "toppar"):
        (root / name).mkdir()
    nframes = 11 if subset else 8
    residues = 5 if subset else 4
    atoms = [(i + 1, "ALA", "CA", "C", 12.011) for i in range(residues)]
    atoms.append((residues + 1, "HOH", "O", "O", 15.999))
    slots = [2, 0, 1, residues] if subset else list(range(len(atoms)))
    frames = list(range(1, 10)) if subset else list(range(nframes))
    xyz = []
    for i in range(nframes):
        if subset:
            d = 13 if i == 5 else 3.75
            positions = [(0, 0, 0), (d, 0, 0), (0, 12, 1), (12, 0, 3), (16, 5, 6)]
        else:
            d = (3.5, 8.0, 3.75, 12.0)[i % 4]
            z = (9.0, 3.5, 4.0, 3.25)[i % 4]
            positions = [(0, 0, 0), (4, 0, 0), (0, d, 0), (4, 0, z)]
        positions.append((1, 2, 2))
        xyz.append(positions)
    xyz = np.asarray(xyz, dtype=np.float32)
    raw, prepared = root / "raw", root / "prepared"
    _write_psf(raw / "original.psf", atoms)
    _write_psf(prepared / "derivative.psf", [atoms[i] for i in slots])
    _write_dcd(
        raw / "original.dcd",
        xyz,
        title="FILENAME=original.dcd CREATED BY NAMD",
        first=5,
        stride=5,
        timestep=0.002,
    )
    _write_dcd(
        prepared / "derivative.dcd",
        xyz[frames][:, slots],
        title="SYNTHETIC EXPORT" if subset else "",
        first=101,
        stride=7,
        timestep=0.02,
    )
    (raw / "original.conf").write_text(
        "structure original.psf\ndcdfile original.dcd\ntimestep 2.0\n"
        f"dcdfreq 5\nfirsttimestep 0\nnumsteps {5 * nframes}\n"
    )
    (raw / "original.log").write_text(
        "Info: TIMESTEP 2\nInfo: DCD FREQUENCY 5\n"
        f"Info: NUMBER OF STEPS {5 * nframes}\nInfo: DCD FIRST STEP 5\n"
        "Info: STRUCTURE FILE original.psf\nInfo: DCD FILENAME original.dcd\n"
        + "".join(
            f"WRITING COORDINATES TO DCD FILE original.dcd AT STEP {5 * (i + 1)}\n"
            for i in range(nframes)
        )
    )
    atom_map, export = root / "export/map.json", root / "export/export.json"
    atom_map.write_text(json.dumps(slots))
    export.write_text(
        json.dumps(
            dict(
                tool="MDAnalysis",
                version=mda.__version__,
                operation="ordered_dcd_extraction",
                transformation="none",
                ordered_parent_indices=slots,
                source_frames=frames,
            )
        )
    )
    prepare_derived_topology(
        root / "order/derived.json",
        parent_psf=raw / "original.psf",
        parent_dcd=raw / "original.dcd",
        derived_psf=prepared / "derivative.psf",
        derived_dcd=prepared / "derivative.dcd",
        atom_map=atom_map,
        export=export,
        config=raw / "original.conf",
        log=raw / "original.log",
    )
    (root / "toppar/synthetic.rtf").write_text(
        "MASS -1 C 12.011 C\nMASS -1 O 15.999 O\n"
    )
    prepare_element_control(
        prepared / "derivative.psf", root / "toppar", root / "elements/control.json"
    )
    shutil.copyfile(
        Path(__file__).with_name("frame-only.yaml"), root / "frame-only.yaml"
    )
    return root


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("new_workspace", type=Path)
    prepare_fixture(parser.parse_args().new_workspace)
