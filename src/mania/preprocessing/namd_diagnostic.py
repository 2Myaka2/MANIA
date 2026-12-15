"""Explicit diagnostic scan and source replay. No controller or execution hook."""

from __future__ import annotations

import hashlib
import json
import platform
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from typing import Any

import numpy as np

from mania._version import __version__
from mania.output_paths import (
    evidence_path,
    publish_new_evidence,
    require_bounded_authority_file,
    require_input_file,
)
from mania.preprocessing.namd_authority import (
    Element,
    SourceIdentity,
    require_namd_input_formats,
    source_identity,
)
from mania.preprocessing.namd_candidate import differences, project
from mania.preprocessing.namd_derived import (
    _dcd_byte_order,
    _dcd_layout,
    _FileState,
    _open_dcd,
    _states,
    _unchanged,
)
from mania.preprocessing.namd_diagnostic_models import (
    DiagnosticRequest,
    ProjectionReview,
    Replica,
    ReviewFields,
    load,
    strict_data,
)
from mania.preprocessing.namd_geometry import (
    CLASSES,
    PROFILE,
    XYZ,
    Data,
    cell_evidence,
    check_frame,
    roster,
    summary,
)
from mania.preprocessing.namd_native_sources import digest
from mania.preprocessing.namd_slots import (
    Equality,
    checkpoint,
    compare_point,
    continuity,
    observe,
    read_at,
)
from mania.preprocessing.scientific_runtime import require_mdanalysis
from mania.run_config import _path

SCHEMA = "mania.export_diagnostic.v1"
LIMIT = 512 << 20
LIMITS = [
    "coordinate_order_unverified",
    "parent_frames_unknown",
    "physical_time_unknown",
    "PBC_UNVERIFIED",
    "SCIENTIFIC_VALIDATION_NOT_PERFORMED",
    "raw XYZ only; wrapping affects distances, jumps and spread",
    "no proof of uniqueness; only the declared hypotheses were compared",
]


def _decision(c: Data, state: Data, file: Data) -> Data:
    if "issue" in state:
        return {"geometry": "untested", "blockers": [state["issue"]]}
    checks = summary(state, len(file["requested"]))
    blocked = list(c["projection"]["rejected"])
    if c["selected_conflicts"]:
        blocked.append("selected definition conflict")
    if c["nonpositive_mass_slots"]:
        blocked.append("nonpositive selected mass")
    if state["point"]["status"] == "contradictory":
        blocked.append("linked point contradicts map")
    if any(v["distribution"]["contradiction"] for v in checks.values()):
        blocked.append("raw geometry contradiction")
        geometry = "contradictory"
    elif (
        file["coverage"] == "incomplete"
        or not checks["bond"]["tested"]
        or any(v["distribution"]["indeterminate"] for v in checks.values())
    ):
        blocked.append("incomplete or indeterminate geometry")
        geometry = "inconclusive"
    else:
        geometry = "compatible on tested classes"
    return dict(geometry=geometry, checks=checks, blockers=blocked)


def _draft(file: Data, candidates: list[Data], comparisons: list[Data]) -> Data:
    surviving = []
    pending = {}
    for c, state in zip(candidates, file["tests"], strict=True):
        if not state["decision"]["blockers"]:
            surviving.append(c["name"])
            if not c["selected"]["coverage"]["verified"]:
                pending[c["name"]] = c["unresolved_types"]
    ambiguities = [
        [d["left"], d["right"]]
        for d in comparisons
        if d["left"] in surviving and d["right"] in surviving and not d["same_order"]
    ]
    return dict(
        surviving=surviving,
        unresolved_assignments=ambiguities,
        chemistry_pending=pending,
        selected=None,
        eligible_methods=[],
        execution="blocked",
        authoritative_release_eligible=False,
        needs=[
            "Independent export correspondence for verified use",
            "Resolve affected alternatives and selected chemistry",
            "Separate clock and coordinate representation evidence",
        ],
    )


