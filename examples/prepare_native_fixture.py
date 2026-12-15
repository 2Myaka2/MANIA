"""Create two independent synthetic archives for the native preparation tutorial."""

import argparse
import runpy
import struct
from pathlib import Path


def _record(data):
    marker = struct.pack("<i", len(data))
    return marker + data + marker


def _trajectory(path, historical_name, atoms, frames):
    # Independent binary fixture: little-endian CHARMM coordinate DCD, cosine cells.
    frequency = 50_000
    header = struct.pack(
        "<4s9if10i",
        b"CORD",
        frames,
        frequency,
        frequency,
        frequency * frames,
        0,
        0,
        0,
        0,
        0,
        2 / 48.88821,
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
    names = (
        f"REMARKS FILENAME={historical_name} CREATED BY NAMD",
        "REMARKS DATE: 01/01/26 CREATED BY USER: synthetic",
    )
    with path.open("xb") as stream:
        stream.write(_record(header))
        stream.write(
            _record(
                struct.pack("<i", 2) + b"".join(n.encode().ljust(80) for n in names)
            )
        )
        stream.write(_record(struct.pack("<i", atoms)))
        for frame in range(frames):
            stream.write(_record(struct.pack("<6d", 40, 0, 40, 0, 0, 40)))
            for axis in range(3):
                points = [
                    (0, 0, 0),
                    (12, 0, 0),
                    (0, 12, 1),
                    (3, 0, 0),
                    (1, 2, 2),
                    (5, 5, 0),
                ]
                coords = [points[i][axis] + frame % 2 for i in range(atoms)]
                stream.write(_record(struct.pack(f"<{atoms}f", *coords)))


def create(root, frames=1000):
    root.mkdir(exist_ok=False)
    parameters = root / "shared"
    parameters.mkdir()
    (parameters / "direct.prm").write_text("MASS -1 C 12.011 C\n")
    # The fixture constructor defines type QO as oxygen. Its MASS line omits
    # the explicit element so the operator exercises a deliberate, scoped review.
    (parameters / "review.prm").write_text(
        "MASS -1 QO 15.999 ! synthetic oxygen site\n"
    )
    (parameters / "decoy.prm").write_text("MASS -1 QO 15.999 N\n")
    write_psf = runpy.run_path(
        str(Path(__file__).with_name("prepare_frame_only_fixture.py"))
    )["_write_psf"]
    for index, name in enumerate(("sample-a", "sample-b")):
        folder = root / name
        folder.mkdir()
        atoms = [(i + 1, "ALA", "CA", "C", 12.011) for i in range(4 + index)]
        atoms.append((len(atoms) + 1, "HOH", "O", "QO", 15.999))
        write_psf(folder / "full.psf", atoms)
        pdb = "".join(
            f"ATOM  {i:5d} {atom:^4s} {resname:3s} A{resid:4d}    "
            f"{i:8.3f}{0:8.3f}{0:8.3f}  1.00  0.00\n"
            for i, (resid, resname, atom, _, _) in enumerate(atoms, 1)
        )
        (folder / "start.pdb").write_text(pdb + "END\n")
        original = f"/synthetic/{name}"
        dcd = f"dcd/{name}.dcd"
        _trajectory(folder / (name + ".dcd"), dcd, len(atoms), frames)
        total = frames * 50_000
        config = (
            "structure top/full.psf\ncoordinates start.pdb\n"
            "parameters direct.prm\nparameters review.prm\nparameters direct.prm\n"
            f"outputname final\ndcdfile {dcd}\nnumsteps {total}\n"
            "timestep 2 ;# fs\ndcdfreq 50000\n"
            "paraTypeCharmm on\nDCDUnitCell on\nseed 21\noutputenergies 1000\n"
            "restartfreq 50000\n"
            "binaryoutput yes\nrestartname final.restart\nbinaryrestart yes\n"
            "exclude scaled1-4\n"
            "oneFourScaling 1.0\ncutoff 12\nswitching yes\nswitchdist 10\n"
            "pairlistdist 14\n"
            "stepspercycle 20\nPME yes\nPMETolerance 1e-6\nPMEGridSpacing 1\n"
            "fullElectFrequency 2\nnonbondedFreq 1\nGPUresident on\nrigidBonds all\n"
            "cellBasisVector1 40 0 0\n"
            "cellBasisVector2 0 40 0\ncellBasisVector3 0 0 40\n"
            "cellOrigin 0 0 0\nwrapAll on\ntemperature 300\nlangevin yes\n"
            "langevinDamping 1\n"
            "langevinTemp 300\nlangevinHydrogen off\nuseGroupPressure yes\n"
            "useFlexibleCell no\n"
            "useConstantArea no\nlangevinPiston on\nlangevinPistonTarget 1\n"
            "langevinPistonPeriod 200\n"
            "langevinPistonDecay 100\nlangevinPistonTemp 300\n"
        )
        if index:
            config = "cwd production\n" + config
        (folder / "input.conf").write_text(config)
        log = (
            f"Info: 1 NAMD 3.0.3 Linux-x86_64-multicore\nInfo: Found 1 config files.\n"
            f"Info: Changed directory to {original}\n"
            "Info: Configuration file is input.conf\n"
            "Info: STRUCTURE FILE top/full.psf\nInfo: COORDINATE PDB start.pdb\n"
            "Info: PARAMETERS direct.prm\n"
            "Info: PARAMETERS review.prm\nInfo: PARAMETERS direct.prm\n"
            f"Info: DCD FILENAME {dcd}\n"
            f"Info: TIMESTEP 2\nInfo: NUMBER OF STEPS {total}\n"
            "Info: DCD FREQUENCY 50000\nInfo: DCD FIRST STEP 50000\n"
            "Info: INITIAL TEMPERATURE 300 K\nInfo: RANDOM NUMBER SEED 21\n"
            "Info: RESTART FILENAME final.restart\nInfo: RESTART FREQUENCY 50000\n"
        )
        writes = "".join(
            f"WRITING COORDINATES TO DCD FILE {dcd} AT STEP {i * 50_000}\n"
            for i in range(1, frames + 1)
        )
        (folder / "input.log").write_text(
            log + writes + f"WRITING COORDINATES TO OUTPUT FILE AT STEP {total}\n"
            f"CLOSING COORDINATE DCD FILE {dcd}\n[Partition 0][Node 0] End of program\n"
        )
        (folder / "final.coor").write_bytes(
            struct.pack("<i", len(atoms)) + bytes(24 * len(atoms))
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    create(parser.parse_args().directory)
