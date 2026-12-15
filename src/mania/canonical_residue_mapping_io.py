"""Read an explicit mapping and bind it to its supplied reference."""

from pathlib import Path

from mania.canonical_reference import ProteinReference
from mania.canonical_reference_io import _read_model
from mania.canonical_residue_mapping import ResidueMappingTable


def read_residue_mapping(
    path: str | Path,
    *,
    reference: ProteinReference,
) -> ResidueMappingTable:
    table = _read_model(path, ResidueMappingTable)
    table.validate_reference(reference)
    return table
