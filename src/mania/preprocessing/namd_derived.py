"""Re-read an external PSF and replay pure, ordered native-DCD extraction.

Only explicit preparation and full verification open or hash trajectory bytes.
The coordinate proof concerns XYZ slots. It grants no scientific time or PBC.
"""

from __future__ import annotations

import math
import re
import struct
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from importlib import import_module
from itertools import groupby, pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, NamedTuple, Self

import numpy as np
from pydantic import Field, ValidationError, model_validator

from mania.output_paths import (
    _dcd_byte_order as _dcd_byte_order,
)
from mania.output_paths import (
    require_input_file,
    safe_absolute,
    validate_output_root,
)
from mania.preprocessing.molecular_partner_metadata_io import read_strict_json
from mania.preprocessing.namd_authority import (
    AuthorityModel,
    LegacyConfigError,
    PositiveInt,
    SourceIdentity,
    _check_legacy_comment,
    _literal_steps,
    derive_time,
    literal_config,
    read_control,
    source_identity,
)
from mania.preprocessing.namd_literal import literal_line
from mania.preprocessing.scientific_runtime import PreprocessingOptionalDependencyError
from mania.run_config import Text, _path

if TYPE_CHECKING:
    from mania.preprocessing.namd_segments import LineageRecord

Index = Annotated[int, Field(ge=0)]
_ERROR = Literal["missing", "stale", "inconsistent", "unavailable"]
_SOURCE_ROLES = (
    "parent_psf",
    "parent_dcd",
    "derived_psf",
    "derived_dcd",
    "atom_map",
    "export",
    "config",
    "log",
)
_TRAJECTORIES = {"parent_dcd", "derived_dcd"}
_Verification = Literal["bounded", "bindings", "full"]


class DerivedEvidenceError(ValueError):
    """Distinguish a missing source, stale binding or contradictory evidence."""

    def __init__(self, code: _ERROR, role: str, message: str) -> None:
        super().__init__(f"{role}: {message}")
        self.code = code
        self.role = role


class ExportProcedure(AuthorityModel):
    """An observed external export. Array position is the derived local index."""

    tool: Text
    version: Text
    operation: Literal["ordered_dcd_extraction"]
    transformation: Literal["none"]
    ordered_parent_indices: tuple[Index, ...] = Field(min_length=1)
    source_frames: tuple[Index, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def check_rosters(self) -> Self:
        if len(set(self.ordered_parent_indices)) != len(self.ordered_parent_indices):
            raise ValueError("The export repeats a parent atom index")
        if any(b <= a for a, b in pairwise(self.source_frames)):
            raise ValueError("Source frame indices must be unique and increasing")
        return self


class DerivedTopologyRecord(AuthorityModel):
    """A closed v1 record. Its bytes alone are never a coordinate-order proof."""

    schema_version: Literal["mania.namd_derived_topology.v1"]
    source_root: Text
    parent_order: Literal["native_namd_literal_config_log_and_header"]
    representation: Literal["untransformed_dcd_xyz_float32_bits"]
    serial_convention: Literal["local_and_parent_psf_serials_equal_own_index_plus_one"]
    parent_psf: SourceIdentity
    parent_dcd: SourceIdentity
    derived_psf: SourceIdentity
    derived_dcd: SourceIdentity
    atom_map: SourceIdentity
    export: SourceIdentity
    config: SourceIdentity
    log: SourceIdentity
    procedure: ExportProcedure
    parent_atom_count: PositiveInt
    derived_atom_count: PositiveInt
    derived_frame_count: PositiveInt


class SegmentedTopologyRecord(AuthorityModel):
    """The coordinate proof for the same roster and atom map bound by lineage."""

    schema_version: Literal["mania.namd_derived_topology.v2"]
    source_root: Text
    parent_order: Literal["verified_namd_segment_lineage"]
    representation: Literal["untransformed_dcd_xyz_float32_bits"]
    serial_convention: Literal["local_and_parent_psf_serials_equal_own_index_plus_one"]
    lineage: SourceIdentity
    parent_atom_count: PositiveInt
    derived_atom_count: PositiveInt
    derived_frame_count: PositiveInt


@contextmanager
def _at(role: str) -> Iterator[None]:
    try:
        yield
    except DerivedEvidenceError:
        raise
    except (ImportError, PreprocessingOptionalDependencyError) as exc:
        raise DerivedEvidenceError(
            "unavailable", role, "The optional MDAnalysis reader is unavailable"
        ) from exc
    except (FileNotFoundError, PermissionError) as exc:
        code: _ERROR = (
            "missing" if isinstance(exc, FileNotFoundError) else "unavailable"
        )
        raise DerivedEvidenceError(
            code, role, exc.strerror or "Cannot read file"
        ) from exc
    except ValidationError as exc:
        errors = exc.errors(
            include_input=False, include_url=False, include_context=False
        )
        details = ", ".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in errors
        )
        raise DerivedEvidenceError("inconsistent", role, details) from exc
    except (ValueError, OSError, ArithmeticError, EOFError, StopIteration) as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            raise DerivedEvidenceError(
                "missing", role, "Required file is missing"
            ) from exc
        raise DerivedEvidenceError("inconsistent", role, str(exc)) from exc


class _FileState(NamedTuple):
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int


