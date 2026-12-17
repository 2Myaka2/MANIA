"""Full native source evidence from explicit, read-only local coordinate scans."""

from __future__ import annotations

import math
import os
import re
import struct
from collections import Counter
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from string import ascii_letters
from typing import Annotated, Any, Literal

import numpy as np
from pydantic import Field

from mania.output_paths import require_bounded_authority_file
from mania.preprocessing.namd_authority import (
    AuthorityModel,
    ChemistryCoverage,
    Digest,
    ElementEntry,
    PositiveInt,
    ReviewedAssignment,
    SourceIdentity,
    _chemistry_entries,
    _ChemistryEvidence,
    require_namd_input_formats,
    source_identity,
)
from mania.preprocessing.namd_derived import (
    _PSF,
    _dcd_byte_order,
    _FileState,
    _open_dcd,
    _state,
    read_psf_topology,
)
from mania.preprocessing.namd_native_config import (
    AmbiguousHistoricalPath,
    Declaration,
    clock,
    configuration_cwd,
    historical_path,
    invocation,
    invocation_directory,
    original_config,
)
from mania.preprocessing.namd_native_sources import (
    BoundSource,
    Decision,
    NativeRequest,
    _resolve_sources,
    check_log_sources,
    digest,
    metadata_paths,
)
from mania.preprocessing.namd_segments import _checked_title, _dcd_header
from mania.preprocessing.scientific_runtime import require_mdanalysis


class Header(AuthorityModel):
    frame_count: PositiveInt
    atom_count: PositiveInt
    istart: int
    nsavc: int
    last_step: int
    delta_akma: float | None
    delta_raw_hex: str
    unit_cell: bool
    titles_hex: tuple[str, ...]


class Cells(AuthorityModel):
    frames_read: int
    periodic_frames: int
    invalid: dict[str, str]
    ambiguous: tuple[int, ...]
    representation: Literal["unverified"] = "unverified"


class NativeTime(AuthorityModel):
    schema_version: Literal["mania.namd_time_authority.v2"] = (
        "mania.namd_time_authority.v2"
    )
    engine_version: Literal["3.0.3"] = "3.0.3"
    config: SourceIdentity
    log: SourceIdentity
    dcd: SourceIdentity
    header: Header
    firsttimestep: Annotated[int, Field(ge=0, le=0)]
    firsttimestep_origin: str
    reference: str
    timestep_fs: str
    frequency: PositiveInt
    production_end_step: PositiveInt
    write_steps: tuple[int, ...]
    write_lines: tuple[int, ...]
    scientific_times_ps: tuple[str, ...]
    spacing_ps: str
    duration_ps: str
    saved_span_ps: str


class NativeElements(AuthorityModel):
    schema_version: Literal["mania.namd_atom_type_elements.v3"]
    psf: SourceIdentity
    sources: tuple[SourceIdentity, ...]
    used_type_counts: dict[str, PositiveInt]
    entries: tuple[ElementEntry, ...]
    decisions: tuple[Decision, ...]


class Population(AuthorityModel):
    rule: str | None
    selection: str
    atoms: int
    residues: int
    segments: int
    resnames: dict[str, int]


class NativeBindings(AuthorityModel):
    schema_version: Literal["mania.namd_native_bindings.v1"] = (
        "mania.namd_native_bindings.v1"
    )
    request: NativeRequest
    original_configuration: str
    invocation_directory: str | None
    effective_base: str
    declarations: tuple[Declaration, ...]
    sources: tuple[BoundSource, ...]
    cells: Cells
    composition: dict[str, Population]
    time_sha256: Digest
    elements_sha256: Digest


