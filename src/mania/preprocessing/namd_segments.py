"""Non-executing source evidence for a bounded NAMD 3.0/3.0.1 segment chain.

Configuration grammar and first frame convention follow the NAMD 3.0.1 User's
Guide, nodes 9 and 12. ScriptTcl.C, SimParameters.C, Output.C and dcdlib.C from
the official NAMD source documentation explain the emitted records. Coordinate
and atom correspondence are proved separately by namd_derived.
"""

from __future__ import annotations

import json
import math
import re
import struct
from collections.abc import Callable, Generator, Iterable
from dataclasses import dataclass
from decimal import Context, Decimal, localcontext
from itertools import islice, pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import Field, model_validator

from mania.output_paths import (
    require_bounded_authority_file,
    require_input_file,
    safe_absolute,
)
from mania.preprocessing.namd_authority import (
    AuthorityModel,
    PositiveInt,
    SourceIdentity,
    Text,
    _unique_pairs,
    source_identity,
)
from mania.preprocessing.namd_derived import (
    _check_segmented_coordinates,
    _dcd_byte_order,
    _dcd_layout,
    _native_titles_match,
    _open_dcd,
    _states,
    _unchanged,
)
from mania.preprocessing.namd_relocation import RelocatedDirectories, SourceRelocation
from mania.run_config import _path

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

# Explicit rejection limits for authority parsing. No limit changes the roster
# or creates a partial admission.
_MAX_SEGMENTS = 256
_MAX_ROWS = 100_000
_MAX_CONFIG = 1024 * 1024
_MAX_LOG = 512 * 1024 * 1024
_MAX_RECORD = 80 * 1024 * 1024
_MAX_LINE = 16 * 1024
_MAX_STEP = 2**31 - 1
_NAMD_TIMEFACTOR = 48.88821

Index = Annotated[int, Field(ge=0)]
Step = Annotated[int, Field(ge=0, le=_MAX_STEP)]
SegmentID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")]
Version = Literal["3.0", "3.0.1"]
_VERSIONS: dict[str, Version] = {"3.0": "3.0", "3.0.1": "3.0.1"}
AdmitSources = Callable[[tuple[Path, ...]], None]
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TOKEN = re.compile(r"[A-Za-z0-9_./+\-]+")
_VAR = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
_DECIMAL = re.compile(r"[+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]{1,3})?")
_UNSIGNED = re.compile(r"[0-9]{1,10}")


@dataclass(frozen=True)
class SegmentInput:
    """Original files for one uninterrupted invocation in source order."""

    segment_id: str
    config: str | Path
    log: str | Path
    dcd: str | Path


class ConfigValue(AuthorityModel):
    name: Text
    value: Text
    line: PositiveInt


class PlannedRun(AuthorityModel):
    line: PositiveInt
    start_step: Step
    end_step: Step
    norepeat: bool


class CoordinateWrite(AuthorityModel):
    """The tuple position is the zero-based parent frame and local write ordinal."""

    step: Step
    log_line: PositiveInt


class Checkpoint(AuthorityModel):
    step: Step
    coordinates: SourceIdentity
    velocities: SourceIdentity
    extended_system: SourceIdentity | None
    coordinate_finish_line: PositiveInt
    velocity_finish_line: PositiveInt


class FreshInitialization(AuthorityModel):
    coordinate_pdb: SourceIdentity
    coordinates: SourceIdentity
    extended_system: SourceIdentity
    cell_source_step: Step
    velocity_reinit_log_line: PositiveInt


class SegmentEvidence(AuthorityModel):
    segment_id: SegmentID
    config: SourceIdentity
    log: SourceIdentity
    dcd: SourceIdentity
    namd_version: Version
    timestep_fs: Text
    frequency: PositiveInt
    config_values: tuple[ConfigValue, ...]
    runs: tuple[PlannedRun, ...] = Field(min_length=1, max_length=_MAX_ROWS)
    run_log_lines: tuple[PositiveInt, ...] = Field(min_length=1, max_length=_MAX_ROWS)
    writes: tuple[CoordinateWrite, ...] = Field(min_length=1, max_length=_MAX_ROWS)
    actual_end_step: Step
    completion: Literal["completed", "checkpoint_linked_prefix"]
    completion_log_line: PositiveInt | None
    checkpoint: Checkpoint | None


class SourceFrame(AuthorityModel):
    segment_id: SegmentID
    parent_frame: Index


class SegmentFrame(AuthorityModel):
    """Zero-based file, parent and per-segment coordinate-write indices."""

    file_index: Index
    segment_id: SegmentID
    parent_frame: Index
    write_ordinal: Index
    step: Step
    timestep_fs: Text
    time_ps: Text


class SegmentExport(AuthorityModel):
    tool: Text
    version: Text
    operation: Literal["ordered_dcd_extraction"]
    transformation: Literal["none"]
    ordered_parent_indices: tuple[Index, ...] = Field(min_length=1)
    source_frames: tuple[SourceFrame, ...] = Field(min_length=1, max_length=_MAX_ROWS)


class _Lineage(AuthorityModel):
    schema_version: str
    parent_psf: SourceIdentity
    derived_psf: SourceIdentity
    derived_dcd: SourceIdentity
    atom_map: SourceIdentity
    export: SourceIdentity
    ordered_parent_indices: tuple[Index, ...] = Field(min_length=1)
    segments: tuple[SegmentEvidence, ...] = Field(
        min_length=1, max_length=_MAX_SEGMENTS
    )
    frames: tuple[SegmentFrame, ...] = Field(min_length=1, max_length=_MAX_ROWS)

    @property
    def sources(self) -> dict[str, SourceIdentity]:
        result = {role: getattr(self, role) for role in _SHARED_ROLES}
        for index, segment in enumerate(self.segments, 1):
            token = f"{index:04d}"
            for role in ("config", "log", "dcd"):
                result[f"parent_{role}_{token}"] = getattr(segment, role)
            if checkpoint := segment.checkpoint:
                for role in ("coordinates", "velocities", "extended_system"):
                    if source := getattr(checkpoint, role):
                        result[f"checkpoint_{token}_{role}"] = source
        return result

    @model_validator(mode="after")
    def _roster(self) -> Self:
        _check_segment_chain(self.segments)
        selected = tuple(
            SourceFrame(segment_id=row.segment_id, parent_frame=row.parent_frame)
            for row in self.frames
        )
        if self.frames != _selected_frames(self.segments, selected):
            raise ValueError("Exact time and write roster contradict the source steps")
        return self


class SegmentLineage(_Lineage):
    schema_version: Literal["mania.namd_segment_lineage.v1"]


class BoundSegmentLineage(_Lineage):
    schema_version: Literal["mania.namd_segment_lineage.v2"]
    relocation: SourceIdentity | None
    initialization: FreshInitialization | None

    @property
    def sources(self) -> dict[str, SourceIdentity]:
        result = super().sources
        if self.relocation is not None:
            result["relocation"] = self.relocation
        if self.initialization is not None:
            for role in ("coordinate_pdb", "coordinates", "extended_system"):
                result[f"initial_0001_{role}"] = getattr(self.initialization, role)
        return result


LineageRecord = SegmentLineage | BoundSegmentLineage


_SHARED_ROLES = ("parent_psf", "derived_psf", "derived_dcd", "atom_map", "export")
_AUTHORITY = frozenset(
    """
    structure timestep firsttimestep dcdfreq dcdfile outputname numsteps
    bincoordinates binvelocities extendedsystem restartname restartfreq restartsave
    binaryrestart coordinates temperature seed reinitvels
""".split()
)
# Literal settings that cannot select, reorder, redirect or script DCD output.
# Repeated parameters are the sole supported multi-value directive population.
_LITERAL_FLAGS = frozenset(
    (
        "usegrouppressure",
        "useflexiblecell",
        "useconstantarea",
        "langevinpiston",
        "cudasoaintegrate",
    )
)
_LITERAL_NUMBERS = frozenset(
    (
        "langevinpistontarget",
        "langevinpistonperiod",
        "langevinpistondecay",
        "langevinpistontemp",
        "onefourscaling",
    )
)
_NEUTRAL_SINGLE = (
    frozenset(
        """
    parameters paratypecharmm exclude 1-4scaling switching switchdist cutoff
    pairlistdist outputenergies outputpressure outputtiming binaryoutput dcdunitcell
    rigidbonds margin langevin langevintemp langevindamping langevinhydrogen
    pme pmegridspacing wrapall wrapwater wrapnearest stepspercycle nonbondedfreq
    fullelectfrequency xstfreq xstfile
""".split()
    )
    | _LITERAL_FLAGS
    | _LITERAL_NUMBERS
)
_NEUTRAL_TRIPLE = frozenset(
    ("cellbasisvector1", "cellbasisvector2", "cellbasisvector3", "cellorigin")
)