def _scan_file(
    r: Replica,
    reader: Any,
    paths: dict[str, Path],
    sources: dict[str, SourceIdentity],
    psf: Data,
    candidates: list[Data],
    compiled: dict[str, Any],
    equality: Equality,
) -> Data:
    name = r.name
    path = paths[f"dcd/{name}"]
    slots = int(reader.header["natoms"])
    if slots <= 0:
        raise ValueError("Nonpositive DCD slot count")
    try:
        _dcd_layout(path, reader, slots)
    except ValueError as exc:
        raise OSError(str(exc)) from exc
    requested = list(range(len(reader))) if r.frames == "all" else list(r.frames)
    if max(requested) >= len(reader):
        raise ValueError("Selector outside actual DCD frame range")
    point, snapshot = checkpoint(r, sources, psf.get("atom_count"), len(reader))
    periodic = bool(reader.header["is_periodic"])
    with path.open("rb") as stream:
        raw = stream.read(48)
    file: Data = dict(
        replica=name,
        shape=[len(reader), slots, 3],
        unit="angstrom",
        psf_count_match=slots == psf.get("atom_count") if "atom_count" in psf else None,
        byte_order=_dcd_byte_order(raw[:4]),
        delta_raw_hex=raw[44:48].hex(),
        periodic=periodic,
        requested=requested,
        checkpoint=(
            dict(point, status="linked", reason="see individual comparisons")
            if snapshot is not None
            else point
        ),
        frames=[],
        tests=[],
        coverage="incomplete",
    )
    active = []
    for c in candidates:
        state: Data = {"name": c["name"]}
        file["tests"].append(state)
        if "issue" in c or len(c["mapping"]) != slots:
            state["issue"] = c.get("issue", "slot count mismatch")
            continue
        if c["name"] not in compiled:
            compiled[c["name"]] = roster(c["projection"])
        tables, coverage = compiled[c["name"]]
        state.update(
            roster=coverage,
            frames={k: [] for k in CLASSES},
            sensitivity={k: [] for k in ("bond", "peptide")},
            examples={
                k: {s: [] for s in ("warning", "contradiction", "indeterminate")}
                for k in CLASSES
            },
            point=point.copy(),
        )
        active.append((c, state, tables))
    previous: XYZ | None = None
    last = None
    selected = set(requested)
    for i in requested:
        try:
            if i - 1 not in selected:
                previous = None
            elif last != i - 1:
                previous = np.array(read_at(reader, i - 1).xyz, dtype=float)
            frame = read_at(reader, i)
            xyz = np.array(frame.xyz, dtype=float)
            if xyz.shape != (slots, 3):
                raise ValueError("Inconsistent DCD slot shape")
            cell = cell_evidence(
                np.asarray(frame.unitcell, dtype=float) if periodic else None,
                r.trusted_cell,
            )
            row = observe(i, xyz, cell, name, equality, previous)
        except (ValueError, RuntimeError, EOFError, OSError, StopIteration) as exc:
            file["failure"] = f"file index {i}: {exc}"
            break
        file["frames"].append(row)
        if row["spread_A"] is not None:
            for c, state, tables in active:
                check_frame(state, tables, i, xyz, cell)
                compare_point(state["point"], snapshot, i, xyz, c["mapping"])
        last, previous = i, xyz
    if "failure" in file:
        # A reverse selector may have read ahead to a predecessor which did
        # not subsequently reach the recorded prefix.
        observed = {row["file_index"] for row in file["frames"]}
        for row in file["frames"]:
            if row["file_index"] - 1 not in observed:
                row.update(max_displacement_A=None, jump=None)
    file["coverage"] = _coverage(file)
    for c, state in zip(candidates, file["tests"], strict=True):
        state["decision"] = _decision(c, state, file)
    return file


def _coverage(file: Data) -> str:
    if (
        "failure" in file
        or len(file["frames"]) != len(file["requested"])
        or any(row["spread_A"] is None for row in file["frames"])
    ):
        return "incomplete"
    return "full" if len(file["requested"]) == file["shape"][0] else "selected"


def _implementation() -> str:
    """Distinguish local builds with the same package version."""
    modules = (
        "namd_diagnostic",
        "namd_diagnostic_models",
        "namd_diagnostic_checks",
        "namd_observation_checks",
        "namd_candidate",
        "namd_slots",
        "namd_geometry",
        "namd_derived",
        "namd_authority",
        "namd_native_evidence",
        "namd_native_sources",
    )
    return digest(
        {
            m: hashlib.sha256(
                Path(__file__).with_name(m + ".py").read_bytes()
            ).hexdigest()
            for m in modules
        }
    )


def _build(request: DiagnosticRequest, paths: dict[str, Path]) -> Data:
    md = require_mdanalysis()
    sources = {name: source_identity(path) for name, path in paths.items()}
    psf, candidates = project(request, paths, sources)
    comparisons = differences(candidates)
    files = []
    compiled: dict[str, Any] = {}
    equality = Equality()
    with ExitStack() as stack:
        for r in request.replicas:
            try:
                reader = stack.enter_context(_open_dcd(paths[f"dcd/{r.name}"]))
                equality.readers[r.name] = reader
                file = _scan_file(
                    r, reader, paths, sources, psf, candidates, compiled, equality
                )
            except (OSError, RuntimeError, EOFError, StopIteration) as exc:
                file = dict(
                    replica=r.name,
                    failure=str(exc)[:512],
                    frames=[],
                    coverage="incomplete",
                )
            if "tests" in file:
                file["draft"] = _draft(file, candidates, comparisons)
            files.append(file)
    return dict(
        schema_version=SCHEMA,
        request=request.model_dump(mode="json"),
        software=dict(
            mania=__version__,
            implementation_sha256=_implementation(),
            MDAnalysis=md.__version__,
            numpy=np.__version__,
            python=platform.python_version(),
        ),
        sources={k: s.model_dump() for k, s in sources.items()},
        psf=psf,
        candidates=candidates,
        comparisons=comparisons,
        profile=deepcopy(PROFILE),
        profile_sha256=digest(PROFILE),
        files=files,
        continuity=continuity(files),
        limitations=LIMITS.copy(),
        outcome="incomplete"
        if any(f["coverage"] == "incomplete" for f in files)
        else "diagnosed",
        execution="blocked",
    )


