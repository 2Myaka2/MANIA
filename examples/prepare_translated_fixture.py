"""Synthetic external producer for the independent prepared-segment example."""

import argparse
import hashlib
import json
import runpy
from pathlib import Path

import numpy as np
import yaml
from MDAnalysis.lib.formats.libdcd import DCDFile

from mania.preprocessing.namd_authority import prepare_element_control


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def create(root, *, solvent_origin=(0, 3, 3)):
    helpers = runpy.run_path(
        str(Path(__file__).with_name("prepare_verified_segments_fixture.py"))
    )
    root = helpers["prepare_fixture"](root, solvent_origin=solvent_origin)
    parent = root / "elements/parent.json"
    prepare_element_control(root / "raw/original.psf", root / "toppar", parent)
    subset = root / "prepared/derivative.dcd"
    prepared = root / "prepared/translated.dcd"
    with DCDFile(str(subset)) as source:
        xyz = np.stack([f.xyz.copy() for f in source])
    # The producer moves the complete solvent group by one box along x.
    xyz[:, 4, 0] += 40
    helpers["_write_dcd"](
        prepared, xyz, title="external example", first=0, stride=1, timestep=1.0
    )
    frames = []
    for i, step in enumerate([5000, 10000, 15000, 25000, 30000]):
        frames.append(
            dict(
                file_index=i,
                segment_id="first" if i < 3 else "second",
                parent_frame=i if i < 3 else i - 2,
                step=step,
                lengths_A=[40.0, 40.0, 40.0],
                shifts=[[0, 0, 0], [1, 0, 0]],
            )
        )
    doc = dict(
        schema_version="mania.segment_preparation.v1",
        producer="synthetic_example",
        version="1",
        units="angstrom",
        operation="ordered_subset_then_integer_translation",
        cell_source="parent_dcd_orthogonal_cosines",
        precision="binary64_then_binary32",
        order_sha256=sha(root / "order/derived.json"),
        elements_sha256=sha(root / "elements/control.json"),
        parent_elements_sha256=sha(parent),
        raw_sha256=sha(subset),
        prepared_sha256=sha(prepared),
        groups=[[0, 1, 2, 3], [4]],
        frames=frames,
    )
    ops = root / "operations.json"
    ops.write_text(json.dumps(doc, indent=2))
    cfg = yaml.safe_load((root / "verified-segments.yaml").read_text())
    cfg["schema_version"] = "mania.run_config.v5"
    system = cfg["systems"][0]
    system.update(
        trajectories=["prepared/translated.dcd"],
        preparation=dict(
            kind="prepared_segments",
            raw_subset="prepared/derivative.dcd",
            parent_elements="elements/parent.json",
            operations="operations.json",
            operations_sha256=sha(ops),
        ),
    )
    cfg["output"]["root"] = "results-translated"
    (root / "translated.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    create(parser.parse_args().workspace)