def _scan(path: Path) -> tuple[Header, Cells]:
    require_mdanalysis()
    with path.open("rb") as stream:
        raw = stream.read(100)
        endian = _dcd_byte_order(raw[:4])
        if len(raw) != 100:
            raise ValueError("truncated DCD header")
        length, count = struct.unpack_from(endian + "ii", raw, 92)
        if count not in range(1, 65) or length != 4 + 80 * count:
            raise ValueError("invalid DCD title record boundaries")
        records = tuple(stream.read(80) for _ in range(count))
        markers = stream.read(16)
        if len(markers) != 16:
            raise ValueError("truncated DCD atom record")
        atoms = struct.unpack_from(endian + "i", markers, 8)[0]
        if atoms <= 0:
            raise ValueError("DCD has no atoms")
    frames, start, stride, last, delta, _ = _dcd_header(path, atoms, display_role="DCD")
    invalid: dict[str, str] = {}
    ambiguous = []
    observed = ncell = 0
    with _open_dcd(path) as reader:
        periodic = bool(reader.header["is_periodic"])
        for index in range(frames):
            try:
                frame = reader.read()
            except (OSError, EOFError, ValueError, RuntimeError):
                raise ValueError(
                    f"DCD frame {index}: unreadable coordinate record"
                ) from None
            observed += 1
            issues = []
            if not np.isfinite(frame.xyz).all():
                issues.append("nonfinite XYZ")
            if periodic:
                ncell += 1
                cell = np.asarray(frame.unitcell, dtype=float)
                reason = _cell_issue(cell)
                if reason == "ambiguous angle convention":
                    ambiguous.append(index)
                elif reason:
                    issues.append(reason)
            if issues:
                invalid[str(index)] = ", ".join(issues)
    return (
        Header(
            frame_count=frames,
            atom_count=atoms,
            istart=start,
            nsavc=stride,
            last_step=last,
            delta_akma=delta if math.isfinite(delta) else None,
            delta_raw_hex=raw[44:48].hex(),
            unit_cell=periodic,
            titles_hex=tuple(t.hex() for t in records),
        ),
        Cells(
            frames_read=observed,
            periodic_frames=ncell,
            invalid=invalid,
            ambiguous=tuple(ambiguous),
        ),
    )


def _cell_issue(cell: Any) -> str | None:
    if (
        cell.shape != (6,)
        or not np.isfinite(cell).all()
        or any(cell[i] <= 0 for i in (0, 2, 5))
    ):
        return "absent, nonfinite or nonpositive cell lengths"
    x, y, z = (float(cell[i]) for i in (1, 3, 4))
    angles = sorted((x, y, z))
    degree_cell = (
        angles[0] > 0
        and angles[2] < 180
        and angles[0] + angles[1] > angles[2]
        and math.fsum(angles) < 360
    )
    if all(-1 <= v <= 1 for v in angles):
        gram = 1 + 2 * x * y * z - x * x - y * y - z * z
        if degree_cell and gram > 0:
            return "ambiguous angle convention"
        if gram > 0 and max(abs(v) for v in angles) < 1:
            return None
        return "degenerate or unsupported angular cell"
    return None if degree_cell else "invalid angles or nonpositive cell volume"