def _inputs(
    request: Path | DiagnosticRequest, record: Path | None = None
) -> tuple[DiagnosticRequest, dict[str, Path], dict[str, _FileState]]:
    paths = {"record": _path(record).absolute()} if record is not None else {}
    if isinstance(request, Path):
        path = require_input_file(_path(request).absolute())
        paths["request"] = path
        root = path.parent
        request = load(path, DiagnosticRequest)
    else:
        root = Path.cwd()
        request = DiagnosticRequest.model_validate_json(request.model_dump_json())
    paths.update({role: root / _path(token) for role, token in request.files().items()})
    states = _states(paths)
    for role, bound in paths.items():
        if role.startswith("dcd/"):
            require_namd_input_formats(dcd=bound)
        elif role == "psf":
            require_namd_input_formats(psf=bound)
        elif role.startswith("definition/"):
            require_bounded_authority_file(bound)
            if bound.suffix.lower() not in {".rtf", ".prm", ".str", ".crd"}:
                raise ValueError("Expected an ordered NAMD definition source")

    if "request" in paths and load(paths["request"], DiagnosticRequest) != request:
        raise ValueError("Request changed while opening sources")
    return request, paths, states


def _run(request: Path | DiagnosticRequest, output: Path | None) -> Data:
    request, paths, states = _inputs(request)
    inputs = tuple(paths.values())
    if output is not None and evidence_path(output, inputs=inputs).exists():
        raise FileExistsError("Evidence destination already exists")
    data = _build(request, paths)
    _unchanged(paths, states)
    record = {"evidence": data, "sha256": digest(data)}
    if output is not None:
        text = json.dumps(record, allow_nan=False, separators=(",", ":")) + "\n"
        if len(text) > LIMIT:
            raise ValueError("Diagnostic exceeds reopenable record size")
        publish_new_evidence(
            output,
            text,
            inputs=inputs,
            before_publish=lambda: _unchanged(paths, states),
        )
    return record


def scan(request: Path | DiagnosticRequest, output: Path) -> Data:
    """Explicitly hash and scan the supplied inputs, publishing an inert record."""
    return _run(request, output)


def read_diagnostic(record: Path) -> Data:
    """Offline integrity checks only. Never open a path taken from a report."""
    from mania.preprocessing.namd_diagnostic_checks import check_record

    try:
        result: Data = json.loads(strict_data(record, limit=LIMIT))
        check_record(result)
    except (
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        OverflowError,
        ValueError,
        RecursionError,
    ) as exc:
        raise ValueError("Invalid or inconsistent export diagnostic") from exc
    return result


def revalidate(record: Path, request: Path | DiagnosticRequest) -> Data:
    """Rebuild from the independently supplied request and compare all evidence."""
    stored = read_diagnostic(record)
    if stored["sha256"] != _run(request, None)["sha256"]:
        raise ValueError("Request, source, software or diagnostic evidence differs")
    return stored


def review(
    record: Path,
    output: Path,
    *,
    request: Path | DiagnosticRequest,
    candidate: str,
    atom_type: str,
    element: Element,
    reviewer: str,
    rationale: str,
) -> ProjectionReview:
    """Rebuild the displayed projection using only independently named inputs."""
    request, paths, states = _inputs(request, record)
    data = read_diagnostic(record)["evidence"]
    if request.model_dump(mode="json") != data["request"]:
        raise ValueError("Review request differs from the displayed request")
    sources = {
        role: source_identity(path)
        for role, path in paths.items()
        if role.split("/")[0] in {"psf", "request", "definition", "list", "review"}
    }
    if set(data["sources"]) != set(paths) - {"record"} or any(
        data["sources"][role] != source.model_dump() for role, source in sources.items()
    ):
        raise ValueError("Review source identity changed")
    psf, candidates = project(request, paths, sources)
    if digest([psf, candidates]) != digest([data["psf"], data["candidates"]]):
        raise ValueError("Displayed PSF, projection or chemistry differs. Rescan first")
    for c in candidates:
        if c["name"] != candidate or "selected" not in c:
            continue
        selected = c["selected"]
        drafts = selected["coverage"]["drafts"]
        if sum(d["atom_type"] == atom_type for d in drafts) != 1:
            break
        fields = ReviewFields(
            scope_sha256=selected["review_scopes"][atom_type],
            atom_type=atom_type,
            element=element,
            reviewer=reviewer,
            rationale=rationale,
        )
        body = dict(schema_version="mania.projected_review.v2", **fields.model_dump())
        receipt = ProjectionReview.model_validate(
            dict(body, decision_sha256=digest(body))
        )
        publish_new_evidence(
            output,
            receipt.model_dump_json() + "\n",
            inputs=tuple(paths.values()),
            before_publish=lambda: _unchanged(paths, states),
        )
        return receipt
    raise ValueError("No matching reviewable definition")
