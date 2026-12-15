"""Reversible PSF projections and map-scoped chemistry, never export proofs."""

from __future__ import annotations

import os
from collections import Counter, defaultdict
from decimal import Decimal
from itertools import combinations
from pathlib import Path
from string import ascii_letters
from typing import Any

from mania.preprocessing.namd_authority import (
    ElementReviewDraft,
    ReviewedAssignment,
    SourceIdentity,
    _chemistry_entries,
    _ChemistryEvidence,
)
from mania.preprocessing.namd_derived import (
    _PSF,
    _psf_sections,
    _validated_psf,
)
from mania.preprocessing.namd_diagnostic_models import (
    DiagnosticRequest,
    OrderedList,
    ProjectionReview,
    load,
)
from mania.preprocessing.namd_native_sources import digest
from mania.preprocessing.scientific_runtime import require_mdanalysis

Data = dict[str, Any]


def _source(path: Path) -> tuple[_PSF, list[int], str]:
    sections = _psf_sections(path)
    group = "empty or absent"
    if "NGRP" in sections:
        counts, rows = sections["NGRP"]
        if counts == [1, 0] and [s for row in rows for s in row.split()] == ["0"] * 3:
            # One zero-origin default group, no internal boundaries or NST2.
            group = "single zero triple [1,0]"
            del sections["NGRP"]
        elif counts not in ([0], [0, 0]) or rows:
            raise ValueError("Unsupported material PSF section NGRP")
    psf, topology = _validated_psf(path, sections)
    md = require_mdanalysis()
    universe = md.Universe(topology, to_guess=())
    protein = universe.select_atoms("protein", sorted=True).indices.tolist()
    return psf, protein, group


def _identity(psf: _PSF, i: int, protein: set[int]) -> Data:
    a = psf.atoms[i]
    number = a.residue.rstrip(ascii_letters)
    return dict(
        source_index=i,
        serial=i + 1,
        segment=a.segment,
        chain=None,
        residue_index=psf.residues[i],
        residue_id=number,
        insertion=a.residue[len(number) :],
        residue_name=a.residue_name,
        name=a.name,
        atom_type=a.atom_type,
        charge_e=str(a.charge),
        mass_Da=str(a.mass),
        move=a.move,
        protein=i in protein,
    )


def duplicate_names(atoms: list[Data]) -> list[list[Any]]:
    names = Counter((a["residue_index"], a["name"]) for a in atoms)
    return [list(k) for k, n in names.items() if n > 1]


def projection_blockers(projection: Data) -> list[str]:
    reasons = []
    if projection["partial_residue_indices"]:
        reasons.append("partial residue")
    if projection["ambiguous_residues"] or projection["duplicate_names"]:
        reasons.append("ambiguous atom or residue identity")
    for key, rows in projection["terms"].items():
        if key in {"NBOND", "NTHETA"} and any(len(set(t)) != len(t) for t in rows):
            reasons.append(f"degenerate {key} topology")
        if projection["scope"][key]["crossing"]:
            reasons.append(f"crossing {key}")
    return sorted(reasons)


def chemistry_flags(selected: Data) -> Data:
    issues = [t for t in selected["coverage"]["types"] if not t["element"]]
    conflicts = {"malformed", "unsupported", "conflicting", "invalid_review"}
    return dict(
        unresolved_types=[t["atom_type"] for t in issues],
        selected_conflicts=sorted(
            t["atom_type"] for t in issues if t["status"] in conflicts
        ),
    )