def _pdb(path: Path, psf: _PSF) -> None:
    # PDB segID is optional and distinct from its one-column chain ID.
    # Without a segID, repeated otherwise identical sites across PSF segments
    # cannot distinguish one segment from another.
    segments: dict[tuple[int, str, str, str], str | None] = {}
    for atom in psf.atoms:
        number = atom.residue.rstrip(ascii_letters)
        key = (int(number), atom.residue[len(number) :], atom.residue_name, atom.name)
        if segments.setdefault(key, atom.segment) != atom.segment:
            segments[key] = None
    index = 0
    with path.open(encoding="ascii") as stream:
        for line, row in enumerate(stream, 1):
            if row.startswith(("ATOM  ", "HETATM")):
                if index >= len(psf.atoms):
                    raise ValueError(f"coordinates:{line}: extra PDB atom")
                atom = psf.atoms[index]
                number = row[22:26].strip()
                insertion = row[26:27].strip()
                if not re.fullmatch(r"[+-]?[0-9]+", number) or (
                    insertion and insertion not in ascii_letters
                ):
                    raise ValueError(
                        f"coordinates:{line}: unresolved PDB residue number "
                        "or insertion code"
                    )
                expected_number = atom.residue.rstrip(ascii_letters)
                expected_resid = int(expected_number)
                if len(str(expected_resid)) > 4:
                    raise ValueError(
                        f"coordinates:{line}: PSF residue exceeds the "
                        "supported decimal PDB residue field"
                    )
                if (
                    int(number) != expected_resid
                    or insertion != atom.residue[len(expected_number) :]
                ):
                    raise ValueError(
                        f"coordinates:{line}: PDB residue identity differs from "
                        "PSF in initialization order"
                    )
                name, resname = row[12:16].strip(), row[17:21].strip()
                if (name, resname) != (atom.name, atom.residue_name):
                    raise ValueError(
                        f"coordinates:{line}: PDB atom/residue name differs"
                    )
                segment = row[72:76].strip()
                if segment and segment != atom.segment:
                    raise ValueError(
                        f"coordinates:{line}: PDB segment differs from PSF"
                    )
                if (
                    not segment
                    and segments[(expected_resid, insertion, resname, name)] is None
                ):
                    raise ValueError(
                        f"coordinates:{line}: missing PDB segment for an ambiguous "
                        "PSF atom identity"
                    )
                try:
                    finite = all(
                        math.isfinite(float(row[i : i + 8])) for i in (30, 38, 46)
                    )
                except ValueError:
                    finite = False
                if not finite:
                    raise ValueError(f"coordinates:{line}: invalid PDB coordinates")
                index += 1
    if index != len(psf.atoms):
        raise ValueError("coordinates: initialization PDB and PSF populations differ")


def _residue_selection(residues: list[Any]) -> str:
    ranges = []
    for _, group in groupby(
        enumerate(r.ix for r in residues), key=lambda row: row[1] - row[0]
    ):
        ids = [row[1] for row in group]
        ranges.append(str(ids[0]) if len(ids) == 1 else f"{ids[0]}:{ids[-1]}")
    return "resindex " + " ".join(ranges) if ranges else "not all"


def composition(
    topology: Any, elements: dict[str, str], selectors: dict[str, str]
) -> dict[str, Population]:
    """Inventory topology-only categories. Ambiguous residues stay unclassified."""
    md = require_mdanalysis()
    u = md.Universe(topology, to_guess=())
    allowed = {"ions", "lipids", "carbohydrates", "other"}
    if set(selectors) - allowed:
        raise ValueError("unsupported component category")
    rules = {
        "protein": "protein",
        "water": "water",
        "ions": None,
        "lipids": None,
        "carbohydrates": None,
        "other": "nucleic",
        **selectors,
    }
    groups = {
        k: set(u.select_atoms(v).indices.tolist()) if v else set()
        for k, v in rules.items()
    }
    if "ions" not in selectors:
        for residue in u.residues:
            if len(residue.atoms) == 1 and elements.get(
                str(residue.atoms.types[0])
            ) in {"Na", "Cl"}:
                groups["ions"].add(int(residue.atoms.indices[0]))
    counts: dict[str, list[Any]] = {k: [] for k in (*rules, "unclassified")}
    for residue in u.residues:
        indices = set(residue.atoms.indices.tolist())
        hits = [k for k, g in groups.items() if not indices.isdisjoint(g)]
        key = (
            hits[0] if len(hits) == 1 and indices <= groups[hits[0]] else "unclassified"
        )
        counts[key].append(residue)
    counts["all"] = list(u.residues)
    rules["all"] = "all"
    rules["unclassified"] = "partial, overlapping or unmatched residue"
    if "ions" not in selectors:
        rules["ions"] = "single-atom residue with source-assigned Na or Cl"
    return {
        k: Population(
            rule=rules.get(k),
            selection=_residue_selection(rows),
            atoms=sum(len(r.atoms) for r in rows),
            residues=len(rows),
            segments=len({r.segindex for r in rows}),
            resnames=dict(Counter(str(r.resname) for r in rows)),
        )
        for k, rows in counts.items()
    }


