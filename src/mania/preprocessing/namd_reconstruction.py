"""Explicit, scoped conditional use of an independently replayed export scan."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import numpy as np

from mania.preprocessing.namd_authority import source_identity
from mania.preprocessing.namd_derived import _states, _unchanged
from mania.preprocessing.namd_diagnostic import LIMITS, _inputs, revalidate
from mania.preprocessing.namd_diagnostic_models import strict_data
from mania.preprocessing.namd_geometry import PROFILE
from mania.preprocessing.namd_native_sources import digest
from mania.preprocessing.scientific_runtime import require_mdanalysis
from mania.run_config import (
    ReviewedReconstruction,
    RunConfig,
    RunModel,
    RunPreflightError,
)

Data = dict[str, Any]


class Eligibility(RunModel):
    method: str
    state: Literal["pending", "eligible", "blocked"]
    reason: str


READY_REASON = "Projection and population checked. Runtime method checks still apply."


def completed_scope(plan: Data, artifacts: tuple[Any, ...]) -> Data:
    return {
        **plan,
        "verification": "sources_replayed_before_execution",
        "eligibility": [
            {**row, "state": "eligible", "reason": READY_REASON}
            for row in plan["eligibility"]
        ],
        "output_binding_sha256": digest(
            [plan["hypothesis_sha256"], [r.model_dump(mode="json") for r in artifacts]]
        ),
    }


def contact_domain(config: RunConfig, candidate: Data) -> dict[int, int]:
    from mania.run_config import Contacts
    from mania.run_plan import _input_statuses

    if not any(
        s.method_id == "contacts" and s.status == "planned"
        for s in _input_statuses(config, config.systems[0])
    ):
        return {}
    option = config.methods.contacts or Contacts()
    residues = {
        a["residue_index"]: a["residue_name"]
        for a in candidate["projection"]["atoms"]
        if a["protein"] or option.selection == "all"
    }
    return {
        i: r
        for i, (r, name) in enumerate(residues.items())
        if name not in option.skip_resnames
    }


def attachment_paths(
    config: RunConfig, *, proposed_config: Path | None = None
) -> tuple[Path, ...]:
    from mania.output_paths import require_bounded_authority_file
    from mania.preprocessing.run_execution import validate_authorities
    from mania.run_config_io import _paths

    s = config.systems[0]
    paths = tuple(
        dict.fromkeys(
            p
            for model in (
                s.reference,
                s.mapping_path,
                s.annotations_path,
                config.methods,
            )
            for p in _paths(model)
        )
    )
    for path in paths:
        require_bounded_authority_file(path, s.trajectories)
    if not paths:
        return ()
    authority_config = config.model_copy()
    if proposed_config is not None:
        authority_config._config_path = proposed_config
    related = validate_authorities(
        authority_config, bounded_trajectory_paths=s.trajectories
    )
    return tuple(dict.fromkeys((*paths, *related)))


def scope(config: RunConfig) -> str:
    """Bind the effective science, review, selectors and independent evidence."""
    payload = config.model_dump(mode="json")
    payload.pop("output")
    payload["systems"][0]["reconstruction"].pop("hypothesis_sha256")
    return digest(payload)


def classification(config: RunConfig) -> Data:
    rec = config.systems[0].reconstruction
    assert rec is not None
    if rec.hypothesis_sha256 != scope(config):
        raise RunPreflightError(
            "Stale reconstruction decision. Review the exact request again."
        )
    return dict(
        kind=rec.kind,
        hypothesis_sha256=rec.hypothesis_sha256,
        limitations=LIMITS,
        authoritative_release_eligible=False,
    )


def bounded(config: RunConfig) -> tuple[Path, ...]:
    from mania.preprocessing.frame_evidence import resolve_frame_indexes

    system = config.systems[0]
    rec = system.reconstruction
    if not isinstance(rec, ReviewedReconstruction):
        raise RunPreflightError(
            "Historical conditional configuration. "
            "Generate a new review and acknowledgement."
        )
    classification(config)
    try:
        req, paths, _ = _inputs(rec.request, rec.record)
        replica = next((x for x in req.replicas if x.name == system.replica_id), None)
        from mania.preprocessing.namd_derived import _dcd_layout, _open_dcd

        with _open_dcd(system.trajectories[0]) as reader:
            _dcd_layout(system.trajectories[0], reader, int(reader.header["natoms"]))
            if len(reader) != rec.available_frames:
                raise ValueError("DCD extent differs from acknowledged selector")
        selected = resolve_frame_indexes(system.frames, rec.available_frames)
        if (
            replica is None
            or paths.get("psf") != system.topology
            or paths.get("dcd/" + system.replica_id) != system.trajectories[0]
            or rec.candidate not in {c.name for c in req.proposals}
            or rec.profile_sha256 != digest(PROFILE)
            or selected
            != (
                tuple(range(rec.available_frames))
                if replica.frames == "all"
                else replica.frames
            )
        ):
            raise ValueError(
                "Request roles, profile, candidate or exact ordered selector differ"
            )
        from mania.output_paths import require_bounded_authority_file

        require_bounded_authority_file(rec.review.path, system.trajectories)
        return (*paths.values(), rec.review.path)
    except (OSError, ValueError, ImportError, RuntimeError, EOFError) as exc:
        raise RunPreflightError(f"Conditional request: {exc}") from exc


def decisions(
    config: RunConfig,
    statuses: tuple[Any, ...],
    universe: Any = None,
    blockers: tuple[str, ...] = (),
) -> tuple[Eligibility, ...]:
    from mania.preprocessing.frame_evidence import resolve_frame_indexes
    from mania.preprocessing.namd_runtime import check_frame_only_method_inputs

    s = config.systems[0]
    rec = s.reconstruction
    assert rec
    n = len(resolve_frame_indexes(s.frames, rec.available_frames))
    result = []
    for status in statuses:
        if status.status != "planned":
            continue
        name = status.method_id
        option = status.effective_parameters
        issues = list(blockers)
        if name in {
            "replay",
            "qc",
            "comparison",
            "replica_aggregation",
            "profile_outputs",
        }:
            issues.append("Requires independent compatible upstream evidence")
        if name == "rmsf" and n < 2:
            issues.append("RMSF requires at least two observed frames")
        if name == "temporal_rin" and option.window_size > n:
            issues.append(
                "Insufficient observed frames for requested file-order window"
            )
        if name in {"pca", "clustering"} and n < 2:
            issues.append("Insufficient observations for feature analysis")
        if universe is not None and not issues:
            try:
                check_frame_only_method_inputs(universe, s, (status,), selected_count=n)
            except (ValueError, AttributeError) as exc:
                issues.append(str(exc))
        result.append(
            Eligibility(
                method=name,
                state="blocked"
                if issues
                else "pending"
                if universe is None
                else "eligible",
                reason=". ".join(issues)
                or (
                    "Full source and geometry replay required"
                    if universe is None
                    else READY_REASON
                ),
            )
        )
    return tuple(result)


def require_decisions(rows: tuple[Eligibility, ...]) -> None:
    issues = [f"{d.method}: {d.reason}" for d in rows if d.state == "blocked"]
    if issues:
        raise RunPreflightError(". ".join(issues))


def _selected_elements(candidate: Data) -> dict[str, str]:
    return {
        row["atom_type"]: row["element"]
        for row in candidate["selected"]["coverage"]["types"]
        if row["element"] is not None
    }


def projection(
    e: Data, replica: str, candidate: str
) -> tuple[Data, Data, Data, list[str]]:
    f = next((x for x in e["files"] if x["replica"] == replica), None)
    c = next((x for x in e["candidates"] if x["name"] == candidate), None)
    if f is None or c is None or "tests" not in f or "issue" in c:
        raise ValueError("Supply a readable DCD, full PSF and a projected candidate")
    test = next(x for x in f["tests"] if x["name"] == candidate)
    issues = list(test["decision"]["blockers"])
    if f["coverage"] == "incomplete":
        issues.append("Resolve incomplete scan")
    if f["requested"] != sorted(f["requested"]):
        issues.append("Supply the intended increasing execution selector and rescan")
    if not c["selected"]["coverage"]["verified"] or c["selected"]["coverage"]["issues"]:
        issues.append(
            "Resolve selected chemistry using definitions or a scoped v2 review"
        )
    if (
        any(x.get("link") and x["name"] == replica for x in e["request"]["replicas"])
        and test.get("point", {}).get("status") != "compatible"
    ):
        issues.append("Resolve or test the supplied independent point link")
    for other in f["tests"]:
        # Missing chemistry or a missing measurement cannot eliminate a map.
        if other["name"] == candidate:
            continue
        alt = next(x for x in e["candidates"] if x["name"] == other["name"])
        if (
            other.get("issue") == "slot count mismatch"
            or other["decision"]["geometry"] == "contradictory"
            or other.get("point", {}).get("status") == "contradictory"
        ):
            continue
        if alt.get("map_sha256") != c["map_sha256"]:
            issues.append("Resolve alternative mapping independently: " + other["name"])
            continue
        left = _selected_elements(c)
        right = _selected_elements(alt)
        for atom_type in sorted(left.keys() & right.keys()):
            if left[atom_type] != right[atom_type]:
                issues.append(
                    f"Selected chemistry conflict for type {atom_type}: "
                    f"{candidate} assigns {left[atom_type]}, "
                    f"{other['name']} assigns {right[atom_type]}"
                )
    if "roster" in test:
        roster = test["roster"]
        if (
            not roster["per_frame"]["angle"]
            or roster["unavailable_omega"]
            or roster["unbonded_slots"]
            or roster["unsupported_stereo_residues"]
        ):
            issues.append(
                "Missing angles, bonds, peptide orientation or stereo evidence"
            )
        for key, check in test["decision"]["checks"].items():
            if check["tested"] != roster["per_frame"][key] * len(f["requested"]):
                issues.append("Incomplete geometry class: " + key)
    return c, f, test, issues


def projected_universe(c: Data) -> Any:
    """Build the induced topology only. Never open a short DCD on the full PSF."""
    md = require_mdanalysis()
    projection = c["projection"]
    atoms = projection["atoms"]
    elements = _selected_elements(c)
    residues: dict[int, int] = {}
    segments: dict[str, int] = {}
    first = []
    for a in atoms:
        if a["residue_index"] not in residues:
            first.append(a)
            residues[a["residue_index"]] = len(residues)
        segments.setdefault(a["segment"], len(segments))
    ri = [residues[a["residue_index"]] for a in atoms]
    si = [segments[a["segment"]] for a in first]
    u = md.Universe.empty(
        len(atoms),
        n_residues=len(first),
        n_segments=len(segments),
        atom_resindex=ri,
        residue_segindex=si,
        trajectory=False,
    )
    attrs = {
        "ids": [a["serial"] for a in atoms],
        "names": [a["name"] for a in atoms],
        "types": [a["atom_type"] for a in atoms],
        "masses": [float(a["mass_Da"]) for a in atoms],
        "charges": [float(a["charge_e"]) for a in atoms],
        "elements": [elements[a["atom_type"]] for a in atoms],
        "resids": [int(a["residue_id"]) for a in first],
        "resnames": [a["residue_name"] for a in first],
        "icodes": [a["insertion"] for a in first],
        "segids": list(segments),
    }
    for attr, values in attrs.items():
        u.add_TopologyAttr(attr, values)
        loaded = getattr(u._topology, attr)
        if loaded.is_guessed or list(loaded.values) != values:
            raise ValueError("Projected topology attribute mismatch: " + attr)
    for key, attr in (
        ("NBOND", "bonds"),
        ("NTHETA", "angles"),
        ("NPHI", "dihedrals"),
        ("NIMPHI", "impropers"),
    ):
        terms = [tuple(t) for t in projection["terms"].get(key, ())]
        u.add_TopologyAttr(attr, terms)
        if list(getattr(u._topology, attr).values) != [
            t[::-1] if t[0] > t[-1] else t for t in terms
        ]:
            raise ValueError("Projected connectivity differs: " + key)
    if (
        list(u.atoms.resindices) != ri
        or list(u.residues.segindices) != si
        or list(u.select_atoms("protein").indices)
        != [i for i, a in enumerate(atoms) if a["protein"]]
    ):
        raise ValueError("Projected atom/residue order differs")
    return u


def _compact_population(indexes: list[int], locator: str) -> object:
    if len(indexes) <= 64:
        return indexes
    return dict(
        count=len(indexes),
        first=indexes[0],
        last=indexes[-1],
        sha256=digest(indexes),
        scan_locator=locator,
    )


def review_view(
    config: RunConfig,
    record: Data,
    scan_identity: Data,
    attachment_ids: list[Data],
    *,
    universe: Any = None,
    invalid_selector: Data | None = None,
) -> Data:
    from mania.preprocessing.frame_evidence import resolve_frame_indexes
    from mania.run_plan import _input_statuses

    system = config.systems[0]
    rec = system.reconstruction
    assert rec
    e = record["evidence"]
    c, f, test, issues = projection(e, system.replica_id, rec.candidate)
    selector = system.frames.model_dump(mode="json", exclude_unset=True)
    selected: list[int] = []
    if invalid_selector is not None:
        selector = invalid_selector
        issues.append("Supply a supported, increasing execution selector.")
    else:
        try:
            selected = list(resolve_frame_indexes(system.frames, rec.available_frames))
            if selected != f["requested"]:
                issues.append(
                    "Execution selector must exactly match the scanned selector."
                )
        except ValueError as exc:
            issues.append(str(exc))
    try:
        statuses = _input_statuses(config, system)
        if not issues and universe is None:
            universe = projected_universe(c)
        checks = decisions(config, statuses, universe, tuple(issues))
        if not checks:
            issues.append("Request at least one enabled method.")
    except (ValueError, RuntimeError) as exc:
        issues.append(str(exc))
        checks = tuple(
            Eligibility(method=name, state="blocked", reason=". ".join(issues))
            for name in sorted(config.methods.model_fields_set)
        )
        statuses = ()
    # The proposal binds settings before the human decision and without the output root.
    proposal = config.model_dump(mode="json", exclude={"output"})
    normalized = proposal["systems"][0]
    normalized["pbc"].pop("declaration")
    if invalid_selector is not None:
        normalized["frames"] = invalid_selector
    for key in (
        "decision",
        "reviewer",
        "accepts_uncertain_order",
        "review",
        "hypothesis_sha256",
    ):
        normalized["reconstruction"].pop(key, None)
    proposals = []
    for alternate in e["candidates"]:
        state = next(row for row in f["tests"] if row["name"] == alternate["name"])
        chemistry = alternate.get("selected", {})
        types = [
            {key: row[key] for key in ("atom_type", "element", "status", "count")}
            for row in chemistry.get("coverage", {}).get("types", [])
        ]
        proposals.append(
            dict(
                name=alternate["name"],
                map_sha256=alternate.get("map_sha256"),
                topology_sha256=alternate.get("topology_sha256"),
                blockers=state["decision"]["blockers"],
                assignments=types,
                decisions=chemistry.get("decisions", []),
            )
        )
    scan_locator = f"evidence.files[replica={system.replica_id}]"
    view = dict(
        schema_version="mania.reconstruction_review.v2",
        execution="blocked",
        replica=system.replica_id,
        candidate=rec.candidate,
        representation=rec.representation,
        pbc_mode=system.pbc.mode,
        rule=c["rule"],
        map_sha256=c["map_sha256"],
        topology_sha256=c["topology_sha256"],
        slots=len(c["mapping"]),
        source_atoms=e["psf"]["atom_count"],
        alternatives=f["draft"]["unresolved_assignments"],
        proposals=proposals,
        verification="offline_diagnostic_only",
        scan=scan_identity,
        diagnostic_sha256=record["sha256"],
        sources=e["sources"],
        attachments=attachment_ids,
        profile=dict(version=e["profile"]["version"], sha256=e["profile_sha256"]),
        configuration_scope_sha256=digest(proposal),
        differences=[
            {
                k: diff[k]
                for k in (
                    "left",
                    "right",
                    "first_slot",
                    "same_members",
                    "same_order",
                    "first",
                )
            }
            | {k: len(diff[k]) for k in ("slots", "residue_slots", "segment_slots")}
            for diff in e["comparisons"]
        ],
        selector={
            **selector,
            **(
                {
                    "indexes": _compact_population(
                        selector["indexes"], scan_locator + ".requested"
                    )
                }
                if isinstance(selector.get("indexes"), list)
                else {}
            ),
        },
        requested=_compact_population(f["requested"], scan_locator + ".requested"),
        selected=_compact_population(selected, "selector"),
        scanned=_compact_population(
            [r["file_index"] for r in f["frames"]],
            scan_locator + ".frames[].file_index",
        ),
        coverage=f["coverage"],
        geometry=test["decision"],
        sensitivity=test.get("sensitivity"),
        jumps=_compact_population(
            [r["file_index"] for r in f["frames"] if r["jump"]],
            scan_locator + ".frames[].jump",
        ),
        chemistry_atoms=c["selected"]["covered_atoms"],
        pending=c["unresolved_types"],
        selected_issues=c["selected"]["coverage"]["issues"],
        outside_issues=c["outside"]["coverage"]["issues"],
        limitations=LIMITS,
        blockers=issues
        + [row.reason for row in checks if row.state == "blocked" and not issues],
        methods=config.methods.model_dump(mode="json", exclude_unset=True),
        effective_methods=[
            dict(
                method=s.method_id,
                options=s.model_dump(mode="json")["effective_parameters"],
            )
            for s in statuses
            if s.status == "planned"
        ],
        eligibility=[row.model_dump() for row in checks],
    )
    return {**view, "review_sha256": digest(view)}


def retained_review(rec: ReviewedReconstruction) -> Data:
    import json

    path = rec.review.path
    raw = strict_data(path)
    if source_identity(path).model_dump() != rec.review.model_dump(mode="json"):
        raise ValueError("Retained review bytes differ from the acknowledgement")
    saved: Data = json.loads(raw)
    if (
        not isinstance(saved, dict)
        or saved.get("schema_version") != "mania.reconstruction_review.v2"
    ):
        raise ValueError("Generate a fresh reconstruction review v2")
    return saved


def compare_review(saved: Data, observed: Data) -> None:
    if digest(saved) != digest(observed):
        raise RunPreflightError(
            "Retained review differs from the current scope. Generate a new review."
        )
    if observed["blockers"]:
        raise RunPreflightError(". ".join(observed["blockers"]))
    if not observed["eligibility"] or any(
        row["state"] != "eligible" for row in observed["eligibility"]
    ):
        raise RunPreflightError("Retained review has no eligible method scope")


@dataclass
class VerifiedProjection:
    universe: Any
    evidence: Data
    candidate: Data
    file: Data
    paths: dict[str, Path]
    states: dict[str, Any]
    eligibility: tuple[Eligibility, ...]

    def check(self) -> None:
        _unchanged(self.paths, self.states)


def verify(
    config: RunConfig, statuses: tuple[Any, ...], *, proposed_config: Path | None = None
) -> VerifiedProjection:
    from mania.preprocessing.namd_runtime import _new_dcd_reader
    from mania.preprocessing.namd_slots import read_at

    bounded(config)
    s = config.systems[0]
    rec = s.reconstruction
    assert isinstance(rec, ReviewedReconstruction)
    try:
        _, paths, initial = _inputs(rec.request, rec.record)
        attachments = attachment_paths(config, proposed_config=proposed_config)
        paths.update({f"attachment/{i}": p for i, p in enumerate(attachments)})
        paths["review"] = rec.review.path
        if config._config_path:
            paths["config"] = config._config_path
        states = _states(paths)
        if any(states[role] != before for role, before in initial.items()):
            raise ValueError("Source changed during open")
        scan = source_identity(rec.record).model_dump()
        attachment_ids = [source_identity(p).model_dump() for p in attachments]
        if attachments and attachments != attachment_paths(
            config, proposed_config=proposed_config
        ):
            raise ValueError("Attachment sources changed during verification")
        retained = retained_review(rec)
        record = revalidate(rec.record, rec.request)
        e = record["evidence"]
        c, f, _, issues = projection(e, s.replica_id, rec.candidate)
        if (
            digest(e["sources"]) != rec.sources_sha256
            or digest(contact_domain(config, c)) != rec.domain_sha256
            or digest(attachment_ids) != rec.attachments_sha256
            or record["sha256"] != rec.diagnostic_sha256
            or scan["sha256"] != rec.record_sha256
            or f["shape"][0] != rec.available_frames
            or c["map_sha256"] != rec.map_sha256
            or c["topology_sha256"] != rec.topology_sha256
            or rec.profile_sha256 != e["profile_sha256"]
        ):
            raise ValueError("Stale acknowledgement or changed evidence")
        require_decisions(decisions(config, statuses, blockers=tuple(issues)))
        u = projected_universe(c)
        ready = decisions(config, statuses, u)
        require_decisions(ready)
        compare_review(
            retained, review_view(config, record, scan, attachment_ids, universe=u)
        )
        # Coordinate-dependent atom selections could silently change the group.
        for status in statuses:
            if status.status != "planned":
                continue
            for name, value in status.effective_parameters:
                if name.endswith("selection") and isinstance(value, str):
                    try:
                        u.select_atoms(value)
                    except (AttributeError, ValueError) as exc:
                        raise ValueError(
                            f"Require static topology selection: {value}"
                        ) from exc
        md = require_mdanalysis()
        reader = _new_dcd_reader(md.coordinates.DCD.DCDReader, s.trajectories[0])
        try:
            u.trajectory = reader
            raw = reader._file
            if (
                type(raw) is not md.lib.formats.libdcd.DCDFile
                or reader.transformations
                or reader.format != "DCD"
                or Path(reader.filename) != s.trajectories[0]
                or raw.fname != str(s.trajectories[0]).encode()
            ):
                raise ValueError("Require the original, untransformed DCD reader")
            if len(reader) != rec.available_frames or reader.n_atoms != len(u.atoms):
                raise ValueError("Opened reader dimensions differ")
            for index in f["requested"]:
                ts = reader[index]
                if ts.frame != index or not np.array_equal(
                    ts.positions, read_at(raw, index).xyz
                ):
                    raise ValueError("Runtime DCD slots differ from decoded file frame")
            _unchanged(paths, states)
            return VerifiedProjection(u, e, c, f, paths, states, ready)
        except BaseException:
            reader.close()
            raise
    except (ValueError, OSError, RuntimeError, EOFError) as exc:
        raise RunPreflightError(f"Conditional source verification: {exc}") from exc
