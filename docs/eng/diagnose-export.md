# Diagnose an export without its parent

[Conditional exports and prepared segments](reconstruction.md) describes the separate Exploratory run configurations v6 and v5. Conditional runs have no method presets.

[English guide](README.md) · [Русский](../rus/diagnose-export.md) · [Verified inputs](namd-inspection.md)

Use the installed Core wheel matching your source tree and the optional MDAnalysis 2.10.0 environment. Start with `mania inspect`. It reads each file independently and samples at most the first five and final frames. A readable size mismatch returns 0 with readiness blocked. Required preflight returns 3. Neither inspection nor an ordinary dry-run performs this diagnostic scan.

## Synthetic walkthrough

Run this Bash block from the matching source root in the active environment. It creates a new workspace, separate inputs and two new records. The generator needs the source example. All MANIA commands use installed code.

```sh
set -eu
source_dir="$PWD"
lab=$(mktemp -d)
cd "$lab"
python -IB "$source_dir/examples/prepare_diagnostic_fixture.py" clean
python -IB "$source_dir/examples/prepare_diagnostic_fixture.py" fault --fault
python -IB -m mania inspect --engine namd --psf fault/full.psf \
  --dcd fault/slots.dcd --selection protein --format json
python -IB -m mania diagnose-export scan --request clean/request.json --output clean.json
python -IB -m mania diagnose-export scan --request fault/request.json --output fault.json
python -IB -m mania diagnose-export read --record fault.json
python -IB -m mania diagnose-export revalidate --record clean.json --request clean/request.json
```

The example has 18 source atoms, 14 protein slots in two segments and nine file frames. The first map skips interleaved waters. The clean record reports 108 bond checks, 54 angles and 18 each of peptide distances, orientations and signed volumes. Chemistry is unresolved. The other file exchanges two slots at index 6, outside discovery. The first failed bond joins slots 0 and 1. Both scans end with execution blocked.

### Review one synthetic type

Continue in the same shell. The fixture specifies nitrogen for the four backbone N sites. Its synthetic MASS row deliberately omits the element. In real work use independent chemical evidence. An atom type name alone cannot establish the assignment. The new record covers all 14 selected atoms and still blocks execution.

```sh
cd "$lab/clean"
printf 'MASS 1 C 12 C\nMASS 2 N 14\nMASS 3 OW 16 O\n' > synthetic.prm
python -IB - <<'PY'
import json
from pathlib import Path
request = json.loads(Path("request.json").read_text())
request.update(definitions=["synthetic.prm"], candidates=[{"name":"protein"}])
with open("draft-request.json", "x") as f:
    json.dump(request, f)
request["candidates"][0]["reviews"] = ["nitrogen.json"]
with open("reviewed-request.json", "x") as f:
    json.dump(request, f)
PY
python -IB -m mania diagnose-export scan --request draft-request.json --output draft.json
python -IB -m mania diagnose-export review --record draft.json --request draft-request.json \
  --candidate protein --type N --element N --reviewer "Synthetic example" \
  --rationale "The synthetic fixture specifies nitrogen for these sites." \
  --output nitrogen.json
python -IB -m mania diagnose-export scan --request reviewed-request.json --output reviewed.json
python -IB -m mania diagnose-export revalidate --record reviewed.json --request reviewed-request.json
```

## Supply files and hypotheses

A minimal UTF-8 request for the clean example, relative to its own directory, is

```json
{"schema_version":"mania.export_request.v1","psf":"full.psf",
 "replicas":[{"name":"example","dcd":"slots.dcd","frames":"all"}]}
```

