# Conditional exports and external segment preparation

[English guide](README.md) · [Русский](../rus/reconstruction.md) · [Diagnostics](diagnose-export.md) · [Verified segments](namd-inspection.md#verified-segments)

Use a matching installed Core wheel with MDAnalysis 2.10.0. Both routes require one independent Exploratory input, a new result directory and a declaration of unverified PBC for the examples. Neither grants scientific validation, a physical imaging guarantee or authoritative release eligibility.

| Evidence | What MANIA can use |
| --- | --- |
| Full PSF, shorter DCD, selected chemistry and reviewed hypothesis, parent missing | Local file order under one acknowledged hypothesis. The diagnostic remains inert. |
| Original segments, raw ordered subset, external operations and prepared DCD | Verified writes and time, including gaps. Each translation must be reproducible. |

A failed verified request stops in its own route. Recover its evidence where possible. Neither ordinary Exploratory nor the older `frame_only` policy enables conditional calculations.

## Synthetic walkthrough

Run the three Bash blocks in one shell, starting in the source directory matching your installation. The artificial 1 Å cutoff makes the middle frame empty. It is specific to the example. Real work requires independent chemical evidence and your own decision.

```sh
set -eu
source_dir="$PWD"
lab=$(mktemp -d)
cd "$lab"
python -IB "$source_dir/examples/prepare_conditional_fixture.py" local
cd local
python -IB -m mania diagnose-export scan --request selected.json --output scan.json
methods='{"contacts":{"cutoff_distance":1.0},"static_rin":{}}'
args=(--request selected.json --record scan.json --replica example --candidate protein)
python -IB -m mania reconstruct review "${args[@]}" --methods "$methods" \
  --root minimal --output review.json
# Synthetic decision only
accept=(--accept-uncertain-order --reviewer "Synthetic example" \
  --decision "Accept uncertain protein order for this synthetic selection only" \
  --pbc "Raw coordinates, unknown imaging")
python -IB -m mania reconstruct acknowledge "${args[@]}" "${accept[@]}" --review review.json \
  --methods "$methods" --root minimal --output minimal.yaml
python -IB -m mania inspect --config minimal.yaml --preflight --format json
python -IB -m mania run --config minimal.yaml --dry-run --format json
python -IB -m mania inspect --config minimal.yaml --verify-derived
python -IB -m mania run --config minimal.yaml
python -IB -m mania artifacts validate --root minimal
```

The proposed selection skips four interleaved waters. Review the map digest, alternatives, first difference, affected counts, requested and scanned indices, geometry counters, jumps, warnings, outside issues and method decisions. The deliberately malformed water definition is outside the selected population. A shared type would affect both. Keep the independent request, its attachments, the diagnostic and the YAML. They can contain identifying information.

### Expanded example

The new method options and equivalent range selector receive a separate acknowledgement. The original scan remains reusable because it covers exactly indices 1, 4 and 7.

```sh
expanded='{"contacts":{"cutoff_distance":1.0},"static_rin":{},"communities":{},
"typed_interactions":{},"temporal_rin":{"window_size":3,"step_size":1},
"fingerprints":{},"pca":{},"clustering":{"basis":"fingerprint","max_k":2},
"rg":{"selection":"protein"},"rmsd":{"fit_selection":"protein",
"evaluation_selection":"protein","reference":{"kind":"first_selected"}},
"rmsf":{"fit_selection":"protein","atom_selection":"protein"},
"sasa":{"target_selection":"segid A","frame_stride":2}}'
args+=(--frames '{"start":1,"stop":9,"stride":3,"max_frames":3}')
python -IB -m mania reconstruct review "${args[@]}" --methods "$expanded" \
  --root expanded --output expanded-review.json
python -IB -m mania reconstruct acknowledge "${args[@]}" "${accept[@]}" --review expanded-review.json \
  --methods "$expanded" --root expanded --output expanded.yaml
python -IB - <<'PY'
from mania.run_config import load_run_config
from mania.workflow import run
from mania.result_readers import validate_run_artifacts
result = run(load_run_config("expanded.yaml"))
matrix = result.inputs[0].values["fingerprints"]
print([row[0] for row in matrix.values])
print(validate_run_artifacts("expanded").summary.status)
PY
```

Expect `[1, 0, 1]` and `completed`. In `systems/s0001/t0001/preprocessing/protein_contact_edges.csv`, the frequency is 2/3. SASA uses global ordinals 0 and 2, file indices 1 and 7. A historical sparse two-row table without completion evidence still uses 2/2.

## Admission and interpretation

* Use the [diagnostic request and chemistry review](diagnose-export.md) with explicit paths and a strictly increasing zero-based frame list or `"all"`. Preserve every genuine competing proposal. One compatible candidate cannot establish historical order. A surviving different assignment needs independent resolution. Do not remove a competing proposal to obtain a run.
* `reconstruct review` creates an inert `mania.reconstruction_review.v2` from the saved evidence. It names each proposal, the effective type assignments and decisions, source and scan digests, the selector, profile, representation, effective methods, attachments and eligibility. Large index rosters have a count, digest and locator. The review uses retained scan evidence and topology prerequisites. It defers raw-coordinate replay. Conflicting supported assignments on a viable map block either choice, even when both proposals use the same order. Outside-only chemistry issues remain visible.
* Pass a closed JSON object of [method options](configuration.md) to `--methods`. Supply `--reference` and `--mapping` for annotation-dependent work and the required annotation path in its method. Relative command paths use the working directory. `--frames` uses exclusive stop, stride and limit or increasing explicit indices. The resolved sequence must match the scan exactly. For wider coverage, retain contrary evidence and make a fresh request and scan.
* `reconstruct acknowledge --review FILE` requires the retained v2 review, uncertainty flag, reviewer, nonblank decision and PBC declaration. MANIA reproduces the review scope, replays sources and checks the review and attachments through publication. It creates `mania.run_config.v6` with `mode: exploratory`, `systems[].reconstruction.kind: conditional_reconstruction` and the identity of the review file. Any changed selector, proposal, setting or attachment requires a fresh review and decision. The separate chemistry decision uses `mania.projected_review.v2`. These records are unsigned.
* Historical v1 reviews and unbound v4 configurations require a fresh v2 review and v6 acknowledgement before execution. Historical archives can still be checked under their recorded scope. Detached read-back and relocating the result directory remain supported under the existing source and checksum rules.
* Ordinary inspection and planning check paths, header extent and scope. The v4 configured inspection and v5 plan show pending checks. Explicit `--verify-derived` and execution reopen original evidence, repeat all applicable checks for every requested frame, build an in-memory projected topology without guessing and check the actual reader. A positive screen is conditional. The [provisional geometry limits](diagnose-export.md) have no empirical qualification. Angular and displacement warnings remain visible. Missing required classes, unbonded slots, unresolved stereochemistry, unsafe cuts, contradictions and unresolved selected chemistry block use. Cell sensitivity cannot repair XYZ.
* Protein contacts and typed layers use the retained definitions, priority and static graph with centrality. Communities, temporal RIN, fingerprints, PCA and clustering keep their existing sample, rank and degeneracy checks. Windows use observed file order. No kinetics or durations follow. Rg needs an explicit selection and positive PSF masses. Fitted RMSD and RMSF need proper fits and references, with at least two RMSF frames. SASA uses 3,840 points, supported radii and explicit disjoint observed atoms for any environment. Omitted partners stay absent. Physical windows, mapped legacy Cα RMSD, time-matched aggregation, verified replay, mixed groups, profiles and Dataset-v1 are unavailable. Only requested methods and their dependencies are activated.
* Conditional SASA keeps its reviewed options. An omitted `frame_stride` uses the effective default of 1 in planning, measurement and read-back. `"enabled": false` leaves SASA unrequested. Changing the effective stride requires a new review and acknowledgement. The 3,840-point grid and the independent SASA stride apply.
* Read `summary.json` and `run_plan.json` with `mania.result_readers.validate_run_artifacts`. Summary v5 and provenance v0.7 carry the conditional scope or its configuration and warnings. Keep `SCIENTIFIC_VALIDATION_NOT_PERFORMED`, `PBC_UNVERIFIED`, the hypothesis digest and `authoritative_release_eligible=false` with every output. The v1 local ledger in `preprocessing/local_observations.json` binds source identities, selector, local-to-source residue domain, method protocols and observed rows. Dependent layers refer to contacts. A complete empty observation supplies zero only inside its evaluated domain. Failed, cancelled, excluded and never attempted work supply no zeros. Incomplete populations withhold full aggregates. Clock, parent, segment and step remain unknown.
* Archive validation checks technical integrity, including mandatory evidence hashes with optional checksums off. The minimal archive can be checked detached. Input checksum mode and external authorities can require originals. For source verification rerun configured inspection with `--verify-derived` before execution, or replay the unchanged configuration with a fresh `output.root`. A coherent replacement of all records cannot be detected without independent evidence. Usage errors return 2, blocked prerequisites 3, execution or archive errors 4 and cancellation 130. A readable failed archive can validate with exit 0.
* In Python use `mania.preprocessing.namd_reconstruction_cli.prepare` with keyword paths `request, record, root, output`, names `candidate, replica` and a methods dictionary. Omit decision fields for review. After reviewing that file pass `review=review_path, accepts_uncertain_order=True, reviewer=..., decision=..., pbc=...`. For full source replay call `mania.preprocessing.namd_runtime.inspect_configured_inputs(path, verify_derived=True)` with a pathlib path.

## Verify prepared coordinates from original segments

```sh
cd "$lab"
python -IB "$source_dir/examples/prepare_translated_fixture.py" translated
cd translated
python -IB -m mania inspect --config translated.yaml --verify-derived --format json
python -IB -m mania run --config translated.yaml --dry-run
python -IB -m mania run --config translated.yaml
python -IB -m mania artifacts validate --root results-translated
```

The external example translates the solvent group by +40 Å on x. Expect `completed_with_skips`. Verified times are 10, 20, 30, 50 and 60 ps. The missing 40 ps contributes no zero. Full contacts and dependent static RIN are withheld. Resolved physical windows retain their original semantics.

Use `mania.run_config.v5` with `namd_input.time.kind: verified_segments` and the existing [exact raw order and lineage](namd-inspection.md#verified-segments). Supply the subset topology, one prepared runtime DCD and `preparation` with `kind: prepared_segments`, `raw_subset`, `parent_elements`, `operations` and `operations_sha256`. Parent and subset controls must agree on assignments and definition sources. See the [synthetic producer](../../examples/prepare_translated_fixture.py) for the closed `mania.segment_preparation.v1` record.

The order digest binds the original configurations, logs, restarts, atom map and writes through lineage. The producer supplies version, byte digests, groups partitioning all zero-based slots without residue or bond cuts and every frame’s segment, parent index, step, box lengths and integer group shifts. Raw extraction checks XYZ exactly. The second verification independently compares all three orthogonal cosine cell records, requires positive lengths and zero angle cosines, adds each integer shift times the corresponding length in Å in binary64, then rounds once to binary32 and checks all prepared positions exactly. Alignment, triclinic cells and other operations are unsupported. No kernel changes coordinates. The proof leaves method-specific fit, selection and physical PBC suitability independent.

After exact replay, MANIA checks the geometry within each translated group and across groups sharing a translation in each frame. Relative component errors must span at most one binary32 spacing at the original scale on that axis, using the larger of the maximum absolute source coordinate and the source span. Each group uses its own original scale for its local check. The joint check uses the combined scale and rejects collapse between groups. Distinct original positions must remain distinct. The check uses one frame at a time and sorts positions to detect collapse. Diagnostics name the affected frame and groups. This is a numerical precision check.

Deep inspection and execution also check each method's selected atoms. Groups used together must have the same shift on each frame used by that method. This applies to paired selections such as the RMSD fit and measurement groups and SASA target and environment. For example, an isolated protein remains eligible when a solvent group shifts separately. A measurement across both requires a shared shift. Coordinate-dependent atom selections need independent support and are refused in this route. The existing Exploratory PBC and Rg restrictions apply.

Read plan and summary v6, provenance v0.8 and `preprocessing/frame_evidence.json` v2 with the source files available. Archive checking replays the chain. For attempt IDs, replacement rollback and cleanup warnings, see [Result publication and replacement](outputs.md#publication).
