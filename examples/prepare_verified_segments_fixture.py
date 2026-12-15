"""Generate two synthetic NAMD source segments and a pure ordered subset export."""

import argparse
import json
import runpy
import shutil
import struct
from pathlib import Path

import MDAnalysis as mda
import numpy as np

from mania.preprocessing.namd_authority import prepare_element_control
from mania.preprocessing.namd_derived import prepare_segmented_topology
from mania.preprocessing.namd_segments import SegmentInput, prepare_segment_lineage

# Both tutorials use the same small PSF and derivative-DCD writers.
_writers = runpy.run_path(
    str(Path(__file__).with_name("prepare_frame_only_fixture.py"))
)
_write_psf = _writers["_write_psf"]
_write_dcd = _writers["_write_dcd"]


def _parent_dcd(path, xyz, first_step, frequency):
    """Emit the small NAMD CORD fixture, including its final integration step."""

    def record(payload):
        marker = struct.pack("<i", len(payload))
        return marker + payload + marker

    last_step = first_step + (len(xyz) - 1) * frequency
    control = struct.pack(
        "<4s9if10i",
        b"CORD",
        len(xyz),
        first_step,
        frequency,
        last_step,
        0,
        0,
        0,
        0,
        0,
        2.0 / 48.88821,
        1,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        24,
    )
    title = f"REMARKS FILENAME={path.name} CREATED BY NAMD".encode("ascii")
    with path.open("xb") as stream:
        stream.write(record(control))
        stream.write(record(struct.pack("<i", 1) + title.ljust(80, b" ")))
        stream.write(record(struct.pack("<i", xyz.shape[1])))
        for frame in xyz:
            stream.write(record(struct.pack("<6d", 40, 0, 40, 0, 0, 40)))
            for component in frame.T:
                stream.write(record(component.astype("<f4").tobytes()))


