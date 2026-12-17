"""Explicit, source-bound NAMD controls; no element or physical-time guessing."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from decimal import Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Annotated, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mania.output_paths import publish_new_evidence, require_input_file, safe_absolute
from mania.preprocessing.namd_literal import LiteralLine, literal_line
from mania.run_config import RunPreflightError, _path

Text = Annotated[str, Field(min_length=1)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
PositiveInt = Annotated[int, Field(gt=0)]
Element = Literal["H", "C", "N", "O", "P", "S", "Na", "Cl"]


class AuthorityModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def require_namd_input_formats(
    psf: Path | None = None, dcd: Path | None = None
) -> None:
    if (psf is not None and psf.suffix.lower() != ".psf") or (
        dcd is not None and dcd.suffix.lower() != ".dcd"
    ):
        raise ValueError("NAMD authority requires explicit PSF/DCD inputs")


class SourceIdentity(AuthorityModel):
    path: Text
    size_bytes: PositiveInt
    sha256: Digest


class SourceRecord(AuthorityModel):
    source: SourceIdentity
    line: PositiveInt
    text: Text


class TypeDefinition(SourceRecord):
    atom_type: Text
    mass: Text
    element_token: str | None


class ReviewedAssignment(AuthorityModel):
    atom_type: Text
    element: Element
    status: Literal["accepted", "unresolved", "rejected"]
    rationale: Text
    evidence: tuple[SourceRecord, ...] = Field(min_length=1)


class ElementEntry(AuthorityModel):
    atom_type: Text
    element: Element
    authority_kind: Literal["direct_definition", "reviewed_explicit_assignment"]
    status: Literal["accepted"]
    definitions: tuple[TypeDefinition, ...] = Field(min_length=1)
    review: ReviewedAssignment | None


class ElementControl(AuthorityModel):
    schema_version: Literal["mania.namd_atom_type_elements.v1"]
    engine: Literal["NAMD"]
    psf: SourceIdentity
    source_directory: Text
    sources: tuple[SourceIdentity, ...] = Field(min_length=1)
    used_type_counts: dict[Text, PositiveInt]
    entries: tuple[ElementEntry, ...] = Field(min_length=1)


class RawFrameTime(AuthorityModel):
    frame: Annotated[int, Field(ge=0)]
    time_ps: Annotated[float, Field(allow_inf_nan=False)]


class DCDIdentity(AuthorityModel):
    path: Text
    size_bytes: PositiveInt
    atom_count: PositiveInt
    frame_count: PositiveInt
    istart: Annotated[int, Field(ge=0)]
    nsavc: PositiveInt
    delta: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    dt_ps: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    unit_cell: bool
    remarks: Text
    observed_times: tuple[RawFrameTime, ...] = Field(min_length=2)


class TimeControl(AuthorityModel):
    schema_version: Literal["mania.namd_time_authority.v1"]
    engine: Literal["NAMD"]
    config: SourceIdentity
    log: SourceIdentity
    dcd: DCDIdentity
    timestep_fs: Text
    dcd_frequency_steps: PositiveInt
    production_start_step: Annotated[int, Field(ge=0)]
    production_end_step: PositiveInt
    coordinate_write_steps: tuple[PositiveInt, ...] = Field(min_length=1)
    scientific_times_ps: tuple[Text, ...] = Field(min_length=1)
    derivation: Literal["config_log_step_times_timestep_fs_divided_by_1000"]
    status: Literal["validated"]


Control = TypeVar("Control", bound=AuthorityModel)


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def read_control(path: Path, model: type[Control]) -> Control:
    text = path.read_text(encoding="utf-8")
    json.loads(text, object_pairs_hook=_unique_pairs)
    return model.model_validate_json(text)


def read_reviewed_assignments(path: Path) -> tuple[ReviewedAssignment, ...]:
    payload = json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs
    )
    if not isinstance(payload, list):
        raise ValueError("Reviewed assignments must be an explicit JSON array")
    return tuple(
        ReviewedAssignment.model_validate_json(json.dumps(row)) for row in payload
    )


def write_control(path: Path, control: AuthorityModel) -> None:
    with path.open("x", encoding="utf-8") as stream:
        stream.write(control.model_dump_json(indent=2) + "\n")


def source_identity(path: Path) -> SourceIdentity:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return SourceIdentity(
        path=str(path.resolve()),
        size_bytes=path.stat().st_size,
        sha256=digest.hexdigest(),
    )


def validate_source(source: SourceIdentity) -> None:
    if source_identity(Path(source.path)) != source:
        raise ValueError(f"Stale source identity/hash: {source.path}")


def psf_population(path: Path) -> tuple[dict[str, int], dict[str, list[str]]]:
    """Read exact NATOM types/masses; names and masses never assign elements."""
    counts: Counter[str] = Counter()
    masses: dict[str, set[str]] = {}
    with path.open() as stream:
        for line in stream:
            if "!NATOM" in line:
                count = int(line.split()[0])
                break
        else:
            raise ValueError("Missing PSF NATOM")
        for index in range(count):
            fields = next(stream).split()
            if len(fields) < 8 or int(fields[0]) != index + 1:
                raise ValueError("Invalid PSF atom record/order")
            atom_type = fields[5]
            counts[atom_type] += 1
            masses.setdefault(atom_type, set()).add(fields[7])
    if not counts:
        raise ValueError("Empty PSF")
    return dict(sorted(counts.items())), {
        key: sorted(value) for key, value in sorted(masses.items())
    }


_TOPPAR_SUFFIXES = {".rtf", ".prm", ".str", ".crd"}


def toppar_sources(
    directory: Path, *, _admission: _ChemistryInputs | None = None
) -> tuple[SourceIdentity, ...]:
    if _admission is not None:
        paths = _admission.toppar_files(directory)
    else:
        paths = tuple(
            path
            for path in sorted(directory.rglob("*"))
            if path.is_file() and path.suffix in _TOPPAR_SUFFIXES
        )
    return tuple(source_identity(path) for path in paths)


class _DefinitionError(ValueError):
    def __init__(self, status: Literal["conflicting", "unsupported"], message: str):
        super().__init__(message)
        self.status = status


def collect_definitions(
    sources: tuple[SourceIdentity, ...],
    used: set[str],
    *,
    on_malformed: Callable[[str | None, SourceIdentity, int | None, str], None]
    | None = None,
) -> dict[str, tuple[TypeDefinition, ...]]:
    result: dict[str, list[TypeDefinition]] = {key: [] for key in sorted(used)}
    for source in sources:
        try:
            lines = Path(source.path).read_text().splitlines()
        except (OSError, UnicodeError) as exc:
            if on_malformed is None:
                raise
            on_malformed(None, source, None, _short_error(exc))
            continue
        for number, line in enumerate(lines, 1):
            fields = line.split("!", 1)[0].split()
            if not fields or fields[0].upper() != "MASS":
                continue
            key = fields[2] if len(fields) >= 3 else None
            try:
                if len(fields) < 4:
                    raise ValueError("Malformed MASS definition")
                if key is None or key not in used:
                    continue
                if len(fields) not in (4, 5):
                    raise ValueError("Ambiguous MASS element token")
                if on_malformed is not None:
                    # Diagnostic syntax only. Mass never selects an element.
                    if not re.fullmatch(r"[+-]?[0-9]+", fields[1]):
                        raise ValueError("Malformed MASS index")
                    try:
                        mass = Decimal(fields[3].replace("D", "E").replace("d", "e"))
                    except InvalidOperation:
                        raise ValueError("Malformed MASS value") from None
                    if not mass.is_finite() or "_" in fields[3]:
                        raise ValueError("Malformed/nonfinite MASS value")
                result[key].append(
                    TypeDefinition(
                        source=source,
                        line=number,
                        text=line,
                        atom_type=key,
                        mass=fields[3],
                        element_token=fields[4] if len(fields) == 5 else None,
                    )
                )
            except ValueError as exc:
                if on_malformed is None:
                    raise
                on_malformed(key, source, number, str(exc))
    return {key: tuple(value) for key, value in result.items()}


def definition_elements(definitions: tuple[TypeDefinition, ...]) -> set[Element]:
    # CHARMM element tokens are case-insensitive; PSF TYPE KEYS are exact.
    tokens: dict[str, Element] = {
        "H": "H",
        "C": "C",
        "N": "N",
        "O": "O",
        "P": "P",
        "S": "S",
        "NA": "Na",
        "CL": "Cl",
    }
    result = set()
    for definition in definitions:
        if definition.element_token is not None:
            token = definition.element_token.upper()
            if token not in tokens:
                raise _DefinitionError(
                    "unsupported", f"Unsupported explicit element token: {token}"
                )
            result.add(tokens[token])
    if len(result) > 1:
        raise _DefinitionError("conflicting", "Conflicting element definitions")
    return result


def _citation(d: TypeDefinition) -> SourceRecord:
    return SourceRecord(source=d.source, line=d.line, text=d.text)


def _validate_element_entry(
    entry: ElementEntry,
    definitions: tuple[TypeDefinition, ...],
    sources: tuple[SourceIdentity, ...],
) -> None:
    key = entry.atom_type
    if not definitions or entry.definitions != definitions:
        raise ValueError(f"Incomplete/conflicting definition provenance: {key}")
    direct = definition_elements(definitions)
    if direct:
        if direct != {entry.element} or entry.authority_kind != "direct_definition":
            raise ValueError(f"Conflicting element authority: {key}")
        if entry.review is not None:
            raise ValueError("Direct definition cannot disguise reviewed authority")
        return
    review = entry.review
    if (
        entry.authority_kind != "reviewed_explicit_assignment"
        or review is None
        or review.status != "accepted"
        or review.atom_type != key
        or review.element != entry.element
    ):
        raise ValueError(f"Unaccepted/unresolved reviewed mapping: {key}")
    for record in review.evidence:
        if record.source not in sources:
            raise ValueError(
                "Review evidence outside reviewed source set or stale source hash"
            )
        lines = Path(record.source.path).read_text().splitlines()
        if record.line > len(lines) or lines[record.line - 1] != record.text:
            raise ValueError("Stale source line evidence")
    citations = tuple(_citation(d) for d in definitions)
    if not any(record in citations for record in review.evidence):
        raise ValueError("Review must cite an exact type definition")


def _validate_element_population(
    control: ElementControl, counts: dict[str, int]
) -> dict[str, ElementEntry]:
    if counts != control.used_type_counts:
        raise ValueError("Wrong exact used-type population")
    entries = {entry.atom_type: entry for entry in control.entries}
    if len(entries) != len(control.entries) or set(entries) != set(counts):
        raise ValueError("Unknown, duplicate, or uncovered exact used type")
    return entries


def validate_elements(control: ElementControl, psf: Path) -> dict[str, str]:
    if source_identity(psf) != control.psf:
        raise ValueError("Wrong PSF binding")
    counts, _ = psf_population(psf)
    entries = _validate_element_population(control, counts)
    sources = toppar_sources(Path(control.source_directory))
    if sources != control.sources:
        raise ValueError("Stale source hash or incomplete source set")
    definitions = collect_definitions(sources, set(counts))
    for key, entry in entries.items():
        _validate_element_entry(entry, definitions[key], sources)
    return {key: entry.element for key, entry in entries.items()}


class LegacyConfigError(ValueError):
    def __init__(
        self, message: str, *, line: int | None = None, explicit_start: bool = False
    ) -> None:
        super().__init__(message)
        self.line = line
        self.explicit_start = explicit_start


class LegacyTerminalCommentError(LegacyConfigError):
    action = (
        "Evaluate the original inputs with mania prepare-native when the fresh "
        "NAMD 3.0.3 evidence is available."
    )

    def __init__(self, directive: str, line: int) -> None:
        self.reason = (
            f"Terminal comment on {directive} at line {line} exceeds native v1."
        )
        super().__init__(f"{self.reason} {self.action}", line=line)


def _check_legacy_comment(line: LiteralLine, directive: str) -> None:
    if (
        line.comment == "terminal"
        and not line.nonliteral
        and len(line.statement.split()) > 1
    ):
        raise LegacyTerminalCommentError(directive, line.number)


def literal_config(path: Path) -> dict[str, str]:
    """A narrow literal config reader, never a Tcl interpreter."""
    keys = {"timestep", "dcdfreq", "firsttimestep", "numsteps", "dcdfile", "structure"}
    result: dict[str, str] = {}
    for number, raw in enumerate(path.read_text().splitlines(), 1):
        line = literal_line(number, raw)
        # Legacy time authority interprets only the six named fields. The
        # independent order check also validates the rest of the configuration.
        fields = line.before_hash.split()
        if not fields:
            continue
        key = fields[0].lower()
        if key in {
            "run",
            "minimize",
            "source",
            "if",
            "for",
            "while",
            "foreach",
            "proc",
            "eval",
            "uplevel",
            "switch",
            "catch",
            "exec",
            "namespace",
            "subst",
        }:
            raise LegacyConfigError(
                "Nonliteral/multiple-run time authority is unsupported", line=number
            )
        if key in keys:
            if key in result:
                raise LegacyConfigError(
                    f"Duplicate config authority: {key}", line=number
                )
            literal_fields = line.statement.split()
            if len(literal_fields) == 1:
                raise LegacyConfigError(
                    f"Missing literal config value: {key}", line=number
                )
            if len(literal_fields) == 2:
                _check_legacy_comment(line, key)
            if len(fields) != 2 or any(c in fields[1] for c in "$[];{}"):
                raise LegacyConfigError(
                    f"Ambiguous config authority: {key}", line=number
                )
            result[key] = fields[1]
    missing = keys - result.keys()
    if missing == {"firsttimestep"}:
        raise LegacyConfigError(
            "Missing literal config authority: native v1 requires an explicit "
            "firsttimestep. Use mania prepare-native with fresh NAMD 3.0.3 inputs.",
            explicit_start=True,
        )
    if missing:
        raise LegacyConfigError("Missing literal config authority")
    return result


def _literal_steps(values: dict[str, str]) -> tuple[int, int, int]:
    try:
        return (
            int(values["dcdfreq"]),
            int(values["firsttimestep"]),
            int(values["numsteps"]),
        )
    except ValueError:
        pass
    raise ValueError("Invalid literal step/count authority")


def derive_time(config: Path, log: Path, frame_count: int) -> dict[str, object]:
    values = literal_config(config)
    try:
        timestep = Decimal(values["timestep"])
    except InvalidOperation:
        raise ValueError("Invalid literal timestep authority") from None
    if not timestep.is_finite() or timestep <= 0:
        raise LegacyConfigError("Invalid integrator timestep")
    frequency, start, end = _literal_steps(values)
    if frequency <= 0 or start < 0 or end <= start or start % frequency:
        raise LegacyConfigError("Unsupported production bounds/frequency")
    text = log.read_text()
    for label, expected in (
        ("TIMESTEP", timestep),
        ("DCD FREQUENCY", frequency),
        ("NUMBER OF STEPS", end),
        ("DCD FIRST STEP", start + frequency),
    ):
        found = re.findall(rf"^Info:\s+{label}\s+(\S+)\s*$", text, re.M)
        if len(found) != 1 or Decimal(found[0]) != expected:
            raise ValueError(f"Config/log disagree: {label}")
    for label, key in (("STRUCTURE FILE", "structure"), ("DCD FILENAME", "dcdfile")):
        found = re.findall(rf"^Info:\s+{label}\s+(\S+)\s*$", text, re.M)
        if found != [values[key]]:
            raise ValueError(f"Config/log source linkage differs: {label}")
    writes = re.findall(
        r"^WRITING COORDINATES TO DCD FILE (\S+) AT STEP (\d+)\s*$",
        text,
        re.M,
    )
    steps = tuple(int(step) for _, step in writes)
    expected_steps = range(start + frequency, end + 1, frequency)
    if (
        any(path != values["dcdfile"] for path, _ in writes)
        or len(steps) != frame_count
        or len(steps) != (end - start) // frequency
        or any(
            actual != expected
            for actual, expected in zip(steps, expected_steps, strict=True)
        )
    ):
        raise ValueError(
            "Missing/duplicate/irregular output steps or frame-count mismatch"
        )
    if len(re.findall(r"^WRITING COORDINATES TO DCD FILE", text, re.M)) != len(writes):
        raise ValueError("Unparsed coordinate-write record")
    with localcontext(
        Context(prec=max(50, len(str(end)) + len(values["timestep"]) + 8))
    ):
        times = tuple(format(Decimal(step) * timestep / 1000, "f") for step in steps)
    return dict(
        timestep_fs=values["timestep"],
        dcd_frequency_steps=frequency,
        production_start_step=start,
        production_end_step=end,
        coordinate_write_steps=steps,
        scientific_times_ps=times,
    )


def validate_time(control: TimeControl, dcd: Path) -> tuple[float, ...]:
    validate_source(control.config)
    validate_source(control.log)
    if (
        str(dcd.resolve()) != control.dcd.path
        or dcd.stat().st_size != control.dcd.size_bytes
    ):
        raise ValueError("Wrong DCD binding/size")
    derived = derive_time(
        Path(control.config.path), Path(control.log.path), control.dcd.frame_count
    )
    if any(getattr(control, key) != value for key, value in derived.items()):
        raise ValueError("Time control differs from config/log derivation")
    if (
        control.dcd.istart != control.coordinate_write_steps[0]
        or control.dcd.nsavc != control.dcd_frequency_steps
        or literal_config(Path(control.config.path))["dcdfile"]
        not in control.dcd.remarks
    ):
        raise ValueError("DCD header/config/log linkage differs")
    return tuple(float(Decimal(value)) for value in control.scientific_times_ps)


class ChemistryIssue(AuthorityModel):
    severity: Literal["error"] = "error"
    code: Text
    role: Text
    locator: Text
    cause: Text
    action: Text


class ElementReviewDraft(AuthorityModel):
    """An exact citation for a reviewer. No decision or element is supplied."""

    atom_type: Text
    source_role: Literal["toppar"] = "toppar"
    status: Literal["unresolved"] = "unresolved"
    element: None = None
    rationale: None = None
    evidence: tuple[SourceRecord, ...]


TypeStatus = Literal[
    "direct",
    "reviewed",
    "review_required",
    "missing",
    "conflicting",
    "unsupported",
    "malformed",
    "invalid_review",
    "unverified",
]


class TypeCoverage(AuthorityModel):
    atom_type: Text
    count: PositiveInt
    status: TypeStatus
    element: Element | None
    definitions: tuple[TypeDefinition, ...]


class ChemistryCoverage(AuthorityModel):
    verified: bool
    psf: SourceIdentity | None
    used_type_counts: dict[Text, PositiveInt]
    sources: tuple[SourceIdentity, ...]
    types: tuple[TypeCoverage, ...]
    drafts: tuple[ElementReviewDraft, ...]
    issues: tuple[ChemistryIssue, ...]


class _SourceProblem(ValueError):
    def __init__(self, locator: str, message: str) -> None:
        super().__init__(message)
        self.locator = locator


class _ChemistryInputs:
    """Admit actual input roles and their inodes before reading any bound bytes."""

    def __init__(self, excluded: Iterable[str | Path]):
        self.occupied: set[tuple[int, int]] = set()
        self.states: dict[Path, os.stat_result] = {}
        for path in excluded:
            try:
                info = Path(path).stat()
            except OSError:
                # Other input roles report their own path failures.
                continue
            self.occupied.add((info.st_dev, info.st_ino))

    def file(self, path: str | Path) -> Path:
        name = require_input_file(_path(path).absolute())
        info = name.stat()
        inode = (info.st_dev, info.st_ino)
        if inode in self.occupied:
            raise ValueError(f"Input aliases another file or role: {name.name}")
        self.occupied.add(inode)
        self.states[name] = info
        # All v1 chemistry roles are text. Guard a mislabeled binary DCD as well.
        with name.open("rb") as stream:
            if b"\x00" in stream.read(8):
                raise ValueError(f"Binary file used as chemistry text: {name.name}")
        return name

    def toppar_files(self, directory: Path) -> tuple[Path, ...]:
        if not directory.is_dir():
            raise ValueError(f"Missing source directory: {directory.name}")

        # Snapshot each directory *before* listing it, including empty directories.
        pending = [directory]
        paths = []
        while pending:
            current = pending.pop()
            self.states[current] = safe_absolute(current).stat()
            for path in current.iterdir():
                try:
                    if path.is_dir():
                        pending.append(safe_absolute(path))
                    elif path.suffix in _TOPPAR_SUFFIXES:
                        admitted = self.file(path)
                        if not self.states[admitted].st_size:
                            raise ValueError("Empty source cannot be bound by v1")
                        paths.append(admitted)
                except (OSError, ValueError) as exc:
                    raise _SourceProblem(
                        str(path.relative_to(directory)), _short_error(exc)
                    ) from exc
        return tuple(sorted(paths))

    def recheck(self) -> None:
        for path, before in self.states.items():
            now = safe_absolute(path).stat()
            if not os.path.samestat(before, now) or (
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            ) != (now.st_size, now.st_mtime_ns, now.st_ctime_ns):
                raise ValueError(
                    f"Chemistry input changed during inspection: {path.name}"
                )


@dataclass
class _ChemistryEvidence:
    psf: SourceIdentity | None = None
    counts: dict[str, int] = field(default_factory=dict)
    sources: tuple[SourceIdentity, ...] = ()
    types: dict[str, TypeCoverage] = field(default_factory=dict)
    drafts: list[ElementReviewDraft] = field(default_factory=list)
    issues: list[ChemistryIssue] = field(default_factory=list)

    def issue(
        self, code: str, role: str, locator: str, cause: str, action: str
    ) -> None:
        label = "".join(c if c.isprintable() else "?" for c in locator) or role
        self.issues.append(
            ChemistryIssue(
                code=f"chemistry.{code}",
                role=role,
                locator=label,
                cause=cause,
                action=action,
            )
        )

    def type(
        self,
        key: str,
        status: TypeStatus,
        definitions: tuple[TypeDefinition, ...],
        element: Element | None = None,
    ) -> None:
        self.types[key] = TypeCoverage(
            atom_type=key,
            count=self.counts[key],
            status=status,
            element=element,
            definitions=definitions,
        )

    def report(self) -> ChemistryCoverage:
        for key in self.counts:
            if key not in self.types:
                self.type(key, "unverified", ())
        return ChemistryCoverage(
            verified=not self.issues and bool(self.counts),
            psf=self.psf,
            used_type_counts=self.counts,
            sources=self.sources,
            types=tuple(self.types[k] for k in sorted(self.types)),
            drafts=tuple(self.drafts),
            issues=tuple(self.issues),
        )


def _short_error(exc: Exception) -> str:
    if isinstance(exc, RunPreflightError):
        return str(exc).partition(":")[0]
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    if isinstance(exc, UnicodeError):
        return "The source text cannot be decoded"
    if isinstance(exc, ValidationError):
        # Do not echo paths, submitted values, or arbitrary unknown field names.
        return "Invalid v1 fields: " + ", ".join(
            dict.fromkeys(
                e["type"] for e in exc.errors(include_url=False, include_input=False)
            )
        )
    return str(exc)


def _required_sources(
    evidence: _ChemistryEvidence, root: Path | None, required: Iterable[str | Path]
) -> None:
    names = {Path(s.path) for s in evidence.sources}
    for value in required:
        path = _path(value)
        if path.suffix not in _TOPPAR_SUFFIXES:
            evidence.issue(
                "unsupported_source",
                "required_source",
                path.name,
                "Required source format is outside v1 (.rtf, .prm, .str, .crd).",
                "Provide authoritative evidence in a supported format.",
            )
            continue
        candidate = safe_absolute(
            (root / path if root is not None else path).absolute()
        )
        if candidate not in names:
            evidence.issue(
                "missing_source",
                "required_source",
                path.name,
                "Required source is missing from the complete inventory.",
                "Supply the required file in the declared source directory.",
            )


def _chemistry_entries(
    evidence: _ChemistryEvidence,
    root: Path,
    reviews: dict[str, ReviewedAssignment],
    supplied: dict[str, ElementEntry] | None,
    duplicate_reviews: set[str],
    *,
    reconcile_masses: bool = False,
    projected: bool = False,
) -> tuple[ElementEntry, ...]:
    malformed: set[str | None] = set()

    def problem(
        key: str | None, source: SourceIdentity, line: int | None, reason: str
    ) -> None:
        # Short MASS lines can fail syntax before the parser filters by type.
        # Only projections split the population. Unattributed errors affect both.
        if projected and key is not None and key not in evidence.counts:
            return
        malformed.add(key)
        where = str(Path(source.path).relative_to(root))
        if line is None:
            evidence.issue(
                "invalid_source",
                "toppar",
                where,
                reason,
                "Restore the complete readable source and revalidate.",
            )
            return
        where = f"{where}:{line}"
        evidence.issue(
            "malformed",
            "toppar",
            where,
            f"{key or 'Unknown type'}: {reason}",
            "Supply a complete, unambiguous original MASS definition.",
        )

    definitions = collect_definitions(
        evidence.sources, set(evidence.counts), on_malformed=problem
    )
    accepted = []
    for key, rows in definitions.items():
        if key in malformed:
            evidence.type(key, "malformed", rows)
            continue
        if not rows:
            evidence.type(key, "missing", rows)
            evidence.issue(
                "missing",
                "toppar",
                key,
                f"No MASS definition for exact used type {key}.",
                "Supply its definition from the authoritative source directory.",
            )
            continue
        sites = ", ".join(
            f"{Path(d.source.path).relative_to(root)}:{d.line}" for d in rows
        )
        try:
            if (
                reconcile_masses
                and len({Decimal(d.mass.lower().replace("d", "e")) for d in rows}) > 1
            ):
                raise _DefinitionError(
                    "conflicting", "Conflicting MASS values for one used type"
                )
            direct = definition_elements(rows)
        except _DefinitionError as exc:
            evidence.type(key, exc.status, rows)
            evidence.issue(
                exc.status,
                "toppar",
                sites,
                f"{key}: {exc}",
                "Resolve the source evidence for this exact type and revalidate.",
            )
            continue
        if key in duplicate_reviews:
            evidence.type(key, "invalid_review", rows)
            continue
        entry = supplied.get(key) if supplied is not None else None
        review = entry.review if entry is not None else reviews.get(key)
        if not direct and review is None:
            evidence.type(key, "review_required", rows)
            evidence.drafts.append(
                ElementReviewDraft(
                    atom_type=key, evidence=tuple(_citation(d) for d in rows)
                )
            )
            evidence.issue(
                "review_required",
                "toppar",
                sites,
                f"Every MASS definition for {key} lacks an element token.",
                "Supply an accepted v1 review citing an exact type definition.",
            )
            continue
        if entry is None:
            if direct:
                element = next(iter(direct))
            else:
                assert review is not None
                element = review.element
            entry = ElementEntry(
                atom_type=key,
                element=element,
                status="accepted",
                authority_kind="direct_definition"
                if direct
                else "reviewed_explicit_assignment",
                review=review,
                definitions=rows,
            )
        try:
            if review is not None and not review.rationale.strip():
                raise ValueError("An accepted review requires a nonblank rationale")
            _validate_element_entry(entry, rows, evidence.sources)
        except ValueError as exc:
            if review is not None:
                evidence.type(key, "invalid_review", rows)
                code = "invalid_review"
            else:
                evidence.type(key, "unverified", rows)
                code = "invalid_control"
            evidence.issue(
                code,
                "element_control" if supplied is not None else "reviews",
                key,
                f"{key}: {exc}",
                "Correct the cited authority for the actual PSF and revalidate.",
            )
            continue
        evidence.type(key, "direct" if direct else "reviewed", rows, entry.element)
        accepted.append(entry)
    return tuple(accepted)


def _bound_entries(
    evidence: _ChemistryEvidence, supplied: ElementControl, locator: str
) -> dict[str, ElementEntry] | None:
    if supplied.sources != evidence.sources:
        old = {s.path: s for s in supplied.sources}
        new = {s.path: s for s in evidence.sources}
        changed = sorted(
            Path(p).name for p in (old.keys() | new.keys()) if old.get(p) != new.get(p)
        )
        evidence.issue(
            "stale_inventory",
            "element_control",
            locator,
            "Stale source hash or incomplete source set: "
            + (", ".join(changed) or "order/duplicates"),
            "Restore the original files or review a new control.",
        )
    try:
        entries = _validate_element_population(supplied, evidence.counts)
    except ValueError as exc:
        evidence.issue(
            "invalid_population",
            "element_control",
            locator,
            str(exc),
            "Recompute the control for this exact PSF.",
        )
        return None
    # A parent/stale control cannot donate its reviews to the current PSF.
    return None if evidence.issues else entries


def _external_reviews(
    reviews: str | Path | None,
    inputs: _ChemistryInputs,
    evidence: _ChemistryEvidence,
    element_control: str | Path | None,
) -> tuple[dict[str, ReviewedAssignment], set[str]]:
    decisions: dict[str, ReviewedAssignment] = {}
    duplicates: set[str] = set()
    if reviews is not None:
        locator = Path(reviews).name
        try:
            if element_control is not None:
                raise ValueError("A separate review cannot amend a supplied v1 control")
            for review in read_reviewed_assignments(inputs.file(reviews)):
                key = review.atom_type
                if key in decisions or key not in evidence.counts:
                    duplicates.add(key)
                    evidence.issue(
                        "invalid_review",
                        "reviews",
                        key,
                        f"Duplicate or unused review type: {key}",
                        "Supply one decision per reviewed used type.",
                    )
                decisions[key] = review
        except (ValueError, OSError, RecursionError) as exc:
            evidence.issue(
                "invalid_review",
                "reviews",
                locator,
                _short_error(exc),
                "Supply a v1 review array with exact source-bound decisions.",
            )
    return decisions, duplicates


def _control_directory(
    control: ElementControl,
    control_path: Path,
    psf: Path,
    source_directory: str | Path | None,
    source_root: str | Path | None,
) -> Path:
    # Check untrusted path spellings against independent bounds before stat or walk.
    stored = _path(control.source_directory).absolute()
    if source_directory is not None:
        if stored != _path(source_directory).absolute():
            raise ValueError(
                "Stored and independently declared source directories differ"
            )
    else:
        if source_root is None:
            parent = control_path.parent
            root = parent if psf.is_relative_to(parent) else parent.parent
        else:
            root = _path(source_root).absolute()
        root = safe_absolute(root)
        if root == root.parent or not root.is_dir():
            raise ValueError(
                "Declare an existing source workspace below the filesystem root"
            )
        if not stored.is_relative_to(root):
            raise ValueError(
                "Stored source directory lies outside the declared source workspace"
            )
    inventory = set(control.sources)
    for identity in inventory:
        member = _path(identity.path)
        if not member.is_relative_to(stored) or member.suffix not in _TOPPAR_SUFFIXES:
            raise ValueError(
                "Stored source member lies outside the v1 source inventory"
            )
    for entry in control.entries:
        cited = tuple(d.source for d in entry.definitions)
        if entry.review is not None:
            cited += tuple(record.source for record in entry.review.evidence)
        if any(identity not in inventory for identity in cited):
            raise ValueError(
                f"{entry.atom_type}: cited source identity is outside the inventory"
            )
    return safe_absolute(stored)


def _inspect_elements(
    psf: str | Path,
    source_directory: str | Path | None,
    *,
    required_sources: Iterable[str | Path],
    element_control: str | Path | None,
    reviews: str | Path | None,
    inputs: _ChemistryInputs,
    source_root: str | Path | None = None,
) -> tuple[ChemistryCoverage, ElementControl | None]:
    evidence = _ChemistryEvidence()
    result: ElementControl | None = None
    supplied: ElementControl | None = None
    role, locator = "psf", Path(psf).name
    try:
        loaded = inputs.file(psf)
        with loaded.open("rb") as stream:
            if stream.read(4).split() != [b"PSF"]:
                raise ValueError("Missing PSF signature")
        try:
            evidence.counts, _ = psf_population(loaded)
        except StopIteration:
            raise ValueError("Truncated PSF atom records") from None
        evidence.psf = source_identity(loaded)
        control_name = (
            Path(element_control).name
            if element_control is not None
            else "element_control"
        )
        if element_control is not None:
            try:
                control_path = inputs.file(element_control)
                supplied = read_control(control_path, ElementControl)
                if evidence.psf != supplied.psf:
                    evidence.issue(
                        "wrong_psf",
                        "element_control",
                        control_name,
                        "Wrong PSF binding on supplied control.",
                        "Prepare a control for the actual loaded PSF.",
                    )
                    return evidence.report(), None
                try:
                    source_directory = _control_directory(
                        supplied, control_path, loaded, source_directory, source_root
                    )
                except (ValueError, OSError) as exc:
                    evidence.issue(
                        "source_scope",
                        "element_control",
                        control_name,
                        _short_error(exc),
                        "Supply a bounded source directory and matching control.",
                    )
                    return evidence.report(), None
            except (ValueError, OSError, RecursionError) as exc:
                evidence.issue(
                    "invalid_control",
                    "element_control",
                    control_name,
                    _short_error(exc),
                    "Supply a readable PSF-bound v1 element control.",
                )
        decisions, duplicates = _external_reviews(
            reviews, inputs, evidence, element_control
        )
        role = "toppar"
        directory = None
        if source_directory is None:
            evidence.issue(
                "sources_unavailable",
                role,
                "source_directory",
                "No usable source directory or element control was supplied.",
                "Supply the complete source directory or a PSF-bound control.",
            )
        else:
            locator = Path(source_directory).name
            directory = safe_absolute(_path(source_directory).absolute())
            evidence.sources = toppar_sources(directory, _admission=inputs)
        role, locator = "required_source", "required_sources"
        _required_sources(evidence, directory, required_sources)
        if directory is not None:
            stored = (
                _bound_entries(evidence, supplied, control_name) if supplied else None
            )
            role, locator = "toppar", directory.name
            entries = _chemistry_entries(
                evidence, directory, decisions, stored, duplicates
            )
            inputs.recheck()
            if not evidence.issues:
                result = ElementControl(
                    schema_version="mania.namd_atom_type_elements.v1",
                    engine="NAMD",
                    psf=evidence.psf,
                    source_directory=str(directory),
                    sources=evidence.sources,
                    used_type_counts=evidence.counts,
                    entries=entries,
                )
    except (OSError, ValueError) as exc:
        if isinstance(exc, _SourceProblem):
            locator = exc.locator
        evidence.issue(
            "invalid_input",
            role,
            locator,
            _short_error(exc),
            "Check this input's format, identity and path, then revalidate.",
        )
    return evidence.report(), result


def inspect_chemistry(
    psf: str | Path,
    source_directory: str | Path | None = None,
    *,
    required_sources: Iterable[str | Path] = (),
    element_control: str | Path | None = None,
    reviews: str | Path | None = None,
    excluded_paths: Iterable[str | Path] = (),
    source_root: str | Path | None = None,
) -> ChemistryCoverage:
    """Diagnose elements for this PSF without coordinates, guessing or a clock.

    Required source names are relative to the source directory or absolute. Other
    input roles (especially trajectories) can be supplied as excluded paths to
    reject aliases before hashing or reading their contents. A stored inventory
    must fit either the independently declared source_directory or source_root.
    Otherwise the control directory (if it contains the PSF) or its parent bounds
    nested inputs. An implicit filesystem root cannot serve as this workspace.
    """
    coverage, _ = _inspect_elements(
        psf,
        source_directory,
        required_sources=required_sources,
        element_control=element_control,
        reviews=reviews,
        inputs=_ChemistryInputs(excluded_paths),
        source_root=source_root,
    )
    return coverage


def prepare_element_control(
    psf: str | Path,
    source_directory: str | Path,
    output: str | Path,
    *,
    reviews: str | Path | None = None,
    required_sources: Iterable[str | Path] = (),
) -> ElementControl:
    """Publish a create-only v1 control in a separate existing evidence directory."""
    inputs = _ChemistryInputs(())
    coverage, control = _inspect_elements(
        psf,
        source_directory,
        required_sources=required_sources,
        element_control=None,
        reviews=reviews,
        inputs=inputs,
    )
    if control is None:
        raise ValueError(
            "; ".join(f"{i.code} [{i.locator}] {i.cause}" for i in coverage.issues)
        )
    target = safe_absolute(_path(output).absolute())
    if any(path.is_relative_to(target.parent) for path in inputs.states):
        raise ValueError("Evidence directory must be separate from input files")
    publish_new_evidence(
        target,
        control.model_dump_json(indent=2) + "\n",
        inputs=tuple(inputs.states),
        before_publish=inputs.recheck,
    )
    return control
