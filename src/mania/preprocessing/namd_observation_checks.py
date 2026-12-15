"""Offline invariants for decoded frame, checkpoint and geometry observations."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np

from mania.preprocessing.namd_authority import SourceIdentity
from mania.preprocessing.namd_diagnostic_models import Replica, SnapshotLink
from mania.preprocessing.namd_geometry import (
    CLASSES,
    DETAILS,
    PROFILE,
    Data,
    _norm,
    cell_evidence,
    classify,
    roster,
)
from mania.preprocessing.namd_native_sources import digest
from mania.preprocessing.namd_slots import (
    _format,
    _inventory,
    _link_issue,
    point_result,
)


def check(ok: bool, what: str) -> None:
    if not ok:
        raise ValueError(f"Inconsistent diagnostic {what}")


def same(x: object, y: object, label: str) -> None:
    check(digest(x) == digest(y), label)


def fields(obj: Data, names: str, optional: str = "") -> None:
    required = set(names.split())
    check(
        isinstance(obj, dict)
        and required <= obj.keys() <= required | set(optional.split()),
        "fields",
    )


def index(i: Any) -> bool:
    return type(i) is int and i >= 0


def number(x: Any, low: float = 0, high: float = math.inf) -> bool:
    return type(x) in (float, int) and math.isfinite(x) and low <= x <= high


def check_checkpoint(
    r: Replica,
    f: Data,
    sources: dict[str, SourceIdentity],
    natoms: int | None,
    valid: list[int],
) -> None:
    """Check a single inventory, then every verdict against that inventory."""
    point = f["checkpoint"]
    n, slots, _ = f["shape"]
    inventory = _inventory(r)
    linked = False
    observed = False
    if r.coordinates:
        source = sources[f"coordinates/{r.name}"]
        if Path(source.path).suffix.lower() != ".coor":
            reason = "Require explicit NAMD binary .coor coordinates"
        elif "atom_count" not in point:
            reason = "Wrong length, invalid count or ambiguous byte order"
        else:
            count = point["atom_count"]
            check(
                index(count)
                and 0 < count < 2**31
                and source.size_bytes == 4 + 24 * count
                and point["byte_order"] in ("<", ">"),
                "coordinate extent",
            )
            check(
                count != int.from_bytes(count.to_bytes(4, "big"), "little"),
                "ambiguous byte order",
            )
            inventory.update(_format(count, point["byte_order"]))
            if count != natoms:
                reason = "Full PSF count unavailable or incompatible"
            elif point["reason"] == "Nonfinite or unrepresentable .coor value":
                reason = point["reason"]
            elif not r.link:
                reason = "Missing independent point link"
            elif "link" not in point:
                reason = "Invalid point link"
                # Historical validation errors carried bounded parser diagnostics.
                if point["reason"] not in (
                    reason,
                    "linked point only",
                    "see individual comparisons",
                    "linked frame untested",
                ):
                    check(
                        isinstance(point["reason"], str)
                        and 0 < len(point["reason"].strip()) <= 512,
                        "invalid link reason",
                    )
                    reason = point["reason"]
            else:
                link = SnapshotLink.model_validate(point["link"])
                inventory["link"] = link.model_dump()
                issue = _link_issue(r, link, sources, n)
                linked = issue is None
                observed = linked and link.file_index in valid
                reason = issue or "linked frame untested"
        inventory["reason"] = reason
    expected = (
        dict(inventory, status="linked", reason="see individual comparisons")
        if linked
        else inventory
    )
    same(point, expected, "checkpoint inventory")
    for state in f["tests"]:
        if "issue" in state:
            continue
        actual = state["point"]
        expected = inventory.copy()
        if observed:
            different, first, maximum = (
                actual[k] for k in ("different_slots", "first_slot", "max_component_A")
            )
            check(
                index(different)
                and different <= slots
                and number(maximum)
                and (maximum > 0) == bool(different),
                "point difference",
            )
            if different:
                check(index(first) and first <= slots - different, "first slot")
            else:
                check(first is None, "matching point")
            expected.update(point_result(different, first, maximum))
        same(actual, expected, "point comparison")


NONFINITE = {"nan", "inf", "-inf"}


def check_frames(
    r: Replica,
    f: Data,
    groups: dict[int, tuple[int, float]],
    distances: dict[tuple[int, int], float],
) -> list[int]:
    n, slots, _ = f["shape"]
    rows = f["frames"]
    expected = f["requested"]
    if r.frames == "all":
        check(
            isinstance(expected, list)
            and len(expected) == n
            and all(index(i) and i == j for j, i in enumerate(expected)),
            "full selector",
        )
    else:
        same(expected, r.frames, "sparse selector")
    same([row["file_index"] for row in rows], expected[: len(rows)], "actual frames")
    check(
        max(expected) < n
        and len(rows) <= len(expected)
        and ("failure" in f) == (len(rows) < len(expected)),
        "read extent",
    )
    if "failure" in f:
        check(
            f["failure"].startswith(f"file index {expected[len(rows)]}: "),
            "read failure",
        )
    valid: dict[int, int] = {}
    for row in rows:
        fields(
            row,
            "file_index finite_components spread_A cell coordinate_group "
            "max_displacement_A jump",
            "nonfinite_examples",
        )
        raw = row["cell"]["raw"]
        same(raw is not None, f["periodic"], "periodic records")
        if raw is not None:
            check(
                isinstance(raw, list)
                and len(raw) == 6
                and all(number(x, -math.inf) or x in NONFINITE for x in raw),
                "cell values",
            )
        same(
            row["cell"],
            cell_evidence(
                None if raw is None else np.asarray(raw, dtype=float), r.trusted_cell
            ),
            "cell interpretation",
        )
        finite = row["finite_components"]
        check(index(finite) and finite <= 3 * slots, "finite component count")
        g, spread = row["coordinate_group"], row["spread_A"]
        missing = 3 * slots - finite
        if missing:
            examples = row["nonfinite_examples"]
            check(
                spread is None
                and g is None
                and isinstance(examples, list)
                and len(examples) == min(missing, DETAILS),
                "missing components",
            )
            last = -1
            for i, j, token in examples:
                check(
                    index(i)
                    and i < slots
                    and index(j)
                    and j < 3
                    and 3 * i + j > last
                    and token in NONFINITE,
                    "nonfinite example",
                )
                last = 3 * i + j
            check(3 * slots - last - 1 >= missing - len(examples), "component order")
        else:
            check(
                "nonfinite_examples" not in row
                and number(spread)
                and index(g)
                and 0 < g <= len(groups) + 1,
                "equality group",
            )
            check(
                groups.setdefault(g, (slots, spread)) == (slots, spread),
                "group identity",
            )
            valid[row["file_index"]] = g
    for row in rows:
        i = row["file_index"]
        distance = row["max_displacement_A"]
        if i in valid and i - 1 in valid:
            pair = tuple(sorted([valid[i - 1], valid[i]]))
            key = (pair[0], pair[1])
            check(
                number(distance)
                and (distance == 0) == (key[0] == key[1])
                and distances.setdefault(key, distance) == distance,
                "adjacent displacement",
            )
            same(row["jump"], distance > PROFILE["jump_A"], "jump")
        else:
            check(distance is None and row["jump"] is None, "unsupported displacement")
    return list(valid)


def _domain(key: str, v: Any) -> bool:
    if key == "handedness":
        return number(v, -1, 1)
    if key in ("bond", "peptide"):
        return number(v)
    return number(v, 0, 180)


def _distribution(key: str, row: list[Any], examples: list[tuple[int, Data]]) -> None:
    """Reserve occurrences for known extrema and examples, then test feasibility."""
    counts = row[1:5]
    low, high = row[5:]
    distance = key in ("bond", "peptide")
    if distance:
        check(not counts[1] and not counts[3], "distance categories")
    if low is None or high is None:
        check(
            low is high is None
            and not any(counts[:3])
            and all(e["value"] is None for _, e in examples),
            "undefined extrema",
        )
        return
    check(_domain(key, low) and _domain(key, high) and low <= high, "extrema range")
    # These are classification breakpoints, not additional measurements.
    if distance:
        interior = PROFILE[key + "_A"]
    elif key == "angle":
        interior = PROFILE["angle_deg"]
    elif key == "omega":
        interior = [PROFILE["planarity_deg"], 90, 180 - PROFILE["planarity_deg"]]
    else:
        interior = [
            -PROFILE["signed_volume_fraction"],
            PROFILE["signed_volume_fraction"],
        ]
    probes = [low, high, *(v for v in interior if low <= v <= high)]
    values = [e["value"] for _, e in examples]
    for v in values:
        check(
            (v is None and not distance) or (_domain(key, v) and low <= v <= high),
            "counterexample range",
        )
    codes = classify(key, np.asarray(probes + values, dtype=float)).tolist()
    possible = set(codes[: len(probes)])
    if not distance:
        possible.add(3)  # undefined vectors do not participate in finite extrema
    check(
        all(not count or j in possible for j, count in enumerate(counts)),
        "impossible classification",
    )
    required = Counter(codes[len(probes) :])
    for (severity, _), code in zip(examples, codes[len(probes) :], strict=True):
        check(code == severity, "counterexample classification")
    for v, category in {low: codes[0], high: codes[1]}.items():
        if v not in values:
            required[category] += 1
    check(all(required[j] <= count for j, count in enumerate(counts)), "extreme counts")


def _sensitivity(
    key: str, cell: Data, total: int, bad: int | None, events: list[tuple[int, Data]]
) -> None:
    lengths = cell["lengths_A"]
    if lengths is None:
        check(
            bad is None and all(e["mic_A"] is None for _, e in events),
            "unavailable MIC",
        )
        return
    check(index(bad) and bad is not None and bad <= total, "MIC count")
    assert bad is not None
    with np.errstate(over="ignore"):
        upper = float(_norm(np.array([lengths], dtype=float) / 2)[0])
    measured = []
    for _, e in events:
        mic = e["mic_A"]
        check(
            number(mic)
            and mic <= min(e["value"], upper)
            and (e["value"] > min(lengths) / 2 or mic == e["value"]),
            "MIC distance",
        )
        measured.append(mic)
    visible = int((classify(key, np.asarray(measured, dtype=float)) == 2).sum())
    check(visible <= bad <= visible + total - len(events), "MIC examples")


def check_geometry(c: Data, state: Data, file: Data, valid: list[int]) -> None:
    same(state["name"], c["name"], "candidate roster")
    if "issue" in c or len(c["mapping"]) != file["shape"][1]:
        fields(state, "name issue decision")
        same(state["issue"], c.get("issue", "slot count mismatch"), "map rejection")
        return
    fields(state, "name roster frames sensitivity examples point decision")
    tables, scope = roster(c["projection"])
    same(state["roster"], scope, "check roster")
    fields(state["frames"], " ".join(CLASSES))
    fields(state["examples"], " ".join(CLASSES))
    fields(state["sensitivity"], "bond peptide")
    cells = {r["file_index"]: r["cell"] for r in file["frames"]}
    for key in CLASSES:
        size = len(tables[key])
        rows = state["frames"][key]
        check(isinstance(rows, list), "geometry rows")
        same([row[0] for row in rows], valid if size else [], "tested file indices")
        distance = key in ("bond", "peptide")
        details = state["examples"][key]
        fields(details, "warning contradiction indeterminate")
        by_frame: dict[int, list[tuple[int, Data]]] = defaultdict(list)
        for row in rows:
            check(
                isinstance(row, list)
                and len(row) == 7
                and all(index(n) for n in row[1:5])
                and sum(row[1:5]) == size,
                "geometry totals",
            )
        positions: dict[tuple[int, ...], list[int]] = defaultdict(list)
        for j, t in enumerate(tables[key]):
            positions[tuple(t)].append(j)
        for severity, label in enumerate(
            ("warning", "contradiction", "indeterminate"), 1
        ):
            events = details[label]
            check(isinstance(events, list), "examples")
            expected: list[int] = []
            for row in rows:
                expected.extend(
                    [row[0]] * min(DETAILS - len(expected), row[severity + 1])
                )
                if len(expected) == DETAILS:
                    break
            same([e["file_index"] for e in events], expected, "example order and count")
            previous: dict[int, int] = {}
            for event in events:
                fields(event, "file_index slots value" + (" mic_A" if distance else ""))
                i = event["file_index"]
                slots = event["slots"]
                check(
                    isinstance(slots, list) and all(index(n) for n in slots),
                    "example slots",
                )
                pos = next(
                    (j for j in positions[tuple(slots)] if j > previous.get(i, -1)),
                    None,
                )
                if pos is None:
                    raise ValueError("Invalid example roster order")
                previous[i] = pos
                by_frame[i].append((severity, event))
        if distance:
            sensitivity = state["sensitivity"][key]
            check(isinstance(sensitivity, list), "sensitivity")
            same(
                [s[:2] for s in sensitivity],
                [[r[0], r[3]] for r in rows if r[3]],
                "flagged pairs",
            )
        for row in rows:
            examples = by_frame.get(row[0], [])
            seen: dict[tuple[int, ...], tuple[int, Data]] = {}
            for severity, event in examples:
                term = tuple(event["slots"])
                prior = seen.setdefault(term, (severity, event))
                check(prior == (severity, event), "duplicate term measurements")
            _distribution(key, row, examples)
        if distance:
            for i, total, bad in sensitivity:
                _sensitivity(key, cells[i], total, bad, by_frame.get(i, []))