* Supply distinct literal paths, absolute or relative to the request, without symlinks or traversal. Use a fresh output in an existing private directory. Records include paths, file hashes, cited lines and supplied attribution. Keep them private. Inputs and earlier outputs are never replaced. Requests and auxiliary JSON are limited to 16 MiB per file, records to 512 MiB. Duplicate keys, extra request fields, implicit bases and Boolean indices are invalid.
* Add named entries to `replicas` to compare files. Use `"all"` or a nonempty ordered list of distinct zero-based file indices such as `[0,2,8]`. An explicit scan hashes entire inputs even with a sparse selector. It streams the selected coordinates. Omit `psf`, candidates and definitions for DCD-only diagnostics. Use complete three-dimensional XYZ DCD files with no fixed atoms.
* With a PSF the default candidate uses MDAnalysis `protein`, sorted in source order, with guessing disabled. This assumes exactly those atoms in that order. To compare proposals add `"candidates":[{"name":"protein"},{"name":"alternative","ordered_list":"order.json"}]`. Use a producer-supplied list with `base` (integer 0 or 1), `indices` (integer array in export order) and `origin` (nonblank explanation). No VMD equivalence is assumed. The first difference, affected local slots, residue and segment identities, protein selection and term ordinals are under `comparisons`. Exchangeable segments can preserve geometry and change assignments. One surviving map never proves uniqueness.
* Optional `definitions` is an ordered array of exact .prm, .rtf, .str or .crd paths. These are supplied sources, without a historical parameter-use claim. Review the selected type counts, masses, every MASS citation, outside issues and crossing terms. An element requires consistent direct evidence or a scoped decision on a reviewable draft. Use `mania diagnose-export review --record FILE --request REQUEST --candidate NAME --type TYPE --element SYMBOL --reviewer PERSON --rationale WHY --output NEW.json` with actual attribution and evidence. Add `"reviews":["NEW.json"]` to that candidate in a new request and scan to a new record. The receipt binds map, PSF, type counts, ordered sources and citations. A native control or a blank rationale is invalid.
* A replica can separately name `coordinates` (.coor), `velocities` and `cell_state`. The latter two are inventory only. Supported coordinates use a unique little- or big-endian signed int32 full atom count followed by exactly 3N finite float64 XYZ values in Å, in PSF order. The format does not encode units or distinguish velocities. Check the original file role. An optional `link` names independent JSON with `schema_version` equal to `mania.snapshot_link.v1`, lowercase `psf_sha256`, `dcd_sha256`, `coordinates_sha256`, matching `replica`, nonnegative integer `step` and `file_index`, `transformation` equal to `none` and nonblank `provenance`. Use existing independent evidence only. Without it omit the link. At the linked selected index only, projected float64 coordinates rounded once to float32 must match exactly. A mismatch contradicts that point. A missing, incompatible or untested link is insufficient. Neither custody nor the step is independently authenticated here.

A malformed `MASS` line with an exact type key affects each population containing that type. For example, `MASS 4 OW` leaves selected C and N coverage intact if OW occurs only outside the map. A type shared by both populations affects both. A line with no identifiable type, such as `MASS` alone, leaves an unresolved source issue in both. Check `coverage.verified` and `coverage.issues` even when the pending type list is empty.

### Reissue earlier decisions

Both CLI and Python require the original, independently retained request for review. In Python call `review(record, output, request=request, candidate=name, atom_type=key, element=symbol, reviewer=person, rationale=why)` using the same request form as the scan. MANIA reopens the request inputs and compares the PSF, ordered list or protein rule, projected terms and counts, ordered definition files, citations, prior decisions and current draft to the display. It checks file stability before creating the receipt. This step does not read or rehash the trajectory. Use explicit `revalidate` to compare all sources.

Only `mania.projected_review.v2` receipts are accepted on a new scan. For an older decision, retain the original record, scan its sources without v1 receipts to a fresh record, examine the current draft and issue a new decision with its request. Rescan to a separate destination including the new receipt. Do not edit an old version field or digest. Consistent historical diagnostics may be read offline. Their earlier decisions convey no current approval. These records are unsigned. Source replay and checksums cannot verify who supplied a rationale or whether a human judgment is correct.

## Interpret the record

Use `--format json` for the CLI envelope (`verification` and `record`). The saved `mania.export_diagnostic.v1` record contains `evidence` and its SHA-256. In Python import `scan`, `read_diagnostic`, `revalidate` and `review` from `mania.preprocessing.namd_diagnostic`. Call `scan(request, output)`, `read_diagnostic(record)` or `revalidate(record, request)` with pathlib paths. A typed `DiagnosticRequest` from `mania.preprocessing.namd_diagnostic_models` can replace the request path. Its relative paths use the current directory. Replay with the same form. Offline reading checks the seal and internal consistency only. Explicit revalidation rebuilds from the independently retained request and original sources with the same software. A coordinated replacement of all evidence cannot be detected without independent bindings.

* `candidates` stores zero-based slot-to-source maps. Source serials are one-based. Chain IDs remain null. PSF segment, residue, insertion, atom and exact decimal fields stay distinct. Terms retain multiplicity and order after renumbering. Partial residues, ambiguous identities and crossing terms block the projection. Only a single `1 0 !NGRP` with exactly `0 0 0` is accepted as a nonempty default group without internal boundaries. Other material group encodings or unsupported sections leave independent DCD checks available. Verified export rules are unchanged.
* `files[].frames` preserves actual requested order. `selected` covers the listed indices, `full` all file frames and `incomplete` indicates failed coverage. A failed or nonfinite observation cannot complete a clean scan. For each finite frame, `spread_A` is √meanᵢ ‖xᵢ − meanⱼ xⱼ‖² with equal weights and raw coordinates. This is sensitive to wrapping and establishes neither folding nor mass-weighted protein Rg. Nonfinite coordinates give null spread with finite component counts and examples. Raw DCD delta bytes confer no time.
* `continuity` compares identical decoded XYZ arrays in slot order after fingerprint hits. It reports equal groups, frozen runs (replica, group, inclusive start and end), repeated blocks within and between files, and cell changes separately. Comparability requires the same slot meaning and representation. Only adjacent selected file indices get a jump test. A maximum raw same-slot displacement above 5 Å is a warning. Imaging can cause it. No restart, deletion or time gap follows.
* `files[].tests` records each proposal. Per-class rows contain file index, compatible, warning, contradiction and indeterminate counts, minimum and maximum. Missing geometry has no measured row. Inspect the roster, unsupported residues, unbonded slots and per-class coverage. Counterexamples use local slots. Up to 16 examples per class and severity, crossing terms per section and repeated blocks per kind are shown with truncation indicators. Totals and the coordinate equality index cover the complete observed population.