def _chemistry(
    psf: SourceIdentity,
    counts: dict[str, int],
    sources: tuple[SourceIdentity, ...],
    tokens: tuple[str, ...],
    decisions: tuple[Decision, ...],
    issues: list[str],
) -> tuple[ChemistryCoverage, dict[str, str], NativeElements | None]:
    root = Path(os.path.commonpath([Path(s.path).parent for s in sources]))
    evidence = _ChemistryEvidence(psf=psf, counts=counts, sources=sources)
    entries = _chemistry_entries(evidence, root, {}, None, set(), reconcile_masses=True)
    scopes = {
        d.atom_type: digest(
            [
                "mania.namd_element_review.v2",
                d.atom_type,
                tuple(str(Path(token)) for token in tokens),
                [s.model_dump() for s in sources],
                [r.model_dump() for r in d.evidence],
            ]
        )
        for d in evidence.drafts
    }
    reviews = {}
    drafts = {d.atom_type: d for d in evidence.drafts}
    occurrences = Counter(d.atom_type for d in decisions)
    invalid = set()
    for decision in decisions:
        key = decision.atom_type
        if key in invalid:
            continue
        if (
            occurrences[key] != 1
            or scopes.get(key) != decision.scope_sha256
            or decision.evidence != drafts[key].evidence
            or not decision.reviewer.strip()
            or not decision.rationale.strip()
        ):
            invalid.add(key)
            issues.append(f"stale, unused, conflicting or incomplete review for {key}")
            continue
        reviews[key] = ReviewedAssignment(
            atom_type=key,
            element=decision.element,
            status="accepted",
            rationale=decision.rationale,
            evidence=drafts[key].evidence,
        )
    if reviews:
        evidence = _ChemistryEvidence(psf=psf, counts=counts, sources=sources)
        entries = _chemistry_entries(
            evidence, root, reviews, None, set(), reconcile_masses=True
        )
    coverage = evidence.report()
    control = (
        NativeElements(
            schema_version="mania.namd_atom_type_elements.v3",
            psf=psf,
            sources=sources,
            used_type_counts=counts,
            entries=entries,
            decisions=decisions,
        )
        if coverage.verified and not invalid
        else None
    )
    return coverage, scopes, control


@dataclass
class Assessment:
    request: NativeRequest
    paths: dict[str, Path]
    decls: tuple[Declaration, ...]
    issues: list[str]
    states: dict[Path, _FileState] = field(default_factory=dict)
    sources: tuple[BoundSource, ...] = ()
    original: Path | None = None
    invocation_directory: str | None = None
    base: Path | None = None
    header: Header | None = None
    cells: Cells | None = None
    time: NativeTime | None = None
    chemistry: ChemistryCoverage | None = None
    scopes: dict[str, str] = field(default_factory=dict)
    elements: NativeElements | None = None
    population: dict[str, Population] = field(default_factory=dict)
    order: bool = False

    def unchanged(self) -> None:
        if any(_state(path) != state for path, state in self.states.items()):
            raise ValueError("native source changed during verification")

    def bindings(self, time_sha: str, element_sha: str) -> NativeBindings:
        if self.issues or not (
            self.order
            and self.cells
            and self.elements
            and self.time
            and self.base
            and self.original
        ):
            raise ValueError(
                "native controls require complete reviewed source evidence"
            )
        return NativeBindings(
            request=self.request,
            original_configuration=str(self.original),
            invocation_directory=self.invocation_directory,
            effective_base=str(self.base),
            declarations=self.decls,
            sources=self.sources,
            cells=self.cells,
            composition=self.population,
            time_sha256=time_sha,
            elements_sha256=element_sha,
        )


def chemistry_role(role: str) -> bool:
    return role == "structure" or role.startswith("parameters:")