def _projection(psf: _PSF, mapping: list[int], protein: set[int]) -> Data:
    inverse = {i: j for j, i in enumerate(mapping)}
    if (
        not mapping
        or len(inverse) != len(mapping)
        or min(mapping) < 0
        or max(mapping) >= len(psf.atoms)
    ):
        raise ValueError("Need distinct in-range source indices, one per slot")
    selected = [_identity(psf, i, protein) for i in mapping]
    members = Counter(psf.residues)
    used = Counter(a["residue_index"] for a in selected)
    partial = sorted(r for r in used if members[r] != used[r])
    residues: dict[tuple[str, int, str], set[int]] = defaultdict(set)
    for a in selected:
        residues[a["segment"], int(a["residue_id"]), a["insertion"]].add(
            a["residue_index"]
        )
    # Detect a second, disjoint occurrence even outside the proposed map.
    for i, atom in enumerate(psf.atoms):
        number = atom.residue.rstrip(ascii_letters)
        label = atom.segment, int(number), atom.residue[len(number) :]
        if label in residues:
            residues[label].add(psf.residues[i])
    ambiguous = [sorted(ids) for ids in residues.values() if len(ids) > 1]
    terms: Data = {}
    scope: Data = {}
    for key, rows in psf.terms.items():
        local = []
        crossing: list[list[int]] = []
        cuts = 0
        for row in rows:
            count = sum(i in inverse for i in row)
            if count == len(row):
                slots = [inverse[i] for i in row]
                if [mapping[j] for j in slots] != list(row):
                    raise ValueError(f"Lost {key} term in projection")
                local.append(slots)
            elif count:
                cuts += 1
                if len(crossing) < 16:
                    crossing.append(list(row))
        terms[key] = local
        scope[key] = dict(
            selected=len(local),
            crossing=cuts,
            outside=len(rows) - cuts - len(local),
            crossing_source_examples=crossing,
            truncated=cuts > 16,
        )
    projection: Data = dict(
        atoms=selected,
        terms=terms,
        scope=scope,
        partial_residue_indices=partial,
        ambiguous_residues=ambiguous,
        duplicate_names=duplicate_names(selected),
    )
    projection["rejected"] = projection_blockers(projection)
    return projection


def projection_binding(
    c: Data, psf: SourceIdentity, order: SourceIdentity | None
) -> str:
    return digest(
        [
            psf.model_dump(),
            c["name"],
            c["rule"],
            c["origin"],
            c["base"],
            order.model_dump() if order else None,
            c["map_sha256"],
            c["topology_sha256"],
        ]
    )


def review_scope(
    binding: str,
    counts: dict[str, int],
    sources: tuple[SourceIdentity, ...],
    draft: ElementReviewDraft,
    *,
    legacy: bool = False,
) -> str:
    domain = "mania.projected_review.v1" if legacy else "mania.projected_review.v2"
    return digest(
        [domain, binding, counts, [s.model_dump() for s in sources], draft.model_dump()]
    )


def _chemistry(
    psf: SourceIdentity,
    counts: dict[str, int],
    sources: tuple[SourceIdentity, ...],
    reviews: list[ProjectionReview],
    binding: str,
) -> Data:
    root = (
        Path(os.path.commonpath([Path(s.path).parent for s in sources]))
        if sources
        else Path(psf.path).parent
    )
    evidence = _ChemistryEvidence(psf=psf, counts=counts, sources=sources)
    _chemistry_entries(
        evidence, root, {}, None, set(), reconcile_masses=True, projected=True
    )
    drafts = {d.atom_type: d for d in evidence.drafts}
    scopes = {
        k: review_scope(binding, counts, sources, draft) for k, draft in drafts.items()
    }
    assignments: dict[str, ReviewedAssignment] = {}
    for review in reviews:
        key = review.atom_type
        if key in assignments or scopes.get(key) != review.scope_sha256:
            raise ValueError(
                f"Duplicate, stale or out-of-scope projection review: {key}"
            )
        assignments[key] = ReviewedAssignment(
            atom_type=key,
            element=review.element,
            status="accepted",
            rationale=review.rationale,
            evidence=drafts[key].evidence,
        )
    if assignments:
        evidence = _ChemistryEvidence(psf=psf, counts=counts, sources=sources)
        _chemistry_entries(
            evidence,
            root,
            assignments,
            None,
            set(),
            reconcile_masses=True,
            projected=True,
        )
    report = evidence.report()
    coverage = report.model_dump(mode="json")
    for issue in coverage["issues"]:
        if issue["code"] == "chemistry.review_required":
            issue["action"] = "Reopen the original request for a projected v2 review."
    return dict(
        coverage=coverage,
        review_scopes=scopes,
        decisions=[r.model_dump() for r in reviews],
        covered_atoms=sum(t.count for t in report.types if t.element),
    )