@dataclass(frozen=True)
class _Config:
    path: Path
    values: dict[str, ConfigValue]
    runs: tuple[PlannedRun, ...]
    timestep: str
    frequency: int
    dcd: str

    def value(self, name: str, default: str = "") -> str:
        value = self.values.get(name)
        return value.value if value else default

    @property
    def first_write(self) -> int:
        return (self.runs[0].start_step // self.frequency + 1) * self.frequency

    @property
    def restart_base(self) -> str:
        return self.value("restartname") or self.value("outputname") + ".restart"


ResolveSource = Callable[[str, _Config], Path]


def _integer(text: str, context: str, *, positive: bool = False) -> int:
    if not _UNSIGNED.fullmatch(text):
        raise ValueError(f"{context}: expected a literal NAMD step/count")
    value = int(text)
    if value > _MAX_STEP or (positive and value == 0):
        raise ValueError(f"{context}: step/count outside supported NAMD range")
    return value


def _timestep(text: str, context: str) -> Decimal:
    if len(text) > 40 or not _DECIMAL.fullmatch(text):
        raise ValueError(f"{context}: expected a literal decimal timestep")
    value = Decimal(text)
    if value <= 0 or not -100 <= value.adjusted() <= 100:
        raise ValueError(f"{context}: timestep outside supported decimal range")
    return value


def _exact_time(step: int, timestep: str) -> str:
    with localcontext(Context(prec=60)):
        value = Decimal(step) * _timestep(timestep, "timestep") / 1000
    return format(value, "f")


def _lines(
    path: Path,
    limit: int,
    *,
    preserve_trailing: bool = False,
    display_role: str | None = None,
) -> Generator[tuple[int, str], None, None]:
    label = display_role if display_role is not None else str(path)
    if path.stat().st_size > limit:
        raise ValueError(f"{label}: evidence exceeds the {limit}-byte limit")
    consumed = 0
    with path.open("rb") as stream:
        for index in range(1, limit + 1):
            data = stream.readline(_MAX_LINE + 1)
            if not data:
                return
            consumed += len(data)
            if len(data) > _MAX_LINE or consumed > limit:
                raise ValueError(
                    f"{label}:{index}: evidence line/file exceeds resource bound"
                )
            if b"\0" in data:
                raise ValueError(
                    f"{label}:{index}: binary data where text evidence is required"
                )
            try:
                value = data.decode("utf-8").removesuffix("\n").removesuffix("\r")
                yield index, value.lstrip(" \t") if preserve_trailing else value.strip()
            except UnicodeDecodeError as exc:
                cause = exc if display_role is None else None
                raise ValueError(f"{label}:{index}: expected UTF-8 evidence") from cause


def _expanded(token: str, variables: dict[str, str], context: str) -> str:
    def substitute(match: re.Match[str]) -> str:
        name = match[1] or match[2]
        if name not in variables:
            raise ValueError(f"{context}: undefined literal variable {name!r}")
        return variables[name]

    value = _VAR.sub(substitute, token)
    if not _TOKEN.fullmatch(value):
        raise ValueError(f"{context}: expected a literal token, got {token!r}")
    return value


def _kelvin(text: str, context: str) -> Decimal:
    if len(text) > 40 or not _DECIMAL.fullmatch(text) or not math.isfinite(float(text)):
        raise ValueError(
            f"{context}: expected a finite nonnegative literal temperature"
        )
    return Decimal(text)


def _finite_number(text: str) -> bool:
    magnitude = text.removeprefix("-")
    return (
        not text.startswith("-+")
        and bool(_DECIMAL.fullmatch(magnitude))
        and math.isfinite(float(text))
    )


def _parse_config(path: Path) -> _Config:
    values: dict[str, ConfigValue] = {}
    variables: dict[str, str] = {}
    runs: list[tuple[int, int, bool]] = []
    for line, text in _lines(path, _MAX_CONFIG):
        context = f"{path}:{line}"
        if text.endswith("\\"):
            raise ValueError(f"{context}: Tcl line continuations are unsupported")
        if not text or text.startswith("#"):
            continue
        statement = re.split(r";\s*#", text, maxsplit=1)[0].strip()
        if not statement:
            continue
        head, *_ = statement.split(maxsplit=1)
        if "#" in statement:
            literal, _, comment = statement.partition("#")
            # Bare inline # is accepted by NAMD's parameter reader. Tcl still
            # processes substitutions and command separators on that line.
            if (
                head in ("set", "run", "reinitvels")
                or not literal.endswith((" ", "\t"))
                or any(char in comment for char in '[]$;\\{}"')
            ):
                raise ValueError(
                    f"{context}: ambiguous inline comment or Tcl statement"
                )
            statement = literal.rstrip()
        key, *operands = statement.split()
        if "reinitvels" in values and key != "run":
            raise ValueError(f"{context}: only run may follow velocity initialization")
        if key == "set":
            if runs or len(operands) != 2 or not _NAME.fullmatch(operands[0]):
                raise ValueError(f"{context}: expected an initial literal set")
            name, literal = operands
            if name in variables:
                raise ValueError(f"{context}: Tcl variable redefinition {name!r}")
            variables[name] = _expanded(literal, {}, context)
            continue
        if key == "run":
            norepeat = len(operands) == 2 and operands[0] == "norepeat"
            if len(operands) != 1 and not norepeat:
                raise ValueError(f"{context}: expected literal run N or run norepeat N")
            steps = _integer(
                _expanded(operands[-1], variables, context), context, positive=True
            )
            runs.append((line, steps, norepeat))
            if len(runs) > _MAX_ROWS:
                raise ValueError(f"{context}: too many NAMD run commands")
            continue
        if key.lower() == "reinitvels" and (key != "reinitvels" or len(operands) != 1):
            raise ValueError(f"{context}: expected the Tcl command reinitvels T")
        key = key.lower()
        if runs or key not in _AUTHORITY | _NEUTRAL_SINGLE | _NEUTRAL_TRIPLE:
            raise ValueError(f"{context}: unsupported NAMD config directive {key!r}")
        if operands[:1] == ["="]:
            operands = operands[1:]
        if len(operands) != (3 if key in _NEUTRAL_TRIPLE else 1):
            raise ValueError(f"{context}: unsupported operands for {key}")
        value = " ".join(_expanded(arg, variables, context) for arg in operands)
        if key in ("restartfreq", "outputpressure"):
            _integer(value, f"{context}: {key}")
        if key in _LITERAL_FLAGS and value.lower() not in (
            "on",
            "off",
            "yes",
            "no",
            "true",
            "false",
            "0",
            "1",
        ):
            raise ValueError(f"{context}: {key} requires a literal boolean")
        if key in _LITERAL_NUMBERS and not _finite_number(value):
            raise ValueError(f"{context}: {key} requires a finite literal number")
        if key in ("1-4scaling", "onefourscaling") and {
            "1-4scaling",
            "onefourscaling",
        }.intersection(values):
            raise ValueError(f"{context}: duplicate 1-4scaling/oneFourScaling setting")
        if key in ("temperature", "reinitvels"):
            _kelvin(value, f"{context}: {key}")
        if key == "seed":
            _integer(value, f"{context}: seed", positive=True)
        if key in _NEUTRAL_TRIPLE and not all(_finite_number(v) for v in value.split()):
            raise ValueError(f"{context}: {key} requires three finite components")
        if key in values and key != "parameters":
            raise ValueError(f"{context}: directive redefinition {key!r}")
        if key != "parameters":
            values[key] = ConfigValue(name=key, value=value, line=line)

    def required(name: str) -> str:
        if name not in values:
            raise ValueError(f"{path}: missing required {name}")
        return values[name].value

    required("structure")
    timestep = required("timestep")
    _timestep(timestep, f"{path}:{values['timestep'].line}: timestep")
    start = _integer(required("firsttimestep"), f"{path}: firsttimestep")
    frequency = _integer(required("dcdfreq"), f"{path}: dcdfreq", positive=True)
    dcd = (
        values["dcdfile"].value
        if "dcdfile" in values
        else required("outputname") + ".dcd"
    )
    if not runs or ("numsteps" in values and values["numsteps"].value != "0"):
        raise ValueError(
            f"{path}: require ordered run commands and optional numsteps 0"
        )
    for option in ("restartsave", "binaryrestart"):
        if option in values and values[option].value.lower() not in (
            "yes",
            "no",
            "on",
            "off",
        ):
            raise ValueError(f"{path}: unsupported literal {option}")
    if "extendedsystem" in values and _NEUTRAL_TRIPLE.intersection(values):
        raise ValueError(
            f"{path}: conflicting extendedSystem and literal cell initialization"
        )
    if "binvelocities" in values:
        if "bincoordinates" not in values or {"temperature", "reinitvels"}.intersection(
            values
        ):
            raise ValueError(
                f"{path}: checkpoint needs coordinates and exclusively file velocities"
            )
    elif {"bincoordinates", "extendedsystem", "reinitvels"}.intersection(values):
        required_fresh = {
            "coordinates",
            "bincoordinates",
            "extendedsystem",
            "temperature",
            "reinitvels",
        }
        if start != 0 or not required_fresh.issubset(values):
            raise ValueError(
                f"{path}: require complete fresh step-zero initialization "
                "or checkpoint coordinates and velocities"
            )
    plan = []
    for line, steps, norepeat in runs:
        end = start + steps
        if end > _MAX_STEP:
            raise ValueError(f"{path}:{line}: planned run exceeds supported step range")
        plan.append(
            PlannedRun(line=line, start_step=start, end_step=end, norepeat=norepeat)
        )
        start = end
    return _Config(path, values, tuple(plan), timestep, frequency, dcd)


def _log_pattern(pattern: str) -> re.Pattern[str]:
    """Accept horizontal field separators without changing any filename bytes."""
    return re.compile(pattern.replace(" ", r"[ \t]+"))


_INFO_LABELS = (
    "STRUCTURE FILE|COORDINATE PDB|TIMESTEP|FIRST TIMESTEP|NUMBER OF STEPS|"
    "DCD FILENAME|DCD FREQUENCY|DCD FIRST STEP|OUTPUT FILENAME|BINARY COORDINATES|"
    "VELOCITY FILE|EXTENDED SYSTEM FILE|RESTART FILENAME|RESTART FREQUENCY|"
    "INITIAL TEMPERATURE|RANDOM NUMBER SEED|Reading pdb file"
)
_INFO = _log_pattern(rf"Info: ({_INFO_LABELS})(?: (.*))?")
_VERSION = _log_pattern(r"Info: (?:([0-9]+) )?NAMD (\S+)(?: .*)?")
_RUN = _log_pattern(r"TCL: Running for ([0-9]+) steps( without repeating first step)?")
_WRITE = _log_pattern(r"WRITING COORDINATES TO DCD FILE (.+?) AT STEP ([0-9]+)")
_CHECKPOINT_START = _log_pattern(
    r"WRITING (COORDINATES|VELOCITIES) TO RESTART FILE AT STEP ([0-9]+)"
)
_CHECKPOINT_FINISH = _log_pattern(r"FINISHED WRITING RESTART (COORDINATES|VELOCITIES)")
_END_STEP = _log_pattern(
    r"WRITING (COORDINATES|VELOCITIES) TO OUTPUT FILE AT STEP ([0-9]+)"
)
_DCD_CLOSE = _log_pattern(r"CLOSING COORDINATE DCD FILE(?: (.+))?")
_REINIT = _log_pattern(r"REINITIALIZING VELOCITIES AT STEP ([0-9]+) TO (\S+) KELVIN\.")
_LOG_PREFIX = _log_pattern(r"^(?:\[Partition 0\]\s*)?(?:\[Node 0\]\s*)?")
# Find reserved evidence even with an unsupported prefix. Ordinary engine
# diagnostics have no authority over the source clock and remain readable.
_LOG_HEAD = _log_pattern(
    rf"\b(?:Info: (?:{_INFO_LABELS}|(?:[0-9]+ )?NAMD (?=[0-9]|Git-|CVS)|"
    r"NO DCD TRAJECTORY OUTPUT|NO RESTART FILE)|"
    r"TCL: Running for|WRITING (?:COORDINATES TO (?:DCD|OUTPUT|RESTART)|"
    r"VELOCITIES TO (?:RESTART|OUTPUT))|"
    r"FINISHED WRITING RESTART|CLOSING COORDINATE DCD|End of program|"
    r"REINITIALIZING VELOCITIES|RESCALING VELOCITIES|"
    r"FATAL ERROR|ERROR:|Charm\+\+ fatal error)"
)


@dataclass(frozen=True)
class _Log:
    version: Version
    writes: tuple[CoordinateWrite, ...]
    run_lines: tuple[int, ...]
    checkpoints: dict[str, tuple[int, int]]
    ended: int | None
    reinit_line: int | None


def _check_log_metadata(
    path: Path, config: _Config, info: dict[str, tuple[str, int]]
) -> None:
    def logged(key: str, *, filename: bool = False) -> tuple[str, int]:
        if key not in info:
            raise ValueError(f"{path}: missing log evidence for {key}")
        value, line = info[key]
        return (value if filename else value.rstrip(" \t"), line)

    restart_frequency = _integer(
        config.value("restartfreq", "0"), f"{config.path}: restartfreq"
    )
    expected = {
        "STRUCTURE FILE": config.value("structure"),
        "COORDINATE PDB": config.value("coordinates"),
        "BINARY COORDINATES": config.value("bincoordinates"),
        "VELOCITY FILE": config.value("binvelocities"),
        "EXTENDED SYSTEM FILE": config.value("extendedsystem"),
        "DCD FILENAME": config.dcd,
        "RESTART FILENAME": config.restart_base if restart_frequency else "",
    }
    # A missing optional output echo is covered by the exact DCD declaration
    # and writes. If a source role is actually reported it must be configured.
    if "OUTPUT FILENAME" in info:
        expected["OUTPUT FILENAME"] = config.value("outputname")
    if "Reading pdb file" in info:
        expected["Reading pdb file"] = config.value("coordinates")
    for key, value in expected.items():
        if not value and key not in info:
            continue
        actual, line = logged(key, filename=True)
        if not value or actual != value:
            raise ValueError(
                f"{path}:{line}: source/checkpoint {key} differs from config"
            )

    expected_numbers = {
        "DCD FREQUENCY": config.frequency,
        "DCD FIRST STEP": config.first_write,
    }
    # The writer normally omits FIRST TIMESTEP for zero. Older excerpts can
    # establish a nonzero start independently from the predecessor checkpoint.
    if "FIRST TIMESTEP" in info:
        expected_numbers["FIRST TIMESTEP"] = config.runs[0].start_step
    if restart_frequency:
        expected_numbers["RESTART FREQUENCY"] = restart_frequency
    elif "RESTART FREQUENCY" in info:
        raise ValueError(
            f"{path}:{info['RESTART FREQUENCY'][1]}: unconfigured RESTART FREQUENCY"
        )
    for key, expected_number in expected_numbers.items():
        actual, line = logged(key)
        if _integer(actual, f"{path}:{line}") != expected_number:
            raise ValueError(
                f"{path}:{line}: {key} differs from config or first coordinate write"
            )
    timestep, line = logged("TIMESTEP")
    if _timestep(timestep, f"{path}:{line}") != Decimal(config.timestep):
        raise ValueError(f"{path}:{line}: log timestep differs from config")
    count, line = logged("NUMBER OF STEPS")
    if _integer(count, f"{path}:{line}") not in (0, config.runs[0].start_step):
        raise ValueError(f"{path}:{line}: unexpected initialization NUMBER OF STEPS")
    if config.value("temperature") or "INITIAL TEMPERATURE" in info:
        actual, line = logged("INITIAL TEMPERATURE")
        if not config.value("temperature") or _kelvin(
            actual, f"{path}:{line}"
        ) != Decimal(config.value("temperature")):
            raise ValueError(f"{path}:{line}: INITIAL TEMPERATURE differs from config")
    if config.value("seed") or "RANDOM NUMBER SEED" in info:
        actual, line = logged("RANDOM NUMBER SEED")
        seed = _integer(actual, f"{path}:{line}", positive=True)
        # NAMD can generate a seed when the config supplies none.
        if config.value("seed") and seed != int(config.value("seed")):
            raise ValueError(f"{path}:{line}: RANDOM NUMBER SEED differs from config")


def _parse_log(path: Path, config: _Config) -> _Log:
    info: dict[str, tuple[str, int]] = {}
    version: Version | None = None
    version_headers: set[bool] = set()
    run_lines: list[int] = []
    writes: list[CoordinateWrite] = []
    pending: dict[str, tuple[int, int]] = {}
    checkpoints: dict[str, tuple[int, int]] = {}
    final_outputs: dict[str, int] = {}
    expected_step = config.first_write
    last_step = config.runs[0].start_step
    closed = ended = reinit_line = None

    def output_step(token: str, context: str) -> int:
        nonlocal last_step
        step = _integer(token, context)
        if step < last_step:
            raise ValueError(f"{context}: output step {step} precedes step {last_step}")
        if pending and step > last_step:
            raise ValueError(
                f"{context}: checkpoint {last_step} is unfinished at step {step}"
            )
        last_step = step
        return step

    for line, text in _lines(path, _MAX_LOG, preserve_trailing=True):
        context = f"{path}:{line}"
        original = _LOG_PREFIX.sub("", text, count=1)
        value = original.rstrip(" \t")
        heading = _LOG_HEAD.search(value)
        if not heading:
            continue
        if heading.start():
            raise ValueError(f"{context}: unsupported prefix on NAMD source evidence")
        if ended is not None:
            raise ValueError(f"{context}: NAMD source evidence after termination")
        head = " ".join(heading[0].split())
        if head in ("FATAL ERROR", "ERROR:", "Charm++ fatal error"):
            raise ValueError(f"{context}: NAMD log reports an execution error")
        if match := _VERSION.fullmatch(value):
            reported_version = _VERSIONS.get(match[2])
            numbered_header = match[1] is not None
            if (
                numbered_header in version_headers
                or run_lines
                or reinit_line is not None
                or reported_version is None
                or version not in (None, reported_version)
            ):
                raise ValueError(
                    f"{context}: require a supported NAMD 3.0/3.0.1 version"
                )
            version = reported_version
            version_headers.add(numbered_header)
        elif match := _INFO.fullmatch(original):
            name, token = match.groups()
            name = " ".join(name.split())
            if token is None or name in info or run_lines or reinit_line is not None:
                raise ValueError(f"{context}: missing, late or ambiguous log {name}")
            info[name] = (token, line)
        elif head == "REINITIALIZING VELOCITIES":
            match = _REINIT.fullmatch(value)
            if (
                not match
                or reinit_line is not None
                or run_lines
                or not config.value("reinitvels")
                or _integer(match[1], context) != config.runs[0].start_step
                or _kelvin(match[2], context) != Decimal(config.value("reinitvels"))
            ):
                raise ValueError(
                    f"{context}: velocity reinitialization differs from the start"
                )
            reinit_line = line
        elif head == "Info: NO RESTART FILE" and not int(
            config.value("restartfreq", "0")
        ):
            if (
                head in info
                or run_lines
                or reinit_line is not None
                or heading.end() != len(value)
            ):
                raise ValueError(f"{context}: duplicate, malformed or late {head}")
            info[head] = ("", line)
        elif head == "TCL: Running for":
            match = _RUN.fullmatch(value)
            if pending:
                raise ValueError(f"{context}: new run with an unfinished checkpoint")
            if final_outputs or not match or len(run_lines) >= len(config.runs):
                raise ValueError(f"{context}: extra or malformed run execution record")
            planned = config.runs[len(run_lines)]
            if (
                _integer(match[1], context) != planned.end_step - planned.start_step
                or bool(match[2]) != planned.norepeat
                or expected_step <= planned.start_step
            ):
                raise ValueError(
                    f"{context}: run differs from config or prior writes are missing"
                )
            run_lines.append(line)
        elif head == "WRITING COORDINATES TO DCD":
            match = _WRITE.fullmatch(value)
            if (
                "COORDINATES" in final_outputs
                or not match
                or match[1] != config.dcd
                or not run_lines
                or output_step(match[2], context) != expected_step
                or expected_step > config.runs[len(run_lines) - 1].end_step
            ):
                raise ValueError(
                    f"{context}: missing, extra or ambiguous coordinate write "
                    f"at step {expected_step}"
                )
            if len(writes) >= _MAX_ROWS:
                raise ValueError(
                    f"{context}: coordinate-write evidence exceeds {_MAX_ROWS} rows"
                )
            writes.append(CoordinateWrite(step=expected_step, log_line=line))
            expected_step += config.frequency
        elif head in (
            "WRITING COORDINATES TO RESTART",
            "WRITING VELOCITIES TO RESTART",
        ):
            match = _CHECKPOINT_START.fullmatch(value)
            if not match or not run_lines:
                raise ValueError(f"{context}: malformed checkpoint write")
            kind, step_text = match.groups()
            step = output_step(step_text, context)
            # NAMD's coordinate writer emits each due DCD before its restart.
            if kind == "COORDINATES" and expected_step <= step:
                raise ValueError(
                    f"{context}: coordinate checkpoint precedes the DCD write "
                    f"due at step {expected_step}"
                )
            frequency = _integer(config.value("restartfreq", "0"), context)
            previous = checkpoints.get(kind)
            active_run = config.runs[len(run_lines) - 1]
            if (
                kind in pending
                or kind in final_outputs
                or (previous and previous[0] >= step)
                or not active_run.start_step < step <= active_run.end_step
                or frequency == 0
                or step % frequency
            ):
                raise ValueError(f"{context}: ambiguous checkpoint step")
            pending[kind] = (step, line)
        elif head == "FINISHED WRITING RESTART":
            match = _CHECKPOINT_FINISH.fullmatch(value)
            if not match or match[1] not in pending:
                raise ValueError(f"{context}: ambiguous checkpoint completion")
            step, _ = pending.pop(match[1])
            checkpoints[match[1]] = (step, line)
        elif head in ("WRITING COORDINATES TO OUTPUT", "WRITING VELOCITIES TO OUTPUT"):
            match = _END_STEP.fullmatch(value)
            if not match:
                raise ValueError(f"{context}: malformed final output record")
            kind, token = match.groups()
            step = output_step(token, context)
            if (
                kind in final_outputs
                or kind in pending
                or len(run_lines) != len(config.runs)
                or step != config.runs[-1].end_step
                or expected_step < step
                or (kind == "COORDINATES" and (not writes or expected_step == step))
            ):
                raise ValueError(
                    f"{context}: final {kind.lower()} output contradicts run completion"
                )
            final_outputs[kind] = line
        elif head == "CLOSING COORDINATE DCD":
            match = _DCD_CLOSE.fullmatch(original)
            if (
                not match
                or match[1] not in (None, config.dcd)
                or "COORDINATES" not in final_outputs
                or closed is not None
            ):
                raise ValueError(f"{context}: ambiguous coordinate DCD completion")
            closed = line
        elif head == "End of program" and heading.end() == len(value):
            if closed is None or pending:
                raise ValueError(f"{context}: incomplete terminal completion evidence")
            ended = line
        else:
            raise ValueError(
                f"{context}: unsupported or contradictory NAMD source evidence: {head}"
            )
    if config.value("reinitvels") and reinit_line is None:
        raise ValueError(f"{path}: missing actual velocity reinitialization")
    _check_log_metadata(path, config, info)
    if pending:
        _, start_line = next(iter(pending.values()))
        raise ValueError(f"{path}:{start_line}: unfinished checkpoint write")
    if not version or not writes:
        raise ValueError(f"{path}: missing version or coordinate writes")
    if final_outputs and ended is None:
        raise ValueError(
            f"{path}:{min(final_outputs.values())}: incomplete terminal completion"
        )
    return _Log(
        version, tuple(writes), tuple(run_lines), checkpoints, ended, reinit_line
    )


def _check_segment_chain(segments: tuple[SegmentEvidence, ...]) -> None:
    if (
        len({segment.segment_id for segment in segments}) != len(segments)
        or sum(len(segment.writes) for segment in segments) > _MAX_ROWS
        or segments[0].checkpoint is not None
        or segments[-1].completion != "completed"
    ):
        raise ValueError(
            "Invalid segment identities, write bounds or terminal completion"
        )
    timestep = Decimal(segments[0].timestep_fs)
    for segment in segments:
        runs, writes = segment.runs, segment.writes
        stopped = segment.completion == "checkpoint_linked_prefix"
        start = runs[0].start_step
        expected_first = (start // segment.frequency + 1) * segment.frequency
        if (
            _timestep(segment.timestep_fs, "timestep") != timestep
            or any(run.end_step <= run.start_step for run in runs)
            or any(a.end_step != b.start_step for a, b in pairwise(runs))
            or len(segment.run_log_lines) > len(runs)
            or writes[0].step != expected_first
            or any(
                b.step - a.step != segment.frequency or b.log_line <= a.log_line
                for a, b in pairwise(writes)
            )
            or any(a >= b for a, b in pairwise(segment.run_log_lines))
            or writes[0].log_line <= segment.run_log_lines[0]
            or writes[-1].step > segment.actual_end_step
            or segment.actual_end_step > runs[len(segment.run_log_lines) - 1].end_step
            or segment.actual_end_step - writes[-1].step >= segment.frequency
            or stopped != (segment.completion_log_line is None)
            or (
                stopped
                and (
                    segment.actual_end_step != writes[-1].step
                    or segment.actual_end_step > runs[-1].end_step
                )
            )
            or (
                not stopped
                and (
                    segment.actual_end_step != runs[-1].end_step
                    or segment.completion_log_line is None
                    or segment.completion_log_line <= writes[-1].log_line
                )
            )
        ):
            raise ValueError(
                f"{segment.segment_id}: inconsistent run or coordinate write evidence"
            )
    for previous, following in pairwise(segments):
        checkpoint = following.checkpoint
        # The velocity writer is independent of the coordinate DCD at the
        # checkpoint step. Its finish must still follow the preceding steps.
        before_step = max(
            line
            for run, line in zip(previous.runs, previous.run_log_lines, strict=False)
            if run.start_step < previous.writes[-1].step
        )
        if len(previous.writes) > 1:
            before_step = max(before_step, previous.writes[-2].log_line)
        if (
            checkpoint is None
            or following.runs[0].start_step != checkpoint.step
            or checkpoint.step != previous.actual_end_step
            or checkpoint.step != previous.writes[-1].step
            or checkpoint.coordinate_finish_line <= previous.writes[-1].log_line
            or checkpoint.velocity_finish_line <= before_step
            or checkpoint.velocity_finish_line == previous.writes[-1].log_line
            or checkpoint.velocity_finish_line == checkpoint.coordinate_finish_line
            or checkpoint.velocity_finish_line in previous.run_log_lines
            or (
                previous.completion_log_line is not None
                and max(
                    checkpoint.coordinate_finish_line, checkpoint.velocity_finish_line
                )
                >= previous.completion_log_line
            )
        ):
            raise ValueError(
                f"{following.segment_id}: checkpoint linkage or global step differs"
            )


def _selected_frames(
    segments: tuple[SegmentEvidence, ...], roster: tuple[SourceFrame, ...]
) -> tuple[SegmentFrame, ...]:
    parents = {segment.segment_id: segment for segment in segments}
    frames = []
    previous_step = -1
    for local_index, source in enumerate(roster):
        parent = parents.get(source.segment_id)
        if parent is None or source.parent_frame >= len(parent.writes):
            raise ValueError(
                f"Local frame {local_index}: roster cites an unavailable parent write"
            )
        write = parent.writes[source.parent_frame]
        if write.step <= previous_step:
            raise ValueError(
                f"Local frame {local_index}: source roster repeats or is out of order"
            )
        frames.append(
            SegmentFrame(
                file_index=local_index,
                segment_id=source.segment_id,
                parent_frame=source.parent_frame,
                write_ordinal=source.parent_frame,
                step=write.step,
                timestep_fs=parent.timestep_fs,
                time_ps=_exact_time(write.step, parent.timestep_fs),
            )
        )
        previous_step = write.step
    return tuple(frames)


def _root(record: Path, source_root: str | Path | None) -> Path:
    root = safe_absolute(
        _path(source_root).absolute()
        if source_root is not None
        else record.parent.parent
    )
    if root == root.parent or not root.is_dir():
        raise ValueError(
            "Require an existing source workspace below the filesystem root"
        )
    return root


def _member(root: Path, candidate: str | Path, *, base: Path | None = None) -> Path:
    path = (base or root) / _path(candidate)
    if not path.is_relative_to(root):
        raise ValueError(f"Nested source outside the trusted source root: {path}")
    return safe_absolute(path)


def _admit_sources(
    paths: dict[str, Path], record: Path, callback: AdmitSources | None
) -> None:
    log_bytes = 0
    for role, path in paths.items():
        require_input_file(path)
        if path.is_relative_to(record.parent):
            raise ValueError(f"{role}: source inside the lineage evidence directory")
        if "dcd" in role.split("_") and path.suffix.lower() != ".dcd":
            raise ValueError(f"{role}: require an explicit DCD path")
        if role.endswith("_psf") and path.suffix.lower() != ".psf":
            raise ValueError(f"{role}: require an explicit PSF path")
        if "dcd" not in role.split("_") and path.suffix.lower() == ".dcd":
            raise ValueError(f"{role}: DCD cannot serve another evidence role")
        if role.startswith("parent_log_"):
            log_bytes += path.stat().st_size
    if log_bytes > _MAX_LOG:
        raise ValueError(
            f"Combined NAMD log evidence exceeds the {_MAX_LOG}-byte limit"
        )
    if callback is not None:
        callback(tuple(paths.values()))


def _admit_text(paths: dict[str, Path]) -> None:
    for role, path in paths.items():
        if (
            role in ("parent_psf", "derived_psf", "atom_map", "export", "relocation")
            or role.startswith(("parent_config_", "parent_log_"))
            or role.endswith(("_extended_system", "_coordinate_pdb"))
        ):
            require_bounded_authority_file(path)


def _json_text(path: Path, maximum: int) -> str:
    with path.open("rb") as stream:
        limit = min(path.stat().st_size, maximum)
        value = stream.read(limit + 1)
    if len(value) > maximum or len(value) > limit:
        raise ValueError(
            f"{path}: JSON evidence exceeds its byte bound or changed during read"
        )
    return value.decode("utf-8")


def _record(
    path: Path, model: type[AuthorityModel] | None = None, *, maximum: int = _MAX_RECORD
) -> AuthorityModel:
    text = _json_text(path, maximum)
    try:
        # Pydantic's JSON mode enforces exact scalar types and allows JSON arrays
        # for tuples, but its decoder alone would accept duplicate fields.
        payload = json.loads(text, object_pairs_hook=_unique_pairs)
        if model is None:
            version = (
                payload.get("schema_version") if isinstance(payload, dict) else None
            )
            if version == "mania.namd_segment_lineage.v1":
                model = SegmentLineage
            elif version == "mania.namd_segment_lineage.v2":
                model = BoundSegmentLineage
            else:
                raise ValueError(f"{path}: unsupported segment lineage schema version")
        return model.model_validate_json(text)
    except RecursionError as exc:
        raise ValueError(
            f"{path}: JSON structure exceeds the parser depth bound"
        ) from exc


def _read_export(
    paths: dict[str, Path], parent_atoms: int, derivative_atoms: int
) -> SegmentExport:
    export = _record(paths["export"], SegmentExport)
    assert isinstance(export, SegmentExport)
    try:
        indexes = json.loads(_json_text(paths["atom_map"], _MAX_RECORD))
    except RecursionError as exc:
        raise ValueError("Atom map structure exceeds the parser depth bound") from exc
    if (
        type(indexes) is not list
        or len(indexes) != derivative_atoms
        or any(type(i) is not int or not 0 <= i < parent_atoms for i in indexes)
        or len(set(indexes)) != derivative_atoms
        or tuple(indexes) != export.ordered_parent_indices
    ):
        raise ValueError("Ordered export atom map differs from PSF slot populations")
    return export


def _atom_count(path: Path) -> int:
    # NATOM is the first data section in the supported PSF representation.
    lines = _lines(path, 1024**3)
    try:
        _, signature = next(lines)
        if signature.split()[:1] == ["PSF"]:
            for _, value in islice(lines, 4096):
                match = re.fullmatch(r"([0-9]+)\s+!NATOM(?:\s*[:].*)?", value)
                if match:
                    return _integer(match[1], f"{path}: NATOM", positive=True)
    except StopIteration:
        pass
    finally:
        lines.close()
    raise ValueError(f"{path}: no bounded PSF NATOM header")


def _checked_title(
    path: Path, name: str, records: list[bytes], *, relocated: bool
) -> bytes | None:
    """Return the raw 80-byte claim only when the writer truncated its title."""
    # dcdlib.C write_dcdheader formats this string into a 200-byte buffer
    # before padding/truncating to 80 bytes. A longer input has no defined title.
    title = f"REMARKS FILENAME={name} CREATED BY NAMD".encode("ascii")
    if len(title) >= 200:
        raise ValueError(
            f"{name!r}: declared name exceeds the NAMD writer title buffer"
        )
    if (
        len(records) == 2
        and records[0] == title[:80].ljust(80)
        and re.fullmatch(
            rb"REMARKS DATE: [0-9]{2}/[0-9]{2}/[0-9]{2} CREATED BY USER: [!-~]+ *",
            records[1],
        )
    ):
        return records[0] if len(title) > 80 else None
    if not relocated and _native_titles_match(path, name):
        # Legacy titles must contain the entire filename and writer claim.
        # An unprefixed claim can still fit when the standard title is too long.
        return None
    raise ValueError(
        f"{path}: native DCD header/title lacks the original name "
        "or writer date/user evidence"
    )


def _dcd_header(
    path: Path,
    atom_count: int,
    *,
    original_name: str | None = None,
    relocated: bool = False,
    display_role: str | None = None,
) -> tuple[int, int, int, int, float, bytes | None]:
    label = display_role if display_role is not None else str(path)
    truncated_title = None
    with path.open("rb") as stream:
        raw = stream.read(100)
        if len(raw) != 100 or raw[4:8] != b"CORD":
            raise ValueError(f"{label}: unsupported DCD header")
        endian = _dcd_byte_order(raw[:4])
        length, titles = struct.unpack_from(endian + "ii", raw, 92)
        if not 0 <= titles <= 64 or length != 4 + 80 * titles:
            raise ValueError(f"{label}: DCD title exceeds its header bound")
        if original_name is None:
            stream.seek(80 * titles, 1)
        else:
            records = [stream.read(80) for _ in range(titles)]
            truncated_title = _checked_title(
                path, original_name, records, relocated=relocated
            )
        atom_record = stream.read(16)
    declared = struct.unpack_from(endian + "i", raw, 8)[0]
    fixed = struct.unpack_from(endian + "i", raw, 40)[0]
    # Check bounds before libdcd can allocate from the declared atom count.
    if (
        atom_record != struct.pack(endian + "4i", length, 4, atom_count, 4)
        or fixed != 0
        or declared <= 0
        or declared * 12 * atom_count > path.stat().st_size
    ):
        raise ValueError(f"{label}: invalid DCD atom or frame count in header")
    with _open_dcd(path) as reader:
        _dcd_layout(path, reader, atom_count)
        return (
            len(reader),
            reader.header["istart"],
            reader.header["nsavc"],
            struct.unpack_from(endian + "i", raw, 20)[0],
            reader.header["delta"],
            truncated_title,
        )


def native_header_delta(timestep_fs: str) -> float:
    """NAMD stores the timestep in AKMA units rounded once to IEEE binary32."""
    return float(
        struct.unpack(
            "=f", struct.pack("=f", float(Decimal(timestep_fs)) / _NAMD_TIMEFACTOR)
        )[0]
    )


def _check_parent_dcd(
    path: Path,
    config: _Config,
    writes: tuple[CoordinateWrite, ...],
    atom_count: int,
    *,
    relocated: bool,
) -> bytes | None:
    length, first, cadence, last, delta, truncated = _dcd_header(
        path, atom_count, original_name=config.dcd, relocated=relocated
    )
    try:
        nominal = native_header_delta(config.timestep)
    except (ValueError, OverflowError) as exc:
        raise ValueError(
            f"{path}: NAMD timestep cannot be represented in the native DCD header"
        ) from exc
    if (
        length != len(writes)
        or first != writes[0].step
        or cadence != config.frequency
        or last != writes[-1].step
        or nominal <= 0
        or delta != nominal
    ):
        raise ValueError(
            f"{path}: native DCD header/title and actual coordinate writes differ"
        )
    return truncated


def _check_config_paths(
    config: _Config, parent_psf: Path, parent_dcd: Path, resolve: ResolveSource
) -> None:
    for value, expected in (
        (config.value("structure"), parent_psf),
        (config.dcd, parent_dcd),
    ):
        if resolve(value, config) != expected:
            raise ValueError(
                f"{config.path}: declared structure/DCD differs from supplied source"
            )


def _initial_paths(config: _Config, *, resolve: ResolveSource) -> dict[str, Path]:
    if config.value("binvelocities"):
        raise ValueError(
            f"{config.path}: first segment references an external checkpoint"
        )
    if not config.value("reinitvels"):
        return {}
    return {
        "initial_0001_coordinate_pdb": resolve(config.value("coordinates"), config),
        "initial_0001_coordinates": resolve(config.value("bincoordinates"), config),
        "initial_0001_extended_system": resolve(config.value("extendedsystem"), config),
    }


def _state_output(config: _Config, prefix: Path, resolve: ResolveSource) -> str | None:
    """Identify a configured writer that can overwrite this native state-file prefix."""
    output = config.value("outputname")
    if output and resolve(output, config) == prefix:
        return "final output"
    cadence = int(config.value("restartfreq", "0"))
    if not cadence:
        return None
    restart = resolve(config.restart_base, config)
    if config.value("restartsave").lower() in ("yes", "on"):
        suffix = prefix.suffix.removeprefix(".")
        if not _UNSIGNED.fullmatch(suffix):
            return None
        step = int(suffix)
        if (
            step % cadence
            or not config.runs[0].start_step <= step <= config.runs[-1].end_step
        ):
            return None
        restart = restart.with_name(f"{restart.name}.{step}")
    return "restart output" if restart == prefix else None


def _checkpoint_paths(
    configs: tuple[_Config, ...], *, resolve: ResolveSource
) -> dict[str, Path]:
    initial = _initial_paths(configs[0], resolve=resolve)
    result = dict(initial)
    for config in configs:
        if not initial and (declaration := config.values.get("coordinates")):
            raise ValueError(
                f"{config.path}:{declaration.line}: coordinate PDB "
                f"{declaration.value!r} requires a bound fresh initialization"
            )
        for path in initial.values():
            if path.suffix in (".coor", ".vel", ".xsc") and (
                cause := _state_output(config, path.with_suffix(""), resolve)
            ):
                raise ValueError(
                    f"{config.path}: {cause} would overwrite initial source {path}"
                )
    for index, (previous, following) in enumerate(pairwise(configs), 2):
        step = following.runs[0].start_step
        if (
            Decimal(previous.timestep) != Decimal(following.timestep)
            or step <= previous.runs[0].start_step
            or step > previous.runs[-1].end_step
            or step % previous.frequency
        ):
            raise ValueError(
                f"{following.path}: changed timestep, reset, overlap or wrong "
                "checkpoint step"
            )
        restart_frequency = _integer(
            previous.value("restartfreq", "0"), f"{previous.path}: checkpoint frequency"
        )
        if (
            restart_frequency == 0
            or step % restart_frequency
            or previous.value("binaryrestart", "yes").lower() not in ("yes", "on")
            or not previous.restart_base
            or not (previous.value("restartname") or previous.value("outputname"))
        ):
            raise ValueError(
                f"{previous.path}: require a supported binary checkpoint write"
            )
        base = previous.restart_base
        if previous.value("restartsave").lower() in ("yes", "on"):
            base += f".{step}"
        _check_restart_outputs(previous, following, base, resolve=resolve)
        if pdb := following.value("coordinates"):
            original = configs[0].value("coordinates")
            if (
                Path(original).is_absolute()
                and Path(pdb).is_absolute()
                and pdb != original
            ) or resolve(pdb, following) != initial["initial_0001_coordinate_pdb"]:
                raise ValueError(
                    f"{following.path}: coordinate PDB differs from the original source"
                )
        extra = following.value("extendedsystem")
        required = [
            ("coordinates", "bincoordinates", "coor"),
            ("velocities", "binvelocities", "vel"),
        ]
        if extra:
            required.append(("extended_system", "extendedsystem", "xsc"))
        # Periodic continuation must identify the prior cell checkpoint as well.
        previous_cell = previous.value("extendedsystem") or any(
            key.startswith("cellbasisvector") for key in previous.values
        )
        if bool(extra) != bool(previous_cell) or _NEUTRAL_TRIPLE.intersection(
            following.values
        ):
            raise ValueError(
                f"{following.path}: missing or unbound checkpoint extendedSystem"
            )
        for role, directive, extension in required:
            token = following.value(directive)
            original = f"{base}.{extension}"
            if not token or (
                Path(original).is_absolute()
                and Path(token).is_absolute()
                and token != original
            ):
                raise ValueError(
                    f"{following.path}: {directive} differs from predecessor checkpoint"
                )
            expected = resolve(original, previous)
            if resolve(token, following) != expected:
                raise ValueError(
                    f"{following.path}: {directive} differs from predecessor checkpoint"
                )
            result[f"checkpoint_{index:04d}_{role}"] = expected
    return result


def _check_restart_outputs(
    previous: _Config,
    following: _Config,
    checkpoint_base: str,
    *,
    resolve: ResolveSource,
) -> None:
    cause = _state_output(following, resolve(checkpoint_base, previous), resolve)
    if cause:
        raise ValueError(f"{following.path}: {cause} would overwrite its checkpoint")
    previous_name, following_name = (
        previous.value("outputname"),
        following.value("outputname"),
    )
    if (
        previous_name
        and following_name
        and resolve(previous_name, previous) == resolve(following_name, following)
    ):
        raise ValueError(f"{following.path}: restart requires a distinct output name")


_XSC_CELL = (
    "step",
    "a_x",
    "a_y",
    "a_z",
    "b_x",
    "b_y",
    "b_z",
    "c_x",
    "c_y",
    "c_z",
    "o_x",
    "o_y",
    "o_z",
)
_XSC_STRAIN = ("s_x", "s_y", "s_z", "s_u", "s_v", "s_w")
_XSC_VOLUME = ("v_x", "v_y", "v_z")
_XSC_LABELS = {
    _XSC_CELL,
    _XSC_CELL + _XSC_STRAIN,
    _XSC_CELL + _XSC_VOLUME,
    _XSC_CELL + _XSC_STRAIN + _XSC_VOLUME,
}


def _read_cell(path: Path, role: str, expected_step: int | None = None) -> int:
    labels: tuple[str, ...] = ()
    step = None
    for line, text in _lines(path, _MAX_CONFIG):
        context = f"{path}:{line}: {role}"
        if text.startswith("#$LABELS"):
            fields = text.split()
            if (
                labels
                or fields[0] != "#$LABELS"
                or tuple(fields[1:]) not in _XSC_LABELS
            ):
                raise ValueError(
                    f"{context}: malformed, duplicate or unsupported XSC labels"
                )
            labels = tuple(fields[1:])
        elif text and not text.startswith("#"):
            fields = text.split()
            if not labels or step is not None or len(fields) != len(labels):
                raise ValueError(
                    f"{context}: require a single XSC row matching its labels"
                )
            step = _integer(fields[0], context)
            if (expected_step is not None and step != expected_step) or not all(
                _finite_number(value) for value in fields[1:]
            ):
                raise ValueError(
                    f"{context}: incorrect XSC step or nonfinite cell data"
                )
    if step is None:
        raise ValueError(f"{path}: {role}: missing XSC cell record")
    return step


def _check_checkpoint_file(path: Path, atoms: int, step: int, role: str) -> str | None:
    if role.endswith("_extended_system"):
        _read_cell(path, role, expected_step=step)
        return None
    with path.open("rb") as stream:
        header = stream.read(4)
    byte_orders = [
        order for order in ("<", ">") if header == struct.pack(order + "i", atoms)
    ]
    if len(byte_orders) != 1 or path.stat().st_size != 4 + 24 * atoms:
        raise ValueError(
            f"{path}: malformed checkpoint, ambiguous byte order or wrong atom count"
        )
    return byte_orders[0]


def _binary_vectors(path: Path, atoms: int, order: str) -> NDArray[np.float64]:
    import numpy as np

    with path.open("rb") as stream:
        stream.seek(4)
        values = np.fromfile(stream, dtype=order + "f8", count=3 * atoms)
    if values.size != 3 * atoms or not np.isfinite(values).all():
        raise ValueError(
            f"{path}: malformed or nonfinite binary coordinates or velocities"
        )
    return values


def _initialization(
    config: _Config,
    log: _Log,
    paths: dict[str, Path],
    identities: dict[str, SourceIdentity],
    atoms: int,
) -> FreshInitialization | None:
    if not config.value("reinitvels"):
        return None
    prefix = "initial_0001_"
    pdb = paths[prefix + "coordinate_pdb"]
    if (
        sum(
            row[:6] in ("ATOM  ", "HETATM")
            for _, row in _lines(pdb, pdb.stat().st_size)
        )
        != atoms
    ):
        raise ValueError(
            f"{pdb}: initial coordinate PDB atom count differs from the PSF"
        )
    role = prefix + "coordinates"
    order = _check_checkpoint_file(paths[role], atoms, 0, role)
    assert order is not None and log.reinit_line is not None
    _binary_vectors(paths[role], atoms, order)
    cell_role = prefix + "extended_system"
    # This file can come from an earlier equilibration clock. Bind its original
    # native step separately from the fresh, explicitly zero production start.
    source_step = _read_cell(paths[cell_role], cell_role)
    return FreshInitialization(
        coordinates=identities[role],
        coordinate_pdb=identities[prefix + "coordinate_pdb"],
        extended_system=identities[cell_role],
        cell_source_step=source_step,
        velocity_reinit_log_line=log.reinit_line,
    )


def _checkpoint(
    index: int,
    previous: _Log,
    following: _Config,
    paths: dict[str, Path],
    identities: dict[str, SourceIdentity],
    atoms: int,
) -> Checkpoint:
    import numpy as np

    step = following.runs[0].start_step
    coor, vel = (
        previous.checkpoints.get(kind) for kind in ("COORDINATES", "VELOCITIES")
    )
    if not coor or not vel or coor[0] != step or vel[0] != step:
        raise ValueError(
            f"{following.path}: predecessor lacks a matching completed checkpoint "
            f"at step {step}"
        )
    prefix = f"checkpoint_{index:04d}_"
    for role, path in paths.items():
        if role.startswith(prefix):
            order = _check_checkpoint_file(path, atoms, step, role)
            if order is None:
                continue
            values = _binary_vectors(path, atoms, order)
            if role.endswith("_coordinates"):
                parent_path = paths[f"parent_dcd_{index - 1:04d}"]
                with _open_dcd(parent_path) as reader:
                    reader.seek(len(previous.writes) - 1)
                    xyz = reader.read().xyz
                with np.errstate(over="ignore", invalid="ignore"):
                    slots = values.astype(np.float32).reshape(atoms, 3)
                if not np.isfinite(slots).all() or not np.array_equal(
                    slots.view(np.uint32), xyz.view(np.uint32)
                ):
                    raise ValueError(
                        f"{path}: checkpoint coordinates differ from last parent write"
                    )
    return Checkpoint(
        step=step,
        coordinates=identities[prefix + "coordinates"],
        velocities=identities[prefix + "velocities"],
        extended_system=identities.get(prefix + "extended_system"),
        coordinate_finish_line=coor[1],
        velocity_finish_line=vel[1],
    )


def _configured_sources(
    root: Path, paths: dict[str, Path], population: int, *, full: bool
) -> tuple[tuple[_Config, ...], dict[str, Path], dict[int, _Log]]:
    configs = tuple(
        _parse_config(paths[f"parent_config_{index:04d}"])
        for index in range(1, population + 1)
    )
    relocated = None
    if "relocation" in paths:
        mapping = _record(paths["relocation"], SourceRelocation, maximum=_MAX_CONFIG)
        assert isinstance(mapping, SourceRelocation)
        relocated = RelocatedDirectories(root, mapping)

    def resolve(value: str, config: _Config) -> Path:
        if relocated is None:
            return _member(root, value, base=config.path.parent)
        return relocated.resolve(value, config.path)

    original_logs = {}
    total_writes = 0
    for index, config in enumerate(configs, 1):
        token = f"{index:04d}"
        if relocated is not None:
            if full:
                # The log must agree about the untranslated spelling of each role.
                log = _parse_log(paths[f"parent_log_{token}"], config)
                total_writes += len(log.writes)
                if total_writes > _MAX_ROWS:
                    raise ValueError(
                        f"Combined coordinate-write evidence exceeds {_MAX_ROWS} rows"
                    )
                original_logs[index] = log
            for name in ("outputname", "restartname"):
                if prefix := config.value(name):
                    resolve(prefix, config)
        _check_config_paths(
            config, paths["parent_psf"], paths[f"parent_dcd_{token}"], resolve
        )
    paths_from_config = _checkpoint_paths(configs, resolve=resolve)
    if relocated is not None:
        relocated.check_used()
    return configs, paths_from_config, original_logs


def _identities(
    paths: dict[str, Path], record: LineageRecord | None, *, full: bool
) -> dict[str, SourceIdentity]:
    saved = record.sources if record is not None else {}
    result = {}
    for role, path in paths.items():
        expected = saved.get(role)
        if expected is not None and path.stat().st_size != expected.size_bytes:
            raise ValueError(f"{role}: source byte size changed")
        if (
            full
            or role in ("export", "atom_map", "relocation")
            or role.startswith("parent_config_")
        ):
            actual = source_identity(path)
            if expected is not None and actual != expected:
                raise ValueError(f"{role}: source SHA-256 changed")
            result[role] = actual
        else:
            assert expected is not None
            result[role] = expected
    return result


def _evaluate(
    paths: dict[str, Path],
    configs: tuple[_Config, ...],
    ids: tuple[str, ...],
    expected: LineageRecord | None,
    original_logs: dict[int, _Log],
    *,
    full: bool,
    order_proof_follows: bool = False,
) -> LineageRecord:
    parent_atoms = _atom_count(paths["parent_psf"])
    derivative_atoms = _atom_count(paths["derived_psf"])
    export = _read_export(paths, parent_atoms, derivative_atoms)
    derivative_frames, *_ = _dcd_header(paths["derived_dcd"], derivative_atoms)
    if derivative_frames != len(export.source_frames):
        raise ValueError(
            "Derived DCD frame count differs from the canonical export roster"
        )
    identities = _identities(paths, expected, full=full)
    segments = []
    truncated_titles: dict[bytes, str] = {}
    previous_log: _Log | None = None
    initialization = (
        expected.initialization if isinstance(expected, BoundSegmentLineage) else None
    )
    total_writes = 0
    for index, (config, segment_id) in enumerate(zip(configs, ids, strict=True), 1):
        token = f"{index:04d}"
        log_path = paths[f"parent_log_{token}"]
        if full:
            current_log = original_logs.get(index) or _parse_log(log_path, config)
            if current_log.ended is None and index == len(configs):
                raise ValueError(
                    f"{log_path}: require terminal completion or evidenced continuation"
                )
            checkpoint: Checkpoint | None = (
                _checkpoint(
                    index, previous_log, config, paths, identities, parent_atoms
                )
                if previous_log is not None
                else None
            )
            if index == 1:
                initialization = _initialization(
                    config, current_log, paths, identities, parent_atoms
                )
            previous_log = current_log
            segment = SegmentEvidence(
                segment_id=segment_id,
                config=identities[f"parent_config_{token}"],
                log=identities[f"parent_log_{token}"],
                dcd=identities[f"parent_dcd_{token}"],
                namd_version=current_log.version,
                timestep_fs=config.timestep,
                frequency=config.frequency,
                config_values=tuple(config.values.values()),
                runs=config.runs,
                run_log_lines=current_log.run_lines,
                writes=current_log.writes,
                actual_end_step=(
                    config.runs[-1].end_step
                    if current_log.ended is not None
                    else current_log.writes[-1].step
                ),
                completion=(
                    "completed"
                    if current_log.ended is not None
                    else "checkpoint_linked_prefix"
                ),
                completion_log_line=current_log.ended,
                checkpoint=checkpoint,
            )
        else:
            assert expected is not None
            segment = expected.segments[index - 1]
            if (
                segment.timestep_fs != config.timestep
                or segment.frequency != config.frequency
                or segment.config_values != tuple(config.values.values())
                or segment.runs != config.runs
            ):
                raise ValueError(f"{config.path}: stored config provenance differs")
            if segment.checkpoint:
                for role, path in paths.items():
                    if role.startswith(f"checkpoint_{token}_"):
                        _check_checkpoint_file(
                            path, parent_atoms, segment.checkpoint.step, role
                        )
            if index == 1 and initialization is not None:
                _check_checkpoint_file(
                    paths["initial_0001_coordinates"],
                    parent_atoms,
                    0,
                    "initial_0001_coordinates",
                )
                _read_cell(
                    paths["initial_0001_extended_system"],
                    "initial_0001_extended_system",
                    initialization.cell_source_step,
                )
        total_writes += len(segment.writes)
        if total_writes > _MAX_ROWS:
            raise ValueError(
                f"Combined coordinate-write evidence exceeds {_MAX_ROWS} rows"
            )
        title = _check_parent_dcd(
            paths[f"parent_dcd_{token}"],
            config,
            segment.writes,
            parent_atoms,
            relocated="relocation" in paths,
        )
        if title is not None:
            if title in truncated_titles:
                raise ValueError(
                    f"{config.path}: ambiguous truncated DCD title shared with "
                    f"segment {truncated_titles[title]!r}"
                )
            truncated_titles[title] = segment_id
        segments.append(segment)

    segment_tuple = tuple(segments)
    shared = {role: identities[role] for role in _SHARED_ROLES}
    frames = _selected_frames(segment_tuple, export.source_frames)
    result: LineageRecord
    if initialization is not None or "relocation" in identities:
        result = BoundSegmentLineage(
            schema_version="mania.namd_segment_lineage.v2",
            **shared,
            ordered_parent_indices=export.ordered_parent_indices,
            segments=segment_tuple,
            frames=frames,
            relocation=identities.get("relocation"),
            initialization=initialization,
        )
    else:
        result = SegmentLineage(
            schema_version="mania.namd_segment_lineage.v1",
            **shared,
            ordered_parent_indices=export.ordered_parent_indices,
            segments=segment_tuple,
            frames=frames,
        )
    if expected is not None and result != expected:
        raise ValueError(
            "Segment lineage record contradicts its original source evidence"
        )
    if truncated_titles:
        if not set(truncated_titles.values()) <= {row.segment_id for row in frames}:
            raise ValueError(
                "A truncated DCD title lacks an exported frame for its coordinate proof"
            )
        if full and not order_proof_follows:
            _check_segmented_coordinates(
                result, parent_atoms, derivative_atoms, full=True, target_reader=None
            )
    return result


def prepare_segment_lineage(
    *,
    source_root: str | Path,
    parent_psf: str | Path,
    derived_psf: str | Path,
    derived_dcd: str | Path,
    atom_map: str | Path,
    export: str | Path,
    segments: Iterable[SegmentInput],
    output: str | Path,
    relocation: str | Path | None = None,
) -> LineageRecord:
    """Verify separate originals, then publish the new create-only lineage record."""
    from mania.output_paths import evidence_path, publish_new_evidence

    target = evidence_path(_path(output))
    root = _root(target, source_root)
    sources = tuple(islice(segments, _MAX_SEGMENTS + 1))
    ids = tuple(segment.segment_id for segment in sources)
    if (
        not 0 < len(sources) <= _MAX_SEGMENTS
        or len(set(ids)) != len(ids)
        or any(
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", name) for name in ids
        )
    ):
        raise ValueError(
            f"Require up to {_MAX_SEGMENTS} ordered, uniquely named segments"
        )
    paths = {
        role: _member(root, path)
        for role, path in zip(
            _SHARED_ROLES,
            (parent_psf, derived_psf, derived_dcd, atom_map, export),
            strict=True,
        )
    }
    for index, segment in enumerate(sources, 1):
        for role in ("config", "log", "dcd"):
            paths[f"parent_{role}_{index:04d}"] = _member(root, getattr(segment, role))
    if relocation is not None:
        paths["relocation"] = _member(root, relocation)
    _admit_sources(paths, target, None)
    initial = _states(paths)
    _admit_text(paths)
    configs, additional, logs = _configured_sources(
        root, paths, len(sources), full=True
    )
    _unchanged(paths, initial)
    paths.update(additional)
    _admit_sources(paths, target, None)
    states = _states(paths)
    if {role: states[role] for role in initial} != initial:
        raise ValueError("Source changed during checkpoint resolution")
    _admit_text(additional)
    record = _evaluate(paths, configs, ids, None, logs, full=True)
    text = record.model_dump_json(indent=2) + "\n"
    if len(text.encode("utf-8")) > _MAX_RECORD:
        raise ValueError("Segment lineage record exceeds its serialized byte bound")
    publish_new_evidence(
        target,
        text,
        inputs=tuple(paths.values()),
        before_publish=lambda: _unchanged(paths, states),
    )
    return record


def read_segment_lineage(
    path: str | Path,
    *,
    source_root: str | Path | None = None,
    full: bool = False,
    admit_sources: AdmitSources | None = None,
) -> LineageRecord:
    """Read the closed record relative to an external trusted root.

    The default source root is the record directory's parent. Bounded reading
    checks exact config/export/map content and PSF, DCD and checkpoint headers.
    Full reading hashes all original bytes and replays all source logs. Truncated
    writer titles also require the ordered export coordinate proof.
    """
    return _read_segment_lineage(
        path,
        source_root=source_root,
        full=full,
        admit_sources=admit_sources,
        order_proof_follows=False,
    )


def _read_segment_lineage(
    path: str | Path,
    *,
    source_root: str | Path | None,
    full: bool,
    admit_sources: AdmitSources | None,
    order_proof_follows: bool,
) -> LineageRecord:
    from mania.output_paths import evidence_path

    target = require_input_file(evidence_path(_path(path)))
    root = _root(target, source_root)
    initial = _states({"record": target})
    require_bounded_authority_file(target)
    record = _record(target)
    assert isinstance(record, (SegmentLineage, BoundSegmentLineage))
    paths = {}
    for role, source in record.sources.items():
        candidate = _path(source.path)
        if not candidate.is_absolute() or str(candidate) != source.path:
            raise ValueError(
                f"{role}: stored source identity requires a canonical absolute path"
            )
        paths[role] = _member(root, candidate)
    _admit_sources(paths, target, admit_sources)
    states = _states({"record": target} | paths)
    if states["record"] != initial["record"]:
        raise ValueError("Lineage record changed during source admission")
    _admit_text(paths)
    configs, additional, logs = _configured_sources(
        root, paths, len(record.segments), full=full
    )
    if {
        key: value
        for key, value in paths.items()
        if key.startswith(("initial_", "checkpoint_"))
    } != additional:
        raise ValueError(
            "Config initialization/checkpoint paths contradict bound lineage sources"
        )
    ids = tuple(segment.segment_id for segment in record.segments)
    result = _evaluate(
        paths,
        configs,
        ids,
        record,
        logs,
        full=full,
        order_proof_follows=order_proof_follows,
    )
    _unchanged({"record": target} | paths, states)
    return result
