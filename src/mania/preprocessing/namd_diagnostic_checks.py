"""Offline cross-checks for the diagnostic envelope, scope and observation ledger."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from mania.preprocessing.namd_authority import (
    ChemistryCoverage,
    ElementReviewDraft,
    SourceIdentity,
    TypeCoverage,
    _citation,
    _DefinitionError,
    definition_elements,
)
from mania.preprocessing.namd_candidate import (
    chemistry_flags,
    differences,
    duplicate_names,
    projection_binding,
    projection_blockers,
    review_scope,
)
from mania.preprocessing.namd_derived import _TERM_WIDTHS
from mania.preprocessing.namd_diagnostic import (
    LIMITS,
    SCHEMA,
    _coverage,
    _decision,
    _draft,
)
from mania.preprocessing.namd_diagnostic_models import (
    Candidate,
    DiagnosticRequest,
    HistoricalReview,
    ProjectionReview,
)
from mania.preprocessing.namd_geometry import DETAILS, PROFILE, Data
from mania.preprocessing.namd_native_sources import digest
from mania.preprocessing.namd_observation_checks import (
    check,
    check_checkpoint,
    check_frames,
    check_geometry,
    fields,
    index,
    same,
)
from mania.preprocessing.namd_slots import continuity


def _text(x: Any) -> bool:
    return isinstance(x, str) and bool(x.strip())


def _decimal(value: str) -> Decimal:
    check(_text(value) and "_" not in value, "decimal syntax")
    try:
        x = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Invalid decimal") from exc
    check(x.is_finite(), "finite decimal")
    return x


def _type_status(t: TypeCoverage, coverage: ChemistryCoverage) -> str:
    """Check what the retained citations actually say without opening their paths."""
    positions = []
    masses = set()
    for d in t.definitions:
        words = d.text.split("!", 1)[0].split()
        check(
            len(d.text.splitlines()) == 1
            and len(words) in (4, 5)
            and words[0].upper() == "MASS"
            and bool(re.fullmatch(r"[+-]?[0-9]+", words[1]))
            and words[2] == d.atom_type == t.atom_type
            and words[3] == d.mass
            and (words[4] if len(words) == 5 else None) == d.element_token,
            "MASS citation",
        )
        masses.add(_decimal(d.mass.lower().replace("d", "e")))
        check(
            d.source in coverage.sources
            and d.line <= d.source.size_bytes
            and len(d.text.encode()) <= d.source.size_bytes,
            "citation source",
        )
        positions.append((coverage.sources.index(d.source), d.line))
    check(positions == sorted(set(positions)), "definition order")
    if t.status == "malformed":
        check(
            any(
                i.code == "chemistry.malformed"
                and i.cause.startswith(t.atom_type + ":")
                for i in coverage.issues
            ),
            "malformed type",
        )
        return "malformed"
    if not positions:
        return "missing"
    if len(masses) > 1:
        return "conflicting"
    try:
        direct = definition_elements(t.definitions)
    except _DefinitionError as exc:
        return exc.status
    if direct:
        check(direct == {t.element}, "direct assignment")
        return "direct"
    return "review_required"


def _chemistry(
    item: Data,
    counts: Counter[str],
    psf: SourceIdentity,
    definitions: tuple[SourceIdentity, ...],
    binding: str,
    old_binding: str,
    reviews: int,
    known: Data,
) -> None:
    fields(item, "coverage review_scopes decisions covered_atoms")
    coverage = ChemistryCoverage.model_validate_json(json.dumps(item["coverage"]))
    same(coverage.model_dump(mode="json"), item["coverage"], "chemistry fields")
    check(coverage.psf == psf and coverage.sources == definitions, "chemistry sources")
    same(coverage.used_type_counts, counts, "type population")
    same([t.atom_type for t in coverage.types], sorted(counts), "unique ordered types")
    decisions = item["decisions"]
    check(isinstance(decisions, list) and len(decisions) == reviews, "receipt count")
    drafts = []
    scopes = {}
    legacy = {}
    reviewed = {}
    required: Counter[str] = Counter()
    for t in coverage.types:
        check(counts[t.atom_type] == t.count, "type count")
        status = _type_status(t, coverage)
        key = t.atom_type
        evidence = (status, t.definitions)
        check(known.setdefault(key, evidence) == evidence, "type sources across scopes")
        if status == "review_required":
            draft = ElementReviewDraft(
                atom_type=key, evidence=tuple(_citation(d) for d in t.definitions)
            )
            scopes[key] = review_scope(binding, dict(counts), definitions, draft)
            legacy[key] = review_scope(
                old_binding, dict(counts), definitions, draft, legacy=True
            )
            if t.status == "reviewed":
                status = "reviewed"
                reviewed[key] = t.element
            else:
                drafts.append(draft)
        check(
            status == t.status
            and (t.element is not None) == (status in ("direct", "reviewed")),
            "type status",
        )
        if not t.element:
            required["chemistry." + status] += 1
    check(tuple(drafts) == coverage.drafts, "draft citations")
    historical = bool(legacy) and legacy == item["review_scopes"]
    same(item["review_scopes"], legacy if historical else scopes, "review scopes")
    assignments = {}
    for row in decisions:
        decision = (
            HistoricalReview.model_validate(row)
            if historical
            else ProjectionReview.model_validate(row)
        )
        key = decision.atom_type
        check(
            key not in assignments
            and key in reviewed
            and decision.scope_sha256 == item["review_scopes"][key],
            "review scope",
        )
        assignments[key] = decision.element
    same(assignments, reviewed, "reviewed assignments")
    issues = Counter(i.code for i in coverage.issues)
    check(
        required <= issues
        and all(
            code in {"chemistry.malformed", "chemistry.invalid_source"}
            for code in issues - required
        ),
        "chemistry issues",
    )
    same(
        sum(t.count for t in coverage.types if t.element),
        item["covered_atoms"],
        "element coverage",
    )
    same(
        coverage.verified,
        bool(counts) and not issues and not required,
        "element status",
    )


def _terms(p: Data, mapping: list[int], n: int) -> None:
    widths = {**_TERM_WIDTHS, "NNB": 2}
    selected = set(mapping)
    check(
        "NBOND" in p["terms"] and p["terms"].keys() == p["scope"].keys(),
        "term sections",
    )
    for section, rows in p["terms"].items():
        scope = p["scope"][section]
        fields(scope, "selected crossing outside crossing_source_examples truncated")
        check(
            isinstance(rows, list) and bool(re.fullmatch("[A-Z][A-Z0-9_]*", section)),
            "term section",
        )
        same(scope["selected"], len(rows), "induced count")
        cuts, outside = scope["crossing"], scope["outside"]
        examples = scope["crossing_source_examples"]
        check(
            index(cuts)
            and index(outside)
            and isinstance(examples, list)
            and len(examples) == min(cuts, DETAILS)
            and (section in widths or not (cuts or outside or rows))
            and (len(mapping) < n or not (cuts or outside)),
            "term scope",
        )
        same(scope["truncated"], cuts > DETAILS, "cut truncation")
        for group, limit in ((rows, len(mapping)), (examples, n)):
            for row in group:
                check(
                    isinstance(row, list)
                    and len(row) == widths[section]
                    and all(index(i) and i < limit for i in row),
                    "term width or index",
                )
                if group is examples:
                    check(
                        0 < sum(i in selected for i in row) < len(row),
                        "crossing example",
                    )
                if section == "NNB":
                    check(row[0] != row[1], "exclusion pair")


def _atoms(p: Data, psf: Data, m: list[int], known: Data) -> list[int]:
    n = psf["atom_count"]
    atoms = p["atoms"]
    check(isinstance(atoms, list) and len(atoms) == len(m), "atom roster")
    labels: dict[tuple[str, int, str], set[int]] = defaultdict(set)
    residues: dict[int, tuple[Any, ...]] = {}
    bad = []
    for slot, (a, i) in enumerate(zip(atoms, m, strict=True)):
        fields(
            a,
            "source_index serial segment chain residue_index residue_id insertion "
            "residue_name name atom_type charge_e mass_Da move protein",
        )
        same([a["source_index"], a["serial"]], [i, i + 1], "atom indices")
        r = a["residue_index"]
        check(
            index(r)
            and r <= i
            and a["chain"] is None
            and type(a["protein"]) is bool
            and (a["move"] is None or type(a["move"]) is int)
            and all(
                _text(a[k]) for k in ("segment", "residue_name", "name", "atom_type")
            )
            and bool(re.fullmatch("[+-]?[0-9]+", a["residue_id"]))
            and bool(re.fullmatch("[a-zA-Z]?", a["insertion"])),
            "atom identity",
        )
        _decimal(a["charge_e"])
        if _decimal(a["mass_Da"]) <= 0:
            bad.append(slot)
        check(a["mass_Da"] in psf["masses_Da"][a["atom_type"]], "PSF mass")
        label = (a["segment"], int(a["residue_id"]), a["insertion"])
        labels[label].add(r)
        identity = (label, a["residue_name"], a["protein"])
        check(residues.setdefault(r, identity) == identity, "residue identity")
        check(known.setdefault(str(i), a) == a, "atom identity across proposals")
    partial = p["partial_residue_indices"]
    check(
        isinstance(partial, list)
        and all(index(i) and i in residues for i in partial)
        and sorted(set(partial)) == partial
        and len(partial) <= n - len(m),
        "partial residues",
    )
    check(isinstance(p["ambiguous_residues"], list), "ambiguous groups")
    seen: set[int] = set()
    for ids in p["ambiguous_residues"]:
        check(
            isinstance(ids, list)
            and len(ids) > 1
            and all(index(i) and i < n for i in ids)
            and sorted(set(ids)) == ids
            and not seen.intersection(ids),
            "ambiguous residues",
        )
        involved = set(ids).intersection(residues)
        check(
            bool(involved) and involved == labels[residues[min(involved)][0]],
            "ambiguous labels",
        )
        seen.update(ids)
    check(
        all(len(ids) == 1 or ids <= seen for ids in labels.values()),
        "missing ambiguity",
    )
    same(p["duplicate_names"], duplicate_names(atoms), "duplicate names")
    return bad


def _candidate(
    c: Data,
    proposal: Candidate,
    psf: Data,
    sources: dict[str, SourceIdentity],
    definitions: tuple[SourceIdentity, ...],
    known: Data,
    atoms: Data,
) -> None:
    same(c["name"], proposal.name, "candidate name")
    if "issue" in c:
        fields(c, "name issue", "origin rule base")
        check(_text(c["issue"]), "candidate failure")
        if set(c) == {"name", "issue"}:
            check(bool(proposal.ordered_list), "missing selection")
            return
    else:
        fields(
            c,
            "name rule origin base mapping map_sha256 projection topology_sha256 "
            "selected outside unresolved_types selected_conflicts "
            "nonpositive_mass_slots positive_mass_count",
        )
    if proposal.ordered_list:
        check(
            c["rule"] == "supplied"
            and _text(c["origin"])
            and index(c["base"])
            and c["base"] <= 1,
            "ordered list",
        )
    else:
        same(
            [c["rule"], c["base"], c["origin"]],
            ["protein", 0, psf["selection"]],
            "rule",
        )
    if "issue" in c:
        return
    m, p = c["mapping"], c["projection"]
    check(
        isinstance(m, list)
        and bool(m)
        and len(set(m)) == len(m)
        and all(index(i) and i < psf["atom_count"] for i in m),
        "indices",
    )
    same(c["map_sha256"], digest([sources["psf"].sha256, m]), "map")
    same(c["topology_sha256"], digest(p), "topology")
    fields(
        p,
        "atoms terms scope partial_residue_indices ambiguous_residues "
        "duplicate_names rejected",
    )
    bad = _atoms(p, psf, m, atoms)
    _terms(p, m, psf["atom_count"])
    same(p["rejected"], projection_blockers(p), "projection blockers")
    if not proposal.ordered_list:
        check(
            m == sorted(m)
            and len(m) == psf["protein_count"]
            and all(a["protein"] for a in p["atoms"]),
            "protein map",
        )
    same(c["nonpositive_mass_slots"], bad, "mass slots")
    same(c["positive_mass_count"], len(m) - len(bad), "mass coverage")
    total: Counter[str] = Counter(psf["used_type_counts"])
    selected = Counter(a["atom_type"] for a in p["atoms"])
    check(selected <= total, "selected population")
    binding = projection_binding(
        c, sources["psf"], sources.get("list/" + proposal.name)
    )
    for role, counts, reviews in (
        ("selected", selected, len(proposal.reviews)),
        ("outside", total - selected, 0),
    ):
        _chemistry(
            c[role],
            counts,
            sources["psf"],
            definitions,
            binding,
            c["map_sha256"],
            reviews,
            known,
        )
    for k, v in chemistry_flags(c["selected"]).items():
        same(c[k], v, "chemistry blockers")


def _psf(psf: Data, request: DiagnosticRequest) -> None:
    if "issue" in psf:
        fields(psf, "issue")
        check(
            _text(psf["issue"])
            and (psf["issue"] == "no PSF supplied") == (request.psf is None),
            "PSF issue",
        )
        return
    fields(psf, "atom_count protein_count used_type_counts masses_Da group selection")
    n = psf["atom_count"]
    check(
        bool(request.psf)
        and index(n)
        and n > 0
        and index(psf["protein_count"])
        and psf["protein_count"] <= n
        and psf["group"] in ("empty or absent", "single zero triple [1,0]")
        and psf["selection"] == "MDAnalysis protein, sorted=True, to_guess=()",
        "PSF header",
    )
    counts = psf["used_type_counts"]
    check(
        counts.keys() == psf["masses_Da"].keys()
        and all(_text(k) and index(v) and v for k, v in counts.items())
        and sum(counts.values()) == n,
        "PSF population",
    )
    for key, masses in psf["masses_Da"].items():
        check(
            isinstance(masses, list)
            and 0 < len(masses) <= counts[key]
            and sorted(set(masses)) == masses,
            "PSF masses",
        )
        for value in masses:
            _decimal(value)


def check_record(record: Data) -> None:
    fields(record, "sha256 evidence")
    data = record["evidence"]
    check(record["sha256"] == digest(data), "digest")
    fields(
        data,
        "schema_version request software sources psf candidates comparisons "
        "profile profile_sha256 files continuity limitations outcome execution",
    )
    check(data["schema_version"] == SCHEMA and data["execution"] == "blocked", "schema")
    same(data["limitations"], LIMITS, "limitations")
    same(data["profile"], PROFILE, "profile")
    same(data["profile_sha256"], digest(PROFILE), "profile identity")
    software = data["software"]
    fields(software, "mania implementation_sha256 MDAnalysis numpy python")
    check(
        bool(re.fullmatch("[0-9a-f]{64}", software["implementation_sha256"]))
        and all(
            re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+[a-zA-Z0-9.+_-]*", software[k])
            for k in ("mania", "MDAnalysis", "python", "numpy")
        ),
        "software",
    )
    request = DiagnosticRequest.model_validate_json(json.dumps(data["request"]))
    same(request.model_dump(mode="json"), data["request"], "request")
    check(set(data["sources"]) - {"request"} == set(request.files()), "source roles")
    sources = {k: SourceIdentity.model_validate(v) for k, v in data["sources"].items()}
    check(
        len({s.path for s in sources.values()}) == len(sources)
        and all(Path(s.path).is_absolute() for s in sources.values()),
        "source paths",
    )
    for role, token in request.files().items():
        target = Path(sources[role].path)
        if "request" in sources:
            check(
                target == Path(sources["request"].path).parent / token, "request path"
            )
        else:
            supplied = Path(token)
            check(
                target == supplied
                if supplied.is_absolute()
                else target.parts[-len(supplied.parts) :] == supplied.parts,
                "request token",
            )
    psf = data["psf"]
    _psf(psf, request)
    definitions = tuple(
        sources[f"definition/{i}"] for i in range(len(request.definitions))
    )
    candidates = data["candidates"]
    check(isinstance(candidates, list) and isinstance(data["files"], list), "rosters")
    known: Data = {}
    atoms: Data = {}
    proposals = () if "issue" in psf else request.proposals
    projections: dict[str, str] = {}
    totals = None
    for c, proposal in zip(candidates, proposals, strict=True):
        _candidate(c, proposal, psf, sources, definitions, known, atoms)
        if "projection" in c:
            # Both digests have been checked. Proposal provenance and reviews
            # can differ even when the PSF and ordered mapping coincide.
            topology = c["topology_sha256"]
            check(
                projections.setdefault(c["map_sha256"], topology) == topology,
                "projection for identical ordered map",
            )
            current = {
                k: v["selected"] + v["crossing"] + v["outside"]
                for k, v in c["projection"]["scope"].items()
            }
            if totals is not None:
                same(current, totals, "source sections across projections")
            totals = current
    same(data["comparisons"], differences(candidates), "comparisons")
    groups: dict[int, tuple[int, float]] = {}
    distances: dict[tuple[int, int], float] = {}
    raw_rows: dict[tuple[str, int, str], list[Any]] = {}
    for r, f in zip(request.replicas, data["files"], strict=True):
        same(f["replica"], r.name, "replica")
        if "shape" not in f:
            fields(f, "replica failure frames coverage")
            check(
                _text(f["failure"])
                and len(f["failure"]) <= 512
                and f["frames"] == []
                and f["coverage"] == "incomplete",
                "failure",
            )
            continue
        fields(
            f,
            "shape replica unit psf_count_match byte_order delta_raw_hex "
            "periodic requested checkpoint frames tests coverage draft",
            "failure",
        )
        n, slots, dim = f["shape"]
        check(
            index(n)
            and n > 0
            and index(slots)
            and slots > 0
            and index(dim)
            and dim == 3
            and f["unit"] == "angstrom"
            and f["byte_order"] in ("<", ">")
            and bool(re.fullmatch("[a-f0-9]{8}", f["delta_raw_hex"]))
            and isinstance(f["tests"], list)
            and isinstance(f["frames"], list),
            "shape",
        )
        same(
            f["psf_count_match"],
            slots == psf["atom_count"] if "atom_count" in psf else None,
            "PSF/DCD sizes",
        )
        valid = check_frames(r, f, groups, distances)
        same(f["coverage"], _coverage(f), "coverage")
        check_checkpoint(r, f, sources, psf.get("atom_count"), valid)
        group_at = {row["file_index"]: row["coordinate_group"] for row in f["frames"]}
        for c, state in zip(candidates, f["tests"], strict=True):
            check_geometry(c, state, f, valid)
            # Equal XYZ and the same projection fix the raw counts and extrema.
            # Cell sensitivity, checkpoint links and bounded examples can differ.
            for kind, rows in state.get("frames", {}).items():
                for row in rows:
                    key = (c["map_sha256"], group_at[row[0]], kind)
                    prior = raw_rows.setdefault(key, row)
                    check(
                        prior is row or prior[1:] == row[1:],
                        "raw geometry for equal coordinates",
                    )
            same(state["decision"], _decision(c, state, f), "decision")
        same(f["draft"], _draft(f, candidates, data["comparisons"]), "draft")
    same(data["continuity"], continuity(data["files"]), "continuity")
    same(
        data["outcome"],
        "incomplete"
        if any(f["coverage"] == "incomplete" for f in data["files"])
        else "diagnosed",
        "outcome",
    )