def assess(
    request: NativeRequest,
    decisions: tuple[Decision, ...] = (),
    *,
    chemistry_only: bool = False,
) -> Assessment:
    """Reopen native evidence or restrict a human review to metadata and chemistry."""
    paths, issues = metadata_paths(request)
    if chemistry_only:
        for path in paths.values():
            require_bounded_authority_file(path)
    metadata_states = {p: _state(p) for p in paths.values()}
    log = None
    original = None
    if "log" in paths:
        try:
            log = invocation(paths["log"])
            original = original_config(log, request.original_config)
        except ValueError as exc:
            issues.append(str(exc))
        except OSError:
            issues.append("log: inaccessible source; check permissions and location")
    paths, decls, issues, config_usable = _resolve_sources(
        request, paths, issues, original
    )
    trajectories = (paths["dcdfile"],) if "dcdfile" in paths else ()
    if chemistry_only:
        paths = {role: path for role, path in paths.items() if chemistry_role(role)}
    result = Assessment(request, paths, decls, issues, original=original)
    result.states = {**{p: _state(p) for p in paths.values()}, **metadata_states}
    identities = {}
    for path in dict.fromkeys(paths.values()):
        try:
            if chemistry_only:
                require_bounded_authority_file(path, trajectories)
            identities[path] = source_identity(path)
        except (ValueError, OSError):
            pass  # Report the role with the missing identity below.
    for role in tuple(paths):
        if paths[role] not in identities:
            del paths[role]
            issues.append(
                f"{role}: unreadable or empty source; check the original file"
            )
    values = {row.key: row.tokens[0] for row in decls}
    config_valid = "config" in paths and config_usable
    linkage = False
    if log and original:
        launch = invocation_directory(log)
        result.invocation_directory = str(launch) if launch else None
        try:
            result.base = original.parent / configuration_cwd(decls)
        except AmbiguousHistoricalPath:
            pass  # The configuration diagnostic is already present.
        if result.base and decls and config_valid:
            try:
                check_log_sources(decls, log, result.base)
                linkage = True
            except (ValueError, OSError) as exc:
                issues.append(str(exc))
    links = []
    for role, p in paths.items():
        d = next(
            (
                r
                for r in decls
                if (f"parameters:{r.line}" if r.key == "parameters" else r.key) == role
            ),
            None,
        )
        token = d.tokens[0] if d else None
        historical = (
            str(result.base / historical_path(token)) if result.base and token else None
        )
        if role == "config" and result.original:
            historical = str(result.original)
        links.append(
            BoundSource(
                role=role,
                declaration_line=d.line if d else None,
                original=token,
                historical_path=historical,
                file=identities[p],
            )
        )
    result.sources = tuple(links)
    confirmed = bool(
        (request.reviewer or "").strip() and (request.link_evidence or "").strip()
    )
    original_layout = (
        result.original is not None
        and result.original == paths.get("config")
        and all(s.historical_path == s.file.path for s in links if s.role != "log")
    )
    confirmed = confirmed or original_layout
    if not confirmed:
        issues.append(
            "source mapping needs --reviewer and --link-evidence "
            "citing retained custody or relocation evidence"
        )
    topology = None
    if "structure" in paths:
        try:
            require_namd_input_formats(psf=paths["structure"])
            topology, parsed_topology = read_psf_topology(paths["structure"])
        except (ValueError, OSError, RuntimeError, IndexError, KeyError) as exc:
            issues.append(f"structure: {exc}")
    pdb_verified = False
    if topology and "coordinates" in paths:
        try:
            _pdb(paths["coordinates"], topology)
            pdb_verified = True
        except UnicodeError:
            issues.append("coordinates: initialization PDB requires readable ASCII")
        except OSError:
            issues.append(
                "coordinates: inaccessible initialization PDB; check permissions"
            )
        except ValueError as exc:
            issues.append(str(exc))
    if "dcdfile" in paths:
        try:
            dcd = paths["dcdfile"]
            require_namd_input_formats(dcd=dcd)
            h, cells = _scan(dcd)
            result.header, result.cells = h, cells
            if cells.invalid or cells.ambiguous:
                affected = sorted({*map(int, cells.invalid), *cells.ambiguous})
                issues.append(f"Invalid or ambiguous file frames: {affected}")
            settings = {r.key: r.value for r in decls}
            if (
                not h.unit_cell
                and any(
                    settings.get(k)
                    for k in (
                        "pme",
                        "wrapall",
                        "cellbasisvector1",
                        "cellbasisvector2",
                        "cellbasisvector3",
                    )
                )
                or "dcdunitcell" in settings
                and h.unit_cell != settings["dcdunitcell"]
            ):
                issues.append(
                    "periodic configuration and DCD unit-cell evidence disagree"
                )
            if decls and config_valid and log and result.base and "log" in paths:
                try:
                    if h.delta_akma is None:
                        raise ValueError("DCD raw timing field is nonfinite")
                    args = clock(
                        decls,
                        log,
                        result.base,
                        (h.frame_count, h.istart, h.nsavc, h.last_step, h.delta_akma),
                    )
                    result.time = NativeTime.model_validate(
                        {
                            **args,
                            "config": identities[paths["config"]],
                            "log": identities[paths["log"]],
                            "dcd": identities[dcd],
                            "header": h,
                        }
                    )
                except (ValueError, OverflowError) as exc:
                    issues.append(str(exc))
                if topology and len(topology.atoms) != h.atom_count:
                    issues.append("full-system PSF and DCD atom counts differ")
                else:
                    records = [bytes.fromhex(t) for t in h.titles_hex]
                    # Check the original token and its absolute spelling.
                    target = result.base / historical_path(values["dcdfile"])
                    candidates = dict.fromkeys(
                        (
                            values["dcdfile"],
                            log.metadata.get("DCD FILENAME", (0, ""))[1],
                            str(target),
                        )
                    )
                    truncated = False
                    for name in candidates:
                        if not name:
                            continue
                        try:
                            if result.base / historical_path(name) != target:
                                continue
                            claim = _checked_title(
                                dcd,
                                name,
                                records,
                                relocated=dcd != target,
                            )
                        except (ValueError, UnicodeError):
                            continue
                        if claim is not None:
                            truncated = True
                            continue
                        result.order = linkage and confirmed and pdb_verified
                        break
                    else:
                        issues.append(
                            "truncated native DCD title cannot establish the complete "
                            "original filename and writer"
                            if truncated
                            else "native DCD title does not corroborate "
                            "the original filename and writer"
                        )
        except (OSError, RuntimeError, EOFError):
            issues.append("dcdfile: unreadable trajectory; check the original file")
        except ValueError as exc:
            issues.append(f"dcdfile: {exc}")
    param_roles = [
        (f"parameters:{r.line}", r.tokens[0]) for r in decls if r.key == "parameters"
    ]
    if topology:
        lookup: dict[str, str] = {}
        if param_roles and all(role in paths for role, _ in param_roles):
            try:
                result.chemistry, result.scopes, result.elements = _chemistry(
                    identities[paths["structure"]],
                    dict(Counter(a.atom_type for a in topology.atoms)),
                    tuple(identities[paths[role]] for role, _ in param_roles),
                    tuple(token for _, token in param_roles),
                    decisions,
                    issues,
                )
                issues.extend(
                    f"{i.code} {i.locator}: {i.cause}" for i in result.chemistry.issues
                )
                lookup = {
                    t.atom_type: t.element
                    for t in result.chemistry.types
                    if t.element is not None
                }
            except (ValueError, OSError) as exc:
                issues.append(str(exc))
        if not chemistry_only:
            try:
                result.population = composition(
                    parsed_topology, lookup, request.components
                )
            except (ValueError, OSError, RuntimeError, AttributeError) as exc:
                issues.append(f"composition: {exc}")
    result.unchanged()
    return result