def project(
    request: DiagnosticRequest,
    paths: dict[str, Path],
    sources: dict[str, SourceIdentity],
) -> tuple[Data, list[Data]]:
    if not request.psf:
        return {"issue": "no PSF supplied"}, []
    try:
        psf, protein, group = _source(paths["psf"])
    except (ValueError, TypeError, IndexError, KeyError, OSError, OverflowError) as exc:
        return {"issue": str(exc)[:512]}, []
    population = Counter(a.atom_type for a in psf.atoms)
    mass_by_type: dict[str, set[str]] = defaultdict(set)
    for atom in psf.atoms:
        mass_by_type[atom.atom_type].add(str(atom.mass))
    info = dict(
        atom_count=len(psf.atoms),
        protein_count=len(protein),
        used_type_counts=dict(population),
        group=group,
        masses_Da={k: sorted(v) for k, v in mass_by_type.items()},
        selection="MDAnalysis protein, sorted=True, to_guess=()",
    )
    definitions = tuple(
        sources[f"definition/{i}"] for i in range(len(request.definitions))
    )
    result = []
    protein_set = set(protein)
    for candidate in request.proposals:
        entry: Data = {"name": candidate.name}
        result.append(entry)
        try:
            if candidate.ordered_list:
                order = load(paths[f"list/{candidate.name}"], OrderedList)
                mapping = [i - order.base for i in order.indices]
                entry.update(rule="supplied", base=order.base, origin=order.origin)
            else:
                mapping = protein
                entry.update(rule="protein", base=0, origin=info["selection"])
            projection = _projection(psf, mapping, protein_set)
        except ValueError as exc:
            entry["issue"] = str(exc)[:512]
            continue
        key = digest([sources["psf"].sha256, mapping])
        entry.update(
            mapping=mapping,
            map_sha256=key,
            projection=projection,
            topology_sha256=digest(projection),
        )
        counts = Counter(a["atom_type"] for a in projection["atoms"])
        reviews = [
            load(paths[f"review/{candidate.name}/{j}"], ProjectionReview)
            for j in range(len(candidate.reviews))
        ]
        binding = projection_binding(
            entry, sources["psf"], sources.get(f"list/{candidate.name}")
        )
        selected = _chemistry(
            sources["psf"], dict(counts), definitions, reviews, binding
        )
        outside = _chemistry(
            sources["psf"], dict(population - counts), definitions, [], binding
        )
        bad_mass = [
            i for i, a in enumerate(projection["atoms"]) if Decimal(a["mass_Da"]) <= 0
        ]
        entry.update(
            selected=selected,
            outside=outside,
            **chemistry_flags(selected),
            nonpositive_mass_slots=bad_mass,
            positive_mass_count=len(mapping) - len(bad_mass),
        )
    return info, result


def differences(candidates: list[Data]) -> list[Data]:
    results = []
    for a, b in combinations((c for c in candidates if "mapping" in c), 2):
        x, y = a["mapping"], b["mapping"]
        p, q = a["projection"], b["projection"]
        n = max(len(x), len(y))

        def atom(item: Data, i: int) -> Data:
            return item["atoms"][i] if i < len(item["atoms"]) else {}

        slots = [i for i in range(n) if atom(p, i) != atom(q, i)]

        def changed(
            field: str, slots: list[int] = slots, p: Data = p, q: Data = q
        ) -> list[int]:
            return [i for i in slots if atom(p, i).get(field) != atom(q, i).get(field)]

        terms = {}
        for k in p["terms"]:
            affected = {}
            for c, projection in ((a, p), (b, q)):
                changed_slots = set(slots)
                affected[c["name"]] = [
                    j
                    for j, t in enumerate(projection["terms"][k])
                    if changed_slots.intersection(t)
                ]
            terms[k] = affected
        results.append(
            dict(
                left=a["name"],
                right=b["name"],
                same_members=set(x) == set(y),
                same_order=x == y,
                first_slot=slots[0] if slots else None,
                only_left=sorted(set(x) - set(y)),
                only_right=sorted(set(y) - set(x)),
                slots=slots,
                first=([atom(p, slots[0]), atom(q, slots[0])] if slots else None),
                residue_slots=changed("residue_index"),
                segment_slots=changed("segment"),
                chain="unavailable in PSF",
                protein_slots=[
                    i
                    for i in slots
                    if atom(p, i).get("protein") or atom(q, i).get("protein")
                ],
                protein_membership_changes=changed("protein"),
                terms=terms,
            )
        )
    return results
