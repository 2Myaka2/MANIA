"""Literal configuration and invocation evidence for fresh NAMD 3.0.3 production."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import Literal

from mania.preprocessing.namd_authority import AuthorityModel
from mania.preprocessing.namd_literal import literal_line
from mania.preprocessing.namd_segments import (
    _CHECKPOINT_FINISH,
    _CHECKPOINT_START,
    _DCD_CLOSE,
    _END_STEP,
    _LOG_HEAD,
    _LOG_PREFIX,
    _MAX_CONFIG,
    _MAX_LOG,
    _RUN,
    _VERSION,
    _WRITE,
    _exact_time,
    _integer,
    _lines,
    _log_pattern,
)
from mania.run_config import _path

GUIDE = "https://www.ks.uiuc.edu/Research/namd/current/ug/node37.html"
_FILES = set(
    "structure coordinates parameters cwd outputname dcdfile restartname".split()
)
_CLOCK = {"firsttimestep", "numsteps", "dcdfreq", "timestep"}
_INTEGERS = set(
    "firsttimestep numsteps dcdfreq seed outputenergies restartfreq stepspercycle "
    "fullelectfrequency nonbondedfreq".split()
)
_BOOLEANS = set(
    "paratypecharmm binaryoutput binaryrestart dcdunitcell switching pme gpuresident "
    "wrapall langevin langevinhydrogen "
    "usegrouppressure useflexiblecell useconstantarea "
    "langevinpiston".split()
)
_VECTORS = {"cellbasisvector1", "cellbasisvector2", "cellbasisvector3", "cellorigin"}
_NUMBERS = set(
    "timestep onefourscaling cutoff switchdist "
    "pairlistdist pmetolerance pmegridspacing "
    "temperature langevindamping langevintemp "
    "langevinpistontarget langevinpistonperiod "
    "langevinpistondecay langevinpistontemp".split()
)
_ENUMS = {
    "exclude": {"none", "1-2", "1-3", "1-4", "scaled1-4"},
    "rigidbonds": {"none", "water", "all"},
}
_DIRECTIVES = _FILES | _INTEGERS | _BOOLEANS | _VECTORS | _NUMBERS | set(_ENUMS)
_DECIMAL = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d{1,3})?", re.ASCII)


class Declaration(AuthorityModel):
    line: int
    spelling: str
    key: str
    category: Literal["clock", "file", "setting"]
    tokens: tuple[str, ...]
    value: str | int | bool | tuple[str, ...]

    def file_operand(self) -> Path:
        if (
            self.category != "file"
            or len(self.tokens) != 1
            or self.value != self.tokens[0]
        ):
            raise ValueError(f"{self.key}: inconsistent native file declaration")
        return historical_path(self.tokens[0])


class AmbiguousHistoricalPath(ValueError):
    """The spelling cannot identify a supported historical POSIX root."""


def historical_path(spelling: str) -> Path:
    # Check before Path can preserve exactly two slashes or collapse three or more.
    if spelling.startswith("//"):
        raise AmbiguousHistoricalPath(
            "ambiguous historical root; use one leading slash"
        )
    return _path(spelling)


def configuration_cwd(decls: tuple[Declaration, ...]) -> Path:
    return next((d.file_operand() for d in decls if d.key == "cwd"), Path("."))


def decimal_literal(token: str) -> Decimal:
    if len(token) > 40 or not _DECIMAL.fullmatch(token):
        raise ValueError("expected a bounded finite decimal")
    try:
        value = Decimal(token)
        binary = float(value)
    except (DecimalException, ValueError, OverflowError):
        raise ValueError("invalid numeric representation") from None
    if not math.isfinite(binary) or (value and binary == 0):
        raise ValueError("number is outside the supported numeric representation")
    return value


def _value(key: str, tokens: tuple[str, ...]) -> str | int | bool | tuple[str, ...]:
    if len(tokens) != (3 if key in _VECTORS else 1):
        raise ValueError("wrong number of literal values")
    value = tokens[0]
    if key in _FILES:
        historical_path(value)
        return value
    if key in _INTEGERS:
        try:
            return _integer(
                value, key, positive=key not in {"firsttimestep", "outputenergies"}
            )
        except ValueError:
            raise ValueError("invalid literal NAMD step/count") from None
    if key in _BOOLEANS:
        if value.lower() not in {"on", "yes", "true", "1", "off", "no", "false", "0"}:
            raise ValueError("invalid boolean")
        return value.lower() in {"on", "yes", "true", "1"}
    if key in _VECTORS:
        for token in tokens:
            decimal_literal(token)
        return tokens
    if key in _NUMBERS:
        number = decimal_literal(value)
        if key == "timestep" and number <= 0:
            raise ValueError("timestep must be positive")
        return value
    if value.lower() in _ENUMS.get(key, set()):
        return value.lower()
    raise ValueError("unknown directive or unsupported value")


def inspect_declarations(path: Path) -> tuple[tuple[Declaration, ...], list[str]]:
    """Keep readable declarations and localized errors for an incomplete profile."""
    declarations, issues, _ = _inspect_declarations(path)
    return declarations, issues


def _inspect_declarations(
    path: Path,
) -> tuple[tuple[Declaration, ...], list[str], bool]:
    """Record whether declarations can be evaluated for linkage and clock."""
    result = []
    issues: list[str] = []
    seen = set()
    duplicates = set()
    usable = True
    for number, raw in _lines(path, _MAX_CONFIG, display_role="config"):
        line = literal_line(number, raw)
        location = f"config:{line.number}"
        if not line.statement:
            if line.continued:
                issues.append(f"{location}: continued comment unsupported")
                usable = False
            continue
        spelling, *values = line.statement.split()
        key = spelling.lower()
        if key == "1-4scaling":
            key = "onefourscaling"
        where = f"{location}: {key}" if key in _DIRECTIVES else location
        try:
            if key != "parameters" and key in seen:
                duplicates.add(key)
                raise ValueError("duplicate singleton directive or alias")
            seen.add(key)
            if line.nonliteral:
                raise ValueError("unsupported command, substitution or continuation")
            if key not in _DIRECTIVES:
                raise ValueError("unknown directive")
            value = _value(key, tuple(values))
            if key == "firsttimestep" and value != 0:
                raise ValueError("only a fresh zero-origin interval is supported")
        except AmbiguousHistoricalPath as exc:
            # Keep the raw occurrence in the inventory. It cannot supply an
            # identity, and omitting a parameter row could falsely complete chemistry.
            issues.append(f"{where}: {exc}")
            value = values[0]
        except ValueError as exc:
            issues.append(f"{where}: {exc}")
            usable = False
            continue
        result.append(
            Declaration(
                line=line.number,
                spelling=spelling,
                key=key,
                tokens=tuple(values),
                value=value,
                category="clock"
                if key in _CLOCK
                else "file"
                if key in _FILES
                else "setting",
            )
        )
    result = [d for d in result if d.key not in duplicates]
    needed = {
        "structure",
        "coordinates",
        "temperature",
        "parameters",
        "timestep",
        "dcdfreq",
        "numsteps",
        "outputname",
        "dcdfile",
    }
    if missing := sorted(needed - {d.key for d in result}):
        issues.append(f"config: missing declarations: {', '.join(missing)}")
        usable = False
    return tuple(result), issues, usable


@dataclass(frozen=True)
class Invocation:
    """Historical names are compared lexically; none are opened as local paths."""

    metadata: dict[str, tuple[int, str]]
    parameters: tuple[str, ...]
    writes: tuple[tuple[int, str, int], ...]
    runs: tuple[tuple[int, int], ...]
    final_step: int
    close_name: str | None
    checkpoints: tuple[tuple[int, int], ...]
    source_issues: tuple[str, ...]
    clock_issues: tuple[str, ...]


_LABELS = (
    "Configuration file is",
    "Changed directory to",
    "Working in the current directory",
    "CURRENT DIRECTORY",
    "FIRST TIMESTEP",
    "TIMESTEP",
    "NUMBER OF STEPS",
    "DCD FREQUENCY",
    "DCD FIRST STEP",
    "DCD FILENAME",
    "STRUCTURE FILE",
    "COORDINATE PDB",
    "OUTPUT FILENAME",
    "Reading pdb file",
    "RESTART FILENAME",
    "RESTART FREQUENCY",
    "NO RESTART FILE",
    "INITIAL TEMPERATURE",
    "RANDOM NUMBER SEED",
)


_METADATA = _log_pattern(r"Info: (" + "|".join(_LABELS) + r")(?: (.*))?")
_CONFIG_COUNT = _log_pattern(r"Info: Found (\d+) config files?\.?")
_PARAMETER = _log_pattern(r"Info: (?:PARAMETERS|PARAMETER FILE) (.+)")
_CLOCK_LABELS = {
    "FIRST TIMESTEP",
    "TIMESTEP",
    "NUMBER OF STEPS",
    "DCD FREQUENCY",
    "DCD FIRST STEP",
}
_INVOCATION_LABELS = set(_LABELS[:4])
# Search even when the ordinary full-line grammar did not match. Unsupported
# prefixes, delimiters and capitalization cannot erase a reserved claim.
_INFO_PREFIX = r"(?:\bInfo\b[^\w]*|^(?:\[[^\]]+\]\s*)*)"
_RESERVED_INFO = re.compile(
    _INFO_PREFIX
    + r"("
    + "|".join(
        label.replace(" ", r"\s+")
        for label in (*_LABELS, "PARAMETERS", "PARAMETER FILE")
    )
    + r")\b",
    re.IGNORECASE | re.ASCII,
)
# These claims affect the scope of the whole fresh full-system invocation.
# Only version-like banners are reserved; NAMD also prints ordinary prose.
_INVOCATION_HEAD = re.compile(
    _INFO_PREFIX + r"(?:[0-9]+\s+NAMD\b|NAMD[\s:=]+(?=[0-9]|Git-|CVS)|Found\b.*?config|"
    r"Configuration\s+file\b|DCD\s+(?:ATOM|SELECTION)|NO\s+DCD\b|"
    r"BINARY\s+COORDINATES\b|VELOCITY\s+FILE\b|EXTENDED\s+SYSTEM\s+FILE\b|"
    r"COMMAND\s+LINE\b|OVERRIDE)",
    re.IGNORECASE | re.ASCII,
)
_TCL_CLAIM = re.compile(
    r"\bTCL\b(?!:\s+Suspending\s+until\s+startup\s+complete\.?\s*$)"
    r"(?:\s*[:=]|[^\w]*Running\b)",
    re.IGNORECASE | re.ASCII,
)
_LOG_ERROR_MARKER = re.compile(
    r"(?i:FATAL\s+ERROR|ERROR:)|\bCharm\+\+[ \t]+fatal[ \t]+error"
)


def invocation(path: Path) -> Invocation:
    fields: dict[str, tuple[int, str]] = {}
    parameters: list[str] = []
    writes: list[tuple[int, str, int]] = []
    runs: list[tuple[int, int]] = []
    final: dict[str, int] = {}
    versions: set[bool] = set()
    closed = ended = False
    close_name = None
    checkpoints: list[tuple[int, int]] = []
    pending: dict[str, int] = {}
    prior_checkpoint: dict[str, int] = {}
    last_output = 0
    source_issues: list[str] = []
    clock_issues: list[str] = []

    def invalid_claim(label: str, message: str) -> None:
        if label in _INVOCATION_LABELS:
            raise ValueError(message)
        if label in _CLOCK_LABELS or label == "DCD FILENAME":
            clock_issues.append(message)
        if label not in _CLOCK_LABELS:
            source_issues.append(message)

    def output_step(token: str, where: str) -> int:
        nonlocal last_output
        step = _integer(token, where)
        if step < last_output or (pending and step > last_output):
            raise ValueError(
                f"{where}: out-of-order output or unfinished restart checkpoint"
            )
        last_output = step
        return step

    for line, raw in _lines(path, _MAX_LOG, display_role="log"):
        value = _LOG_PREFIX.sub("", raw, count=1)
        where = f"log:{line}"
        if (m := _VERSION.fullmatch(value)) and (
            m[1] or re.match(r"[0-9]|Git-|CVS", m[2], re.I)
        ):
            if m[2] != "3.0.3" or (m[1] is not None) in versions or writes or ended:
                raise ValueError(f"{where}: unsupported version or repeated invocation")
            versions.add(m[1] is not None)
        elif m := _CONFIG_COUNT.fullmatch(value):
            if m[1] != "1" or "config_count" in fields:
                raise ValueError(f"{where}: ambiguous multi-config invocation")
            fields["config_count"] = (line, m[1])
        elif value == "End of program":
            if ended or not closed or "COORDINATES" not in final or pending:
                raise ValueError(f"{where}: incomplete or duplicate termination")
            ended = True
        elif m := _DCD_CLOSE.fullmatch(value):
            if closed or ended or not writes:
                raise ValueError(f"{where}: DCD closure out of sequence")
            closed, close_name = True, m[1]
        elif m := _END_STEP.fullmatch(value):
            if ended or m[1] in final or not writes or pending:
                raise ValueError(f"{where}: inconsistent final output")
            final[m[1]] = output_step(m[2], where)
        elif m := _WRITE.fullmatch(value):
            if closed or ended or final:
                raise ValueError(f"{where}: coordinate write after final output")
            writes.append((line, m[1], output_step(m[2], where)))
        elif m := _CHECKPOINT_START.fullmatch(value):
            kind = m[1]
            step = output_step(m[2], where)
            if (
                closed
                or ended
                or final
                or kind in pending
                or step <= prior_checkpoint.get(kind, 0)
            ):
                raise ValueError(f"{where}: late or repeated restart checkpoint")
            pending[kind] = step
            checkpoints.append((line, step))
        elif m := _CHECKPOINT_FINISH.fullmatch(value):
            if m[1] not in pending:
                raise ValueError(f"{where}: unexpected restart checkpoint completion")
            prior_checkpoint[m[1]] = pending.pop(m[1])
        elif m := _RUN.fullmatch(value):
            if runs or writes or closed or ended:
                raise ValueError(f"{where}: additional or late run")
            if m[2] or checkpoints:
                raise ValueError(
                    f"{where}: continuation is unsupported in a fresh production"
                )
            runs.append((line, _integer(m[1], where, positive=True)))
        elif m := _PARAMETER.fullmatch(value):
            if writes or ended:
                raise ValueError(f"{where}: late parameter declaration")
            parameters.append(m[1])
        elif m := _METADATA.fullmatch(value):
            label = " ".join(m[1].split())
            if label in fields or writes or ended:
                invalid_claim(label, f"{where}: repeated or late {label}")
            elif label == "NO RESTART FILE" and m[2]:
                invalid_claim(label, f"{where}: malformed {label}")
            else:
                fields[label] = (line, m[2] or "")
        elif m := _RESERVED_INFO.search(value):
            spelling = " ".join(m[1].split()).upper()
            label = next(
                (name for name in _LABELS if name.upper() == spelling), spelling
            )
            invalid_claim(
                label, f"{where}: unsupported prefix or malformed {label} claim"
            )
        elif (
            _INVOCATION_HEAD.search(value)
            or _TCL_CLAIM.search(value)
            or _LOG_HEAD.search(value)
            or re.search(
                r"WRITING COORDINATES TO DCD|CLOSING COORDINATE DCD|End of program|"
                r"TO OUTPUT FILE AT STEP|FATAL ERROR|ERROR:|"
                r"REINITIALIZING VELOCITIES|RESCALING VELOCITIES",
                " ".join(value.split()),
                re.IGNORECASE,
            )
        ):
            if _LOG_ERROR_MARKER.search(value):
                raise ValueError(
                    f"{where}: explicit error marker in invocation evidence"
                )
            raise ValueError(
                f"{where}: unsupported or malformed invocation evidence "
                "under the selected profile"
            )
    if not (versions and ended and parameters):
        raise ValueError(
            "log: missing NAMD 3.0.3, ordered parameter echoes or completed invocation"
        )
    if len(set(final.values())) != 1:
        raise ValueError("log: contradictory final steps")
    return Invocation(
        fields,
        tuple(parameters),
        tuple(writes),
        tuple(runs),
        final["COORDINATES"],
        close_name,
        tuple(checkpoints),
        tuple(source_issues),
        tuple(clock_issues),
    )


def invocation_directory(log: Invocation) -> Path | None:
    reported = {
        historical_path(value)
        for label in ("CURRENT DIRECTORY", "Working in the current directory")
        if (value := log.metadata.get(label, (0, ""))[1])
    }
    if len(reported) > 1:
        raise ValueError("contradictory invocation directories in the log")
    return next((p for p in reported if p.is_absolute()), None)


def original_config(log: Invocation, supplied: str | None) -> Path:
    fields = log.metadata
    if "Configuration file is" not in fields:
        raise ValueError("missing single Configuration file is log record")
    invocation_name = fields["Configuration file is"][1]
    if len(invocation_name.split()) != 1 or any(c in invocation_name for c in ";{}"):
        raise ValueError(
            "multi-config or invocation override on Configuration file is line"
        )
    token = historical_path(invocation_name)
    launch = invocation_directory(log)
    names = [token]
    changed = fields.get("Changed directory to", (0, ""))[1]
    if changed:
        directory = historical_path(changed)
        if launch:
            directory = launch / directory
        names.append(directory / token.name)
    if launch and (not changed or token.parent != Path(".")):
        names.append(launch / token)
    if supplied is not None:
        original = historical_path(supplied)
        if not original.is_absolute():
            raise ValueError("--original-config requires the original absolute name")
        names.append(original)
    absolute = next((name for name in names if name.is_absolute()), None)
    if absolute is None:
        raise ValueError(
            "supply --original-config with the original absolute configuration name"
        )
    for name in names:
        if name.is_absolute():
            agrees = name == absolute
        else:
            agrees = absolute.parts[-len(name.parts) :] == name.parts
        if not agrees:
            raise ValueError(
                "original configuration conflicts with reported name or directory"
            )
    return absolute


def clock(
    decls: tuple[Declaration, ...],
    log: Invocation,
    base: Path,
    header: tuple[int, int, int, int, float],
) -> dict[str, object]:
    from mania.preprocessing.namd_segments import native_header_delta

    if log.clock_issues:
        raise ValueError("; ".join(log.clock_issues))
    values = {row.key: row.tokens[0] for row in decls}
    end, frequency = int(values["numsteps"]), int(values["dcdfreq"])
    timestep = values["timestep"]
    expected = {
        "TIMESTEP": Decimal(timestep),
        "NUMBER OF STEPS": Decimal(end),
        "DCD FREQUENCY": Decimal(frequency),
        "DCD FIRST STEP": Decimal(frequency),
    }
    if "FIRST TIMESTEP" in log.metadata:
        expected["FIRST TIMESTEP"] = Decimal(0)
    for label, want in expected.items():
        if label not in log.metadata:
            raise ValueError(f"log: missing {label}")
        line, observed = log.metadata[label]
        try:
            actual_value = decimal_literal(observed)
        except ValueError as exc:
            raise ValueError(f"log:{line}: {label}: {exc}") from exc
        if actual_value != want:
            raise ValueError(f"log:{line}: {label} contradicts the configured clock")
    if any(n != end for _, n in log.runs) or log.final_step != end:
        raise ValueError("log production or final step contradicts numsteps")
    count, start, stride, last, delta = header
    target = base / historical_path(values["dcdfile"])
    if "DCD FILENAME" in log.metadata:
        line, observed = log.metadata["DCD FILENAME"]
        if base / historical_path(observed) != target:
            raise ValueError(f"log:{line}: DCD FILENAME differs from the clock target")
    restart_frequency = int(values.get("restartfreq", "0"))
    for line, step in log.checkpoints:
        if not restart_frequency or step > end or step % restart_frequency:
            raise ValueError(
                f"log:{line}: restart checkpoint outside configured cadence "
                "or production"
            )
    for index, (line, name, actual) in enumerate(log.writes):
        step = (index + 1) * frequency
        if base / historical_path(name) != target:
            raise ValueError(f"log:{line}: coordinate write identifies another target")
        if actual != step:
            raise ValueError(f"log:{line}: coordinate write contradicts the cadence")
    if log.close_name is not None and base / historical_path(log.close_name) != target:
        raise ValueError("DCD closure identifies another target")
    if not count or count != len(log.writes) or count != end // frequency:
        raise ValueError(
            f"write coverage: {len(log.writes)} actual, "
            f"{count} frames, {end // frequency} expected"
        )
    if (start, stride, last) != (frequency, frequency, count * frequency) or (
        delta <= 0 or delta != native_header_delta(timestep)
    ):
        raise ValueError(
            "raw DCD start/stride/last step or float32 NAMD timestep differs"
        )
    steps = tuple(step for _, _, step in log.writes)
    return dict(
        firsttimestep=0,
        firsttimestep_origin="explicit"
        if "firsttimestep" in values
        else "NAMD 3.0.3 documented default",
        reference=GUIDE,
        timestep_fs=timestep,
        frequency=frequency,
        production_end_step=end,
        write_steps=steps,
        write_lines=tuple(line for line, _, _ in log.writes),
        scientific_times_ps=tuple(_exact_time(step, timestep) for step in steps),
        spacing_ps=_exact_time(frequency, timestep),
        duration_ps=_exact_time(end, timestep),
        saved_span_ps=_exact_time(steps[-1] - steps[0], timestep),
    )