For the same PSF and ordered map, the projected topology must agree across proposals. Names, list origins, index bases and review scopes may differ. Within a coordinate equality group, each raw class must have identical counts and extrema for that map. The cell, minimum-image comparison, checkpoint availability and retained examples may differ.

An out-of-range checkpoint link is insufficient. A valid link omitted by a sparse selector remains untested. The offline reader checks that verdicts agree with recorded differences and actual finite observations. Displacement requires both adjacent finite indices in the saved record, including after an interruption or a reversed selection. Offline checks can detect impossible totals, extrema and examples. They cannot reconstruct omitted source terms or all coordinates. Invalid records raise `ValueError` in Python. CLI `read` returns 4 in either format with a bounded error and blocked execution.

### Frozen raw screens

`mania.raw_geometry.v1` uses binary32 XYZ and binary64 arithmetic. The [implementation](../../src/mania/preprocessing/namd_geometry.py) records the conservative limits below, checked with synthetic vector controls. They are proposed diagnostic policy pending scientific review. They supply no equilibrium parameters.

| Class | Interpretation |
| --- | --- |
| Raw bonds and peptide links | Outside [0.6, 2.5] Å for any supplied bond or [1.0, 1.8] Å for an explicit inter-residue protein C–N link contradicts the raw geometry. Chain breaks create no links. Other bonds including disulfides receive the generic screen. |
| Supplied angles | Below 35° contradicts the screen. Above 175° warns. |
| Peptide orientation | For bonded Cα–C–N–Cα, unsigned plane angle within 30° of 0° or 180° includes cis and trans, including proline. Intermediate angles warn. |
| Signed Cα geometry | For listed standard L residue names with bonded N, C and Cβ and at most one extra HA, use the scalar triple product of the three unit vectors from Cα in that order. Values below −0.05 contradict the L hypothesis. Absolute values ≤0.05 or undefined vectors are indeterminate. Glycine is inapplicable. Unsupported patches, other centres and missing groups receive no stereochemical assignment. |

Before classification and recording, the normalized signed triple product is constrained to its mathematical range [−1, 1] to remove floating-point overshoot. Undefined directions remain indeterminate. The offline reader rejects stored values outside this range.

All margins are provisional heuristics. The broad bond range tests gross collapse and separation, the narrower C–N band challenges a specific linkage, and the angular bounds flag collapse, near-linearity and twisting. The small signed-volume band withholds an assignment near a flat centre. The independent synthetic Fischer construction places N on the left and H on the right toward the viewer, with carboxyl above and methyl below pointing away. The ordered unit triple product is positive and changes sign under reflection. This checks the sign convention only. None of the synthetic controls validates a universal physical cutoff.

Only if the replica's DCD basis and units are independently trusted, set `trusted_cell` to `orthogonal-cosines` or `orthogonal-degrees`. The six fields must give positive Å lengths at positions 0, 2, 5 and exactly three zeros or three 90s respectively. Invalid, missing, incompatible and triclinic cells yield null MIC. For each flagged distance use the nearest periodic image per axis for comparison only. `sensitivity` lists index, raw contradictions and remaining MIC contradictions or null. No coordinate changes, preparation claim or reversal of the raw decision follows.

In a trusted orthogonal 10 Å box the pair at 0.1 and 9.9 Å changes from about 9.8 to 0.2 Å, still outside the generic screen. The pair at 0.5 and 9 Å changes from 8.5 to 1.5 Å, inside the screen. The pair at 0 and 4 Å stays at 4 Å. All three raw contradictions remain.

The inert `draft` lists surviving hypotheses, unresolved alternatives and missing chemistry. No method is eligible. Historical order, parent indices, physical time and PBC remain unverified. An inspection or diagnosis can return 0 with blocked conclusions. Usage errors return 2, unavailable prerequisites 3, incomplete scans or integrity and publication errors 4 and cancellation 130. Preserve the request and previous good records. Never use these records as a run configuration or authority.