def _state(path: Path) -> _FileState:
    st = path.stat()
    return _FileState(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _input_path(
    role: str,
    value: str | Path,
    *,
    stored: bool = False,
    root: Path | None = None,
) -> Path:
    with _at(role):
        path = _path(value)
        if stored and (not path.is_absolute() or str(path) != value):
            raise ValueError(
                "Stored source identity requires a canonical absolute path"
            )
        candidate = path.absolute()
        if root is not None and not candidate.is_relative_to(root):
            raise ValueError("Nested source lies outside the declared source root")
        actual = require_input_file(candidate)
        if role in _TRAJECTORIES and actual.suffix.lower() != ".dcd":
            raise ValueError("Expected the explicit DCD role")
        if role in {"parent_psf", "derived_psf"} and actual.suffix.lower() != ".psf":
            raise ValueError("Expected the explicit PSF role")
        if role not in _TRAJECTORIES and actual.suffix.lower() == ".dcd":
            raise ValueError("A trajectory cannot serve as text evidence")
        return actual


def _bound_source_root(record_path: Path, source_root: str | Path | None) -> Path:
    with _at("source_root"):
        root = (
            record_path.parent.parent
            if source_root is None
            else _path(source_root).absolute()
        )
        root = safe_absolute(root)
        if not root.is_dir() or root == root.parent:
            raise ValueError(
                "An existing source workspace below the filesystem root is required"
            )
        return root


def _separate_record(record_path: Path, paths: dict[str, Path]) -> None:
    if any(p.is_relative_to(record_path.parent) for p in paths.values()):
        raise DerivedEvidenceError(
            "inconsistent",
            "record",
            "Evidence directory must be separate from input files",
        )


def _text_input(path: Path) -> None:
    # A renamed binary trajectory must not be consumed as text in bounded inspection.
    with path.open("rb") as stream:
        if b"\x00" in stream.read(8):
            raise ValueError("Binary input in a text evidence role")


def _states(paths: dict[str, Path]) -> dict[str, _FileState]:
    result = {}
    owners: dict[tuple[int, int], str] = {}
    for role, path in paths.items():
        with _at(role):
            require_input_file(path)
            state = _state(path)
            key = (state.device, state.inode)
            if key in owners:
                raise ValueError(f"Evidence file aliases another role ({owners[key]})")
            owners[key] = role
            result[role] = state
    return result


def _unchanged(paths: dict[str, Path], prior: dict[str, _FileState]) -> None:
    for role, current in _states(paths).items():
        if current != prior[role]:
            raise DerivedEvidenceError(
                "stale", role, "File changed during verification"
            )


def _source_identities(
    paths: dict[str, Path],
    states: dict[str, _FileState],
    record: DerivedTopologyRecord | None,
    *,
    full: bool,
) -> dict[str, SourceIdentity]:
    result = {}
    for role in _SOURCE_ROLES:
        with _at(role):
            expected = getattr(record, role) if record is not None else None
            if expected is not None and states[role].size != expected.size_bytes:
                raise DerivedEvidenceError("stale", role, "Source byte size changed")
            if role in _TRAJECTORIES and not full:
                assert expected is not None
                result[role] = expected
                continue
            if role not in _TRAJECTORIES:
                _text_input(paths[role])
            actual = source_identity(paths[role])
            if expected is not None and actual != expected:
                raise DerivedEvidenceError("stale", role, "Source SHA-256 changed")
            result[role] = actual
    return result


def _map_and_procedure(paths: dict[str, Path]) -> ExportProcedure:
    with _at("atom_map"):
        indices = read_strict_json(paths["atom_map"])
        if (
            not isinstance(indices, list)
            or not indices
            or any(type(i) is not int or i < 0 for i in indices)
            or len(set(indices)) != len(indices)
        ):
            raise ValueError(
                "Require one unique nonnegative integer for each local slot"
            )
    with _at("export"):
        procedure = read_control(paths["export"], ExportProcedure)
        if procedure.ordered_parent_indices != tuple(indices):
            raise ValueError("Recorded export atom order differs from the external map")
    return procedure


# Besides the six authority fields parsed by the existing v1 reader, permit literal
# simulation settings that cannot select, reorder, redirect or script DCD output.
# Other directives require evidence outside this single native-source route.
_NATIVE_LITERALS = frozenset(
    """structure dcdfile timestep dcdfreq firsttimestep numsteps coordinates
    parameters paratypecharmm exclude 1-4scaling switching switchdist cutoff
    pairlistdist temperature outputname outputenergies binaryoutput restartfreq
    dcdunitcell rigidbonds margin cellbasisvector1 cellbasisvector2 cellbasisvector3
    cellorigin langevin langevintemp langevindamping langevinhydrogen pme pmegridspacing
    """.split()
)


def _check_native_statements(config: Path) -> None:
    # The order proof checks all statements, including ancillary settings that
    # the legacy clock reader has no authority to interpret.
    with config.open(encoding="utf-8") as stream:
        for number, raw in enumerate(stream, 1):
            line = literal_line(number, raw)
            statement = line.before_hash
            if not statement:
                continue
            directive = statement.split()[0].lower()
            if directive in _NATIVE_LITERALS:
                _check_legacy_comment(line, directive)
            if directive not in _NATIVE_LITERALS or any(
                c in statement for c in "$[];{}\\\"'"
            ):
                raise LegacyConfigError(
                    f"Unsupported config directive on line {number}", line=number
                )


def _native_titles_match(path: Path, filename: str) -> bool:
    # libdcd's printable remarks discard bytes and title boundaries. Check the
    # original 80-byte titles so padding or a second writer cannot join a claim.
    provenance = f"FILENAME={filename} CREATED BY NAMD".encode()
    with path.open("rb") as stream:
        endian = _dcd_byte_order(stream.read(4))
        stream.seek(92)  # End of the 84-byte CORD record and its two markers.
        markers = stream.read(8)
        if len(markers) != 8:
            return False
        length, count = struct.unpack(endian + "ii", markers)
        if count < 1 or length != 4 + 80 * count:
            return False
        for index in range(count):
            record = stream.read(80)
            if len(record) != 80:
                return False
            title = record.strip(b" \x00")
            if index == 0:
                if title not in (provenance, b"REMARKS " + provenance):
                    return False
            elif title and (
                index != 1
                or not re.fullmatch(
                    rb"REMARKS DATE: \d{2}/\d{2}/\d{2} CREATED BY USER: [!-~]+",
                    title,
                )
            ):
                return False
        return stream.read(4) == struct.pack(endian + "i", length)


def check_native_order(
    *,
    psf: Path,
    dcd: Path,
    config: Path,
    log: Path,
    frame_count: int,
    header: Mapping[str, Any],
) -> None:
    """Check original-source linkage against independently observed DCD metadata."""
    paths = {
        role: _input_path(role, path)
        for role, path in (
            ("parent_psf", psf),
            ("parent_dcd", dcd),
            ("config", config),
            ("log", log),
        )
    }
    states = _states(paths)
    config, log = paths["config"], paths["log"]
    for role in ("config", "log"):
        with _at(role):
            _text_input(paths[role])
    with _at("config"):
        _check_native_statements(config)
        values = literal_config(config)
        for key, role in (("structure", "parent_psf"), ("dcdfile", "parent_dcd")):
            declared = safe_absolute(config.parent / _path(values[key]))
            if declared != paths[role]:
                raise ValueError(f"Native {key} does not identify the supplied {role}")
        frequency, start, end = _literal_steps(values)
        if frequency <= 0 or end < start or (end - start) // frequency != frame_count:
            raise ValueError(
                "Native production bounds do not match the parent DCD frame count"
            )
    with _at("log"):
        # This checks every actual write and the structure/DCD names in the log.
        # Neither the resulting write steps nor times qualify the derivative's clock.
        derive_time(config, log, frame_count)
    with _at("parent_dcd"):
        delta = header["delta"]
        if (
            header["istart"] != start + frequency
            or header["nsavc"] != frequency
            or delta is None
            or not math.isfinite(delta)
            or delta <= 0
            or not _native_titles_match(paths["parent_dcd"], values["dcdfile"])
        ):
            raise ValueError(
                "Native DCD header does not corroborate its source and writes"
            )
    _unchanged(paths, states)


def _open_dcd(path: Path) -> Any:
    return import_module("MDAnalysis.lib.formats.libdcd").DCDFile(str(path))


def _dcd_layout(path: Path, reader: Any, atoms: int) -> None:
    # libdcd estimates frame count from file size. Check its estimate against both
    # the on-disk count and whole-frame extent before accepting even one frame.
    with path.open("rb") as stream:
        data = stream.read(44)
    if len(data) != 44 or data[4:8] != b"CORD":
        raise ValueError("Missing standard DCD coordinate header")
    endian = _dcd_byte_order(data[:4])
    nsets = struct.unpack_from(endian + "i", data, 8)[0]
    nfixed = struct.unpack_from(endian + "i", data, 40)[0]
    if nfixed != 0 or reader.ndims != 3:
        raise ValueError("Only complete three-dimensional DCD XYZ slots are supported")
    if int(reader.header["natoms"]) != atoms:
        raise ValueError("DCD atom count differs from the independently read PSF")
    if (
        len(reader) < 1
        or nsets != len(reader)
        or path.stat().st_size != reader._header_size + len(reader) * reader._framesize
    ):
        raise ValueError(
            "DCD has inconsistent frame count or incomplete/trailing bytes"
        )


def _restore_dcd_position(reader: Any, next_frame: int) -> None:
    if next_frame == len(reader):
        # A one-frame owned reader can already be at EOF after initialization.
        reader.seek(next_frame - 1)
        reader.read()
    else:
        reader.seek(next_frame)


@contextmanager
def _coordinate_readers(
    paths: dict[str, Path],
    procedure: ExportProcedure,
    parent_atoms: int,
    target_atoms: int,
    target_reader: Any = None,
) -> Iterator[tuple[Any, Any]]:
    with ExitStack() as stack:
        readers = {}
        for role, atoms in (
            ("parent_dcd", parent_atoms),
            ("derived_dcd", target_atoms),
        ):
            with _at(role):
                if role == "derived_dcd" and target_reader is not None:
                    reader = target_reader
                    # The runtime hands off its newly opened reader. Restore its
                    # next frame without replacing the runtime's cached Timestep.
                    stack.callback(_restore_dcd_position, reader, reader.tell())
                else:
                    reader = _open_dcd(paths[role])
                    stack.callback(reader.close)
                _dcd_layout(paths[role], reader, atoms)
                readers[role] = reader
        parent, target = readers["parent_dcd"], readers["derived_dcd"]
        check_native_order(
            psf=paths["parent_psf"],
            dcd=paths["parent_dcd"],
            config=paths["config"],
            log=paths["log"],
            frame_count=len(parent),
            header=parent.header,
        )
        with _at("export"):
            if len(target) != len(procedure.source_frames):
                raise ValueError("The export must identify every derived frame")
            if procedure.source_frames[-1] >= len(parent):
                raise ValueError(
                    "Recorded source frame is outside the actual parent DCD"
                )
        yield parent, target


def check_derived_headers(record: DerivedTopologyRecord) -> None:
    """Check both DCD headers and parent text links without reading XYZ slots."""
    paths = {role: Path(getattr(record, role).path) for role in _SOURCE_ROLES}
    with _coordinate_readers(
        paths, record.procedure, record.parent_atom_count, record.derived_atom_count
    ):
        pass


def _coordinate_proof(
    paths: dict[str, Path],
    procedure: ExportProcedure,
    parent_atoms: int,
    target_atoms: int,
    target_reader: Any = None,
) -> None:
    with _coordinate_readers(
        paths, procedure, parent_atoms, target_atoms, target_reader
    ) as (parent, target):
        with _at("derived_dcd"):
            target.seek(0)
        selection = np.asarray(procedure.ordered_parent_indices, dtype=np.intp)
        _compare_coordinate_frames(
            parent,
            target,
            enumerate(procedure.source_frames),
            selection=selection,
            parent_atoms=parent_atoms,
            target_atoms=target_atoms,
        )


def _compare_coordinate_frames(
    parent: Any,
    target: Any,
    mappings: Iterable[tuple[int, int]],
    *,
    selection: Any,
    parent_atoms: int,
    target_atoms: int,
    parent_role: str = "parent_dcd",
) -> None:
    for local, source in mappings:
        with _at(parent_role):
            parent.seek(source)
            xyz = parent.read().xyz
            if xyz.dtype != np.float32 or xyz.shape != (parent_atoms, 3):
                raise ValueError("Unsupported source coordinate representation")
            if not np.isfinite(xyz).all():
                raise ValueError(f"Nonfinite coordinates in source frame {source}")
            # Detect collisions with selected and unselected slots alike.
            _, inverse, counts = np.unique(
                xyz, axis=0, return_inverse=True, return_counts=True
            )
            if (counts[inverse.reshape(-1)[selection]] != 1).any():
                raise ValueError(
                    f"Ambiguous selected coordinates in source frame {source}"
                )
        with _at("derived_dcd"):
            actual = target.read().xyz
            if actual.dtype != np.float32 or actual.shape != (target_atoms, 3):
                raise ValueError("Unsupported derived coordinate representation")
            if not np.isfinite(actual).all():
                raise ValueError(f"Nonfinite coordinates in derived frame {local}")
            if not np.array_equal(
                xyz[selection].view(np.uint32), actual.view(np.uint32)
            ):
                raise ValueError(
                    f"Derived frame {local} differs from source frame {source} "
                    "in the recorded XYZ coordinate slots"
                )


def _evaluate(
    paths: dict[str, Path],
    states: dict[str, _FileState],
    *,
    record: DerivedTopologyRecord | None,
    source_root: Path,
    verification: _Verification,
    target_reader: Any = None,
) -> DerivedTopologyRecord:
    identities = _source_identities(
        paths, states, record, full=verification != "bounded"
    )
    procedure = _map_and_procedure(paths)
    if record is not None and procedure != record.procedure:
        raise DerivedEvidenceError(
            "inconsistent", "export", "Record differs from export procedure"
        )
    with _at("derived_psf"):
        parent_atoms, target_atoms = _check_topology(
            paths["parent_psf"], paths["derived_psf"], procedure.ordered_parent_indices
        )
    candidate = DerivedTopologyRecord(
        schema_version="mania.namd_derived_topology.v1",
        source_root=str(source_root),
        parent_order="native_namd_literal_config_log_and_header",
        representation="untransformed_dcd_xyz_float32_bits",
        serial_convention="local_and_parent_psf_serials_equal_own_index_plus_one",
        procedure=procedure,
        parent_atom_count=parent_atoms,
        derived_atom_count=target_atoms,
        derived_frame_count=len(procedure.source_frames),
        **identities,
    )
    if record is not None and candidate != record:
        raise DerivedEvidenceError(
            "inconsistent", "record", "Record disagrees with source counts"
        )
    if verification == "full":
        _coordinate_proof(paths, procedure, parent_atoms, target_atoms, target_reader)
    _unchanged(paths, states)
    return candidate


def prepare_derived_topology(
    output: str | Path,
    *,
    parent_psf: str | Path,
    parent_dcd: str | Path,
    derived_psf: str | Path,
    derived_dcd: str | Path,
    atom_map: str | Path,
    export: str | Path,
    config: str | Path,
    log: str | Path,
    source_root: str | Path | None = None,
) -> DerivedTopologyRecord:
    """Fully verify the extraction, then publish a new record outside the inputs.

    Supply an existing separate evidence directory and a fresh output filename.
    By default the parent of the evidence directory bounds every source path.
    Supply source_root on preparation and reopening for another arrangement.
    """
    from mania.output_paths import evidence_path, publish_new_evidence

    supplied = dict(
        parent_psf=parent_psf,
        parent_dcd=parent_dcd,
        derived_psf=derived_psf,
        derived_dcd=derived_dcd,
        atom_map=atom_map,
        export=export,
        config=config,
        log=log,
    )
    with _at("output"):
        target = evidence_path(_path(output))
    root = _bound_source_root(target, source_root)
    paths = {
        role: _input_path(role, value, root=root) for role, value in supplied.items()
    }
    states = _states(paths)
    _separate_record(target, paths)
    with _at("output"):
        if target.exists():
            raise ValueError("Evidence output already exists")
        validate_output_root(target, inputs=tuple(paths.values()))
        if not target.parent.is_dir():
            raise ValueError(
                "Create the separate evidence directory before preparation"
            )
    record = _evaluate(
        paths, states, record=None, source_root=root, verification="full"
    )
    with _at("output"):
        publish_new_evidence(
            target,
            record.model_dump_json(indent=2) + "\n",
            inputs=tuple(paths.values()),
            before_publish=lambda: _unchanged(paths, states),
        )
    return record


def _reopen(
    path: str | Path,
    derived_psf: str | Path | None,
    derived_dcd: str | Path | None,
    *,
    source_root: str | Path | None,
    verification: _Verification,
    target_reader: Any = None,
    admit_sources: Callable[[dict[str, Path]], None] | None = None,
) -> DerivedTopologyRecord:
    from mania.output_paths import evidence_path

    with _at("record"):
        source = _input_path("record", evidence_path(_path(path)))
    root = _bound_source_root(source, source_root)
    with _at("record"):
        before = _state(source)
        _text_input(source)
        record = read_control(source, DerivedTopologyRecord)
    if record.source_root != str(root):
        raise DerivedEvidenceError(
            "inconsistent",
            "source_root",
            "Record differs from the declared source root",
        )
    paths = {
        role: _input_path(role, getattr(record, role).path, stored=True, root=root)
        for role in _SOURCE_ROLES
    }
    _separate_record(source, paths)
    paths["record"] = source
    if admit_sources is not None:
        admit_sources(paths.copy())
    states = _states(paths)
    if states["record"] != before:
        raise DerivedEvidenceError("stale", "record", "Record changed while opening")
    for role, expected in (("derived_psf", derived_psf), ("derived_dcd", derived_dcd)):
        if expected is not None and _input_path(role, expected) != paths[role]:
            raise DerivedEvidenceError(
                "inconsistent", role, "Record binds a different inspected file"
            )
    return _evaluate(
        paths,
        states,
        record=record,
        source_root=root,
        verification=verification,
        target_reader=target_reader,
    )


def read_derived_topology(
    path: str | Path,
    *,
    derived_psf: str | Path | None = None,
    derived_dcd: str | Path | None = None,
    source_root: str | Path | None = None,
    admit_sources: Callable[[dict[str, Path]], None] | None = None,
) -> DerivedTopologyRecord:
    """Check record, nested paths, text digests and topology; defer DCD verification."""
    return _reopen(
        path,
        derived_psf,
        derived_dcd,
        source_root=source_root,
        verification="bounded",
        admit_sources=admit_sources,
    )


def verify_derived_topology(
    path: str | Path,
    *,
    derived_psf: str | Path | None = None,
    derived_dcd: str | Path | None = None,
    source_root: str | Path | None = None,
) -> DerivedTopologyRecord:
    """Rehash all sources and replay all coordinate slots; performs no writes."""
    return _reopen(
        path,
        derived_psf,
        derived_dcd,
        source_root=source_root,
        verification="full",
    )


def _verify_opened_derived_topology(
    path: Path,
    *,
    derived_psf: Path,
    derived_dcd: Path,
    target_reader: Any,
    admit_sources: Callable[[dict[str, Path]], None],
) -> DerivedTopologyRecord:
    """Replay with the controller's already bound and owned DCD reader."""
    return _reopen(
        path,
        derived_psf,
        derived_dcd,
        source_root=None,
        verification="full",
        target_reader=target_reader,
        admit_sources=admit_sources,
    )


def recheck_derived_topology_bindings(
    path: Path,
    *,
    derived_psf: Path,
    derived_dcd: Path,
    admit_sources: Callable[[dict[str, Path]], None],
) -> DerivedTopologyRecord:
    """Rehash all recorded inputs for readback of an existing coordinate proof."""
    return _reopen(
        path,
        derived_psf,
        derived_dcd,
        source_root=None,
        verification="bindings",
        admit_sources=admit_sources,
    )


def _check_segmented_coordinates(
    lineage: LineageRecord,
    parent_atoms: int,
    derivative_atoms: int,
    *,
    full: bool,
    target_reader: Any,
) -> None:
    target_path = Path(lineage.derived_dcd.path)
    with ExitStack() as stack, _at("derived_dcd"):
        target = target_reader
        if target is None:
            target = _open_dcd(target_path)
            stack.callback(target.close)
        elif full:
            stack.callback(_restore_dcd_position, target, target.tell())
        _dcd_layout(target_path, target, derivative_atoms)
        if len(target) != len(lineage.frames):
            raise ValueError("Lineage must identify every derived frame")
        if not full:
            return
        target.seek(0)
        selection = np.asarray(lineage.ordered_parent_indices, dtype=np.intp)
        parents = {
            segment.segment_id: (f"parent_dcd_{ordinal:04d}", Path(segment.dcd.path))
            for ordinal, segment in enumerate(lineage.segments, 1)
        }
        for segment_id, frames in groupby(lineage.frames, lambda row: row.segment_id):
            role, path = parents[segment_id]
            with _at(role), ExitStack() as parent_stack:
                parent = _open_dcd(path)
                parent_stack.callback(parent.close)
                _dcd_layout(path, parent, parent_atoms)
                _compare_coordinate_frames(
                    parent,
                    target,
                    ((row.file_index, row.parent_frame) for row in frames),
                    selection=selection,
                    parent_atoms=parent_atoms,
                    target_atoms=derivative_atoms,
                    parent_role=role,
                )


def _evaluate_segmented(
    lineage_path: Path,
    *,
    source_root: Path,
    order_path: Path,
    expected: SegmentedTopologyRecord | None,
    full: bool,
    derived_psf: str | Path | None = None,
    derived_dcd: str | Path | None = None,
    target_reader: Any = None,
    admit_sources: Callable[[dict[str, Path]], None] | None = None,
) -> tuple[
    SegmentedTopologyRecord, LineageRecord, dict[str, Path], dict[str, _FileState]
]:
    from mania.preprocessing.namd_segments import _read_segment_lineage

    paths = {"lineage": lineage_path}
    if expected is not None:
        paths["record"] = order_path
    configured = {
        role: _input_path(role, value, root=source_root)
        for role, value in (("derived_psf", derived_psf), ("derived_dcd", derived_dcd))
        if value is not None
    }
    if admit_sources is not None:
        admit_sources({**paths, **configured})
    states = _states({**paths, **configured})
    with _at("lineage"):
        _text_input(lineage_path)
        identity = source_identity(lineage_path)
        if expected is not None and expected.lineage != identity:
            raise DerivedEvidenceError(
                "stale", "lineage", "Segment lineage digest changed"
            )

    def admit_lineage_sources(nested: tuple[Path, ...]) -> None:
        if not set(configured.values()).issubset(nested):
            raise DerivedEvidenceError(
                "inconsistent", "lineage", "Lineage binds a different inspected file"
            )
        nested_paths = {f"lineage_source_{i}": path for i, path in enumerate(nested)}
        _separate_record(order_path, nested_paths)
        admitted = {**paths, **nested_paths}
        if admit_sources is not None:
            admit_sources(admitted)
        prior = _states(admitted)
        if any(prior[role] != states[role] for role in paths):
            raise DerivedEvidenceError(
                "stale", "lineage", "An authority changed while opening"
            )
        paths.update(nested_paths)
        states.update(prior)

    with _at("lineage"):
        lineage = _read_segment_lineage(
            lineage_path,
            source_root=source_root,
            full=full,
            admit_sources=admit_lineage_sources,
            order_proof_follows=True,
        )
    for role, path in configured.items():
        if getattr(lineage, role).path != str(path):
            raise DerivedEvidenceError(
                "inconsistent", role, "Lineage binds a different inspected file"
            )
    with _at("derived_psf"):
        parent_atoms, target_atoms = _check_topology(
            Path(lineage.parent_psf.path),
            Path(lineage.derived_psf.path),
            lineage.ordered_parent_indices,
        )
    order = SegmentedTopologyRecord(
        schema_version="mania.namd_derived_topology.v2",
        source_root=str(source_root),
        parent_order="verified_namd_segment_lineage",
        representation="untransformed_dcd_xyz_float32_bits",
        serial_convention="local_and_parent_psf_serials_equal_own_index_plus_one",
        lineage=identity,
        parent_atom_count=parent_atoms,
        derived_atom_count=target_atoms,
        derived_frame_count=len(lineage.frames),
    )
    if expected is not None and order != expected:
        raise DerivedEvidenceError(
            "inconsistent", "record", "Record disagrees with source counts"
        )
    _check_segmented_coordinates(
        lineage, parent_atoms, target_atoms, full=full, target_reader=target_reader
    )
    _unchanged(paths, states)
    return order, lineage, paths, states


def prepare_segmented_topology(
    output: str | Path,
    *,
    lineage_path: str | Path,
    source_root: str | Path | None = None,
) -> SegmentedTopologyRecord:
    """Re-read originals and prove every export slot before publishing new evidence."""
    from mania.output_paths import evidence_path, publish_new_evidence

    with _at("output"):
        target = evidence_path(_path(output))
        if target.exists() or not target.parent.is_dir():
            raise ValueError("Provide a new filename in an existing evidence directory")
    root = _bound_source_root(target, source_root)
    lineage = _input_path("lineage", lineage_path, root=root)
    order, _, paths, states = _evaluate_segmented(
        lineage, source_root=root, order_path=target, expected=None, full=True
    )
    with _at("output"):
        publish_new_evidence(
            target,
            order.model_dump_json(indent=2) + "\n",
            inputs=tuple(paths.values()),
            before_publish=lambda: _unchanged(paths, states),
        )
    return order


def _reopen_segmented_topology(
    path: str | Path,
    *,
    full: bool,
    derived_psf: str | Path | None = None,
    derived_dcd: str | Path | None = None,
    source_root: str | Path | None = None,
    lineage_path: str | Path | None = None,
    target_reader: Any = None,
    admit_sources: Callable[[dict[str, Path]], None] | None = None,
) -> tuple[SegmentedTopologyRecord, LineageRecord]:
    from mania.output_paths import evidence_path

    source = _input_path("record", evidence_path(_path(path)))
    root = _bound_source_root(source, source_root)
    if admit_sources is not None:
        admit_sources({"record": source})
    compared = {"record": source}
    for role, value in (
        ("derived_dcd", derived_dcd),
        ("derived_psf", derived_psf),
        ("lineage", lineage_path),
    ):
        if value is not None:
            compared[role] = _input_path(role, value, root=root)
    before = _states(compared)
    with _at("record"):
        _text_input(source)
        record = read_control(source, SegmentedTopologyRecord)
    if record.source_root != str(root):
        raise DerivedEvidenceError(
            "inconsistent",
            "source_root",
            "Record differs from the declared source root",
        )
    lineage = _input_path("lineage", record.lineage.path, stored=True, root=root)
    if lineage_path is not None and lineage != compared["lineage"]:
        raise DerivedEvidenceError(
            "inconsistent",
            "lineage",
            "Record binds a different configured lineage file",
        )
    candidate, clock, _, _ = _evaluate_segmented(
        lineage,
        source_root=root,
        order_path=source,
        expected=record,
        full=full,
        derived_psf=derived_psf,
        derived_dcd=derived_dcd,
        target_reader=target_reader,
        admit_sources=admit_sources,
    )
    _unchanged(compared, before)
    return candidate, clock


def read_segmented_topology(
    path: str | Path,
    *,
    derived_psf: str | Path | None = None,
    derived_dcd: str | Path | None = None,
    source_root: str | Path | None = None,
    lineage_path: str | Path | None = None,
) -> SegmentedTopologyRecord:
    """Check topology, lineage bindings and headers with full XYZ replay deferred."""
    record, _ = _reopen_segmented_topology(
        path,
        full=False,
        derived_psf=derived_psf,
        derived_dcd=derived_dcd,
        source_root=source_root,
        lineage_path=lineage_path,
    )
    return record


def verify_segmented_topology(
    path: str | Path,
    *,
    derived_psf: str | Path | None = None,
    derived_dcd: str | Path | None = None,
    source_root: str | Path | None = None,
    lineage_path: str | Path | None = None,
) -> SegmentedTopologyRecord:
    """Verify actual source writes and every mapped runtime coordinate directly."""
    record, _ = _reopen_segmented_topology(
        path,
        full=True,
        derived_psf=derived_psf,
        derived_dcd=derived_dcd,
        source_root=source_root,
        lineage_path=lineage_path,
    )
    return record


# MDAnalysis supplies the runtime topology. Read the original PSF fields too:
# insertion codes, exact decimals and the exclusion list are lost in its projection.
_TERM_WIDTHS = {
    "NBOND": 2,
    "NTHETA": 3,
    "NPHI": 4,
    "NIMPHI": 4,
    "NDON": 2,
    "NACC": 2,
    "NCRTERM": 8,
}
_COVALENT_SECTIONS = {"NBOND", "NTHETA", "NPHI", "NIMPHI", "NCRTERM"}
_SECTION_HEADER = re.compile(
    r"^\s*(\d+(?:\s+\d+)*)\s+!([A-Za-z][A-Za-z0-9_]*)(?=[:\s]|$)"
)


@dataclass(frozen=True)
class _PSFAtom:
    segment: str
    residue: str
    residue_name: str
    name: str
    atom_type: str
    charge: Decimal
    mass: Decimal
    move: int | None


@dataclass
class _PSF:
    atoms: list[_PSFAtom]
    residues: list[int]
    terms: dict[str, list[tuple[int, ...]]]


def _psf_atom(serial: int, line: str) -> _PSFAtom:
    fields = line.split()
    if len(fields) not in (8, 9):
        raise ValueError("Unsupported or incomplete PSF atom fields")
    if int(fields[0]) != serial:
        raise ValueError("PSF atom serials must follow file order from one")
    if not re.fullmatch(r"[+-]?[0-9]+[A-Za-z]?", fields[2]):
        raise ValueError("Unsupported PSF residue identifier or insertion code")
    if any("_" in value for value in fields[6:8]):
        raise ValueError("Invalid PSF charge or mass")
    try:
        charge, mass = Decimal(fields[6]), Decimal(fields[7])
    except InvalidOperation as exc:
        raise ValueError("Invalid PSF charge or mass") from exc
    if not charge.is_finite() or not mass.is_finite():
        raise ValueError("Nonfinite PSF charge or mass")
    return _PSFAtom(
        fields[1],
        fields[2],
        fields[3],
        fields[4],
        fields[5],
        charge,
        mass,
        int(fields[8]) if len(fields) == 9 else None,
    )


def _psf_sections(path: Path) -> dict[str, tuple[list[int], list[str]]]:
    sections: dict[str, tuple[list[int], list[str]]] = {}
    with path.open(encoding="utf-8") as stream:
        flags = next(stream, "").split()
        if (
            not flags
            or flags[0] != "PSF"
            or set(flags[1:]) - {"EXT", "NAMD", "XPLOR", "CMAP"}
        ):
            raise ValueError("Unsupported PSF format flags")
        for line in stream:
            if not line.strip():
                continue
            match = _SECTION_HEADER.match(line)
            if match:
                key = match[2].upper()
                if key in sections:
                    raise ValueError(f"Duplicate PSF section {key}")
                counts = [int(value) for value in match[1].split()]
                values: list[str] = []
                sections[key] = (counts, values)
                if key == "NTITLE":
                    for _ in range(counts[0]):
                        if not next(stream, ""):
                            raise ValueError("Truncated PSF title")
            elif sections and key != "NTITLE":
                values.append(line)
            else:
                raise ValueError("Unexpected content outside a PSF section")
    if not {"NTITLE", "NATOM", "NBOND"} <= sections.keys():
        raise ValueError("PSF requires explicit NTITLE, NATOM and NBOND sections")
    return sections


def _exclusion_pairs(
    count: int, values: list[int], natoms: int
) -> list[tuple[int, ...]]:
    if count == 0 and not values:
        return []
    if len(values) != count + natoms:
        raise ValueError("NNB requires the exclusion list and one end pointer per atom")
    result: list[tuple[int, ...]] = []
    start = 0
    for atom, end in enumerate(values[count:]):
        if not start <= end <= count:
            raise ValueError("Invalid NNB exclusion pointers")
        for partner in values[start:end]:
            if not 1 <= partner <= natoms or partner - 1 == atom:
                raise ValueError("Invalid NNB exclusion atom")
            result.append((atom, partner - 1))
        start = end
    if start != count:
        raise ValueError("Incomplete NNB exclusion pointers")
    return result


def _psf_terms(
    name: str, counts: list[int], lines: list[str], natoms: int
) -> list[tuple[int, ...]]:
    count = counts[0]
    if name not in {*_TERM_WIDTHS, "NNB"}:
        if any(counts) or lines:
            raise ValueError(f"Unsupported material PSF section {name}")
        return []
    if len(counts) != 1:
        raise ValueError(f"Unsupported count fields in PSF section {name}")
    numbers = [int(word) for line in lines for word in line.split()]
    if name == "NNB":
        return _exclusion_pairs(count, numbers, natoms)
    width = _TERM_WIDTHS[name]
    if len(numbers) != count * width or any(not 1 <= i <= natoms for i in numbers):
        raise ValueError(f"Incomplete or invalid atom list in PSF section {name}")
    indices = [i - 1 for i in numbers]
    return [tuple(indices[i : i + width]) for i in range(0, len(indices), width)]


def _term_key(name: str, row: tuple[int, ...]) -> tuple[int, ...]:
    return tuple(sorted(row)) if name in ("NBOND", "NNB") else row


def _read_psf(path: Path) -> _PSF:
    return read_psf_topology(path)[0]


def read_psf_topology(path: Path) -> tuple[_PSF, Any]:
    """Read raw atom/term identities and their independently checked topology."""
    return _validated_psf(path, _psf_sections(path))


def _validated_psf(
    path: Path, sections: dict[str, tuple[list[int], list[str]]]
) -> tuple[_PSF, Any]:
    """Consume parsed sections, comparing raw identities to the runtime reader."""
    from mania.preprocessing.scientific_runtime import require_mdanalysis

    counts, records = sections.pop("NATOM")
    title_counts, _ = sections.pop("NTITLE")
    if counts != [len(records)] or not records or len(title_counts) != 1:
        raise ValueError("Invalid PSF atom/title count")
    atoms = [_psf_atom(i, row) for i, row in enumerate(records, 1)]
    terms = {
        name: _psf_terms(name, count, lines, len(atoms))
        for name, (count, lines) in sections.items()
    }

    md = require_mdanalysis()
    try:
        topology = md.topology.PSFParser.PSFParser(str(path)).parse()
    except (IndexError, KeyError, TypeError, StopIteration) as exc:
        raise ValueError("The runtime PSF reader rejected the section layout") from exc
    if topology.n_atoms != len(atoms):
        raise ValueError("PSF runtime reader atom count differs")
    residues = topology.tt.atoms2residues(np.arange(len(atoms))).tolist()
    segments = topology.tt.residues2segments(residues)
    previous_residue = None
    for i, (atom, r, s) in enumerate(zip(atoms, residues, segments, strict=True)):
        residue = (atom.segment, atom.residue, atom.residue_name)
        if i and (residue == previous_residue) != (r == residues[i - 1]):
            raise ValueError("PSF reader loses residue membership or insertion codes")
        previous_residue = residue
        if (
            topology.ids.values[i] != i
            or topology.names.values[i] != atom.name
            or topology.types.values[i] != atom.atom_type
            or topology.segids.values[s] != atom.segment
            or topology.resnames.values[r] != atom.residue_name
            or topology.resids.values[r]
            != int(
                atom.residue.rstrip(
                    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
                )
            )
            or not np.isfinite(topology.charges.values[i])
            or not np.isfinite(topology.masses.values[i])
            or topology.charges.values[i] != np.float32(float(atom.charge))
            or topology.masses.values[i] != float(atom.mass)
        ):
            raise ValueError("Atom identity differs between raw PSF and runtime reader")
    for key, attr in (
        ("NBOND", "bonds"),
        ("NTHETA", "angles"),
        ("NPHI", "dihedrals"),
        ("NIMPHI", "impropers"),
    ):
        parsed = getattr(topology, attr).values
        # The reader normalizes the direction of every connection. Preserve the
        # exact ordered raw terms for the subsequent induced-topology comparison.
        if Counter(tuple(row) for row in parsed) != Counter(
            row[::-1] if row[0] > row[-1] else row for row in terms.get(key, [])
        ):
            raise ValueError(f"PSF reader and original section disagree: {key}")
    return _PSF(atoms, residues, terms), topology


def _check_topology(
    parent_psf: Path, derived_psf: Path, ordered_parent_indices: tuple[int, ...]
) -> tuple[int, int]:
    """Independently re-read both PSFs and check the induced, ordered topology."""
    with _at("parent_psf"):
        parent = _read_psf(parent_psf)
    with _at("derived_psf"):
        derived = _read_psf(derived_psf)
    mapping = ordered_parent_indices
    if (
        len(mapping) != len(derived.atoms)
        or any(type(i) is not int or not 0 <= i < len(parent.atoms) for i in mapping)
        or len(set(mapping)) != len(mapping)
    ):
        raise ValueError("Atom map must cover each local slot with one distinct parent")

    residue_pairs = set()
    for local, original in enumerate(mapping):
        if derived.atoms[local] != parent.atoms[original]:
            raise ValueError(
                f"PSF atom identity differs at local {local}, parent {original}"
            )
        residue_pairs.add((derived.residues[local], parent.residues[original]))
    if len(residue_pairs) != len({d for d, _ in residue_pairs}) or len(
        residue_pairs
    ) != len({p for _, p in residue_pairs}):
        raise ValueError("Order splits or merges original PSF residue membership")

    selected = set(mapping)
    for name in sorted(parent.terms.keys() | derived.terms.keys()):
        expected: Counter[tuple[int, ...]] = Counter()
        for row in parent.terms.get(name, []):
            if all(i in selected for i in row):
                expected[_term_key(name, row)] += 1
            elif name in _COVALENT_SECTIONS and any(i in selected for i in row):
                raise ValueError(f"Unsupported covalent cut across {name}")
        observed = Counter(
            _term_key(name, tuple(mapping[i] for i in row))
            for row in derived.terms.get(name, [])
        )
        if observed != expected:
            raise ValueError(f"Induced PSF topology section differs: {name}")
    return len(parent.atoms), len(derived.atoms)
