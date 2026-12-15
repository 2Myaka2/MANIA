"""Strict supplied annotations, never inferred biology or default authority."""

from pathlib import Path

from mania.biological_annotations import SystemAnnotations
from mania.canonical_reference import ProteinReference
from mania.canonical_reference_io import _read_model


def read_system_annotations(
    path: str | Path,
    *,
    reference: ProteinReference,
) -> SystemAnnotations:
    annotations = _read_model(path, SystemAnnotations)
    annotations.validate_reference(reference)
    return annotations