def _segment(raw, label, start, xyz, *, restart):
    frequency = 5000
    end = start + len(xyz) * frequency
    dcd = raw / (label + ".dcd")
    conf = raw / (label + ".conf")
    log = raw / (label + ".log")
    _parent_dcd(dcd, xyz, start + frequency, frequency)
    directives = [
        f"set job {label}",
        "structure original.psf",
        "timestep 2.0",
        "dcdfreq 5000 ;# one coordinate write per 10 ps",
        f"firsttimestep {start}",
        "outputname $job",
    ]
    info = [
        "Info: 1 NAMD 3.0.1 synthetic evidence",
        "Info: STRUCTURE FILE original.psf",
        "Info: TIMESTEP 2.0",
        "Info: NUMBER OF STEPS 0",
        f"Info: DCD FILENAME {label}.dcd",
        "Info: DCD FREQUENCY 5000",
        f"Info: DCD FIRST STEP {start + frequency}",
    ]
    if restart:
        directives.extend(
            ["bincoordinates first.restart.coor", "binvelocities first.restart.vel"]
        )
        info.extend(
            [
                "Info: BINARY COORDINATES first.restart.coor",
                "Info: VELOCITY FILE first.restart.vel",
            ]
        )
    else:
        directives.extend(
            ["restartname first.restart", f"restartfreq {end}", "binaryrestart yes"]
        )
        info.extend(
            ["Info: RESTART FILENAME first.restart", f"Info: RESTART FREQUENCY {end}"]
        )
    runs = (
        [len(xyz) * frequency] if restart else [frequency, (len(xyz) - 1) * frequency]
    )
    step = start
    for length in runs:
        directives.append(f"run {length}")
        info.append(f"TCL: Running for {length} steps")
        for _ in range(length // frequency):
            step += frequency
            info.append(f"WRITING COORDINATES TO DCD FILE {label}.dcd AT STEP {step}")
    if not restart:
        for kind, suffix, values in (
            ("COORDINATES", "coor", xyz[-1]),
            ("VELOCITIES", "vel", np.zeros_like(xyz[-1])),
        ):
            info.extend(
                [
                    f"WRITING {kind} TO RESTART FILE AT STEP {end}",
                    f"FINISHED WRITING RESTART {kind}",
                ]
            )
            (raw / ("first.restart." + suffix)).write_bytes(
                struct.pack("<i", len(values)) + values.astype("<f8").tobytes()
            )
    info.extend(
        [
            f"WRITING COORDINATES TO OUTPUT FILE AT STEP {end}",
            f"CLOSING COORDINATE DCD FILE {label}.dcd",
            "[Partition 0][Node 0] End of program",
        ]
    )
    conf.write_text("\n".join(directives) + "\n", encoding="ascii")
    log.write_text("\n".join(info) + "\n", encoding="ascii")
    return SegmentInput(label, conf, log, dcd)


def prepare_fixture(root, *, records=True, solvent_origin=(0, 3, 3)):
    """Create a fresh workspace. Set records=False to exercise the preparation CLI."""
    root = Path(root).absolute()
    root.mkdir(exist_ok=False)
    for name in ("raw", "prepared", "export", "lineage", "order", "elements", "toppar"):
        (root / name).mkdir()
    raw, prepared = root / "raw", root / "prepared"
    atoms = [(i + 1, "ALA", "CA", "C", 12.011) for i in range(4)]
    atoms.append((5, "HOH", "O", "O", 15.999))
    slots = [2, 0, 1, 3, 4]
    _write_psf(raw / "original.psf", atoms)
    _write_psf(prepared / "derivative.psf", [atoms[i] for i in slots])
    frames = np.asarray(
        [
            [(0, 0, 0), (d, 0, 0), (0, 14, 1), (12, 0, 7), solvent_origin]
            for d in (3.75, 12, 3.75, 11, 6, 4)
        ],
        dtype=np.float32,
    )
    frames += np.arange(len(frames), dtype=np.float32)[:, None, None] / 8
    segments = (
        _segment(raw, "first", 0, frames[:3], restart=False),
        _segment(raw, "second", 15000, frames[3:], restart=True),
    )
    selected = (0, 1, 2, 4, 5)
    _write_dcd(
        prepared / "derivative.dcd",
        frames[list(selected)][:, slots],
        title="",
        first=0,
        stride=1,
        timestep=1.0,
    )
    atom_map, export = root / "export/map.json", root / "export/export.json"
    atom_map.write_text(json.dumps(slots), encoding="utf-8")
    export.write_text(
        json.dumps(
            dict(
                tool="MDAnalysis",
                version=mda.__version__,
                operation="ordered_dcd_extraction",
                transformation="none",
                ordered_parent_indices=slots,
                source_frames=[
                    dict(segment_id=segments[i // 3].segment_id, parent_frame=i % 3)
                    for i in selected
                ],
            )
        ),
        encoding="utf-8",
    )
    (root / "toppar/synthetic.rtf").write_text(
        "MASS -1 C 12.011 C\nMASS -1 O 15.999 O\n", encoding="ascii"
    )
    prepare_element_control(
        prepared / "derivative.psf", root / "toppar", root / "elements/control.json"
    )
    if records:
        lineage = root / "lineage/segments.json"
        prepare_segment_lineage(
            source_root=root,
            parent_psf=raw / "original.psf",
            derived_psf=prepared / "derivative.psf",
            derived_dcd=prepared / "derivative.dcd",
            atom_map=atom_map,
            export=export,
            segments=segments,
            output=lineage,
        )
        prepare_segmented_topology(
            root / "order/derived.json", lineage_path=lineage, source_root=root
        )
    shutil.copyfile(
        Path(__file__).with_name("verified-segments.yaml"),
        root / "verified-segments.yaml",
    )
    return root


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    parser.add_argument(
        "--originals-only",
        action="store_true",
        help="Leave lineage and order for explicit preparation",
    )
    args = parser.parse_args()
    print(prepare_fixture(args.workspace, records=not args.originals_only))
